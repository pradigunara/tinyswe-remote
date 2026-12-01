from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CONFIG_NAME = "config.json"
DEFAULT_PORT = 8766
LOOPBACK_HOST = "127.0.0.1"

# The superassistant mode fronts the gateway with the MCP SuperAssistant proxy,
# so a browser extension speaks its SSE dialect. The proxy's default port is
# 3006, which is what an extension already configured against it expects.
DEFAULT_PROXY_PORT = 3006
DEFAULT_PROXY_HOST = "localhost"

# Tracks `@latest`, unlike the backend. The proxy is the compatibility layer
# between the extension and this gateway, and it is still 0.1.x, so fixes land
# often and a stale pin is more likely to hurt than a surprise upgrade. The cost
# is that `bunx` re-resolves on every launch, which needs network. Pin it with
# TINYSWE_PROXY_SPEC when you want a reproducible launch, for example
# "@srbhptl39/mcp-superassistant-proxy@0.1.9".
DEFAULT_PROXY_SPEC = "@srbhptl39/mcp-superassistant-proxy@latest"

# The name the proxy prefixes onto every tool: `tinyswe.code`, `tinyswe.skill`.
# The proxy separates servers with a dot, and this is the name the extension and
# any saved prompts already use.
PROXY_SERVER_NAME = "tinyswe"

# Servers the proxy always serves, on top of `tinyswe`. The proxy is what unifies
# several MCP servers behind one endpoint, so bundling the usual companion is the
# point: one SSE URL in the extension, both tool sets. A user config or an
# existing generated file overrides any entry here, and `tinyswe` is always
# replaced with the current gateway URL.
DEFAULT_PROXY_SERVERS: dict[str, dict[str, Any]] = {
    "exa": {
        "type": "streamable-http",
        "url": "https://mcp.exa.ai/mcp",
    },
}

# A fixed, memorable client ID. It is not a secret: the client secret is the
# only credential that guards the tools, and this ID must be typed into Gemini
# by hand.
DEFAULT_CLIENT_ID = "tinyswe-remote"

# The backend is a published, pinned build of tinyswe-mcp. Pinning matters here:
# `bunx github:...` re-resolves when the specifier changes, so an unpinned spec
# would silently upgrade the server under a running gateway.
DEFAULT_BACKEND_SPEC = "github:pradigunara/tinyswe-mcp#v0.8.1"

# A hostname, not a URL: the scheme is always https, and the path is always /mcp.
HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$")
IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")

# Loopback has no TLS certificate, so it is the one host served over plain http.
# It exists so the whole OAuth flow can be verified locally before a tunnel.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

class ConfigurationError(RuntimeError):
    """A missing or unsafe local gateway configuration."""

@dataclass(frozen=True, slots=True)
class GatewayConfig:
    public_hostname: str
    client_id: str
    client_secret: str
    allowed_redirect_uris: tuple[str, ...] = ()

    @property
    def public_base_url(self) -> str:
        return f"{self.scheme}://{self.public_hostname}"

    @property
    def scheme(self) -> str:
        return "http" if self.public_hostname in LOOPBACK_HOSTS else "https"

    @property
    def mcp_url(self) -> str:
        return f"{self.public_base_url}/mcp"

def backend_spec() -> str:
    return os.environ.get("TINYSWE_MCP_SPEC", "").strip() or DEFAULT_BACKEND_SPEC

def proxy_spec() -> str:
    return os.environ.get("TINYSWE_PROXY_SPEC", "").strip() or DEFAULT_PROXY_SPEC

def bunx_path() -> str:
    """The launcher for both the backend and the superassistant proxy."""
    found = shutil.which("bunx")
    if found is None:
        raise ConfigurationError(
            "bunx is required to launch the tinyswe-mcp backend and the proxy."
        )
    return found

def default_state_home() -> Path:
    configured = os.environ.get("TINYSWE_REMOTE_HOME")
    if configured:
        return Path(os.path.abspath(os.path.expanduser(configured)))
    data_home = Path(
        os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))
    ).expanduser()
    return Path(os.path.abspath(data_home / "tinyswe-remote"))

def generate_client_secret() -> str:
    """A 256-bit URL-safe secret. The only credential protecting the tools."""
    return secrets.token_urlsafe(32)

