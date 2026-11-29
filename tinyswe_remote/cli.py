from __future__ import annotations

import http.client
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from .config import (
    CONFIG_NAME,
    DEFAULT_CLIENT_ID,
    DEFAULT_PORT,
    LOOPBACK_HOST,
    ConfigurationError,
    GatewayConfig,
    backend_spec,
    default_state_home,
    ensure_state_outside_project,
    generate_client_secret,
    read_configuration,
    resolve_workspace_root,
    secure_private_directory,
    validate_hostname,
    validate_redirect_uri_pattern,
    write_configuration,
)
from .tui import ActivityFeed, build_view


def _source_checkout_root() -> Path | None:
    root = Path(__file__).resolve().parent.parent
    if (root / "pyproject.toml").is_file() and (root / "tinyswe-remote").is_file():
        return root
    return None


def _working_directory() -> Path:
    return _source_checkout_root() or Path.cwd()


def _redirect_uri_patterns(current: tuple[str, ...] = ()) -> tuple[str, ...]:
    print("Restrict which redirect URI the client may use? Leave blank to accept any.")
    print("Gemini's callback is only learnable from a real connection, so blank is the")
    print("normal choice for a first run. A trailing '*' matches a prefix.")
    default = ",".join(current)
    raw = _ask("Allowed redirect URI patterns, comma-separated", default).strip()
    if not raw:
        return ()
    return tuple(
        validate_redirect_uri_pattern(part) for part in raw.split(",") if part.strip()
    )

def _existing_configuration(state_home: Path) -> GatewayConfig | None:
    """The current configuration, or None when there is nothing usable to keep.

    Re-running `setup` used to generate a fresh client secret every time, which
    silently invalidated every client already configured against the gateway: the
    remote side keeps the old secret and every token request then fails. A
    missing or unreadable file is treated as "nothing to keep" rather than an
    error, because setup is the command that fixes a broken configuration.
    """
    try:
        return read_configuration(state_home)
    except (ConfigurationError, OSError):
        return None


def _ask(prompt: str, default: str | None = None) -> str:
    """Read a line, using `default` when the answer is empty."""
    suffix = f" [{default}]" if default else ""
    answer = input(f"{prompt}{suffix}: ").strip()
    return answer or (default or "")


def setup(rotate_secret: bool = False) -> int:
    state_home = default_state_home()
    print("This gateway is its own OAuth authorization server. No GitHub account, no")
    print("upstream identity provider, and no browser sign-in page are involved.")
    print("You define the client ID and secret here, then paste them into Gemini.")
    print()
    print("The workspace root is not configured here. Launch exposes the directory you")
    print("run it from, or TINYSWE_MCP_ROOT when that is set.")
    print()

    # An existing configuration is the default for every prompt, and its secret is
    # reused. Generating a new secret on every run silently broke a client that was
    # already configured: it keeps the old secret and every token request fails.
    existing = _existing_configuration(state_home)

    hostname = validate_hostname(
        _ask("Public hostname, e.g. mcp.example.com",
             existing.public_hostname if existing else None)
    )
    print()
    print("Dynamic client registration is disabled, so Gemini asks for these values")
    print("under Advanced features on its custom-app screen.")
    print()

    client_id = _ask(
        "OAuth client ID",
        existing.client_id if existing else DEFAULT_CLIENT_ID,
    )
    if not client_id:
        raise ConfigurationError("OAuth client ID must not be blank.")

    allowed_redirect_uris = _redirect_uri_patterns(
        existing.allowed_redirect_uris if existing else ()
    )

    if existing is not None and not rotate_secret:
        client_secret = existing.client_secret
        kept_secret = True
    else:
        client_secret = generate_client_secret()
        kept_secret = False

    state_home = secure_private_directory(state_home)
    config_path = state_home / CONFIG_NAME

    config = GatewayConfig(
        public_hostname=hostname,
        client_id=client_id,
        client_secret=client_secret,
        allowed_redirect_uris=allowed_redirect_uris,
    )
    write_configuration(state_home, config)
    print()
    print(f"Secure configuration saved at {config_path} (mode 0600).")
    if kept_secret:
        print("The existing client secret was kept, so a client already configured")
        print("against this gateway keeps working. Use --rotate-secret to replace it.")
    print()
    print("Values for the Gemini custom-app screen:")
    print(f"  MCP server URL:  {config.mcp_url}")
    print(f"  Client ID:       {config.client_id}")
    print(f"  Client secret:   {config.client_secret}")
    print()
    print("Run `tinyswe-remote credentials` to print these again at any time.")
    print("Next run: tinyswe-remote check")
    return 0


