# tinyswe-remote

A private OAuth gateway for a local [tinyswe-mcp](../tinyswe-mcp) server.

`tinyswe-mcp` speaks stdio, which is right for a local client and useless for a web client. This
gateway runs it behind an HTTP MCP endpoint with its own OAuth 2.1 authorization server, so a remote
client such as Gemini web can connect and use the tools.

The structure is copied from [serena-remote](../serena-remote). The differences are the backend
(`bunx github:pradigunara/tinyswe-mcp#<tag>` instead of `uvx serena start-mcp-server`) and the
authorization server: this gateway is its own, with one client whose id and secret you generate. There
is no GitHub app, no Google project, and no third-party sign-in.

## Read this first

**This exposes a shell on your machine to whoever holds the client secret.**

`TINYSWE_MCP_ROOT` confines the file tools (`readFile`, `writeFile`, `grep`, `glob`), and that
containment holds. It does **not** confine the `code` tool, which is a worker with working
`import("node:child_process")` and `import("node:fs")`. A caller who gets through can run any command
as your user, anywhere.

There is no per-user identity here. The secret is the only credential, so anyone who learns it has
full access, and there is no allowlist to fall back on. That is the trade you make for having no
external identity provider. If it is not acceptable, run this gateway inside a container with only the
project directory bind-mounted, and launch from the mount path. That is the only measure here that
constrains a determined caller.

If you would rather have an identity check, use GitHub or Google as the upstream provider instead
(`OAuthProxy` plus a token verifier). That path costs one console visit and one browser sign-in.

## Prerequisites

- `uv` (which runs this tool), and Python 3.13.
- `bunx` on `PATH`, since the backend is a published `tinyswe-mcp` build.
- `ctun` and `cloudflared` on `PATH`. A source checkout can also use `../ctun` as a fallback.
- A hostname you control.

The gateway pins FastMCP 4.1.0 in `pyproject.toml` and `uv.lock`. The backend spec is pinned in
`tinyswe_remote/config.py` (`DEFAULT_BACKEND_SPEC`); override it with `TINYSWE_MCP_SPEC`.

## Install

Install straight from GitHub. Nothing is published to PyPI, so the git URL is the distribution
channel:

```sh
uv tool install 'git+https://github.com/pradigunara/tinyswe-remote.git'
```

The command installs the console script `tinyswe-remote` into an isolated environment and puts it on
`PATH`. `uv` fetches a suitable Python if 3.13 is not already present.

Pin a tag when you want a stable build. A bare URL tracks the default branch and re-resolves on the
next install:

```sh
uv tool install 'git+https://github.com/pradigunara/tinyswe-remote.git@v0.2.1'
```

SSH works the same way, for a private fork or an SSH-only setup:

```sh
uv tool install 'git+ssh://git@github.com/pradigunara/tinyswe-remote.git'
```

To upgrade later, reinstall with `--force`, because `uv` keeps the existing tool version otherwise:

```sh
uv tool install --force 'git+https://github.com/pradigunara/tinyswe-remote.git@v0.2.1'
```

From a local checkout, which is what you want while developing:

```sh
uv tool install .
```

## 1. Setup and check

```sh
tinyswe-remote setup
tinyswe-remote check
```

`setup` asks for:

- the public hostname, for example `mcp.example.com`;
- an OAuth client ID, default `tinyswe-remote` (not a secret; you type it into Gemini);
- optional redirect URI restrictions (blank is the normal first-run answer);
- then it generates a 256-bit client secret.

It does **not** ask for a workspace root. That is a launch-time fact, described below.

It prints the three values to paste into Gemini, and writes them to
`$XDG_DATA_HOME/tinyswe-remote` (or `~/.local/share/tinyswe-remote`), directory mode `0700`, file
mode `0600`. Override the location with `TINYSWE_REMOTE_HOME`. Setup refuses a state directory inside
this project or inside any Git worktree.

The secret is shown once, at setup. It is not printed again: `check` names the file that holds it.

`check` validates the configuration and the required commands. It does not open a tunnel and does not
print the secret.

## 2. Launch

```sh
cd ~/projects/my-project
tinyswe-remote launch
```

