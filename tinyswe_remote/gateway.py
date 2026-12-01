from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from .config import (
    LOOPBACK_HOST,
    GatewayConfig,
    backend_spec,
    bunx_path,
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
    return bunx_path()


def _backend_environment(workspace_root: Path, event_log: Path | None) -> dict[str, str]:
    """Environment for the backend process.

    `TINYSWE_MCP_ROOT` is what confines every file tool. It is passed explicitly
    rather than inherited so the workspace cannot be widened by an unrelated
    variable in the launching shell.

    `TINYSWE_EVENT_LOG` is set only when a viewer is attached. Without it the
    backend writes no telemetry at all, which is the right default for a server
    that may also be launched by hand.
    """
    environment = dict(os.environ)
    environment["TINYSWE_MCP_ROOT"] = str(workspace_root)
    environment.setdefault("TINYSWE_MCP_TIMEOUT", BACKEND_TIMEOUT_DEFAULT)
    environment.setdefault("TINYSWE_MCP_MAX_TIMEOUT", BACKEND_MAX_TIMEOUT_DEFAULT)
    # A remote caller never sees stderr, so keep the backend's own noise minimal.
    environment.setdefault("TINYSWE_MCP_LOG", "warn")
    if event_log is not None:
        environment["TINYSWE_EVENT_LOG"] = str(event_log)
    else:
        environment.pop("TINYSWE_EVENT_LOG", None)
    return environment


def _new_backend(workspace_root: Path, backend_umask: int, event_log: Path | None) -> Any:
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
    environment = _backend_environment(workspace_root, event_log)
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
    """GitHub OAuth in front of the tools, limited to the configured logins.

    GitHub rather than a local secret because Google's Connected Apps platform
    requires dynamic client registration, which a pre-registered-client server
    cannot offer without becoming open to anyone who finds the URL. GitHub
    supplies the authentication step, and `allowed_logins` supplies the
    authorization step.
    """
    from .auth import OwnerOnlyGitHubProvider

    return OwnerOnlyGitHubProvider(
        github_client_id=config.github_client_id,
        github_client_secret=config.github_client_secret,
        base_url=base_url,
        allowed_logins=config.allowed_logins,
        allowed_client_redirect_uris=list(config.allowed_redirect_uris) or None,
    )


def _activity_middleware(event_log: Path | None):
    """Middleware that records each outer MCP tool call.

    The backend already logs what happens *inside* a `code` call. This records the
    call itself, so the viewer can show a duration and an outcome for the whole
    thing, including the wait before the backend reports anything.

    Failures here are swallowed: telemetry must never fail a tool call.
    """
    if event_log is None:
        return None

    import json
    import time

    from fastmcp.server.middleware import Middleware

    class ActivityMiddleware(Middleware):
        async def on_call_tool(self, context, call_next):
            name = getattr(context.message, "name", "?")
            started = time.monotonic()

            def emit(payload: dict) -> None:
                try:
                    with event_log.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(payload) + "\n")
                except OSError:
                    pass

            emit({"t": "call", "tool": name})
            ok = True
            try:
                return await call_next(context)
            except BaseException:
                ok = False
                raise
            finally:
                emit({"t": "done", "tool": name, "ms": (time.monotonic() - started) * 1000, "ok": ok})

    return ActivityMiddleware()


def _new_app(
    auth_provider: Any,
    workspace_root: Path,
    backend_umask: int,
    readiness_id: str,
    event_log: Path | None,
):
    from fastmcp import FastMCP
    from starlette.responses import Response

    # `auth=None` is the superassistant mode: the proxy runs on this machine and
    # is the only client, so there is no remote caller to authenticate. The app
    # still binds loopback only.
    app = FastMCP("tinyswe-remote gateway", auth=auth_provider)
    app.provider_error_strategy = "raise"
    app.mount(_new_backend(workspace_root, backend_umask, event_log))

    middleware = _activity_middleware(event_log)
    if middleware is not None:
        app.add_middleware(middleware)

    @app.custom_route(
        f"/_tinyswe-remote-ready/{readiness_id}",
        methods=["GET"],
        include_in_schema=False,
    )
    async def readiness(_request):
        return Response(status_code=204)

    return app


def _exit_with_parent(parent_pid: int) -> None:
    """Exit when the launching process goes away.

    `launch` starts the gateway in its own session so a terminal Ctrl+C reaches
    only `launch`, which then shuts both children down in order. The cost is that
    a `launch` killed outright (SIGKILL, a crash, a closed terminal) leaves the
    gateway orphaned and holding the port, and the next launch then refuses to
    start. Watching the parent closes that hole.

    A watchdog thread rather than `prctl(PR_SET_PDEATHSIG)` because that is
    Linux-only and needs ctypes; this works the same everywhere.
    """
    import threading
    import time

    def watch() -> None:
        while True:
            time.sleep(1.0)
            if os.getppid() != parent_pid:
                os._exit(0)

    threading.Thread(target=watch, name="parent-watchdog", daemon=True).start()


def run_production(
    state_home: Path,
    port: int,
    readiness_id: str,
    workspace_root: Path,
    event_log: Path | None,
    parent_pid: int | None = None,
    authenticate: bool = True,
) -> None:
    backend_umask = os.umask(0o077)
    config: GatewayConfig | None = read_configuration(state_home) if authenticate else None
    state_home = secure_private_directory(state_home)
    fastmcp_home = secure_private_directory(state_home / "fastmcp")
    os.environ["FASTMCP_HOME"] = str(fastmcp_home)
    os.environ["FASTMCP_LOG_LEVEL"] = "WARNING"

    if parent_pid is not None:
        _exit_with_parent(parent_pid)

    auth_provider = (
        _auth_provider(config, _public_base_url(config)) if config is not None else None
    )
    secure_private_tree(fastmcp_home)
    app = _new_app(auth_provider, workspace_root, backend_umask, readiness_id, event_log)
    app.run(transport="http", host=LOOPBACK_HOST, port=port)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the authenticated tinyswe-mcp HTTP gateway.")
    parser.add_argument("--state-home", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--readiness-id", required=True)
    # Required, not defaulted: `launch` resolves the root from the caller's
    # directory, and a silent fallback here would expose the wrong tree.
    parser.add_argument("--workspace-root", type=Path, required=True)
    # Optional: without it the gateway and backend write no activity at all.
    parser.add_argument("--event-log", type=Path, default=None)
    # Optional: when set, the gateway exits if this process disappears.
    parser.add_argument("--parent-pid", type=int, default=None)
    # The superassistant mode runs the gateway behind a local proxy, so there is
    # no remote client to authenticate. Loopback binding is the whole boundary.
    parser.add_argument("--no-auth", action="store_true")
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
            arguments.event_log,
            arguments.parent_pid,
            authenticate=not arguments.no_auth,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"tinyswe-remote gateway failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
