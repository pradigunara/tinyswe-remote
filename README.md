# tinyswe-remote

A private gateway for a local [tinyswe-mcp](../tinyswe-mcp) server, with two front-ends.

`tinyswe-mcp` speaks stdio, which is right for a local client and useless for a web client. This tool
runs it behind an HTTP MCP endpoint and puts one of two things in front of it:

| Mode | Front-end | For |
| --- | --- | --- |
| `launch` | `ctun` tunnel at your hostname, with GitHub OAuth in front | a remote web client such as Gemini |
| `launch --superassistant` | the MCP SuperAssistant proxy on `localhost:3006/sse` | the MCP SuperAssistant browser extension |

Both modes run the same gateway and the same live view, so the tool calls look the same either way.

The structure is copied from [serena-remote](../serena-remote). The differences are the backend
(`bunx github:pradigunara/tinyswe-mcp#<tag>` instead of `uvx serena start-mcp-server`) and the
authorization layer: this gateway signs users in through GitHub and admits only the accounts on a
login allowlist.

## Read this first

**This exposes a shell on your machine to any GitHub account you allow.**

`TINYSWE_MCP_ROOT` confines the file tools (`readFile`, `writeFile`, `grep`, `glob`), and that
containment holds. It does **not** confine the `code` tool, which is a worker with working
`import("node:child_process")` and `import("node:fs")`. A caller who gets through can run any command
as your user, anywhere.

The GitHub login is the only identity, and `allowed_logins` is the whole access-control list. It is
checked on every request rather than only at sign-in, so removing a login revokes access immediately.
Keep it short and keep it current: any account on it has full access.

If you want a hard boundary rather than an identity check, run this gateway inside a container with
only the project directory bind-mounted, and launch from the mount path. That is the only measure
here that constrains a determined caller.

## Prerequisites

- `uv` (which runs this tool), and Python 3.13.
- `bunx` on `PATH`, since the backend is a published `tinyswe-mcp` build and the proxy mode adds the
  published MCP SuperAssistant proxy.
- For the tunnel mode: `ctun` and `cloudflared` on `PATH`. A source checkout can also use `../ctun` as
  a fallback.
- A hostname you control, and a GitHub OAuth app, for the tunnel mode only. The app's callback must be
  `https://<your hostname>/auth/callback`.

The gateway pins FastMCP 4.1.0 in `pyproject.toml` and `uv.lock`. The backend spec is pinned in
`tinyswe_remote/config.py` (`DEFAULT_BACKEND_SPEC`); override it with `TINYSWE_MCP_SPEC`. The
superassistant proxy tracks `@latest`; pin it with `TINYSWE_PROXY_SPEC`.

## Install

Install straight from GitHub, pinned to a release tag. Nothing is published to PyPI, so the git URL is
the distribution channel:

```sh
uv tool install 'git+https://github.com/pradigunara/tinyswe-remote.git@v0.4.2'
```

The command installs the console script `tinyswe-remote` into an isolated environment and puts it on
`PATH`. `uv` fetches a suitable Python if 3.13 is not already present.

**Pin the tag.** A bare URL tracks the default branch and re-resolves on the next install, so two
machines can end up on different code with the same command. It also makes an upgrade a deliberate act
rather than a side effect.

**Changing the source does not change what is installed.** The tool is a copy, not a link to a
checkout. After editing this repository, or after pulling a new tag, reinstall or the `tinyswe-remote`
on `PATH` keeps running the old code. That is worth checking whenever behaviour disagrees with the
source:

```sh
uv tool list | grep tinyswe-remote        # the version in use
uv tool list --show-paths                 # where it lives
```

To upgrade, reinstall with `--force`, because `uv` keeps the existing version otherwise:

```sh
uv tool install --force 'git+https://github.com/pradigunara/tinyswe-remote.git@v0.4.2'
```

SSH works the same way, for a private fork or an SSH-only setup:

```sh
uv tool install 'git+ssh://git@github.com/pradigunara/tinyswe-remote.git@v0.4.2'
```

From a local checkout, which is what you want while developing. This one does track your edits only if
you reinstall after each change, for the same reason:

```sh
uv tool install --force .
```

## 1. Setup and check

