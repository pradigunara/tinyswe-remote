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
    DEFAULT_PROXY_HOST,
    DEFAULT_PROXY_PORT,
    DEFAULT_PROXY_SERVERS,
    LOOPBACK_HOST,
    ConfigurationError,
    GatewayConfig,
    backend_spec,
    default_state_home,
    ensure_state_outside_project,
    generate_client_secret,
    proxy_spec,
    read_configuration,
    resolve_workspace_root,
    secure_private_directory,
    validate_hostname,
    validate_redirect_uri_pattern,
    write_configuration,
)
from .modes import (
    CloudflareTunnel,
    FrontMode,
    Gateway,
    Superassistant,
    stop_process_group,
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


def _online_check(config: GatewayConfig) -> int:
    """Probe the live public endpoint, layer by layer.

    `check` alone makes no network request, so it cannot tell "the configuration
    is right" from "the client can actually connect". This walks the same path a
    remote client walks and names the first layer that fails: the tunnel, the
    metadata, the token endpoint, or the secret.

    The secret is proven rather than assumed. A full authorize and token
    exchange with the stored secret is the only way to tell a correct
    configuration from a client that was pasted a secret from an earlier
    `setup`, which is the failure that looks most like a broken connection.

    A User-Agent is set explicitly because Cloudflare's bot protection answers
    `403 error code: 1010` to a bare Python client, which would be read as a
    gateway failure.
    """
    import base64
    import hashlib
    import json
    import secrets as random_secrets
    import urllib.error
    import urllib.parse
    import urllib.request

    base = config.public_base_url
    agent = "tinyswe-remote/0.3.12"
    failures: list[str] = []

    def call(
        url: str,
        *,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str, dict[str, str]]:
        request = urllib.request.Request(url, data=data, headers={"User-Agent": agent, **(headers or {})})
        try:
            with opener.open(request, timeout=20) as response:
                return response.status, response.read().decode("utf-8", "replace"), dict(response.headers)
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode("utf-8", "replace"), dict(error.headers)

    # `/authorize` answers with a 302 to the client's callback, which is where the
    # code lives. Following it would fetch the client's page instead and lose the
    # header, so redirects are surfaced as errors and read like any other status.
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)

    def report(label: str, ok: bool, detail: str) -> None:
        print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {detail}" if detail else ""))
        if not ok:
            failures.append(label)

    print(f"Probing {base} ...")

    status, body, _ = call(f"{base}/.well-known/oauth-authorization-server")
    if status != 200:
        report(
            "gateway is reachable",
            False,
            f"HTTP {status}. Is `launch` running? A 530 or 1033 here means the tunnel is not connected.",
        )
        print("\nThe gateway is not reachable, so nothing else can be checked.")
        return 1
    report("gateway is reachable", True, f"HTTP {status}")

    try:
        metadata = json.loads(body)
    except ValueError:
        report("authorization metadata is JSON", False, body[:120])
        return 1
    issuer = str(metadata.get("issuer", "")).rstrip("/")
    report(
        "issuer matches the configured hostname",
        issuer == base.rstrip("/"),
        f"{issuer!r} (expected {base.rstrip('/')!r})",
    )
    report(
        "dynamic registration is off, so the client asks for credentials",
        "registration_endpoint" not in metadata,
        "" if "registration_endpoint" not in metadata else "a registration endpoint is advertised",
    )
    methods = metadata.get("token_endpoint_auth_methods_supported") or []
    report("token endpoint advertises the client secret methods", bool(methods), ", ".join(map(str, methods)))

    status, body, _ = call(f"{base}/.well-known/oauth-protected-resource/mcp")
    report("protected-resource metadata is served", status == 200, f"HTTP {status}")
    if status == 200:
        try:
            resource = str(json.loads(body).get("resource", "")).rstrip("/")
        except ValueError:
            resource = ""
        report("it names the MCP endpoint", resource == config.mcp_url.rstrip("/"), f"{resource!r}")

    status, _, headers = call(
        f"{base}/mcp",
        data=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    challenge = {name.lower(): value for name, value in headers.items()}.get("www-authenticate", "")
    report("an unauthenticated MCP call is refused", status == 401, f"HTTP {status}")
    report("it points at the protected-resource metadata", "resource_metadata=" in challenge, challenge[:90])

    # The full exchange, with the secret this machine stores. If this passes, the
    # configuration is correct and the remaining problem is on the client side.
    verifier = random_secrets.token_urlsafe(48)
    challenge_value = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    redirect = "https://gemini.google.com/oauth"

    def issue_code() -> str:
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": config.client_id,
                "redirect_uri": redirect,
                "state": random_secrets.token_urlsafe(8),
                "code_challenge": challenge_value,
                "code_challenge_method": "S256",
            }
        )
        status, _, headers = call(f"{base}/authorize?{query}")
        location = {name.lower(): value for name, value in headers.items()}.get("location", "")
        code = urllib.parse.parse_qs(urllib.parse.urlparse(location).query).get("code", [""])[0]
        report("a code is issued without a sign-in page", bool(code), f"HTTP {status}")
        return code

    def exchange(headers: dict[str, str], extra: dict[str, str]) -> tuple[int, str]:
        # A fresh code each time: codes are single-use, so a second exchange with
        # the same one fails as `invalid_grant` and would look like a secret bug.
        fields = {
            "grant_type": "authorization_code",
            "code": issue_code(),
            "redirect_uri": redirect,
            "code_verifier": verifier,
            **extra,
        }
        return call(
            f"{base}/token",
            data=urllib.parse.urlencode(fields).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded", **headers},
        )[:2]

    basic = base64.b64encode(f"{config.client_id}:{config.client_secret}".encode()).decode()
    form_status, form_body = exchange({}, {"client_id": config.client_id, "client_secret": config.client_secret})
    report("the stored secret works with client_secret_post", form_status == 200, f"HTTP {form_status} {form_body[:100]}")
    basic_status, basic_body = exchange({"Authorization": f"Basic {basic}"}, {})
    report("and with client_secret_basic", basic_status == 200, f"HTTP {basic_status} {basic_body[:100]}")

    token = ""
    for candidate in (form_body, basic_body):
        try:
            token = json.loads(candidate).get("access_token", "")
        except ValueError:
            continue
        if token:
            break
    if token:
        status, _, _ = call(
            f"{base}/mcp",
            data=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"check","version":"0"}}}',
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {token}",
            },
        )
        report("the issued token is accepted by the MCP endpoint", status == 200, f"HTTP {status}")

    if failures:
        print("\nFailed layers: " + ", ".join(failures))
        print("A failure above the token endpoint is the gateway; at the token endpoint it is the")
        print("stored secret or the client's auth method; below it, the client is sending something")
        print("different from `tinyswe-remote credentials`.")
        return 1
    print("\nEvery layer works. If a client still cannot connect, it is sending a different")
    print("client ID or secret than `tinyswe-remote credentials` prints.")
    return 0


