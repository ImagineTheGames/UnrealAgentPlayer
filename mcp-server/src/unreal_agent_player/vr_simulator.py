"""Close the Meta XR Simulator that `uap pie start --mode vr` causes to start (ClickUp 17tm467dex0).

Incident 2026-12-08: an agent's VR-mode PIE test started a Meta XR Simulator
(MetaXRSimulator.exe + synth_env_server.exe + local_sharing_server.exe). Nothing closed it and it
ran ~23 h. uap never launches the simulator itself (the OpenXR runtime does, when VR Preview
starts), so the only honest way to own it is a before/after process diff:

  * `pie start --mode vr` snapshots the tool pids BEFORE the start (pid -> process start time) and
    keeps that snapshot in a small state file, because `pie start` and `pie stop` are separate
    processes.
  * after the world is live, tool pids that were not in the snapshot are recorded in the launch
    registry (kind "tool", the same registry the PowerShell closers read), so the orphan sweep and
    the job-end closer see them as owned.
  * `pie stop` (confirmed stop) closes exactly those pids: one that was running before the start,
    or that another owner registered, or that a different lease holder may be using, is NEVER
    touched. Closing is by PID, re-checked against the recorded start time and the exact process
    name, never by name alone.

Windows only; every failure is swallowed into a note -- this must never break a PIE start/stop.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import launch_registry as _reg

TOOL_NAMES = frozenset({"metaxrsimulator.exe", "synth_env_server.exe", "local_sharing_server.exe"})
_START_TOLERANCE = 20_000_000          # 2 s in .NET ticks: the same slack the PowerShell side uses


def _safe(project: str | None) -> str:
    return re.sub(r"[^a-z0-9._-]+", "_", (project or "").strip().lower()) or "_default"


def state_path(project: str | None) -> Path:
    return _reg.registry_dir().parent / "uap-vr-sim" / f"{_safe(project)}.json"


def _default_enumerate() -> list[tuple[int, str]]:
    from . import coordination
    return coordination._enumerate_processes()


def tool_snapshot(enumerate_fn: Callable[[], list[tuple[int, str]]] | None = None) -> dict[int, int]:
    """{pid: start ticks} of every running simulator tool process. Raises OSError off Windows."""
    procs = (enumerate_fn or _default_enumerate)()
    return {int(p): _reg._pid_start_ticks(int(p)) for p, n in procs if str(n).lower() in TOOL_NAMES}


def new_pids(before: dict[int, int], after: dict[int, int]) -> list[int]:
    """Pids in `after` that were not running in `before` (a reused pid has a different start time)."""
    out = []
    for pid, ticks in after.items():
        b = before.get(pid)
        if b is not None and abs(int(b) - int(ticks)) <= _START_TOLERANCE:
            continue
        out.append(pid)
    return sorted(out)


def _tool_entries(directory: Path | None = None) -> list[dict[str, Any]]:
    d = Path(directory) if directory else _reg.registry_dir()
    out: list[dict[str, Any]] = []
    try:
        for f in d.glob("tool-*.json"):
            try:
                e = json.loads(f.read_text(encoding="utf-8"))
                if e.get("kind") == "tool":
                    e["_file"] = str(f)
                    out.append(e)
            except Exception:
                continue
    except Exception:
        pass
    return out


def register_tool(pid: int, ticks: int, owner: str, owner_kind: str,
                  directory: Path | None = None) -> Path | None:
    """Write a kind=tool launch-registry entry (schema of LaunchRegistry-Lib.ps1). Never raises."""
    try:
        import datetime as _dt
        d = Path(directory) if directory else _reg.registry_dir()
        d.mkdir(parents=True, exist_ok=True)
        now = _dt.datetime.now(_dt.timezone.utc)
        entry_id = f"tool-{int(pid)}-{now.strftime('%Y%m%dT%H%M%S')}{now.microsecond // 1000:03d}"
        entry = {
            "id": entry_id, "kind": "tool", "pid": int(pid), "pidStart": int(ticks),
            "device": "", "package": "", "appId": "", "hostName": "",
            "launcher": "uap", "owner": owner, "ownerKind": owner_kind, "ownerPid": os.getpid(),
            "started": now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond * 10:07d}Z",
        }
        f = d / f"{entry_id}.json"
        f.write_text(json.dumps(entry, indent=4), encoding="utf-8")
        return f
    except Exception:
        return None


def _terminate(pid: int, want_ticks: int) -> str:
    """Terminate ONE pid if it is still the same simulator tool process. Returns the outcome."""
    if os.name != "nt":
        return "unsupported"
    import ctypes
    from ctypes import wintypes
    if _reg._pid_start_ticks(pid) == 0:
        return "gone"
    if want_ticks and abs(_reg._pid_start_ticks(pid) - want_ticks) > _START_TOLERANCE:
        return "pid-reused"
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x0001, False, int(pid))   # PROCESS_TERMINATE
    if not h:
        return "gone"
    try:
        return "closed" if k32.TerminateProcess(h, 1) else "failed"
    finally:
        k32.CloseHandle(h)


def begin(project: str | None, agent: str | None, *,
          enumerate_fn: Callable[[], list[tuple[int, str]]] | None = None) -> dict[str, Any]:
    """Call BEFORE `pie start --mode vr`. Saves the pre-start tool snapshot."""
    try:
        owner, kind = _reg.launch_owner(agent)
        before = tool_snapshot(enumerate_fn)
        p = state_path(project)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"owner": owner, "ownerKind": kind,
                                 "before": {str(k): v for k, v in before.items()}}),
                     encoding="utf-8")
        return {"ok": True, "already_running": sorted(before)}
    except Exception as exc:          # never break a PIE start
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _load(project: str | None) -> dict[str, Any] | None:
    try:
        d = json.loads(state_path(project).read_text(encoding="utf-8"))
        d["before"] = {int(k): int(v) for k, v in (d.get("before") or {}).items()}
        return d
    except Exception:
        return None


def record(project: str | None, *,
           enumerate_fn: Callable[[], list[tuple[int, str]]] | None = None) -> list[int]:
    """Call once the VR world is live: register the simulator pids this start caused."""
    st = _load(project)
    if not st:
        return []
    try:
        after = tool_snapshot(enumerate_fn)
        mine = new_pids(st["before"], after)
        taken = {int(e["pid"]) for e in _tool_entries()}
        for pid in mine:
            if pid not in taken:
                register_tool(pid, after[pid], st["owner"], st["ownerKind"])
        return mine
    except Exception:
        return []


def end(project: str | None, *, other_holders: Callable[[], list[str]] | None = None,
        enumerate_fn: Callable[[], list[tuple[int, str]]] | None = None,
        terminate_fn: Callable[[int, int], str] | None = None) -> dict[str, Any]:
    """Call after a CONFIRMED `pie stop`. Closes the simulator pids the matching start caused.

    Returns {} when no `--mode vr` start is on record for the project (nothing to do).
    `other_holders()` -> agents other than the owner that hold a lease on this project; any of them
    means the simulator may be theirs, so nothing is closed (and the state is kept).
    """
    st = _load(project)
    if not st:
        return {}
    out: dict[str, Any] = {"closed": [], "skipped": []}
    try:
        owner = st["owner"]
        try:
            holders = [h for h in (other_holders() if other_holders else []) if h and h != owner]
        except Exception:
            holders = ["unknown"]
        if holders:
            out["kept"] = f"not closed: another lease holder is active ({', '.join(sorted(set(holders)))})"
            return out
        after = tool_snapshot(enumerate_fn)
        mine = new_pids(st["before"], after)
        entries = _tool_entries()
        foreign = {int(e["pid"]) for e in entries if e.get("owner") != owner}
        term = terminate_fn or _terminate
        for pid in mine:
            if pid in foreign:
                out["skipped"].append({"pid": pid, "reason": "registered by another owner"})
                continue
            res = term(pid, after[pid])
            (out["closed"] if res == "closed" else out["skipped"]).append(
                pid if res == "closed" else {"pid": pid, "reason": res})
        for e in entries:
            if e.get("owner") == owner and int(e["pid"]) in set(mine) | {int(x) for x in out["closed"]}:
                _reg.unregister_launch(Path(e["_file"]))
        # Entries of ours whose process is already gone are dead weight.
        live = set(after)
        for e in _tool_entries():
            if e.get("owner") == owner and int(e["pid"]) not in live:
                _reg.unregister_launch(Path(e["_file"]))
        try:
            state_path(project).unlink(missing_ok=True)
        except Exception:
            pass
        return out
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