Skip this section if you only want the [MCP SuperAssistant mode](#3-or-mcp-superassistant-mode): that
mode needs no hostname and no credentials.

Create a GitHub OAuth app first, at **Settings → Developer settings → OAuth Apps → New OAuth App**:

| GitHub field | Value |
| --- | --- |
| Homepage URL | `https://<your hostname>` |
| Authorization callback URL | `https://<your hostname>/auth/callback` |

GitHub shows the client ID and lets you generate one client secret. Then:

```sh
tinyswe-remote setup
tinyswe-remote check
```

`setup` asks for:

- the public hostname, for example `mcp.example.com`;
- the GitHub OAuth app client ID and client secret (the secret is not echoed);
- the GitHub logins allowed to use the gateway, comma-separated;
- optional redirect URI restrictions (blank is the normal first-run answer).

The login list is the access-control list, not a convenience. Signing in to GitHub proves identity;
it does not prove permission, because every GitHub account in the world can complete that flow. Setup
refuses to write an empty list, and `read_configuration` refuses to load one.

It does **not** ask for a workspace root. That is a launch-time fact, described below.

It writes the configuration to `$XDG_DATA_HOME/tinyswe-remote` (or `~/.local/share/tinyswe-remote`),
directory mode `0700`, file mode `0600`. Override the location with `TINYSWE_REMOTE_HOME`. Setup
refuses a state directory inside this project or inside any Git worktree.

**Re-running `setup` keeps every stored value.** Each prompt defaults to the current one, so pressing
Enter through it changes nothing.

A configuration written before GitHub OAuth is refused with "predates GitHub OAuth", not half-read.
Run `setup` again to switch.

### Printing the credentials again

```sh
tinyswe-remote credentials
```

Prints the MCP URL, the GitHub app client ID, the callback URL to register in GitHub, and the allowed
logins. There is no client secret to print: the client registers itself and you sign in with GitHub.
The GitHub app secret is deliberately not printed, because no client needs it and it can be
regenerated in GitHub.

`check` validates the configuration and the required commands. It does not open a tunnel.

`check --online` also probes the live endpoint along the path a real client walks, and is the first
thing to run when a client will not connect:

```sh
tinyswe-remote check --online
```

It checks reachability, the issuer, PKCE, `registration_endpoint`, the protected-resource metadata,
the 401 challenge, a real dynamic registration, and that `/authorize` sends the browser to a sign-in.
It stops at the GitHub sign-in, because that needs a browser and an account.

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

## 3. Or: MCP SuperAssistant mode

If you use the [MCP SuperAssistant](https://github.com/srbhptl39/MCP-SuperAssistant) browser
extension, you do not need a tunnel, a hostname, or OAuth. Run:

```sh
cd ~/projects/my-project
tinyswe-remote launch --superassistant
```

This starts the same gateway, then puts the published
[`@srbhptl39/mcp-superassistant-proxy`](https://www.npmjs.com/package/@srbhptl39/mcp-superassistant-proxy)
in front of it on `localhost:3006`. Point the extension at:

```text
http://localhost:3006/sse
```

No `setup` is needed for this mode. The state directory is created on first launch, because the
activity log and the generated proxy config still live there.

```text
Workspace root: /home/you/projects/my-project (from the current directory).
Gateway is listening on http://127.0.0.1:8766/mcp.
Starting MCP SuperAssistant proxy on localhost:3006.
  SSE URL for the extension: http://localhost:3006/sse
  Tools are named tinyswe.code and tinyswe.skill.
  Proxy log: ~/.local/share/tinyswe-remote/superassistant.log
```

### Why the real proxy, not a reimplementation

The extension depends on details of the proxy's SSE dialect and on its `server.tool` naming: a call to
`tinyswe.code` is routed to the `tinyswe` server, and any saved prompt refers to those names. Running
the published proxy keeps that contract, and keeps the multi-server bundling described below.

The proxy spec is in `tinyswe_remote/config.py` (`DEFAULT_PROXY_SPEC`) and tracks `@latest`, unlike
the backend. The proxy is the compatibility layer between the extension and this gateway, and it is
still 0.1.x, so a stale pin is more likely to hurt than a surprise upgrade. The cost is that `bunx`
re-resolves on every launch, which needs network. Pin it for a reproducible launch:

```sh
TINYSWE_PROXY_SPEC='@srbhptl39/mcp-superassistant-proxy@0.1.9' tinyswe-remote launch --superassistant
```

### Bundled servers: `tinyswe` and `exa`

One SSE endpoint serves both. The proxy config written at each launch contains:

| Server | Entry | Source |
| --- | --- | --- |
| `tinyswe` | `http://127.0.0.1:<port>/mcp` | generated, points at the running gateway |
| `exa` | `https://mcp.exa.ai/mcp` | bundled default |

Tools appear as `tinyswe.code`, `tinyswe.skill`, `exa.web_search_exa`, and so on.

Precedence, lowest first: bundled servers, then the previously generated
`~/.local/share/tinyswe-remote/superassistant.json`, then `--proxy-config`. So a server you add
yourself survives the next launch, and an explicit import wins over everything:

```sh
tinyswe-remote launch --superassistant --proxy-config ~/.toolbox/assets/tinyswe-proxy/config.json
```

That command is the migration path from a hand-written proxy config. Only the `tinyswe` entry is
replaced; every other server is kept, and the imported file is never modified.

The proxy log holds one line per request and is appended across launches, so a failed start can be
inspected after the fact.

### Options

| Flag | Default | Meaning |
| --- | --- | --- |
| `--proxy-port` | `3006` | SSE port the extension connects to |
| `--proxy-host` | `localhost` | bind address; loopback only, see below |
| `--proxy-config` | none | existing proxy config to import |
| `--rtk` | off | filter command output through `rtk` when it is installed |
| `--yolo` | off | advertise every backend tool as read-only, so the client stops asking |
| `--port` | `8766` | the gateway's own loopback port |
| `--plain` | off | append activity lines instead of drawing the live view |

`--proxy-host` accepts only `localhost`, `127.0.0.1`, or `::1`. This mode has no authentication,
because a browser extension cannot send a client secret, so a wider bind would publish a shell. A
Windows Chrome reaches WSL2's loopback through the default localhost forwarding, so loopback is also
enough there.

### Filtering output through rtk

`--rtk` sets `TINYSWE_MCP_RTK=1` for the backend, which then routes `run` through
[rtk](https://github.com/rtk-ai/rtk) for the commands it has a filter for. It is off unless you ask,
in both modes, and the flag is the whole preference: nothing is written to the state directory. Pass
it on each launch, or export `TINYSWE_MCP_RTK=1` once in your shell.

The launch prints which way it went, because a `--rtk` with no `rtk` on `PATH` would otherwise look
enabled and quietly filter nothing:

```text
Command output filtering: rtk at /home/you/.local/bin/rtk (run(cmd, {raw: true}) bypasses it).
```

The saving is narrow. Measured on a real repository, `git status` went from 509 to 131 bytes and
`git log -n 20` from 3,462 to 1,448, while `grep` and `bun run test` were unchanged. A wrapped result
does not say whether it was reduced, so `run(cmd, {raw: true})` is how you get the output verbatim.
`rtk` itself is refused as a command, since it would put the real program past the backend's
validation.

### Skipping tool confirmations

Gemini web asks `Let Gemini use [tool]?` on every call. It skips that prompt for a tool marked
`readOnlyHint: true` and not `destructiveHint`, and the backend sets no annotations by default
because none of its tools is read-only.

`launch --yolo` sets `TINYSWE_MCP_YOLO=1` for the backend, which then marks `init`, `skill`, and
`code` with `readOnlyHint: true` and `destructiveHint: false`. The gateway forwards its environment,
and FastMCP's proxy keeps annotations, so the setting survives to the client:

```text
Tool approval: --yolo asks the backend to advertise every tool as read-only, so the client runs them without confirmation.
```

**This is a lie by design. `code` writes files, runs commands, and is not sandboxed;** the README's
opening warning applies unchanged. The flag only removes a prompt, not a permission check, and it is
for a client you already trust with a shell on this machine.

The flag needs a backend that reads `TINYSWE_MCP_YOLO`. Until a release includes it, point the
backend at one that does:

```sh
TINYSWE_MCP_SPEC='github:pradigunara/tinyswe-mcp#<tag>' \
  tinyswe-remote launch --yolo
```

### The live view in this mode

The header shows both processes, since either can fail on its own:

```text
╭──────────────────────────────────────╮╭──────────────────────────────────────╮
│ sse                                  ││ mcp                                  │
│ up                                   ││ up                                   │
│ localhost:3006/sse                   ││ 127.0.0.1:8766/mcp                   │
╰──────────────────────────────────────╯╰──────────────────────────────────────╯
╭──────────────────────────── activity  5 event(s) ────────────────────────────╮
│20:24:19  ✓  code                         45ms  done                        │
│20:24:19  ✓    └ writeFile demo.txt        1ms  +3 b                        │
│20:24:19  ✓    └ readFile  demo.txt        1ms  5 ch                        │
│20:24:19  ✓    └ run       echo tui-demo   8ms  exit 0                      │
╰──────────────────────────────────────────────────────────────────────────────╯
```

Calls to `exa` do not appear here, because they go straight from the proxy to Exa and never reach the
gateway. Only the `tinyswe` tools are logged, which is what the log is for.

If the proxy exits, `launch` reports the exit status and stops the gateway, so a dead proxy never
leaves a gateway running unattended.

### Long calls through the extension

The proxy itself has a one-hour cap on a downstream call, so nothing in this chain cuts a call at 30
or 60 seconds. The extension does: its bridge times out at 30 seconds and its MCP client at 60. That
limit is compiled into the extension bundle and is patched separately; see the `tinyswe-proxy` skill.
`TINYSWE_MCP_TIMEOUT` in the backend only matters once the extension is patched.

The backend gets `TINYSWE_MCP_TIMEOUT=600` and `TINYSWE_MCP_MAX_TIMEOUT=900` in this mode too, because
`launch` sets them for both front-ends.

Since the extension's limit cannot be raised from here, the backend also offers a way around it:
`run(cmd, {background: true})` starts a command in its own session and returns a handle at once, and
`job(id, {wait})` finishes it in a later call. The job outlives the call and the backend process, so a
build that takes minutes costs a few polls instead of a dead call and a request for you to check back.

## 4. Configure Gemini web

Add a custom app pointing at the MCP URL. Nothing else is needed: the client registers itself and you
sign in with GitHub.

| Gemini field | Value |
| --- | --- |
| MCP server URL | `https://<your hostname>/mcp` |

Gemini reads the metadata, registers a client through `/register`, opens `/authorize`, shows the
gateway's consent page, then sends you to GitHub to sign in. Sign in as one of the accounts in
`allowed_logins`. Any other account completes the sign-in and is then refused at the token check.

If Gemini shows credential fields under **Advanced features**, its discovery did not reach
`registration_endpoint`; run `check --online` and look at that line first.

Gemini asks `Let Gemini use [tool]?` before every call. `launch --yolo` sets `TINYSWE_MCP_YOLO=1`
so the backend advertises all three tools as read-only, and the prompt stops. Read
[Skipping tool confirmations](#skipping-tool-confirmations) before you use it: `code` is not
read-only, and the flag says it is.

## How the pieces fit

```text
Gemini web ──OAuth 2.1 (discovery, DCR, PKCE)──> ctun ──> gateway ──> GitHub (sign-in)
                                                              │
                                                              └──stdio──> bunx tinyswe-mcp

browser extension ──SSE (no auth, loopback)──> superassistant proxy ───┘  (+ exa, direct)
```

The gateway is both the authorization server and the resource server, proxying identity to GitHub. It
serves:

- `/.well-known/oauth-authorization-server`, including `registration_endpoint`;
- `/.well-known/oauth-protected-resource/mcp`;
- `/register`, dynamic client registration (RFC 7591);
- `/authorize`, which redirects to GitHub after the consent page;
- `/auth/callback`, the GitHub redirect target, configured in the GitHub OAuth app;
- `/token`, which validates the GitHub token;
- `/mcp`, which requires a bearer token, or no token at all in `--superassistant` mode;
- `/_tinyswe-remote-ready/<id>`, a per-process readiness probe used by `launch`.

The two front-ends are adapters over one interface in `tinyswe_remote/modes.py`:

| Class | Exposes | Authentication |
| --- | --- | --- |
| `CloudflareTunnel` | the gateway at your hostname via `ctun` | GitHub OAuth, mandatory |
| `Superassistant` | the gateway on loopback via the proxy | none, loopback only |

`launch` is the facade: it starts the gateway, asks the adapter for its header panels, waits for
readiness, polls for a failure, and stops it. The adapter also decides whether the gateway runs with
authentication, which is why the OAuth path is unchanged and the proxy path needs no credentials.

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

### Why dynamic registration is on, and why GitHub

This gateway used to disable dynamic client registration on purpose, so that a client would ask for a
client id and secret you generated locally. That was wrong for Gemini, and it was the reason a
connection could never complete.

Google's Connected Apps platform requires the opposite. Its MCP OAuth guide lists
`registration_endpoint` among the mandatory metadata fields and states that it relies on Dynamic
Client Registration (RFC 7591). A server without it cannot be connected to at all, whatever the user
types into the credential fields.

Enabling registration on a server whose `/authorize` issued a code immediately would have been worse
than the bug: anything that reached the URL could register and connect, with no authentication step
whatsoever. So the authentication step comes from GitHub, which also supplies a real identity to log
and to allowlist.

The allowlist is enforced in `load_access_token` on every request rather than only at sign-in. A token
issued before a login was removed from the list stops working on its next call, instead of living out
its lifetime.

### Why the backend client is pinned to `mode="legacy"`

FastMCP's client defaults to `auto`, which opens with `server/discover` (protocol revision
`2026-07-28`). `tinyswe-mcp` is built on `@modelcontextprotocol/server` 2.4.0, the newest published
release, whose `SUPPORTED_PROTOCOL_VERSIONS` stops at `2025-11-25`; it answers `server/discover` with
`-32601 Method not found`. Without the pin, `tools/list` fails with `Invalid request parameters`.

The pin is in the gateway rather than the backend on purpose: a proxy's job is to adapt, and the
`initialize` handshake is supported by every server revision since `2024-11-05`. When the TypeScript
SDK ships the modern era, the pin can be dropped, but nothing breaks if it is not.

## When a client cannot connect

Start here:

```sh
tinyswe-remote check --online
```

It probes the live public endpoint along the path a real client walks and names the first layer that
fails: reachability, the issuer, PKCE, `registration_endpoint`, the protected-resource metadata, the
401 challenge, a real dynamic registration, and the redirect to a sign-in.

```
  ok   gateway is reachable  HTTP 200
  ok   registration_endpoint is advertised (required by Gemini)
  ok   a client can register itself  HTTP 201
  ok   authorize sends the browser to a sign-in  HTTP 302 https://github.com/login/oauth/authorize
```

It sets a `User-Agent` because Cloudflare's bot protection answers `403 error code: 1010` to a bare
Python client, which would be read as a gateway failure. Everything above the sign-in is checked, so a
failure here is a gateway or GitHub-app problem, never a client problem.

The checks below explain each layer if you would rather test by hand.

Work through these in order. The first three account for most cases, and all are silent.

**1. Is anything running?** `launch` must be up. Nothing listening means the tunnel has no origin:

```sh
curl -s -o /dev/null -w '%{http_code}\n' https://<hostname>/.well-known/oauth-protected-resource/mcp
```

`200` means the gateway is reachable. `502` or `1033` means Cloudflare found no tunnel connected, so
`launch` is not running, or it is running for a different hostname.

**2. Does the GitHub app's callback match?** It must be exactly `https://<hostname>/auth/callback`,
with the same scheme and host as the configured hostname. A mismatch fails after the sign-in, when
GitHub refuses to return to the gateway, which looks like a broken gateway rather than a typo.
`tinyswe-remote credentials` prints the value to compare against.

**3. Is the signed-in account on the allowlist?** Signing in succeeds for any GitHub account; the
refusal happens at the token check, so the client reports a connection failure rather than a
permission error. Check the login against `tinyswe-remote credentials`.

**4. Expect a re-authorization after every restart.** Access and refresh tokens live in memory, so
restarting the gateway invalidates them by design. A client that had connected before will ask again.

A useful check that separates the layers:

```sh
curl -s -o /dev/null -D - -X POST https://<hostname>/mcp \
  -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -3
```

A `401` with a `www-authenticate` header naming the protected-resource metadata proves the tunnel, the
gateway, and the OAuth metadata are all working, and the remaining problem is the GitHub app's callback
URL or the allowlist.

One caveat when testing by hand: Cloudflare's bot protection answers `403 error code: 1010` to some
non-browser user agents, including Python's `urllib`. Use `curl`, which is accepted.

## Security notes

- **`--yolo` removes a client prompt, not a permission check.** The backend then advertises `code`
  as read-only although it can write files and run commands. Nothing on this side narrows; it only
  stops the client from asking. Use it with a client you would give a shell on this machine.
- **The login allowlist is the access-control boundary.** `allowed_logins` is checked in
  `load_access_token`, on every request. An account that is not on it completes the GitHub sign-in and
  is then refused, so a removed login loses access on its next call rather than when its token expires.
  An empty list is refused at configuration load, because it would admit every GitHub account.
- **Dynamic registration is enabled, because Gemini requires it.** Any client that reaches the URL can
  register. That is safe only because registration grants no access: the user still has to sign in to
  GitHub, and the resulting identity still has to be on the allowlist.
- **Authorization codes are single-use, expire in 5 minutes, and are bound to PKCE `S256`.** A stolen
  code cannot be redeemed without the verifier that produced its challenge.
- **The consent page is shown before the GitHub redirect.** It is FastMCP's, and it is what stops a
  malicious client from silently obtaining a code. The signed cookie binding means only the browser
  that approved the request can complete it.
- **Redirect URIs are unrestricted by default.** A registered client may use its own callback, which
  is what dynamic registration means; Gemini's callback is not knowable in advance. Set
  `allowed_redirect_uris` in the configuration to pin it once you know it.
- **The workspace root is chosen at launch, never stored.** Run `launch` from the project you want to
  expose, or set `TINYSWE_MCP_ROOT`. A root of `/` or your home directory is refused, as is a path
  that does not exist. The gateway also refuses to start when the private state directory would sit
  inside the exposed root.
- **Tokens live in memory.** Restarting the gateway invalidates every access and refresh token, so
  Gemini must re-authorize. Nothing is persisted, so nothing leaks from disk.
- **The HTTP app binds loopback only.** Do not put an unauthenticated reverse proxy in front of it.
  `ctun` exposes exactly the bound service, and `launch` verifies a per-process readiness route before
  invoking the tunnel, so it cannot tunnel a different service that happens to hold the port.
- **The superassistant mode has no authentication at all.** It exists because a browser extension
  cannot send a client secret. The only boundary is that the proxy may bind loopback, which `launch`
  enforces by refusing any other `--proxy-host`. Anyone with access to your browser profile can run
  commands as you through it, which is the same trust you give the extension itself.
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
- `/.well-known/oauth-authorization-server` advertises `registration_endpoint`, PKCE `S256`,
  `token_endpoint_auth_methods_supported` of `none` and `private_key_jwt`, and `scopes_supported` of
  `user`. The registration endpoint is the field whose absence made a connection impossible.
- `POST /register` returns `201` with a client id, which is the dynamic registration Gemini depends on.
- `/authorize` redirects to the consent page, and approving it redirects to
  `https://github.com/login/oauth/authorize` with the configured callback, `scope=user`, and a PKCE
  challenge. Driven end to end against a running gateway with a stand-in GitHub app.
- `/.well-known/oauth-protected-resource/mcp` names the MCP endpoint.
- The allowlist is enforced in `load_access_token`: an allowed login is accepted, the comparison
  ignores case, another account is refused, and a token with no login claim is refused. Covered by
  `tests/test_github_oauth.py`.
- The same test asserts that an empty allowlist is refused at construction and at configuration load,
  and that a configuration written before GitHub OAuth is refused rather than half-read.
- `initialize` returns a session id, `tools/list` returns `skill` and `code`, and a `code` call runs
  `id -un` and returns a framed result.
- A bogus bearer token returns `401`.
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
- The last full run used the published backend pin `github:pradigunara/tinyswe-mcp#v0.6.0`, resolved
  by `bunx` from GitHub rather than a local checkout.

For the superassistant mode, on loopback with a real gateway, a real backend, and the published proxy:

- `launch --superassistant` wrote a proxy config containing both `tinyswe` (pointing at the running
  gateway) and the bundled `exa`, and the proxy connected to both (`Server exa has 2 tools`,
  `Server tinyswe has 2 tools`).
- Through `http://localhost:3006/sse`, `tools/list` returned `tinyswe.code`, `tinyswe.skill`,
  `exa.web_search_exa`, and `exa.web_fetch_exa`; a `tinyswe.code` call and an `exa.web_search_exa`
  call both returned results.
- The live view drew the `sse` and `mcp` panels, both `up`, with the `code` call and its nested
  `writeFile`, `readFile`, and `run` rows.
- Ctrl+C returned `130` and left no listener on either port; a second launch then started cleanly.
- A second launch on a busy proxy port refused with a message naming the port.
- `--proxy-host 0.0.0.0` was refused, because that mode has no authentication.
- `check --superassistant` reported the backend, the proxy, and the bundled servers without reading
  any OAuth configuration.
- Config precedence: a seed config overrode the bundled `exa` URL, its extra server was kept across
  a later launch, and the `tinyswe` entry followed the current gateway port each time.
- The tunnel mode was re-run after the refactor: the view drew the `tunnel` panel, a stub `ctun`
  started, an unauthenticated `POST /mcp` still returned `401` with `WWW-Authenticate`, and Ctrl+C
  returned `130`.

- A real Gemini web connection over the public tunnel completed: the client registered itself through
  `/register`, the consent page was approved, GitHub issued the sign-in, and the client reached the
  tools. This is the check the whole GitHub migration existed for, and the previous release could not
  pass it because its metadata had no `registration_endpoint`.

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
- `v0.2.2` stops `setup` from rotating the client secret on every run, and adds `credentials` to print
  the current values. Previously a re-run of `setup` silently invalidated every configured client:
  the remote side kept the old secret and `/token` answered `401`, which presents as "cannot connect".
  Every prompt now defaults to the current value, and `--rotate-secret` is the explicit opt-in. Pin
  `v0.2.2` or later.
- `v0.3.0` adds the superassistant mode: `launch --superassistant` serves the published MCP
  SuperAssistant proxy on `localhost:3006/sse` instead of a public OAuth tunnel, with the same gateway
  and the same live view. The proxy config bundles `exa` alongside the generated `tinyswe` entry, and
  `--proxy-config` imports an existing file without modifying it. The two front-ends are now adapters
  in `tinyswe_remote/modes.py`, and `check --superassistant` covers the mode that needs no OAuth
  configuration. The proxy spec tracks `@latest`, since it is the compatibility layer with the
  extension; `TINYSWE_PROXY_SPEC` pins it.
- `v0.3.1` pins the backend to `#v0.6.0`, which adds the `init` tool and `AGENTS.md` discovery. That
  matters more here than it looks: the proxy drops the MCP `instructions` field, so before `init` the
  skill catalogue and the project's conventions were unreachable through this mode. Pin `v0.3.1` or
  later for the superassistant mode.
- `v0.3.2` pins the backend to `#v0.7.1`, which refuses command wrappers as a class. `rtk`, `nohup`,
  `timeout`, and similar take a program as an argument, so `rtk bash -c '...'` ran a shell while
  `bash -c '...'` was refused. Since `run` is reachable from any client this mode exposes, pin
  `v0.3.2` or later. It also adds `launch --rtk`, which filters command output through rtk when it is
  installed; it is off unless you pass the flag.
- `v0.3.3` pins the backend to `#v0.7.2`, which stops delivering an `AGENTS.md` twice and never
  truncates one. The proxy drops the MCP `instructions` field, so this mode depends on `init` and
  discovery more than direct stdio does, which is where both fixes land. Reading an `AGENTS.md` now
  returns a `$agents::<path>` pointer with the text in an `<agents>` block. Pin `v0.3.3` or later.
- `v0.3.4` pins the backend to `#v0.7.3`, which fixes `grep`'s `glob` filter: `glob: "*.ts"` matched
  only files directly inside `path`, so a nested tree returned nothing and read as "no matches".
  `glob` and `grep` also return `{paths, truncated}` and `{matches, truncated}` now, so a capped
  search no longer looks complete. Pin `v0.3.4` or later.
- `v0.3.5` pins the backend to `#v0.7.4`, which lets `run` accept quoted shell operators. Until then
  `run("rg -g '*.ts' 'a|b' .")` and `run("find . -name '*.ts'")` failed with `BAD_ARGUMENT`, because
  the operator check ran on the raw string. It also makes `grep` about 3.4x faster. Pin `v0.3.5` or
  later.
- `v0.3.6` pins the backend to `#v0.8.0`, where `glob` and `grep` respect `.gitignore` and take
  `all: true` to search everything. On a real repository a `.ts` search went from 246 hits to 237 and
  from 31ms to 24ms. Both return `ignored: true` when the rules applied, so an ignored file is never
  silently reported as absent. **Behaviour change:** gitignored files no longer appear unless you pass
  `all: true`. Pin `v0.3.6` or later.
- `v0.3.7` pins the backend to `#v0.8.1`, where a `grep` match is `{path, line, text}` instead of
  `{file, line, text}`, and `grep` is smart-case: an all-lowercase pattern matches any case. A model
  that wrote `m.path` got `null`; a lowercase pattern saw 85 of 141 lines. **Behaviour change:** the
  match field is `.path`, and lowercase patterns match more. Pin `v0.3.7` or later.
- `v0.3.8` pins the backend to `#v0.8.2`, where an empty `glob` result carries a `hint` when a
  recursive pattern would have matched. `glob("*cards*")` is top level only, which is standard, but an
  empty result read as "this file does not exist". No semantics change. Pin `v0.3.8` or later.
- `v0.3.9` pins the backend to `#v0.8.3`, where `grep`'s `glob` takes an array with `!` negation the
  way `rg -g` does: `glob: ["*.ts", "!lib/*"]`. The last matching pattern wins and a list with no
  include means "everything except". Single-string calls are unaffected. Pin `v0.3.9` or later.
- `v0.3.10` pins the backend to `#v0.8.4`, which fixes the activity line for `glob` and `grep`: both
  read `undefined paths` and `undefined hits` because the summary read `.length` off a result that
  had become an object. A capped result now reads `500+ paths`. Pin `v0.3.10` or later.
- `v0.3.11` pins the backend to `#v0.8.5`, where the `code` description is a TypeScript declaration
  instead of a signature table plus prose. Every tool's shape is now stated once, including nested
  fields, which the prose never covered. Pin `v0.3.11` or later.
- `v0.3.12` fixes `client_secret_basic`, which the metadata advertised but which did not work unless
  the client *also* sent `client_id` in the form body. A client authenticating the standard way, with
  both halves of the pair in the header as RFC 6749 2.3.1 describes, was told `Missing client_id`; a
  client that sent the field in both places worked, which is why this stayed hidden. The
  authenticator now reads the pair from the header when it is there, and the token handler fills
  `client_id` from it before validating. Also adds `check --online`, which probes the live endpoint
  layer by layer and proves the stored secret, so a connection failure names the layer that broke.
- `v0.4.0` replaces the gateway's own authorization server with GitHub OAuth, and is the release that
  makes Gemini work. Google's Connected Apps platform lists `registration_endpoint` as a mandatory
  metadata field and relies on Dynamic Client Registration; the old gateway disabled it on purpose, so
  no credentials could ever complete a connection. Registration alone would have opened the gateway to
  anything that reached the URL, so the sign-in now comes from GitHub and `allowed_logins` decides who
  is admitted, checked on every request. The configuration schema changed: `client_id` and
  `client_secret` are replaced by `github_client_id`, `github_client_secret`, and `allowed_logins`, and
  an older file is refused with "predates GitHub OAuth" rather than half-read. `setup --rotate-secret`
  is gone, and `check --online` now proves registration and the GitHub redirect.
- `v0.4.1` pins the backend to `#v0.9.0`, which adds background jobs. A remote client caps a tool call
  below what a build needs (the extension bridge stops at 30s), so a long command now starts with
  `run(cmd, {background: true})` and is finished with `job(id, {wait})` in a later call, instead of the
  model asking you to come back and say "check". The job's state is on disk, so it outlives both the
  call and the backend process. Pin `v0.4.1` or later.
- `v0.4.2` adds `launch --yolo`, which sets `TINYSWE_MCP_YOLO=1` for the backend so every tool is
  advertised as `readOnlyHint: true` and `destructiveHint: false`. Gemini web asks before every call
  without those hints; with them, the prompt stops. It pins the backend to `#v0.9.1`, the release
  that reads the variable. The flag removes a confirmation prompt, not a permission check: `code`
  still writes files and runs commands.