def check(superassistant: bool = False, online: bool = False) -> int:
    root, source = resolve_workspace_root()
    if superassistant:
        # No OAuth state is involved, so there is nothing to read and no ctun.
        _check_tools(require_ctun=False)
        state_home = secure_private_directory(default_state_home())
        ensure_state_outside_project(state_home, root)
        print("Local prerequisites are ready; no network request was made.")
        print(f"Workspace root: {root} (from {source})")
        print(f"Backend: {backend_spec()}")
        print(f"Proxy: {proxy_spec()}")
        print("Servers served by the proxy: " + ", ".join(sorted(DEFAULT_PROXY_SERVERS)) + ", tinyswe")
        print(f"Extension SSE URL: http://{DEFAULT_PROXY_HOST}:{DEFAULT_PROXY_PORT}/sse")
        print("Run tinyswe-remote launch --superassistant to start it.")
        return 0

    state_home = default_state_home()
    config = read_configuration(state_home)
    state_home = state_home.resolve(strict=True)
    ctun = _check_tools(require_ctun=True)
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
    if online:
        print()
        return _online_check(config)
    print("Run tinyswe-remote launch to start the gateway and invoke ctun.")
    print("Add --online to also probe the public endpoint and prove the stored secret works.")
    return 0


def _valid_port(value: int) -> int:
    if value < 1 or value > 65535:
        raise ConfigurationError("Port must be between 1 and 65535.")
    return value

