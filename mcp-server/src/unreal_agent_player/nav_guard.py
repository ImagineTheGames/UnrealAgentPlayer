"""Detect Python that reaches a NavigationSystemV1 static (class default object) call.

Any such call ensures `!HasAnyFlags(RF_ClassDefaultObject)` (NavigationSystem.h:293) while PIE is
live and writes a crash report on the SHARED editor. Shared by `uap exec` / `exec-file` (cli.py)
and the MCP `exec_python` tool, which previously had NO guard at all.
"""
from __future__ import annotations

import re

# Any attribute access / call on the class: `NavigationSystemV1.<name>` (call, bound static,
# `from unreal import NavigationSystemV1 as N`). `static_class` is the one harmless class lookup.
EXEC_NAV_STATIC_RE = re.compile(
    r"\bNavigationSystemV1\s*\.\s*(?!static_class\b)(?P<fn>[A-Za-z_]\w*)")

EXEC_NAV_ALIAS_RE = re.compile(
    r"(?:=\s*(?:unreal\s*\.\s*)?NavigationSystemV1\s*(?:$|[;,)#])"
    r"|\bgetattr\s*\(\s*(?:unreal\s*\.\s*)?NavigationSystemV1\b"
    r"|^\s*from\s+unreal\s+import\b[^\n#]*\bNavigationSystemV1\b"
    r"|^\s*import\b[^\n#]*\bNavigationSystemV1\b)",
    re.MULTILINE)


def nav_cdo_fn(code: str) -> str | None:
    """Method name (or `<alias>`) when `code` reaches a NavigationSystemV1 static, else None."""
    m = EXEC_NAV_STATIC_RE.search(code or "")
    if m:
        return m.group("fn")
    if EXEC_NAV_ALIAS_RE.search(code or ""):
        return "<alias>"
    return None


def nav_refusal_message(fn: str) -> str:
    return (f"refusing: `NavigationSystemV1.{fn}` from Python ensures while PIE is live, "
            "whatever the arguments (PIE runs it on the class default object; "
            "`UNavigationSystemV1::GetWorld` ensures `!HasAnyFlags(RF_ClassDefaultObject)` "
            "[NavigationSystem.h:293]) and writes a crash report on the SHARED editor. Passing a "
            "world does not help. Use the game-side helper instead: "
            "`unreal.SONavDevLibrary.find_nav_path(pie_world, start, end)`, "
            "`.project_point_to_nav(pie_world, point, extent)`, `.get_nav_data_summary(pie_world)`. "
            "See docs/agents/editor-python-traps.md. The script was NOT run.")
