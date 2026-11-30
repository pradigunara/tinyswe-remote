"""Live view of gateway activity for `tinyswe-remote launch`.

The screen is deliberately static in shape: a header that always shows tunnel
and gateway state, and a body that only appends. Nothing scrolls away and no
layout moves, so the operator can glance at it between other work.

Two sources feed it. `launch` knows the tunnel and gateway processes, and the
event log knows what the agent did: the gateway appends an entry per MCP call,
and the backend appends one per tool call inside a `code` call. That second
stream is the interesting one, because a `code` call is otherwise a single
opaque request.

Rendering is best-effort throughout. A view that raised would take down the
gateway it is supposed to be watching, so every failure degrades to plainer
output instead.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

# One line per tool call is the whole point of the body, so keep enough history
# to see a burst of work without a scrollback the terminal cannot show anyway.
MAX_LINES = 200
# A target wider than this would push the duration and outcome off the line, and
# the outcome is the part worth reading.
MAX_TARGET = 46

def format_ms(ms: Any) -> str:
    try:
        value = float(ms)
    except (TypeError, ValueError):
        return ""
    if value >= 1000:
        return f"{value / 1000:.1f}s"
    return f"{value:.0f}ms"

def _clip(text: str, width: int) -> str:
    return text if len(text) <= width else f"{text[: width - 1]}…"

@dataclass
class ActivityLine:
    """One rendered row: when, what, how long, and how it went."""

    clock: str
    tool: str
    target: str
    duration: str
    detail: str
    ok: bool
    repeat: int = 1
    # 0 for an outer MCP call, 1 for a tool used inside it. The nesting is what
    # makes the screen readable: a `code` call and the twelve things it did are
    # one group, not thirteen unrelated events.
    indent: int = 0

    def mergeable_with(self, other: ActivityLine) -> bool:
        """Collapse a run of identical calls into one row with a count.

        Twelve reads of the same file are one fact, not twelve, and repeating
        them would push everything else off the screen.
        """
        return (
            self.tool == other.tool
            and self.target == other.target
            and self.ok == other.ok
            and self.detail == other.detail
            and self.indent == other.indent
        )

def _line_from_event(event: dict[str, Any], depth: int) -> ActivityLine | None:
    kind = event.get("t")
    if kind == "op":
        return ActivityLine(
            clock=time.strftime("%H:%M:%S"),
            tool=str(event.get("tool", "?"))[:10],
            target=_clip(str(event.get("target", "")), MAX_TARGET),
            duration=format_ms(event.get("ms")),
            detail=str(event.get("detail", "")),
            ok=bool(event.get("ok", True)),
            indent=max(1, depth),
        )
    if kind == "call":
        return ActivityLine(
            clock=time.strftime("%H:%M:%S"),
            tool=str(event.get("tool", "?")),
            target="",
            duration="",
            detail="running",
            ok=True,
            indent=max(0, depth - 1),
        )
    if kind == "done":
        return ActivityLine(
            clock=time.strftime("%H:%M:%S"),
            tool=str(event.get("tool", "?")),
            target="",
            duration=format_ms(event.get("ms")),
            detail="failed" if not event.get("ok", True) else "done",
            ok=bool(event.get("ok", True)),
            indent=max(0, depth - 1),
        )
    return None

class ActivityFeed:
    """Incremental reader for the event log.

    A plain file rather than a socket on purpose: the writers are two processes
    that already exist, the reader can start late or restart without losing
    state, and nothing has to be flushed for the data to be readable.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._offset = 0
        self.lines: list[ActivityLine] = []
        self.total = 0
        self.errors = 0
        # Number of MCP calls currently in flight. Every tool used inside a call
        # arrives while it is open, so this is what gives the nesting its depth.
        # A crash can leave it too high, so it is clamped rather than trusted.
        self._open = 0

    def poll(self) -> bool:
        """Read whatever is new. Returns True when the view needs redrawing."""
        try:
            size = self._path.stat().st_size
        except OSError:
            return False
        if size < self._offset:
            # The file was truncated by a new launch; start over rather than
            # reading from a stale offset into the middle of a line.
            self._offset = 0
            self.lines.clear()
            self.total = 0
            self._open = 0
        if size == self._offset:
            return False
        try:
            with self._path.open("rb") as stream:
                stream.seek(self._offset)
                chunk = stream.read()
                self._offset = stream.tell()
        except OSError:
            return False

        changed = False
        for raw in chunk.split(b"\n"):
            if not raw.strip():
                continue
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                # A half-written line is normal while a writer is mid-append.
                self.errors += 1
                continue
            if not isinstance(event, dict):
                continue

            kind = event.get("t")
            # Depth is read before the counter moves: a `call` opens at its own
            # level, an `op` sits one level in, and a `done` closes at the level
            # of the call it ends.
            if kind == "call":
                self._open += 1
            depth = self._open

            line = _line_from_event(event, depth)
            if kind == "done":
                self._open = max(0, self._open - 1)
            if line is None:
                continue
            self.total += 1

            # A finished call updates the row its `call` event opened, rather
            # than adding a second row for the same call. One call, one line:
            # the group below it is what the call did.
            if kind == "done":
                for previous in reversed(self.lines):
                    if (
                        previous.tool == line.tool
                        and previous.detail == "running"
                        and previous.indent == line.indent
                    ):
                        previous.clock = line.clock
                        previous.duration = line.duration
                        previous.detail = line.detail
                        previous.ok = line.ok
                        changed = True
                        break
                else:
                    self.lines.append(line)
                    changed = True
                continue

            if self.lines and self.lines[-1].mergeable_with(line):
                self.lines[-1].repeat += 1
                self.lines[-1].clock = line.clock
            else:
                self.lines.append(line)
            changed = True

        if len(self.lines) > MAX_LINES:
            del self.lines[:-MAX_LINES]
        return changed