def credentials() -> int:
    """Print the values a client needs, including the secret.

    `setup` shows the secret once, which is not enough: a client configured weeks
    ago needs the same secret again after a reinstall or a re-configuration, and
    the alternative is rotating it and breaking every existing client. The output
    goes to stdout so it can be copied, and this command reads only local state.
    """
    state_home = default_state_home()
    config = read_configuration(state_home)
    print(f"MCP server URL:  {config.mcp_url}")
    print(f"Client ID:       {config.client_id}")
    print(f"Client secret:   {config.client_secret}")
    if config.allowed_redirect_uris:
        print("Allowed redirect URIs: " + ", ".join(config.allowed_redirect_uris))
    else:
        print("Allowed redirect URIs: any")
    return 0


def _ctun_path() -> Path:
    found = shutil.which("ctun")
    if found:
        path = Path(found).resolve()
    else:
        source_root = _source_checkout_root()
        if source_root is None:
            raise ConfigurationError(
                "Cannot find an executable ctun on PATH; the existing wrapper is required."
            )
        path = (source_root.parent / "ctun").resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ConfigurationError(
            "Cannot find an executable ctun on PATH or at ../ctun beside the source "
            "checkout; the existing wrapper is required."
        )
    return path


def _check_tools(*, require_ctun: bool) -> Path | None:
    missing = [tool for tool in ("bunx",) if shutil.which(tool) is None]
    if require_ctun and shutil.which("cloudflared") is None:
        missing.append("cloudflared")
    if missing:
        raise ConfigurationError(
            f"Required user-installed command(s) not found on PATH: {', '.join(missing)}"
        )
    return _ctun_path() if require_ctun else None


def check() -> int:
    state_home = default_state_home()
    config = read_configuration(state_home)
    state_home = state_home.resolve(strict=True)
    ctun = _check_tools(require_ctun=True)
    root, source = resolve_workspace_root()
    ensure_state_outside_project(state_home, root)
    print("Configuration and local prerequisites are ready; no network request was made.")
    print(f"Workspace root: {root} (from {source})")
    print(f"OAuth client ID: {config.client_id}")
    print(f"Client secret: stored in {state_home / CONFIG_NAME} (mode 0600)")
    print("  print it with: tinyswe-remote credentials")
    if config.allowed_redirect_uris:
        print("Allowed redirect URIs: " + ", ".join(config.allowed_redirect_uris))
    else:
        print("Allowed redirect URIs: any (unrestricted; see README to pin one)")
    print(f"Backend: {backend_spec()}")
    print(f"Protected MCP URL: {config.mcp_url}")
    print(f"Tunnel wrapper: {ctun}")
    print("Run tinyswe-remote launch to start the gateway and invoke ctun.")
    return 0


def _valid_port(value: int) -> int:
    if value < 1 or value > 65535:
        raise ConfigurationError("Port must be between 1 and 65535.")
    return value


def _assert_port_available(port: int) -> None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            # Without this, a port whose previous owner has just exited still
            # reports "in use" while its connections sit in TIME_WAIT, so an
            # immediate relaunch fails for no real reason. The server sets it
            # too, so the probe matches what would actually happen.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((LOOPBACK_HOST, port))
    except OSError as exc:
        raise ConfigurationError(
            f"Loopback port {port} is already in use or unavailable; refusing to start ctun."
        ) from exc


def _wait_for_gateway(
    process: subprocess.Popen[bytes],
    port: int,
    readiness_id: str,
    timeout: float = 30.0,
) -> None:
    deadline = time.monotonic() + timeout
    readiness_path = f"/_tinyswe-remote-ready/{readiness_id}"
    while time.monotonic() < deadline:
        result = process.poll()
        if result is not None:
            raise ConfigurationError(f"Gateway exited before becoming ready (exit status {result}).")
        connection = http.client.HTTPConnection(LOOPBACK_HOST, port, timeout=0.25)
        try:
            connection.request("GET", readiness_path)
            response = connection.getresponse()
            response.read()
            if response.status == 204 and process.poll() is None:
                return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        time.sleep(0.1)
    raise ConfigurationError("Gateway did not pass its private readiness check within 30 seconds.")


