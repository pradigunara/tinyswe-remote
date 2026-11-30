"""The two front-ends `launch` can put in front of the gateway.

`launch` always runs the same middle: an authenticated-or-not FastMCP gateway
over the stdio backend, writing one activity log. What differs is the process
that clients actually talk to:

- `CloudflareTunnel` exposes the gateway at a public hostname with OAuth, which
  is what a web client such as Gemini needs.
- `Superassistant` exposes it on loopback as an SSE endpoint through the MCP
  SuperAssistant proxy, which is what the browser extension speaks.

Both are adapters over one `FrontMode` interface, so the launcher does not care
which one it started: it asks for the header panels, waits for readiness, polls
for a failure, and stops it. Keeping the proxy as a real process rather than
reimplementing its behaviour matters, because the extension depends on details
of its SSE dialect and its `server.tool` naming.
"""

from __future__ import annotations

import http.client
import json
import os
import signal
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import (
    DEFAULT_PROXY_SERVERS,
    LOOPBACK_HOST,
    PROXY_SERVER_NAME,
    ConfigurationError,
    bunx_path,
    proxy_spec,
)

# Written on every superassistant launch. It is generated state, not a source of
# truth: `--proxy-config` seeds it from an existing file, and the `tinyswe` entry
# is always replaced with the current gateway URL.
PROXY_CONFIG_NAME = "superassistant.json"
PROXY_LOG_NAME = "superassistant.log"

# label, value, detail, style. The header is a row of these.
Panel = tuple[str, str, str, str]

# The proxy answers GET with "ok" on every path given to `--healthEndpoint`.
PROXY_HEALTH_PATH = "/healthz"


@dataclass(frozen=True, slots=True)
class Gateway:
    """What the launcher started, as the front-end needs to see it."""

    port: int

    @property
    def mcp_url(self) -> str:
        return f"http://{LOOPBACK_HOST}:{self.port}/mcp"


class FrontMode(ABC):
    """What sits between the client and the gateway.

    The gateway panel is part of this interface on purpose: only the mode knows
    the URL a client should use, and the header should show the whole chain in
    one place.
    """

    name: str
    requires_authentication: bool

    def __init__(self, gateway_port: int) -> None:
        self._gateway_port = gateway_port
        self._gateway_state = "starting"

    # -- header -----------------------------------------------------------

    def set_gateway_state(self, state: str) -> None:
        self._gateway_state = state

    def status(self) -> dict[str, str]:
        """Current value of every panel, keyed by label."""
        values = {self._label(): self._state()}
        values["mcp"] = self._gateway_state
        return values

    def panels(self) -> list[Panel]:
        """Initial panels in display order; values come from `status()`."""
        return [
            (self._label(), "starting", self._detail(), self._style()),
            ("mcp", "starting", f"{LOOPBACK_HOST}:{self._gateway_port}/mcp", "green"),
        ]

    @abstractmethod
    def _label(self) -> str: ...

    @abstractmethod
    def _detail(self) -> str: ...

    @abstractmethod
    def _style(self) -> str: ...

    @abstractmethod
    def _state(self) -> str: ...

    # -- lifecycle --------------------------------------------------------

    @abstractmethod
    def banner(self, gateway: Gateway) -> list[str]:
        """Lines to print before starting, describing where clients connect."""

    @abstractmethod
    def start(self, gateway: Gateway, environment: dict[str, str], cwd: Path) -> None: ...

    @abstractmethod
    def wait_ready(self) -> None: ...

    @abstractmethod
    def failure(self) -> str | None:
        """A message when the front-end died on its own, else None."""

    @abstractmethod
    def stop(self) -> None: ...


def stop_process_group(
    process: subprocess.Popen[bytes] | None,
    *,
    terminate_group: bool = True,
    grace_seconds: float = 10.0,
) -> None:
    """Stop a process started with `start_new_session=True`, and its children."""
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


class CloudflareTunnel(FrontMode):
    """Expose the gateway at a public hostname through the existing ctun wrapper.

    OAuth is required here: the hostname is on the public internet, and the
    client secret is the only credential guarding a shell.
    """

    name = "tunnel"
    requires_authentication = True

    def __init__(self, ctun: Path, hostname: str, gateway_port: int) -> None:
        super().__init__(gateway_port)
        self._ctun = ctun
        self._hostname = hostname
        self._process: subprocess.Popen[bytes] | None = None
        self._exited: int | None = None

    def _label(self) -> str:
        return "tunnel"

    def _detail(self) -> str:
        return self._hostname

    def _style(self) -> str:
        return "cyan"

    def _state(self) -> str:
        if self._exited is not None:
            return f"exited {self._exited}"
        return "up" if self._process is not None else "starting"

    def banner(self, gateway: Gateway) -> list[str]:
        return [f"Starting existing ctun wrapper for {self._hostname}:{gateway.port}."]

    def start(self, gateway: Gateway, environment: dict[str, str], cwd: Path) -> None:
        self._process = subprocess.Popen(
            [str(self._ctun), str(gateway.port), self._hostname],
            cwd=cwd,
            env=environment,
            start_new_session=True,
        )

    def wait_ready(self) -> None:
        # ctun holds the tunnel open in the foreground and reports nothing on
        # success, so "started" is the only readiness signal there is.
        pass

    def failure(self) -> str | None:
        if self._process is None:
            return None
        status = self._process.poll()
        if status is None:
            return None
        self._exited = status
        return f"The ctun tunnel exited (exit status {status})."

    def stop(self) -> None:
        stop_process_group(self._process)


