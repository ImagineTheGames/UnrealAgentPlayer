"""Scope `--instance <name>` to the calling agent (ClickUp 17tm466zeq0).

Two agents each ran `-game` clients. `--instance Context_1` matched by command-line SUBSTRING and
landed on the OTHER agent's client, so cvars and a motion script ran on the wrong game. Rules now:

  * a name selector is an EXACT, case-insensitive match on the client's -DevAuthToolName=;
    never a prefix or substring (Context_1 must not match Context_10 or a path);
  * a client the launch registry says another agent launched is refused unless --any-agent;
  * `pid:<n>`, `port:<n>` and `editor` are unchanged (explicit, so deliberate).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from unreal_agent_player import launch_registry as _reg
from unreal_agent_player.errors import AgentError, ErrorCode

_CONTEXT_RE = re.compile(r"""-DevAuthToolName=(?:"([^"]*)"|'([^']*)'|(\S+))""", re.IGNORECASE)


def is_name_selector(sel: str | None) -> bool:
    s = (sel or "").strip().lower()
    return bool(s) and s != "editor" and not s.startswith(("pid:", "port:"))


def context_name(cmdline: str | None) -> str:
    """The -DevAuthToolName= value on a command line, or ''."""
    m = _CONTEXT_RE.search(cmdline or "")
    if not m:
        return ""
    return next((g for g in m.groups() if g is not None), "").strip()


def name_matches(sel: str, cmdline: str | None) -> bool:
    """Exact (case-insensitive) match of the selector against the client's context name."""
    name = context_name(cmdline)
    return bool(name) and name.lower() == (sel or "").strip().lower()


def registered_owner(pid: Any, directory: Path | None = None) -> tuple[str, str] | None:
    """(owner, ownerKind) the launch registry holds for a live pid, or None when unregistered.

    Newest entry wins. An entry whose recorded start time differs from the live process's is a
    reused pid, not this client, and is ignored.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    d = Path(directory) if directory else _reg.registry_dir()
    if not d.is_dir():
        return None
    best: tuple[str, tuple[str, str]] | None = None
    for f in d.glob("*.json"):
        try:
            e = json.loads(f.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(e, dict) or e.get("pid") != pid or not e.get("owner"):
            continue
        start = int(e.get("pidStart") or 0)
        live = _reg._pid_start_ticks(pid)
        if start and live and abs(start - live) > 10_000_000:   # > 1 s apart: pid reuse
            continue
        key = str(e.get("started") or f.name)
        if best is None or key > best[0]:
            best = (key, (str(e["owner"]), str(e.get("ownerKind") or "")))
    return best[1] if best else None


def check_owner(info: dict[str, Any], sel: str, agent: str | None, any_agent: bool,
                directory: Path | None = None) -> None:
    """Refuse a NAME-selected client that another agent launched. Raises AgentError."""
    if any_agent or not is_name_selector(sel):
        return
    owner = registered_owner(info.get("pid"), directory)
    if owner is None or owner[1] != "agent":
        return                                  # unregistered or job-launched: not provably foreign
    mine = (agent or "").strip().lower()
    if mine and owner[0].lower() == mine:
        return
    who = f"agent {mine!r}" if mine else "a caller with no --agent token"
    raise AgentError(
        ErrorCode.INSTANCE_NOT_FOUND,
        f"--instance {sel!r} is pid {info.get('pid')}, launched by agent {owner[0]!r}, not by {who}. "
        f"Refusing to drive another agent's client. Pass --any-agent to do it on purpose, or "
        f"--instance pid:{info.get('pid')}.",
        recoverable=False)
