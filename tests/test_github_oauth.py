"""GitHub OAuth: the two properties a connection depends on.

Run with `uv run python tests/test_github_oauth.py`.

The first property is why this project moved off its own authorization server.
Google's Connected Apps platform lists `registration_endpoint` as a mandatory
metadata field and relies on Dynamic Client Registration, so a server without it
cannot be connected to at all, whatever credentials the user types. The old
provider disabled registration on purpose, which is exactly what stopped Gemini.

The second property is what makes registration safe. Once any client may
register, signing in to GitHub is the only authentication step, and every GitHub
account in the world can do that. The login allowlist is the real boundary, and
it is enforced per request rather than only at login.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastmcp.server.auth.providers.github import AccessToken, GitHubProvider
from starlette.applications import Starlette

from tinyswe_remote.auth import OwnerOnlyGitHubProvider
from tinyswe_remote.config import (
    ConfigurationError,
    GatewayConfig,
    read_configuration,
    write_configuration,
)

failures = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global failures
    if condition:
        print(f"  ok   {label}")
    else:
        failures += 1
        print(f"  FAIL {label}{f'  {detail}' if detail else ''}")


BASE = "https://tinyswe.detase.men"


async def asgi_get(app, path: str):
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "server": ("tinyswe.detase.men", 443),
        "client": ("127.0.0.1", 1),
        "headers": [(b"host", b"tinyswe.detase.men")],
    }
    out = {"status": None, "body": b""}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            out["status"] = message["status"]
        elif message["type"] == "http.response.body":
            out["body"] += message.get("body", b"")

    await app(scope, receive, send)
    return out


def build(allowed: tuple[str, ...] = ("pradigunara",)) -> OwnerOnlyGitHubProvider:
    return OwnerOnlyGitHubProvider(
        github_client_id="dummy-client-id",
        github_client_secret="dummy-client-secret",
        base_url=BASE,
        allowed_logins=allowed,
    )


async def main() -> int:
    # --- 1. The metadata field Gemini requires ---
    provider = build()
    app = Starlette(routes=provider.get_routes("/mcp"))
    response = await asgi_get(app, "/.well-known/oauth-authorization-server")
    metadata = json.loads(response["body"])
    check("metadata is served", response["status"] == 200, str(response["status"]))
    check(
        "registration_endpoint is advertised",
        bool(metadata.get("registration_endpoint")),
        "Gemini cannot connect without it",
    )
    check(
        "it points at the gateway's own /register",
        str(metadata.get("registration_endpoint", "")).endswith("/register"),
        str(metadata.get("registration_endpoint")),
    )
    check("response_types_supported contains code", "code" in metadata.get("response_types_supported", []))
    check("PKCE S256 is advertised", "S256" in metadata.get("code_challenge_methods_supported", []))
    # A public client registers with `none`, which the old server could not do.
    check(
        "public clients may authenticate with none",
        "none" in metadata.get("token_endpoint_auth_methods_supported", []),
        str(metadata.get("token_endpoint_auth_methods_supported")),
    )

    # --- 2. The allowlist is the real boundary ---
    try:
        build(())
        check("an empty allowlist is refused", False, "constructed with no allowed logins")
    except ValueError:
        check("an empty allowlist is refused", True)

    async def token_for(login: str) -> AccessToken | None:
        """Run load_access_token with the upstream check stubbed out."""
        provider = build(("pradigunara",))
        original = GitHubProvider.load_access_token

        async def fake(_self, _token: str):
            return AccessToken(
                token="t",
                client_id="c",
                scopes=["user"],
                expires_at=None,
                subject="26076000",
                claims={"login": login},
            )

        GitHubProvider.load_access_token = fake
        try:
            return await provider.load_access_token("t")
        finally:
            GitHubProvider.load_access_token = original

    check("an allowed login is accepted", (await token_for("pradigunara")) is not None)
    # GitHub logins are case-insensitive, and the stored list is lowercased.
    check("the comparison ignores case", (await token_for("Pradigunara")) is not None)
    check("another account is refused", (await token_for("someone-else")) is None)
    check("a token with no login claim is refused", (await token_for("")) is None)

    # --- 3. Configuration refuses the shapes that would open the gateway ---
    # A dot-directory in $HOME, not tempfile: the state directory must sit outside
    # a Git worktree, and /tmp here has a .git above it.
    import shutil

    home = Path.home() / ".tinyswe-remote-test-github"
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(mode=0o700)
    try:
        root = home
        good = GatewayConfig(
            public_hostname="tinyswe.detase.men",
            github_client_id="Ov23li",
            github_client_secret="secret",
            allowed_logins=("pradigunara",),
        )
        write_configuration(root, good)
        loaded = read_configuration(root)
        check("a configuration round-trips", loaded == good, str(loaded))
        check("the callback URL is derived", loaded.callback_url == f"{BASE}/auth/callback", loaded.callback_url)

        # The old schema must be reported as needing setup, not half-read.
        (root / "config.json").write_text(
            json.dumps(
                {
                    "public_hostname": "tinyswe.detase.men",
                    "client_id": "tinyswe-remote",
                    "client_secret": "old",
                    "allowed_redirect_uris": [],
                }
            )
        )
        try:
            read_configuration(root)
            check("the pre-GitHub schema is refused", False, "it was read")
        except ConfigurationError as error:
            check("the pre-GitHub schema is refused", "predates GitHub OAuth" in str(error), str(error))

        # An empty list would admit every GitHub account.
        (root / "config.json").write_text(
            json.dumps(
                {
                    "public_hostname": "tinyswe.detase.men",
                    "github_client_id": "Ov23li",
                    "github_client_secret": "secret",
                    "allowed_logins": [],
                    "allowed_redirect_uris": [],
                }
            )
        )
        try:
            read_configuration(root)
            check("an empty allowlist is refused by the config", False, "it was read")
        except ConfigurationError as error:
            check("an empty allowlist is refused by the config", "at least one" in str(error), str(error))
    finally:
        shutil.rmtree(home, ignore_errors=True)

    print(f"\n{'GITHUB OAUTH TESTS PASSED' if failures == 0 else f'{failures} FAILURE(S)'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
