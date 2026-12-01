"""Client authentication at /token, exercised without a network or a tunnel.

Run with `uv run python tests/test_oauth_client_auth.py`. There is no pytest in
this project, so the checks are plain asserts with a count, and a non-zero exit
means a failure.

The defect this guards: the discovery document advertises both
`client_secret_post` and `client_secret_basic`, and `EitherLocationAuthenticator`
says it accepts either location. It required `client_id` in the form body even
when the Basic header carried it, so a client that authenticates the standard
way -- credentials only in the header -- was told "Missing client_id" while the
metadata promised it would work.
"""

from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp.server.auth.middleware.client_auth import AuthenticationError
from starlette.requests import Request

from tinyswe_remote.auth import EitherLocationAuthenticator, SharedSecretOAuthProvider

CLIENT_ID = "tinyswe-remote"
CLIENT_SECRET = "s3cret-value-for-tests"

failures = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global failures
    if condition:
        print(f"  ok   {label}")
    else:
        failures += 1
        print(f"  FAIL {label}{f'  {detail}' if detail else ''}")


def make_request(body: bytes, headers: dict[str, str]) -> Request:
    """A minimal ASGI POST request carrying `body` as the form."""
    raw_headers = [
        (b"content-type", b"application/x-www-form-urlencoded"),
        (b"content-length", str(len(body)).encode()),
    ] + [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/token",
        "headers": raw_headers,
        "query_string": b"",
    }

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def basic(client_id: str, secret: str) -> str:
    token = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    return f"Basic {token}"


async def main() -> int:
    provider = SharedSecretOAuthProvider(
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        base_url="http://127.0.0.1:8766",
    )
    authenticator = EitherLocationAuthenticator(provider)

    async def attempt(body: bytes, headers: dict[str, str]):
        try:
            client = await authenticator.authenticate_request(make_request(body, headers))
            return client.client_id, None
        except AuthenticationError as exc:
            return None, exc.message

    # The reported bug: credentials in the header only, as RFC 6749 2.3.1 allows.
    client_id, error = await attempt(b"grant_type=authorization_code&code=x", {"authorization": basic(CLIENT_ID, CLIENT_SECRET)})
    check("accepts Basic auth with no client_id in the form", error is None, str(error))
    check("returns the client from the Basic header", client_id == CLIENT_ID, str(client_id))

    # The original supported form must keep working.
    body = f"grant_type=authorization_code&code=x&client_id={CLIENT_ID}&client_secret={CLIENT_SECRET}".encode()
    client_id, error = await attempt(body, {})
    check("still accepts the secret in the form body", error is None, str(error))
    check("returns the client from the form body", client_id == CLIENT_ID, str(client_id))

    # A wrong secret in either location is still rejected.
    _, error = await attempt(b"grant_type=authorization_code&code=x", {"authorization": basic(CLIENT_ID, "wrong")})
    check("rejects a wrong secret in Basic", error is not None, str(error))

    body = f"grant_type=authorization_code&code=x&client_id={CLIENT_ID}&client_secret=wrong".encode()
    _, error = await attempt(body, {})
    check("rejects a wrong secret in the form", error is not None, str(error))

    # A mismatched pair must not be accepted by mixing the two locations.
    _, error = await attempt(b"grant_type=authorization_code&code=x", {"authorization": basic("someone-else", CLIENT_SECRET)})
    check("rejects an unknown client id in Basic", error is not None, str(error))

    # No credentials at all is still a failure.
    _, error = await attempt(b"grant_type=authorization_code&code=x", {})
    check("rejects a request with no credentials", error is not None, str(error))

    # The authenticator is only half the path. The SDK token handler builds its
    # request model from the form, so Basic auth failed again after
    # authentication with "client_id: Field required". This walks the real
    # routes: /authorize issues a code, /token redeems it with a Basic header.
    #
    # Driven through ASGI directly rather than with an HTTP client: httpx is not
    # a dependency here, and adding one just for this is not worth it. The
    # endpoints cannot be called as plain functions, because some are wrapped in
    # ASGI middleware.
    from urllib.parse import parse_qs, urlencode, urlparse

    from starlette.applications import Starlette

    app = Starlette(routes=provider.get_routes("/mcp"))

    async def asgi(method: str, path: str, query: str = "", body: bytes = b"", headers: dict[str, str] | None = None):
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "root_path": "",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 12345),
            "headers": [(b"host", b"testserver")] + [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        }
        sent: dict[str, object] = {"status": None, "headers": {}, "body": b""}

        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message: dict[str, object]) -> None:
            if message["type"] == "http.response.start":
                sent["status"] = message["status"]
                sent["headers"] = {k.decode().lower(): v.decode() for k, v in message["headers"]}  # type: ignore[union-attr]
            elif message["type"] == "http.response.body":
                sent["body"] = sent["body"] + message.get("body", b"")  # type: ignore[operator]

        await app(scope, receive, send)
        return sent

    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    challenge = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    redirect = "https://gemini.google.com/oauth"

    async def code_for() -> str:
        response = await asgi(
            "GET",
            "/authorize",
            query=urlencode(
                {
                    "response_type": "code",
                    "client_id": CLIENT_ID,
                    "redirect_uri": redirect,
                    "state": "xyz",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                }
            ),
        )
        location = response["headers"]["location"]  # type: ignore[index]
        return parse_qs(urlparse(location).query)["code"][0]

    async def redeem(headers: dict[str, str], fields: dict[str, str]):
        body = urlencode(fields).encode()
        response = await asgi(
            "POST",
            "/token",
            body=body,
            headers={"content-type": "application/x-www-form-urlencoded", **(headers or {})},
        )
        return response["status"], response["body"].decode()  # type: ignore[union-attr]

    status, text = await redeem(
        {"authorization": basic(CLIENT_ID, CLIENT_SECRET)},
        {"grant_type": "authorization_code", "code": await code_for(), "redirect_uri": redirect, "code_verifier": verifier},
    )
    check("exchanges a code with Basic auth end to end", status == 200, text[:200])
    check("returns an access token", '"access_token"' in text, text[:200])

    status, text = await redeem(
        {},
        {
            "grant_type": "authorization_code",
            "code": await code_for(),
            "redirect_uri": redirect,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "code_verifier": verifier,
        },
    )
    check("exchanges a code with form auth end to end", status == 200, text[:200])

    # A wrong secret must still fail at the end of the real route.
    status, text = await redeem(
        {"authorization": basic(CLIENT_ID, "wrong")},
        {"grant_type": "authorization_code", "code": await code_for(), "redirect_uri": redirect, "code_verifier": verifier},
    )
    check("rejects a wrong Basic secret end to end", status == 401, text[:200])

    print(f"\n{'AUTH TESTS PASSED' if failures == 0 else f'{failures} FAILURE(S)'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
