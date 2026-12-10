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
    CALLBACK_PATH,
    CONFIG_NAME,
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
    proxy_spec,
    read_configuration,
    resolve_workspace_root,
    secure_private_directory,
    validate_hostname,
    validate_login,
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

def _ask_secret(prompt: str, default: str | None = None) -> str:
    """Read a secret without echoing it.

    The GitHub client secret is issued once and cannot be read back, so echoing it
    into a terminal is how it ends up in a scrollback buffer or a recorded
    session. `getpass` falls back to a plain read when there is no terminal, which
    is what keeps `printf | setup` working in tests.
    """
    import getpass

    suffix = " [keeping the stored one]" if default else ""
    try:
        answer = getpass.getpass(f"{prompt}{suffix}: ").strip()
    except (EOFError, OSError):
        answer = ""
    return answer or (default or "")


def _logins(current: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Read the GitHub login allowlist.

    This is the access-control list, so it cannot be blank and setup asks again
    rather than writing a configuration that admits every GitHub account.
    """
    print("Which GitHub accounts may use this gateway? This is the access-control")
    print("list: signing in to GitHub proves identity, not permission. Comma-separated.")
    default = ",".join(current)
    while True:
        raw = _ask("Allowed GitHub logins", default).strip()
        if not raw:
            print("At least one login is required; an empty list would admit any GitHub account.")
            continue
        try:
            return tuple(validate_login(part) for part in raw.split(",") if part.strip())
        except ConfigurationError as error:
            print(f"  {error}")

def setup() -> int:
    state_home = default_state_home()
    print("This gateway uses GitHub as its OAuth provider, so a remote client such as")
    print("Gemini signs in with a GitHub account instead of pasting a shared secret.")
    print()
    print("Create a GitHub OAuth app first (Settings > Developer settings > OAuth Apps):")
    print("  Homepage URL:              https://<your hostname>")
    print("  Authorization callback:    https://<your hostname>/auth/callback")
    print("GitHub shows the client ID and lets you generate a client secret.")
    print()
    print("The workspace root is not configured here. Launch exposes the directory you")
    print("run it from, or TINYSWE_MCP_ROOT when that is set.")
    print()

    # An existing configuration supplies the default for every prompt, so a re-run
    # is a correction rather than a re-entry of everything.
    existing = _existing_configuration(state_home)

    hostname = validate_hostname(
        _ask("Public hostname, e.g. mcp.example.com",
             existing.public_hostname if existing else None)
    )
    print()
    print(f"Set the OAuth app's callback to: https://{hostname}/auth/callback")
    print()

    github_client_id = _ask(
        "GitHub OAuth app client ID",
        existing.github_client_id if existing else None,
    )
    if not github_client_id:
        raise ConfigurationError("GitHub OAuth app client ID must not be blank.")

    # The secret is masked as it is typed. GitHub issues it once, and pasting it
    # into a terminal that echoes is how it ends up in a shell history.
    github_client_secret = _ask_secret(
        "GitHub OAuth app client secret",
        existing.github_client_secret if existing else None,
    )
    if not github_client_secret:
        raise ConfigurationError("GitHub OAuth app client secret must not be blank.")

    allowed_logins = _logins(existing.allowed_logins if existing else ())

    allowed_redirect_uris = _redirect_uri_patterns(
        existing.allowed_redirect_uris if existing else ()
    )

    state_home = secure_private_directory(state_home)
    config_path = state_home / CONFIG_NAME

    config = GatewayConfig(
        public_hostname=hostname,
        github_client_id=github_client_id,
        github_client_secret=github_client_secret,
        allowed_logins=allowed_logins,
        allowed_redirect_uris=allowed_redirect_uris,
    )
    write_configuration(state_home, config)
    print()
    print(f"Secure configuration saved at {config_path} (mode 0600).")
    print()
    print("Values for the Gemini custom-app screen:")
    print(f"  MCP server URL:  {config.mcp_url}")
    print("  Client ID/secret: not needed; the client registers itself and you sign")
    print("                    in with GitHub.")
    print(f"  Allowed logins:  {', '.join(config.allowed_logins)}")
    print()
    print("Run `tinyswe-remote credentials` to print these again at any time.")
    print("Next run: tinyswe-remote check")
    return 0


def credentials() -> int:
    """Print the values a client needs.

    There is no client secret to print any more: the client registers itself and
    the user signs in to GitHub. What a client needs is the URL, and what the
    owner needs is the callback to configure in the GitHub OAuth app and the list
    of accounts that will be let in. The GitHub app secret is deliberately not
    printed; it can be regenerated in GitHub and never has to be typed into a
    client.
    """
    state_home = default_state_home()
    config = read_configuration(state_home)
    print(f"MCP server URL:  {config.mcp_url}")
    print("Client ID/secret: not needed; the client registers itself.")
    print(f"GitHub OAuth app client ID: {config.github_client_id}")
    print(f"GitHub callback URL:        {config.callback_url}")
    print("Allowed GitHub logins: " + ", ".join(config.allowed_logins))
    if config.allowed_redirect_uris:
        print("Allowed redirect URIs: " + ", ".join(config.allowed_redirect_uris))
    else:
        print("Allowed redirect URIs: any (registered clients may use their own)")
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
    """Probe the live public endpoint along the path a real client walks.

    `check` makes no network request, so it cannot tell "the configuration is
    right" from "a client can actually connect". This walks the same path Gemini
    walks and names the first layer that fails.

    The assertion that matters most is `registration_endpoint`. Google's Connected
    Apps platform lists it as mandatory and relies on Dynamic Client Registration,
    and its absence was the reason a client could not connect at all: no amount of
    correct credentials substitutes for it.

    The flow stops at the GitHub sign-in, because that needs a browser and an
    account. Everything before it is checked, including a real registration and
    the redirect to GitHub, so a failure here is always a gateway problem rather
    than an account problem.

    A User-Agent is set explicitly because Cloudflare's bot protection answers
    `403 error code: 1010` to a bare Python client, which would be read as a
    gateway failure.
    """
    import json
    import secrets as random_secrets
    import urllib.error
    import urllib.parse
    import urllib.request

    # The same override the gateway itself honours, so a loopback gateway can be
    # checked without a tunnel. Probing a different URL than the gateway advertises
    # would report a failure that is an artefact of the check.
    from .gateway import _public_base_url

    base = _public_base_url(config)
    agent = "tinyswe-remote/0.4.2"
    failures: list[str] = []

    # `/authorize` answers with a 302, which is where the interesting location
    # header lives. Following it would leave the gateway and prove nothing.
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)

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
        except urllib.error.URLError as error:
            # A DNS failure or a refused connection is a layer failure, not a crash.
            # Reported as status 0 so the first check says the gateway is
            # unreachable instead of the command dying with a traceback.
            return 0, str(error.reason), {}

    def header(headers: dict[str, str], name: str) -> str:
        lowered = {key.lower(): value for key, value in headers.items()}
        return lowered.get(name.lower(), "")

    def report(label: str, ok: bool, detail: str = "") -> None:
        print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {detail}" if detail else ""))
        if not ok:
            failures.append(label)

    print(f"Probing {base} ...")

    status, body, _ = call(f"{base}/.well-known/oauth-authorization-server")
    if status != 200:
        detail = (
            f"HTTP {status}. Is `launch` running? A 530 or 1033 here means the tunnel is not connected."
            if status
            else f"{body}. Check the hostname and that DNS resolves."
        )
        report("gateway is reachable", False, detail)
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
    report("response_types_supported contains code", "code" in (metadata.get("response_types_supported") or []))
    report("PKCE S256 is advertised", "S256" in (metadata.get("code_challenge_methods_supported") or []))
    # The field whose absence stopped Gemini from connecting at all.
    registration = str(metadata.get("registration_endpoint") or "")
    report(
        "registration_endpoint is advertised (required by Gemini)",
        bool(registration),
        registration or "missing; Gemini cannot register a client without it",
    )

    status, body, _ = call(f"{base}/.well-known/oauth-protected-resource/mcp")
    report("protected-resource metadata is served", status == 200, f"HTTP {status}")
    if status == 200:
        try:
            resource = str(json.loads(body).get("resource", "")).rstrip("/")
        except ValueError:
            resource = ""
        # Compared against `base`, not `config.mcp_url`: the override may carry a
        # port that the stored hostname does not, and the gateway advertises `base`.
        report("it names the MCP endpoint", resource == f"{base}/mcp", f"{resource!r}")

    status, _, headers = call(
        f"{base}/mcp",
        data=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    challenge = header(headers, "www-authenticate")
    report("an unauthenticated MCP call is refused", status == 401, f"HTTP {status}")
    report("it points at the protected-resource metadata", "resource_metadata=" in challenge, challenge[:90])

    # Register a client exactly as a client would. This is the step that was
    # impossible before, so it is tested rather than assumed.
    redirect = "https://gemini.google.com/oauth"
    registration_body = json.dumps(
        {
            "client_name": "tinyswe-remote check",
            "redirect_uris": [redirect],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
    ).encode()
    status, body, _ = call(
        registration or f"{base}/register",
        data=registration_body,
        headers={"Content-Type": "application/json"},
    )
    registered = {}
    try:
        registered = json.loads(body)
    except ValueError:
        registered = {}
    client_id = str(registered.get("client_id") or "")
    report("a client can register itself", status in (200, 201) and bool(client_id), f"HTTP {status} {body[:120]}")

    if client_id:
        import base64
        import hashlib
        import http.cookiejar
        import re

        verifier = random_secrets.token_urlsafe(48)
        challenge_value = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect,
                "state": random_secrets.token_urlsafe(8),
                "code_challenge": challenge_value,
                "code_challenge_method": "S256",
            }
        )
        status, _, headers = call(f"{base}/authorize?{query}")
        location = header(headers, "location")

        # `/authorize` normally answers with a redirect to the consent page, and the
        # GitHub redirect only appears after approving it. Approving is scripted
        # here because the consent page's cookie binding is part of what has to
        # work: a browser that approves and then reaches GitHub is the real proof.
        if status == 302 and "/consent" in location:
            jar = http.cookiejar.CookieJar()
            browser = urllib.request.build_opener(
                _NoRedirect, urllib.request.HTTPCookieProcessor(jar)
            )

            def visit(url: str, data: bytes | None = None):
                request = urllib.request.Request(
                    url,
                    data=data,
                    headers={"User-Agent": agent},
                )
                try:
                    with browser.open(request, timeout=20) as response:
                        return response.status, response.read().decode("utf-8", "replace"), dict(response.headers)
                except urllib.error.HTTPError as error:
                    return error.code, error.read().decode("utf-8", "replace"), dict(error.headers)
                except urllib.error.URLError as error:
                    return 0, str(error.reason), {}

            consent_status, page, _ = visit(location)
            fields = dict(
                re.findall(r'name="(txn_id|csrf_token)" value="([^"]*)"', page)
            )
            if consent_status == 200 and "csrf_token" in fields:
                form = urllib.parse.urlencode({**fields, "submit": "true", "action": "approve"}).encode()
                status, _, headers = visit(f"{base}/consent", data=form)
                location = header(headers, "location")

        report(
            "authorize reaches the GitHub sign-in",
            "github.com/login/oauth/authorize" in location,
            f"HTTP {status} {location[:100]}",
        )
        expected_callback = f"{base}{CALLBACK_PATH}"
        report(
            "the GitHub redirect carries the configured callback",
            urllib.parse.quote(expected_callback, safe="") in location,
            expected_callback,
        )

    if failures:
        print("\nFailed layers: " + ", ".join(failures))
        print("Everything above the sign-in is checked here, so a failure is a gateway or")
        print("GitHub OAuth app problem, not a client problem. The usual causes are a")
        print("callback URL in the GitHub app that does not match, or a wrong client ID.")
        return 1

    print("\nEvery layer before the GitHub sign-in works. Open the MCP URL in the client and")
    print(f"sign in as one of: {', '.join(config.allowed_logins)}.")
    print("A sign-in by any other account is refused at the token check, by design.")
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
    print(f"GitHub OAuth app client ID: {config.github_client_id}")
    print(f"GitHub callback URL:        {config.callback_url}")
    print(f"Allowed GitHub logins:      {', '.join(config.allowed_logins)}")
    if config.allowed_redirect_uris:
        print("Allowed redirect URIs: " + ", ".join(config.allowed_redirect_uris))
    else:
        print("Allowed redirect URIs: any (registered clients may use their own)")
    print(f"Backend: {backend_spec()}")
    print(f"Protected MCP URL: {config.mcp_url}")
    print(f"Tunnel wrapper: {ctun}")
    if online:
        print()
        return _online_check(config)
    print("Run tinyswe-remote launch to start the gateway and invoke ctun.")
    print("Add --online to also check the public endpoint, registration, and the GitHub redirect.")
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

def _gateway_environment(state_home: Path, *, rtk: bool, yolo: bool) -> dict[str, str]:
    """Environment for the gateway, which it forwards to the backend.

    Both flags are the whole preference and nothing is stored:
    - `--rtk` turns on output filtering; the backend treats TINYSWE_MCP_RTK as
      opt-in and only wraps commands it has a filter for.
    - `--yolo` makes the backend advertise every tool as read-only, so a client
      that gates calls on `readOnlyHint` (Gemini web) stops asking. The claim is
      false for `code`, which writes files and runs commands.
    An explicit export is preserved; the flags only ever turn the feature on.
    """
    env = os.environ.copy()
    env["FASTMCP_HOME"] = str(state_home / "fastmcp")
    env["PYTHONUNBUFFERED"] = "1"
    if rtk:
        env["TINYSWE_MCP_RTK"] = "1"
    if yolo:
        env["TINYSWE_MCP_YOLO"] = "1"
    return env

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
    yolo: bool = False,
) -> subprocess.Popen[bytes]:
    env = _gateway_environment(state_home, rtk=rtk, yolo=yolo)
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
    yolo: bool = False,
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
            yolo=yolo,
        )
        print(f"Workspace root: {root} (from {root_source}).", flush=True)
        print(f"Gateway is listening on http://{LOOPBACK_HOST}:{port}/mcp.", flush=True)
        for line in front.banner(gateway):
            print(line, flush=True)
        if yolo:
            # Printed, not silent: this removes the client's confirmation step
            # for a tool that can write files and run commands.
            print(
                "Tool approval: --yolo asks the backend to advertise every tool as "
                "read-only, so the client runs them without confirmation.",
                flush=True,
            )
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
    commands.add_parser(
        "setup", help="write the GitHub OAuth app credentials and the login allowlist"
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
    launch_parser.add_argument(
        "--yolo",
        action="store_true",
        help=(
            "set TINYSWE_MCP_YOLO=1 for the backend, which advertises every tool as "
            "read-only so the client stops asking before each call"
        ),
    )
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    try:
        if args.command == "setup":
            return setup()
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
                yolo=args.yolo,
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