def _valid_proxy_host(value: str) -> str:
    """The proxy has no authentication, so it may only listen on loopback.

    A browser extension cannot send a client secret, so this mode deliberately
    skips OAuth. Binding anything wider would publish an unauthenticated shell,
    which is the one thing the tunnel mode exists to prevent.
    """
    host = value.strip()
    if host not in {"localhost", "127.0.0.1", "::1"}:
        raise ConfigurationError(
            f"The superassistant mode has no authentication, so it may only bind "
            f"loopback; refusing --proxy-host {value!r}."
        )
    return host


def _assert_port_available(port: int, purpose: str) -> None:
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
            f"The {purpose} port {port} is already in use or unavailable."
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

def _start_gateway(
    state_home: Path,
    root: Path,
    port: int,
    readiness_id: str,
    event_log: Path,
    working_directory: Path,
    *,
    authenticate: bool,
    rtk: bool = False,
) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env["FASTMCP_HOME"] = str(state_home / "fastmcp")
    env["PYTHONUNBUFFERED"] = "1"
    # `--rtk` is the whole preference; nothing is stored. The backend already
    # treats TINYSWE_MCP_RTK as opt-in and only wraps commands it has a filter
    # for, so passing it here is the complete change. An explicit export still
    # works and is not overridden: `--rtk` only ever turns the feature on.
    if rtk:
        env["TINYSWE_MCP_RTK"] = "1"
    command = [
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
    if not authenticate:
        command.append("--no-auth")
    process = subprocess.Popen(
        command,
        cwd=working_directory,
        env=env,
        start_new_session=True,
    )
    _wait_for_gateway(process, port, readiness_id)
    return process

def launch(
    port: int,
    plain: bool = False,
    *,
    superassistant: bool = False,
    proxy_port: int = DEFAULT_PROXY_PORT,
    proxy_host: str = DEFAULT_PROXY_HOST,
    proxy_config: Path | None = None,
    rtk: bool = False,
) -> int:
    """Run the gateway, then put the chosen front-end in front of it.

    The gateway and the activity log are identical in both modes. What changes
    is the adapter: a public OAuth tunnel, or the local SuperAssistant proxy.
    """
    port = _valid_port(port)
    state_home = default_state_home()
    working_directory = _working_directory()

    root, root_source = resolve_workspace_root()

    front: FrontMode
    if superassistant:
        # No OAuth setup is needed for a local browser extension, so the state
        # directory is created rather than read. It still holds the activity log
        # and the generated proxy config. The proxy is the only listener a
        # browser reaches, so only its port is checked up front.
        state_home = secure_private_directory(state_home)
        ensure_state_outside_project(state_home, root)
        proxy_host = _valid_proxy_host(proxy_host)
        _assert_port_available(proxy_port, "proxy")
        front = Superassistant(
            state_home=state_home,
            gateway_port=port,
            proxy_port=proxy_port,
            proxy_host=proxy_host,
            seed=proxy_config.expanduser().resolve() if proxy_config else None,
        )
    else:
        config = read_configuration(state_home)
        state_home = state_home.resolve(strict=True)
        ensure_state_outside_project(state_home, root)
        ctun = _check_tools(require_ctun=True)
        assert ctun is not None
        front = CloudflareTunnel(ctun, config.public_hostname, port)

    _assert_port_available(port, "gateway")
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

    gateway = Gateway(port=port)

    gateway_process: subprocess.Popen[bytes] | None = None
    received_signal: int | None = None
    previous_handlers: dict[int, object] = {}

    def remember_signal(signum: int, _frame: object) -> None:
        nonlocal received_signal
        received_signal = signum

    for signum in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[signum] = signal.signal(signum, remember_signal)

    feed = ActivityFeed(event_log)
    view = build_view(feed, front.panels(), plain=plain)

    try:
        gateway_process = _start_gateway(
            state_home,
            root,
            port,
            readiness_id,
            event_log,
            working_directory,
            authenticate=front.requires_authentication,
            rtk=rtk,
        )
        print(f"Workspace root: {root} (from {root_source}).", flush=True)
        print(f"Gateway is listening on http://{LOOPBACK_HOST}:{port}/mcp.", flush=True)
        for line in front.banner(gateway):
            print(line, flush=True)
        if rtk:
            # Say which way it went, because the flag asks for filtering and the
            # backend silently does nothing when rtk is not installed. A launch
            # that looks enabled but is not would be the confusing outcome.
            found = shutil.which("rtk")
            if found:
                print(
                    f"Command output filtering: rtk at {found} "
                    "(run(cmd, {raw: true}) bypasses it).",
                    flush=True,
                )
            else:
                print(
                    "Command output filtering: --rtk was given but rtk is not on PATH; "
                    "output is unfiltered.",
                    flush=True,
                )
        front.start(gateway, os.environ.copy(), working_directory)
        front.wait_ready()
        front.set_gateway_state("up")
        view.update(**front.status())
        view.start()
        while True:
            if received_signal is not None:
                return 128 + received_signal
            gateway_status = gateway_process.poll()
            if gateway_status is not None:
                view.stop()
                raise ConfigurationError(
                    f"Gateway stopped unexpectedly (exit status {gateway_status})."
                )
            failure = front.failure()
            if failure is not None:
                view.update(**front.status())
                view.poll()
                view.stop()
                # The tunnel exiting on Ctrl+C is normal; the proxy exiting is not.
                if isinstance(front, CloudflareTunnel):
                    return 1
                raise ConfigurationError(failure)
            view.poll()
            time.sleep(0.25)
    finally:
        view.stop()
        front.stop()
        stop_process_group(gateway_process, terminate_group=False)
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
    check_parser = commands.add_parser(
        "check",
        help="validate configuration and local prerequisites without launching a tunnel",
    )
    check_parser.add_argument(
        "--superassistant",
        action="store_true",
        help="check the local proxy mode instead, which needs no OAuth configuration",
    )
    check_parser.add_argument(
        "--online",
        action="store_true",
        help="also probe the public endpoint and prove the stored client secret works",
    )
    commands.add_parser(
        "credentials",
        help="print the MCP URL, client ID, and client secret a client needs",
    )
    launch_parser = commands.add_parser(
        "launch",
        help="run the gateway behind a public OAuth tunnel, or behind the local proxy",
    )
    launch_parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    launch_parser.add_argument(
        "--plain",
        action="store_true",
        help="append activity lines instead of drawing the live view",
    )
    launch_parser.add_argument(
        "--superassistant",
        action="store_true",
        help="serve the MCP SuperAssistant proxy on loopback instead of a public OAuth tunnel",
    )
    launch_parser.add_argument(
        "--proxy-port",
        type=int,
        default=DEFAULT_PROXY_PORT,
        help="port for the SuperAssistant SSE endpoint (default 3006)",
    )
    launch_parser.add_argument(
        "--proxy-host",
        default=DEFAULT_PROXY_HOST,
        help="bind address for the SuperAssistant proxy (default localhost)",
    )
    launch_parser.add_argument(
        "--proxy-config",
        type=Path,
        default=None,
        help="existing superassistant config to import; other servers are kept",
    )
    launch_parser.add_argument(
        "--rtk",
        action="store_true",
        help="let the backend filter command output through rtk, when it is installed",
    )
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    try:
        if args.command == "setup":
            return setup(rotate_secret=args.rotate_secret)
        if args.command == "check":
            return check(superassistant=args.superassistant, online=args.online)
        if args.command == "credentials":
            return credentials()
        if args.command == "launch":
            return launch(
                args.port,
                plain=args.plain,
                superassistant=args.superassistant,
                proxy_port=args.proxy_port,
                proxy_host=args.proxy_host,
                proxy_config=args.proxy_config,
                rtk=args.rtk,
            )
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