class Superassistant(FrontMode):
    """Expose the gateway on loopback as an SSE endpoint for the extension.

    No OAuth: the proxy runs on this machine and is the only client, and the
    gateway still binds loopback only. The browser extension has no way to send
    a client secret, so authentication here would only break it.

    The proxy is used as published rather than reimplemented. It is what turns
    `tinyswe.code` into a call on the `tinyswe` server, and the extension's saved
    prompts refer to those names.
    """

    name = "superassistant"
    requires_authentication = False

    def __init__(
        self,
        state_home: Path,
        gateway_port: int,
        proxy_port: int,
        proxy_host: str,
        seed: Path | None,
    ) -> None:
        super().__init__(gateway_port)
        self._state_home = state_home
        self._proxy_port = proxy_port
        self._proxy_host = proxy_host
        self._seed = seed
        self._process: subprocess.Popen[bytes] | None = None
        self._log: Any = None
        self._exited: int | None = None

    def _label(self) -> str:
        return "sse"

    def _detail(self) -> str:
        return f"{self._proxy_host}:{self._proxy_port}/sse"

    def _style(self) -> str:
        return "magenta"

    def _state(self) -> str:
        if self._exited is not None:
            return f"exited {self._exited}"
        return "up" if self._process is not None else "starting"

    def banner(self, gateway: Gateway) -> list[str]:
        return [
            f"Starting MCP SuperAssistant proxy on {self._proxy_host}:{self._proxy_port}.",
            f"  SSE URL for the extension: http://{self._proxy_host}:{self._proxy_port}/sse",
            f"  Tools are named {PROXY_SERVER_NAME}.code and {PROXY_SERVER_NAME}.skill.",
            f"  Proxy log: {self._state_home / PROXY_LOG_NAME}",
        ]

    def _write_configuration(self, gateway: Gateway) -> Path:
        """Write the proxy's server list, with `tinyswe` pointed at this gateway.

        The proxy is what unifies several MCP servers behind one endpoint, so the
        bundled set (`exa`) is always present and only `tinyswe` is generated.
        Precedence, lowest first: bundled servers, the previously generated file,
        then `--proxy-config`. That keeps a server the user added last week while
        letting an explicit import win. The imported file is never modified.
        """
        target = self._state_home / PROXY_CONFIG_NAME
        servers: dict[str, Any] = {
            name: dict(entry) for name, entry in DEFAULT_PROXY_SERVERS.items()
        }
        # The generated file first so a repeat launch keeps extra servers, then
        # the explicit import so it overrides both.
        for source in (target, self._seed):
            if source is None or not source.is_file():
                continue
            try:
                document = json.loads(source.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ConfigurationError(
                    f"Cannot read the superassistant config at {source}: {exc}"
                ) from exc
            if not isinstance(document, dict) or not isinstance(
                document.get("mcpServers"), dict
            ):
                raise ConfigurationError(
                    f"The superassistant config at {source} has no mcpServers object."
                )
            servers.update(document["mcpServers"])

        servers[PROXY_SERVER_NAME] = {"type": "streamable-http", "url": gateway.mcp_url}
        try:
            target.write_text(
                json.dumps({"mcpServers": servers}, indent=2) + "\n",
                encoding="utf-8",
            )
            os.chmod(target, 0o600)
        except OSError as exc:
            raise ConfigurationError(
                f"Cannot write the proxy configuration at {target}."
            ) from exc
        return target

    def start(self, gateway: Gateway, environment: dict[str, str], cwd: Path) -> None:
        config = self._write_configuration(gateway)
        # The proxy logs every request to stdout, which would fight the live view.
        try:
            self._log = (self._state_home / PROXY_LOG_NAME).open("ab")
            os.chmod(self._state_home / PROXY_LOG_NAME, 0o600)
        except OSError as exc:
            raise ConfigurationError(
                f"Cannot write the proxy log at {self._state_home / PROXY_LOG_NAME}."
            ) from exc
        self._process = subprocess.Popen(
            [
                bunx_path(),
                proxy_spec(),
                "--config",
                str(config),
                "--port",
                str(self._proxy_port),
                "--host",
                self._proxy_host,
                "--healthEndpoint",
                PROXY_HEALTH_PATH,
            ],
            cwd=cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=self._log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    def wait_ready(self) -> None:
        # `bunx` may resolve the package on the first run, which is slower than
        # the gateway's own start, so this waits longer than the gateway check.
        assert self._process is not None
        probe_host = "127.0.0.1" if self._proxy_host in {"localhost", "::1"} else self._proxy_host
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            status = self._process.poll()
            if status is not None:
                self._exited = status
                raise ConfigurationError(
                    f"The superassistant proxy exited before becoming ready (exit status "
                    f"{status}); see {self._state_home / PROXY_LOG_NAME}."
                )
            connection = http.client.HTTPConnection(probe_host, self._proxy_port, timeout=0.5)
            try:
                connection.request("GET", PROXY_HEALTH_PATH)
                response = connection.getresponse()
                response.read()
                if response.status == 200:
                    return
            except (OSError, http.client.HTTPException):
                pass
            finally:
                connection.close()
            time.sleep(0.25)
        raise ConfigurationError(
            "The superassistant proxy did not answer its health check within 120 seconds."
        )

    def failure(self) -> str | None:
        if self._process is None:
            return None
        status = self._process.poll()
        if status is None:
            return None
        self._exited = status
        return (
            f"The superassistant proxy exited (exit status {status}); "
            f"see {self._state_home / PROXY_LOG_NAME}."
        )

    def stop(self) -> None:
        stop_process_group(self._process)
        if self._log is not None:
            try:
                self._log.close()
            except OSError:
                pass
            self._log = None