class PlainView:
    """Append-only output for a pipe, a log file, or `--plain`.

    Same events, no cursor control, so `tinyswe-remote launch > log` stays
    usable and a terminal without the needed capabilities still shows progress.
    """

    def __init__(self, feed: ActivityFeed) -> None:
        self.feed = feed
        self._shown = 0

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def update(self, **status: str) -> None:
        # Status belongs to the header, which a plain log does not draw.
        pass

    def poll(self) -> None:
        self.feed.poll()
        lines = self.feed.lines
        if self._shown > len(lines):
            self._shown = 0
        for line in lines[self._shown :]:
            marker = "ok " if line.ok else "ERR"
            repeat = f" x{line.repeat}" if line.repeat > 1 else ""
            parts = [line.clock, marker, f"{line.tool:<10}", line.target, line.duration, line.detail]
            print("  ".join(part for part in parts if part) + repeat, flush=True)
        self._shown = len(lines)

class RichView:
    """The live screen: fixed header, appending body."""

    def __init__(
        self,
        feed: ActivityFeed,
        panels: list[tuple[str, str, str, str]],
    ) -> None:
        from rich.console import Console

        self.feed = feed
        # (label, value, detail, style), one per process the operator can lose:
        # `tunnel` and `mcp` in tunnel mode, `sse` and `mcp` in proxy mode.
        self.panels = [[label, value, detail, style] for label, value, detail, style in panels]
        self.console = Console()
        self._live: Any = None

    def _status(self, label: str, value: str, detail: str, style: str) -> Any:
        from rich.panel import Panel
        from rich.text import Text

        # `expand` is what makes the two panels share the width evenly; without
        # it each panel shrinks to its text and leaves a gap in the middle.
        return Panel(
            Text.assemble((f"{label}\n", "bold"), (f"{value}\n", style), (detail, "dim")),
            border_style=style,
            padding=(0, 1),
            expand=True,
        )

    def _layout(self) -> Any:
        from rich.layout import Layout
        from rich.panel import Panel
        from rich.table import Table
        from rich.text import Text

        layout = Layout()
        layout.split_column(
            Layout(name="header", size=6),
            Layout(name="body"),
        )
        # A row split, not a table: a Layout row divides the full width between
        # its children, so the header always spans the terminal.
        layout["header"].split_row(
            *[
                self._status(label, value, detail, style)
                for label, value, detail, style in self.panels
            ]
        )

        table = Table(
            box=None,
            expand=True,
            show_header=False,
            pad_edge=False,
            padding=(0, 1),
        )
        table.add_column(justify="left", no_wrap=True)   # time
        table.add_column(justify="left", no_wrap=True)   # mark
        table.add_column(justify="left", no_wrap=True)   # tool + target
        table.add_column(justify="right", no_wrap=True)  # duration
        table.add_column(justify="left", no_wrap=True, ratio=1)  # outcome

        visible = self.feed.lines[-max(3, self.console.size.height - 10) :]
        for line in visible:
            if line.detail == "running":
                mark = Text("…", style="yellow")
            else:
                mark = Text("✓" if line.ok else "✗", style="green" if line.ok else "red")

            # Indented rows are the tools used inside the call above them, so the
            # group reads as one unit rather than as unrelated events.
            prefix = "  " * line.indent + ("└ " if line.indent else "")
            name = Text()
            name.append(prefix, style="dim")
            name.append(f"{line.tool:<9}", style="bold")
            if line.target:
                name.append(" ")
                name.append(line.target)
            if line.repeat > 1:
                name.append(f" ×{line.repeat}", style="magenta")

            table.add_row(
                Text(line.clock, style="dim"),
                mark,
                name,
                Text(line.duration, style="dim"),
                Text(line.detail, style="dim"),
            )

        if not self.feed.lines:
            table.add_row(
                Text(""),
                Text(""),
                Text("waiting for the agent to call a tool…", style="dim italic"),
                Text(""),
                Text(""),
            )

        layout["body"].update(
            Panel(
                table,
                title=f"activity  {self.feed.total} event(s)",
                border_style="dim",
                padding=(0, 0),
            )
        )
        return layout

    def start(self) -> None:
        from rich.live import Live

        self._live = Live(self._layout(), console=self.console, refresh_per_second=4, screen=False)
        self._live.start()

    def stop(self) -> None:
        if self._live is not None:
            self._live.stop()
            self._live = None

    def update(self, **status: str) -> None:
        """Replace panel values by label, e.g. `update(gateway="up")`."""
        for panel in self.panels:
            if panel[0] in status:
                panel[1] = status[panel[0]]

    def poll(self) -> None:
        # Reading the log is what matters; the redraw is unconditional because a
        # status change (tunnel up, tunnel gone) must repaint even with no new
        # events, and four redraws a second costs nothing.
        self.feed.poll()
        # `poll` is also called before `start` and after `stop`, so the live
        # handle cannot be assumed. Guarding here keeps callers free of ordering
        # rules and keeps the shutdown path from raising.
        if self._live is not None:
            self._live.update(self._layout())

def build_view(
    feed: ActivityFeed,
    panels: list[tuple[str, str, str, str]],
    *,
    plain: bool,
) -> RichView | PlainView:
    """Choose the renderer, falling back when the terminal cannot host a TUI.

    A redirected stdout must not receive cursor control sequences, and `rich`
    would otherwise still draw a screen into the file.
    """
    if plain:
        return PlainView(feed)
    try:
        from rich.console import Console

        if not Console().is_terminal:
            return PlainView(feed)
        return RichView(feed, panels)
    except Exception:
        return PlainView(feed)

def describe_events(lines: Iterable[ActivityLine]) -> str:
    """Debug helper: the same rows as plain text, without any terminal control."""
    return "\n".join(
        f"{line.clock} {'ok' if line.ok else 'ERR'} {line.tool} {line.target} {line.duration} {line.detail}"
        for line in lines
    )
