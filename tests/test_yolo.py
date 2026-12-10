"""`--yolo`: the launcher forwards TINYSWE_MCP_YOLO to the backend.

Run with `uv run python tests/test_yolo.py`.

The flag is one environment assignment, so what is worth testing is that it
cannot regress silently in either direction: off by default, on when asked, and
still overridable by an explicit export.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tinyswe_remote.cli import _build_parser, _gateway_environment

failures = 0
saved = {
    name: os.environ.pop(name)
    for name in ("TINYSWE_MCP_YOLO", "TINYSWE_MCP_RTK")
    if name in os.environ
}


def check(label: str, condition: bool, detail: str = "") -> None:
    global failures
    if condition:
        print(f"  ok   {label}")
    else:
        failures += 1
        print(f"  FAIL {label}{f'  {detail}' if detail else ''}")


STATE = Path("/tmp/tinyswe-remote-test")

try:
    env = _gateway_environment(STATE, rtk=False, yolo=False)
    check(
        "off by default", "TINYSWE_MCP_YOLO" not in env, env.get("TINYSWE_MCP_YOLO", "")
    )

    env = _gateway_environment(STATE, rtk=False, yolo=True)
    check("--yolo sets TINYSWE_MCP_YOLO=1", env.get("TINYSWE_MCP_YOLO") == "1")
    check("--yolo does not touch rtk", "TINYSWE_MCP_RTK" not in env)

    # An operator who exports the variable gets the same behaviour without the
    # flag. The flag only ever turns the feature on.
    os.environ["TINYSWE_MCP_YOLO"] = "1"
    env = _gateway_environment(STATE, rtk=False, yolo=False)
    check("an explicit export is preserved", env.get("TINYSWE_MCP_YOLO") == "1")

    args = _build_parser().parse_args(["launch"])
    check("launch defaults to off", args.yolo is False)
    args = _build_parser().parse_args(["launch", "--yolo"])
    check("launch accepts --yolo", args.yolo is True)
finally:
    os.environ.pop("TINYSWE_MCP_YOLO", None)
    os.environ.update(saved)

print()
if failures:
    print(f"{failures} check(s) failed")
    raise SystemExit(1)
print("YOLO PASSED")