**The directory you run it from becomes the workspace root.** The agent may read and write inside it
and nowhere else. Run launch from the project you want to expose, and the root follows you between
projects with no configuration step.

The root is resolved in this order:

1. **`TINYSWE_MCP_ROOT`**, if set. Same variable the backend itself reads, so one name never means
   two different things.
2. **The current directory**, otherwise.

`launch` prints which root it chose and where the value came from, before the tunnel opens:

```text
Workspace root: /home/you/projects/my-project (from the current directory).
Gateway is listening on http://127.0.0.1:8766/mcp.
```

A root of `/` or your home directory is refused, because "paths cannot escape the root" means
nothing when the root is everything. So is a directory that does not exist, and a path that is a
file. Set `TINYSWE_MCP_ROOT` to a specific directory instead.

The gateway binds `127.0.0.1:8766`, then `ctun` tunnels it to your hostname. An alternate local port
is available with `--port N`; the public MCP URL does not change.

Press Ctrl+C to stop both. The gateway's shutdown also closes the backend subprocess.

### The live view

In a terminal, `launch` draws a static screen: tunnel and gateway status in the header, and every tool
call the agent makes below it.

```text
╭──────────────────────────────────────╮╭──────────────────────────────────────╮
│ tunnel                               ││ gateway                              │
│ up                                   ││ up                                   │
│ tinyswe.detase.men                   ││ 127.0.0.1:8766                       │
╰──────────────────────────────────────╯╰──────────────────────────────────────╯
╭──────────────────────────── activity  7 event(s) ────────────────────────────╮
│10:49:24  ✓  code                          380ms  done                        │
│10:49:24  ✓    └ writeFile live.txt          1ms  +12 b                       │
│10:49:24  ✓    └ readFile  live.txt ×2       1ms  18 ch                       │
│10:49:24  ✓    └ glob      *.txt             1ms  1 paths                     │
│10:49:24  ✓    └ run       echo tui-check   10ms  exit 0                      │
╰──────────────────────────────────────────────────────────────────────────────╯
```

A `code` call is **one** MCP request, so from outside it looks identical whether it read twelve files
or returned a constant. The indented rows are the tools it used, reported by the backend through the
activity log described in the `tinyswe-mcp` README. That is the whole reason the log exists.

The display is tuned for density, since the screen is small and the information is repetitive:

- **One line per call.** The `call` event opens the row and the `done` event fills in its duration and
  outcome, so a call is never shown twice.
- **Nested, not flat.** Tools used inside a call are indented under it with `└`, so a group of related
  work reads as one unit.
- **Repeated calls collapse.** Twelve reads of the same file become `readFile a.txt ×2`, because the
  count is the fact and the repetition is noise.
- **Short outcomes, not payloads.** `+12 b`, `18 ch`, `1 paths`, `exit 0`, `NOT_FOUND`. A JSON blob per
  event would be exact and unreadable; this fits a column.
- **Right-aligned durations**, so a slow step stands out without reading the numbers.
- **Targets are capped at 46 characters**, so one long path cannot push the outcome off the line.

`--plain` replaces the screen with appended lines, which is what you want for a log file. It is
selected automatically when stdout is not a terminal, so `tinyswe-remote launch > log` works and no
cursor control reaches the file.

Nothing is lost by closing the screen: the same events are in
`~/.local/share/tinyswe-remote/activity.jsonl`, truncated at each launch.

### Stopping cleanly

The gateway runs in its own session, so a terminal interrupt reaches only `launch`, which then stops
the tunnel and the gateway in that order. If `launch` is killed outright, the gateway notices its
parent is gone and exits within a second, so it cannot orphan a listener and block the next launch.

## 3. Configure Gemini web

Gemini web asks for OAuth credentials only when the server does not support dynamic client
registration. This gateway disables it, so the fields appear under **Advanced features**.

| Gemini field | Value |
| --- | --- |
| MCP server URL | `https://<your hostname>/mcp` |
| OAuth client ID | `tinyswe-remote` (or whatever you chose) |
| OAuth client secret | the generated secret from `setup` |

There is no sign-in page. Gemini calls `/authorize`, the gateway issues a code at once, and Gemini
exchanges it at `/token` with the secret. The first tool call happens a second or two later.