def _stop_process_group(
    process: subprocess.Popen[bytes] | None,
    *,
    terminate_group: bool = True,
    grace_seconds: float = 10.0,
) -> None:
    if process is None:
        return
    process_group = process.pid
    try:
        if terminate_group:
            os.killpg(process_group, signal.SIGTERM)
        else:
            process.terminate()
    except ProcessLookupError:
        pass

    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        pass

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.killpg(process_group, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        try:
            os.killpg(process_group, signal.SIGKILL)
        except ProcessLookupError:
            pass

    try:
        process.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def launch(port: int, plain: bool = False) -> int:
    port = _valid_port(port)
    state_home = default_state_home()
    config = read_configuration(state_home)
    state_home = state_home.resolve(strict=True)
    ctun = _check_tools(require_ctun=True)
    assert ctun is not None
    working_directory = _working_directory()

    root, root_source = resolve_workspace_root()
    ensure_state_outside_project(state_home, root)

    _assert_port_available(port)
    readiness_id = secrets.token_urlsafe(24)

    # One file carries both streams: the gateway appends an entry per MCP call,
    # and the backend appends one per tool call inside a `code` call. Truncated
    # per launch so the view never shows a previous session's work.
    event_log = state_home / "activity.jsonl"
    try:
        event_log.write_text("", encoding="utf-8")
        os.chmod(event_log, 0o600)
    except OSError as exc:
        raise ConfigurationError(f"Cannot prepare the activity log at {event_log}.") from exc

    env = os.environ.copy()
    env["FASTMCP_HOME"] = str(state_home / "fastmcp")
    env["PYTHONUNBUFFERED"] = "1"
    gateway_command = [
        sys.executable,
        "-P",
        "-m",
        "tinyswe_remote.gateway",
        "--state-home",
        str(state_home),
        "--port",
        str(port),
        "--readiness-id",
        readiness_id,
        "--workspace-root",
        str(root),
        "--event-log",
        str(event_log),
        # The gateway runs in its own session, so it cannot see a terminal
        # interrupt. If this process dies outright, the watchdog is what stops
        # it from orphaning a listener and blocking the next launch.
        "--parent-pid",
        str(os.getpid()),
    ]
    gateway_process: subprocess.Popen[bytes] | None = None
    tunnel_process: subprocess.Popen[bytes] | None = None
    received_signal: int | None = None
    previous_handlers: dict[int, object] = {}

    def remember_signal(signum: int, _frame: object) -> None:
        nonlocal received_signal
        received_signal = signum

    for signum in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[signum] = signal.signal(signum, remember_signal)

    feed = ActivityFeed(event_log)
    view = build_view(
        feed, config.public_hostname, port, str(root), plain=plain
    )

    try:
        gateway_process = subprocess.Popen(
            gateway_command,
            cwd=working_directory,
            env=env,
            start_new_session=True,
        )
        _wait_for_gateway(gateway_process, port, readiness_id)
        print(f"Workspace root: {root} (from {root_source}).", flush=True)
        print(f"Gateway is listening on http://{LOOPBACK_HOST}:{port}/mcp.", flush=True)
        print(
            f"Starting existing ctun wrapper for {config.public_hostname}:{port}.",
            flush=True,
        )
        tunnel_process = subprocess.Popen(
            [str(ctun), str(port), config.public_hostname],
            cwd=working_directory,
            env=env,
            start_new_session=True,
        )
        view.update(tunnel="up", gateway="up")
        view.start()
        while True:
            if received_signal is not None:
                return 128 + received_signal
            gateway_status = gateway_process.poll()
            if gateway_status is not None:
                view.stop()
                raise ConfigurationError(f"Gateway stopped unexpectedly (exit status {gateway_status}).")
            tunnel_status = tunnel_process.poll()
            if tunnel_status is not None:
                view.update(tunnel=f"exited {tunnel_status}", gateway="up")
                view.poll()
                view.stop()
                return tunnel_status
            view.poll()
            time.sleep(0.25)
    finally:
        view.stop()
        _stop_process_group(tunnel_process)
        _stop_process_group(gateway_process, terminate_group=False)
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


def _build_parser():
    import argparse

    parser = argparse.ArgumentParser(
        prog="tinyswe-remote",
        description="Configure and run the local tinyswe-mcp OAuth gateway.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    setup_parser = commands.add_parser(
        "setup", help="generate the OAuth client credentials and write the configuration"
    )
    setup_parser.add_argument(
        "--rotate-secret",
        action="store_true",
        help="replace the client secret; any configured client must be updated",
    )
    commands.add_parser(
        "check", help="validate configuration and local prerequisites without launching a tunnel"
    )
    commands.add_parser(
        "credentials",
        help="print the MCP URL, client ID, and client secret a client needs",
    )
    launch_parser = commands.add_parser(
        "launch", help="run the authenticated gateway and invoke ctun"
    )
    launch_parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    launch_parser.add_argument(
        "--plain",
        action="store_true",
        help="append activity lines instead of drawing the live view",
    )
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    try:
        if args.command == "setup":
            return setup(rotate_secret=args.rotate_secret)
        if args.command == "check":
            return check()
        if args.command == "credentials":
            return credentials()
        if args.command == "launch":
            return launch(args.port, plain=args.plain)
        raise AssertionError("unreachable command")
    except (EOFError, KeyboardInterrupt):
        # Ctrl+D or Ctrl+C at a prompt is a cancel, not a crash.
        print("\ntinyswe-remote: cancelled; no changes were written.", file=sys.stderr)
        return 130
    except (ConfigurationError, OSError, RuntimeError, ValueError) as exc:
        print(f"tinyswe-remote: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