def secure_private_directory(path: Path) -> Path:
    path = Path(os.path.abspath(path.expanduser()))
    resolved = path.resolve(strict=False)
    application_root = Path(__file__).resolve().parents[1]
    if (
        resolved == application_root
        or resolved in application_root.parents
        or application_root in resolved.parents
    ):
        raise ConfigurationError("Keep private state separate from the gateway project directory.")
    for directory in (resolved, *resolved.parents):
        if (directory / ".git").exists():
            raise ConfigurationError(
                "Keep gateway secrets outside Git worktrees; choose a private state directory outside the repository."
            )
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode):
        raise ConfigurationError(f"Expected a real directory at {path}.")
    if metadata.st_uid != os.getuid():
        raise ConfigurationError(f"Directory is not owned by the current user: {path}")
    os.chmod(path, 0o700)
    return path.resolve(strict=True)

def ensure_state_outside_project(state_home: Path, workspace_root: Path) -> None:
    state_home = state_home.resolve(strict=False)
    workspace_root = workspace_root.resolve(strict=True)
    if (
        state_home == workspace_root
        or state_home in workspace_root.parents
        or workspace_root in state_home.parents
    ):
        raise ConfigurationError(
            "Keep gateway secrets and OAuth state outside the exposed workspace root."
        )
    for directory in (state_home, *state_home.parents):
        if (directory / ".git").exists():
            raise ConfigurationError(
                "Keep gateway secrets outside Git worktrees; choose a private state directory outside the repository."
            )

def resolve_workspace_root(explicit: str | None = None) -> tuple[Path, str]:
    """The directory the agent may read and write, resolved at launch.

    Not stored in the configuration on purpose. The gateway is started from the
    project a user wants to expose, so the caller's directory is the only default
    that stays correct when they move between projects. `TINYSWE_MCP_ROOT`
    overrides it, and it is deliberately the same variable the backend reads, so
    one name cannot mean two different things.

    A root of `/` or the home directory is refused here rather than at the
    backend. The backend refuses it too, but by then the tunnel is already up and
    the failure arrives as an opaque MCP error.
    """
    configured = (explicit or "").strip() or os.environ.get("TINYSWE_MCP_ROOT", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        source = "TINYSWE_MCP_ROOT"
    else:
        candidate = Path.cwd()
        source = "the current directory"

    try:
        root = candidate.resolve(strict=True)
    except OSError as exc:
        raise ConfigurationError(
            f"The workspace root does not exist: {candidate}. "
            "Run launch from the project directory, or set TINYSWE_MCP_ROOT."
        ) from exc
    if not root.is_dir():
        raise ConfigurationError(f"The workspace root is not a directory: {root}")

    home = Path.home().resolve()
    if root == Path(root.anchor) or root == home:
        raise ConfigurationError(
            f"Refusing to expose {root} as the workspace root, because confinement would allow "
            "the entire filesystem. Run launch from the project directory, or set "
            "TINYSWE_MCP_ROOT to a specific directory."
        )
    return root, source

def secure_private_tree(root: Path) -> None:
    root = secure_private_directory(root)
    for entry in root.rglob("*"):
        metadata = entry.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            raise ConfigurationError(f"Refusing a symlink in private state: {entry}")
        if metadata.st_uid != os.getuid():
            raise ConfigurationError(f"Private state is not owned by the current user: {entry}")
        if stat.S_ISDIR(metadata.st_mode):
            os.chmod(entry, 0o700)
        elif stat.S_ISREG(metadata.st_mode):
            os.chmod(entry, 0o600)
        else:
            raise ConfigurationError(f"Unexpected file type in private state: {entry}")

def _open_flags(base: int) -> int:
    return base | getattr(os, "O_NOFOLLOW", 0)

def _read_json(path: Path) -> dict[str, Any]:
    try:
        descriptor = os.open(path, _open_flags(os.O_RDONLY))
    except OSError as exc:
        raise ConfigurationError(
            f"Configuration is missing or cannot be safely opened: {path}. Run `tinyswe-remote setup`."
        ) from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise ConfigurationError(f"Configuration is not a user-owned regular file: {path}")
        with os.fdopen(descriptor, "r", encoding="utf-8", closefd=False) as stream:
            try:
                value = json.load(stream)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ConfigurationError(
                    f"Configuration is malformed at line {getattr(exc, 'lineno', '?')}; "
                    "run `tinyswe-remote setup`."
                ) from exc
    finally:
        os.close(descriptor)
    if not isinstance(value, dict):
        raise ConfigurationError("Configuration must be a JSON object.")
    return value

def _secure_private_file(path: Path) -> None:
    try:
        descriptor = os.open(path, _open_flags(os.O_RDONLY))
    except OSError as exc:
        raise ConfigurationError(f"Cannot safely set private file permissions: {path}.") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise ConfigurationError(f"File is not a user-owned regular file: {path}")
        os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)