## How the pieces fit

```
Gemini web ──OAuth 2.1 (discovery, PKCE, client secret)──> gateway ──stdio──> bunx tinyswe-mcp
```

The gateway is the authorization server and the resource server in one process. It serves:

- `/.well-known/oauth-authorization-server`, with no `registration_endpoint`;
- `/.well-known/oauth-protected-resource/mcp`;
- `/authorize`, which issues a code immediately;
- `/token`, which requires the client secret;
- `/mcp`, which requires a bearer token;
- `/_tinyswe-remote-ready/<id>`, a per-process readiness probe used by `launch`.

### Where the activity comes from

Two writers share one file, `activity.jsonl` in the state directory:

| Writer | Event | Meaning |
| --- | --- | --- |
| Gateway middleware | `call`, `done` | One outer MCP tool call, with its total duration |
| Backend | `op` | One tool used inside a `code` call, with its own duration |

The backend writes only when `TINYSWE_EVENT_LOG` is set, which `launch` does and a manual gateway run
does not. Both writers append one JSON object per line, so the reader can follow the file with a byte
offset and needs no protocol of its own.

The gateway's own middleware uses FastMCP's `on_call_tool` hook. It is installed only when a viewer is
attached, and it swallows its own write failures, because telemetry must never fail a tool call.

### Why dynamic registration is off

Gemini only offers its credential fields when the server does not advertise a registration endpoint.
Turning registration off is what lets a client id and secret you defined be used at all. It also
removes a self-registration path that a public endpoint would otherwise expose.

### Why the backend client is pinned to `mode="legacy"`

FastMCP's client defaults to `auto`, which opens with `server/discover` (protocol revision
`2026-07-28`). `tinyswe-mcp` is built on `@modelcontextprotocol/server` 2.4.0, the newest published
release, whose `SUPPORTED_PROTOCOL_VERSIONS` stops at `2025-11-25`; it answers `server/discover` with
`-32601 Method not found`. Without the pin, `tools/list` fails with `Invalid request parameters`.

The pin is in the gateway rather than the backend on purpose: a proxy's job is to adapt, and the
`initialize` handshake is supported by every server revision since `2024-11-05`. When the TypeScript
SDK ships the modern era, the pin can be dropped, but nothing breaks if it is not.

## Security notes

- **One client, one secret, no registration endpoint.** Nothing can self-register. The secret is
  compared with `hmac.compare_digest`, in the form body or in a Basic header, whichever the client
  sends.
- **Authorization codes are single-use, expire in 5 minutes, and are bound to PKCE `S256`.** The MCP
  SDK validates the verifier before the code is redeemed. A stolen code is useless without the secret,
  and a stolen secret is useless without a code the holder can redeem.
- **Redirect URIs are unrestricted by default.** This is not an open redirect in practice: an
  intercepted code cannot be exchanged without the secret, and PKCE ties the code to the requester's
  own verifier. Set `allowed_redirect_uris` in the configuration (re-run `setup` with a pattern such as
  `https://gemini.google.com/*`) to pin it once you know Gemini's callback.
- **The workspace root is chosen at launch, never stored.** Run `launch` from the project you want to
  expose, or set `TINYSWE_MCP_ROOT`. A root of `/` or your home directory is refused, as is a path
  that does not exist. The gateway also refuses to start when the private state directory would sit
  inside the exposed root.
- **Tokens live in memory.** Restarting the gateway invalidates every access and refresh token, so
  Gemini must re-authorize. Nothing is persisted, so nothing leaks from disk.
- **The HTTP app binds loopback only.** Do not put an unauthenticated reverse proxy in front of it.
  `ctun` exposes exactly the bound service, and `launch` verifies a per-process readiness route before
  invoking the tunnel, so it cannot tunnel a different service that happens to hold the port.
- **Files the agent writes are created with umask `077`**, so a remote caller cannot produce
  world-readable files.
- **The backend gets `TINYSWE_MCP_TIMEOUT=600` and `TINYSWE_MCP_MAX_TIMEOUT=900` by default**, since a
  remote coding agent plausibly runs a build or a test suite. Existing values are respected.
