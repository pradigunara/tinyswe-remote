from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from .config import (
    LOOPBACK_HOST,
    GatewayConfig,
    backend_spec,
    read_configuration,
    secure_private_directory,
    secure_private_tree,
)

# Generous by default: a remote coding agent plausibly runs a build or a test
# suite through `run`, and the 120s default would cut that off with no hint. The
# values are passed through if the operator already set them.
BACKEND_TIMEOUT_DEFAULT = "600"
BACKEND_MAX_TIMEOUT_DEFAULT = "900"


def _bunx_path() -> str:
    found = shutil.which("bunx")
    if found is None:
        raise RuntimeError("bunx is required to launch the tinyswe-mcp stdio backend.")
    return found


def _backend_environment(workspace_root: Path) -> dict[str, str]:
    """Environment for the backend process.

    `TINYSWE_MCP_ROOT` is what confines every file tool. It is passed explicitly
    rather than inherited so the workspace cannot be widened by an unrelated
    variable in the launching shell.
    """
    environment = dict(os.environ)
    environment["TINYSWE_MCP_ROOT"] = str(workspace_root)
    environment.setdefault("TINYSWE_MCP_TIMEOUT", BACKEND_TIMEOUT_DEFAULT)
    environment.setdefault("TINYSWE_MCP_MAX_TIMEOUT", BACKEND_MAX_TIMEOUT_DEFAULT)
    # A remote caller never sees stderr, so keep the backend's own noise minimal.
    environment.setdefault("TINYSWE_MCP_LOG", "warn")
    return environment


def _new_backend(workspace_root: Path, backend_umask: int) -> Any:
    """Build the proxy that fronts the stdio backend.

    `mode="legacy"` pins the wire era to the `initialize` handshake, and that is
    deliberate rather than incidental. FastMCP's client defaults to `auto`, which
    opens with `server/discover` (protocol 2026-07-28). tinyswe-mcp is built on
    `@modelcontextprotocol/server` 2.4.0, whose newest published release stops at
    `2025-11-25` and answers `server/discover` with `-32601 Method not found`.
    The result was `Invalid request parameters` on `tools/list`.

    Pinning the era here is the right place to fix it: a proxy's job is to adapt,
    and the `initialize` handshake is supported by every server revision since
    2024-11-05. That way the gateway does not break whenever the backend's SDK
    and FastMCP's client disagree about which era is current.
    """
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport
    from fastmcp.server import create_proxy

    bunx = _bunx_path()
    environment = _backend_environment(workspace_root)
    # The umask launcher keeps files the agent writes private to this user, since
    # a remote caller can create files the operator never asked for.
    umask_launcher = (
        "import os,sys; mask=int(sys.argv[1],8); command=sys.argv[2:]; "
        "os.umask(mask); os.execvp(command[0], command)"
    )
    transport = StdioTransport(
        command=sys.executable,
        args=["-c", umask_launcher, f"{backend_umask:o}", bunx, backend_spec()],
        env=environment,
    )
    return create_proxy(Client(transport, mode="legacy"), provider_error_strategy="raise")


def _public_base_url(config: GatewayConfig) -> str:
    """The issuer URL clients will see.

    Normally this is derived from the configured hostname. The override exists
    for loopback verification, where the gateway listens on a non-443 port and
    the derived URL would advertise port 80. It is not for production: the value
    must match the hostname the client actually reaches.
    """
    override = os.environ.get("TINYSWE_REMOTE_PUBLIC_URL", "").strip()
    if override:
        if not override.startswith(("http://", "https://")):
            raise RuntimeError("TINYSWE_REMOTE_PUBLIC_URL must start with http:// or https://")
        return override.rstrip("/")
    return config.public_base_url


def _auth_provider(config: GatewayConfig, base_url: str):
    """The gateway is its own authorization server; there is no upstream IdP."""
    from .auth import SharedSecretOAuthProvider

    return SharedSecretOAuthProvider(
        client_id=config.client_id,
        client_secret=config.client_secret,
        base_url=base_url,
        allowed_redirect_uris=config.allowed_redirect_uris,
    )


def _new_app(
    auth_provider: Any,
    workspace_root: Path,
    backend_umask: int,
    readiness_id: str,
):
    from fastmcp import FastMCP
    from starlette.responses import Response

    app = FastMCP("tinyswe-remote gateway", auth=auth_provider)
    app.provider_error_strategy = "raise"
    app.mount(_new_backend(workspace_root, backend_umask))

    @app.custom_route(
        f"/_tinyswe-remote-ready/{readiness_id}",
        methods=["GET"],
        include_in_schema=False,
    )
    async def readiness(_request):
        return Response(status_code=204)

    return app


def run_production(
    state_home: Path, port: int, readiness_id: str, workspace_root: Path
) -> None:
    backend_umask = os.umask(0o077)
    config: GatewayConfig = read_configuration(state_home)
    state_home = secure_private_directory(state_home)
    fastmcp_home = secure_private_directory(state_home / "fastmcp")
    os.environ["FASTMCP_HOME"] = str(fastmcp_home)
    os.environ["FASTMCP_LOG_LEVEL"] = "WARNING"

    auth_provider = _auth_provider(config, _public_base_url(config))
    secure_private_tree(fastmcp_home)
    app = _new_app(auth_provider, workspace_root, backend_umask, readiness_id)
    app.run(transport="http", host=LOOPBACK_HOST, port=port)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the authenticated tinyswe-mcp HTTP gateway.")
    parser.add_argument("--state-home", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--readiness-id", required=True)
    # Required, not defaulted: `launch` resolves the root from the caller's
    # directory, and a silent fallback here would expose the wrong tree.
    parser.add_argument("--workspace-root", type=Path, required=True)
    arguments = parser.parse_args()
    if not 1 <= arguments.port <= 65535:
        print("Gateway port must be between 1 and 65535.", file=sys.stderr)
        return 2
    try:
        run_production(
            arguments.state_home,
            arguments.port,
            arguments.readiness_id,
            arguments.workspace_root,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"tinyswe-remote gateway failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