def validate_hostname(value: str) -> str:
    candidate = value.strip().lower()
    if "://" in candidate or "/" in candidate or ":" in candidate:
        raise ConfigurationError(
            "Enter a bare hostname such as mcp.example.com, without a scheme, port, or path."
        )
    if not HOSTNAME.match(candidate) and not _is_ipv4(candidate):
        raise ConfigurationError(f"Not a usable public hostname: {candidate}")
    return candidate

def _is_ipv4(value: str) -> bool:
    if not IPV4.match(value):
        return False
    return all(0 <= int(part) <= 255 for part in value.split("."))

def validate_redirect_uri_pattern(value: str) -> str:
    candidate = value.strip()
    if not candidate:
        raise ConfigurationError("A redirect URI pattern must not be blank.")
    if not candidate.startswith(("http://", "https://")):
        raise ConfigurationError(
            f"A redirect URI pattern must start with http:// or https://: {candidate}"
        )
    if "*" in candidate[:-1]:
        raise ConfigurationError(
            f"A redirect URI pattern may only use '*' as its final character: {candidate}"
        )
    return candidate

def read_configuration(state_home: Path) -> GatewayConfig:
    state_home = Path(os.path.abspath(state_home.expanduser()))
    values = _read_json(state_home / CONFIG_NAME)
    expected = {
        "public_hostname",
        "client_id",
        "client_secret",
        "allowed_redirect_uris",
    }
    # `workspace_root` was stored in an earlier release. It is now a launch-time
    # fact, so an old file that still carries it is read rather than rejected.
    if set(values) - {"workspace_root"} != expected:
        raise ConfigurationError(
            f"Configuration fields are incomplete or unexpected at {state_home / CONFIG_NAME}; "
            "run `tinyswe-remote setup`."
        )

    state_home = secure_private_directory(state_home)
    _secure_private_file(state_home / CONFIG_NAME)

    hostname_value = values.get("public_hostname")
    if not isinstance(hostname_value, str):
        raise ConfigurationError("Public hostname is missing.")
    public_hostname = validate_hostname(hostname_value)

    client_id = values.get("client_id")
    client_secret = values.get("client_secret")
    if not isinstance(client_id, str) or not client_id.strip():
        raise ConfigurationError("OAuth client ID is missing.")
    if not isinstance(client_secret, str) or not client_secret.strip():
        raise ConfigurationError("OAuth client secret is missing.")

    raw_patterns = values.get("allowed_redirect_uris")
    if not isinstance(raw_patterns, list) or not all(
        isinstance(pattern, str) for pattern in raw_patterns
    ):
        raise ConfigurationError("allowed_redirect_uris must be a list of strings.")
    allowed_redirect_uris = tuple(
        validate_redirect_uri_pattern(pattern) for pattern in raw_patterns
    )

    return GatewayConfig(
        public_hostname=public_hostname,
        client_id=client_id,
        client_secret=client_secret,
        allowed_redirect_uris=allowed_redirect_uris,
    )

def write_configuration(state_home: Path, config: GatewayConfig) -> Path:
    state_home = Path(os.path.abspath(state_home.expanduser()))
    state_home = secure_private_directory(state_home)
    path = state_home / CONFIG_NAME
    temporary = state_home / f".{CONFIG_NAME}.{secrets.token_hex(8)}.tmp"
    payload = {
        "public_hostname": config.public_hostname,
        "client_id": config.client_id,
        "client_secret": config.client_secret,
        "allowed_redirect_uris": list(config.allowed_redirect_uris),
    }
    descriptor = os.open(
        temporary,
        _open_flags(os.O_WRONLY | os.O_CREAT | os.O_EXCL),
        0o600,
    )
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
        directory_fd = os.open(state_home, _open_flags(os.O_RDONLY))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise
    return path