- **The activity log holds tool names, paths, and outcomes.** It is mode `0600` in the state
  directory, and it records what the agent touched. It does not record file contents or command
  output, only a short summary such as `25 hits`.
- **`code` is not sandboxed.** See the warning at the top.

## Verification performed

All of the following ran on loopback with a real gateway process and a real backend:

- Readiness route returns `204`; unauthenticated `POST /mcp` returns `401` with `WWW-Authenticate`
  naming the protected-resource metadata.
- `/.well-known/oauth-authorization-server` advertises `client_secret_post` and `client_secret_basic`,
  PKCE `S256`, and **no** `registration_endpoint`. `POST /register` returns `404`.
- `/.well-known/oauth-protected-resource/mcp` names the gateway as its own authorization server.
- `/authorize` returns `302` with a code and preserves `state`, with no login page.
- `/token` rejects a wrong secret, a missing secret, and a wrong PKCE verifier; accepts the correct
  secret in the form body and in a Basic header; refuses a replayed code.
- A refresh token obtained via `authorization_code` exchanges successfully.
- `initialize` returns a session id, `tools/list` returns `skill` and `code`, and a `code` call runs
  `id -un` and returns a framed result.
- A bogus bearer token returns `401`.
- With `allowed_redirect_uris` set to `https://gemini.google.com/*`, a matching callback redirects and
  a foreign one is refused with `400 invalid_request`.
- `setup` and `check` run end to end and write a `0600` configuration.
- Workspace-root resolution: the caller's directory is used by default, `TINYSWE_MCP_ROOT` overrides
  it, and `/`, the home directory, a missing path, and a file are all refused with a message naming
  the fix. A `launch` run from a subdirectory reported that subdirectory as the root, and the
  backend's `tools.root` matched it.
- A configuration written by an earlier release, which still contains `workspace_root`, loads
  unchanged.
- The live view was exercised under a real pty: a launch was driven through OAuth, a `code` call was
  made with `writeFile`, two `readFile`s, `glob`, and `run`, and the captured screen showed the outer
  call with `380ms done`, the four nested tools, `readFile live.txt ×2` collapsed, and `exit 0`.
- The `--plain` renderer, the non-TTY fallback, and `--plain` forcing were each checked directly.
- A gateway left behind by a killed `launch` exited on its own within a second, freeing the port.
- The last full run used the published backend pin `github:pradigunara/tinyswe-mcp#v0.5.1`, resolved
  by `bunx` from GitHub rather than a local checkout.

Not exercised: a real Gemini web connection. That needs your hostname, a live tunnel, and the Gemini
account eligibility rules (personal account, 18+, US, activity on). Try it first.

## Releases

- `v0.1.0` is the first published build. It pins the `tinyswe-mcp` backend to `#v0.4.0`.
- `v0.1.1` pins the backend to `#v0.4.1`, so remote clients get the narration rule that stops a run
  of tool calls from appearing as an empty answer. It also fixes the `setup` help text, which still
  described an allowlist the gateway no longer has. Pin `v0.1.1` or later.
- `v0.1.2` moves the workspace root out of the configuration. `setup` no longer asks for it, and
  `launch` exposes the directory it is run from, unless `TINYSWE_MCP_ROOT` is set. An existing
  configuration that still contains `workspace_root` loads unchanged, and the stored value is simply
  ignored. This is a behaviour change: launch from the project you want to expose.
- `v0.1.3` pins the backend to `#v0.4.2`, which puts a blank line between narrated steps so they no
  longer run together into one paragraph. Pin `v0.1.3` or later.
- `v0.2.0` adds the live view: `launch` draws tunnel and gateway status with the agent's tool calls
  below it, using `rich`, and `--plain` keeps the append-only output. It pins the backend to `#v0.5.0`
  for the activity log the view reads. It also fixes two launch bugs found while testing: a port in
  `TIME_WAIT` no longer blocks a relaunch, and a gateway orphaned by a killed `launch` now exits on
  its own instead of holding the port.
- `v0.2.1` pins the backend to `#v0.5.1`, which separates narrated steps with a trailing ellipsis
  instead of a bullet marker that ended up mid-sentence. Pin `v0.2.1` or later.
