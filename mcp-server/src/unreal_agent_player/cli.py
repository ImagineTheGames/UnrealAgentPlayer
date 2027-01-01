from __future__ import annotations

import argparse
import contextlib
import io
import itertools
import json
import os
import pathlib
import re
import shlex
import sys
import threading
import time
from datetime import datetime as datetime_cls
from datetime import timezone

from unreal_agent_player import coordination as _coord
from unreal_agent_player import imaging
from unreal_agent_player import instance_scope as _instance_scope
from unreal_agent_player import packaged_scan as _packaged_scan
from unreal_agent_player import social_guard as _social
from unreal_agent_player import throttle as _throttle
from unreal_agent_player import vr_simulator as _vr_sim
from unreal_agent_player.errors import AgentError, ErrorCode
from unreal_agent_player.matexpr_guard import delete_expression_refusal
from unreal_agent_player.nav_guard import (
    EXEC_NAV_ALIAS_RE as _EXEC_NAV_ALIAS_RE,
)
from unreal_agent_player.nav_guard import (
    EXEC_NAV_STATIC_RE as _EXEC_NAV_STATIC_RE,
)
from unreal_agent_player.nav_guard import (
    nav_refusal_message,
)
from unreal_agent_player.render_target_guard import render_target_read_refusal
from unreal_agent_player.reporting import session as sess


class _Lazy:
    """A module (or one attribute of it) imported on FIRST USE instead of at startup.

    httpx + asyncio + the contract/transport/report-rendering modules cost ~190 ms to import, and
    `help`, `lease`, `report note` and the other local-only verbs never touch any of them. The
    names stay module globals, so `monkeypatch.setattr(cli, "PythonRemoteExecClient", Fake)`
    still replaces them outright.
    """

    __slots__ = ("_attr", "_mod", "_obj")

    def __init__(self, mod: str, attr: str | None = None):
        self._mod = mod
        self._attr = attr
        self._obj = None

    def _get(self):
        if self._obj is None:
            import importlib
            m = importlib.import_module(self._mod)
            self._obj = getattr(m, self._attr) if self._attr else m
        return self._obj

    def __getattr__(self, name):
        return getattr(self._get(), name)

    def __call__(self, *a, **kw):
        return self._get()(*a, **kw)


asyncio = _Lazy("asyncio")
_contract = _Lazy("unreal_agent_player.contract")
_viewer = _Lazy("unreal_agent_player.reporting.viewer")
render = _Lazy("unreal_agent_player.reporting.render", "render")
PythonRemoteExecClient = _Lazy("unreal_agent_player.transport", "PythonRemoteExecClient")
RemoteControlClient = _Lazy("unreal_agent_player.transport", "RemoteControlClient")


def _agent_token(agent: str | None = None) -> str:
    """The caller's report identity: --agent, else $UAP_AGENT_ID, else empty (tokenless)."""
    return (agent or os.environ.get("UAP_AGENT_ID") or "").strip()


def _load_active(agent: str | None = None) -> sess.ReportSession | None:
    """THIS agent's open report (the sole open one when tokenless).

    Raises sess.ReportAmbiguous when tokenless and several reports are open: never guesses.
    """
    run = sess.get_active_run(_agent_token(agent))
    if run is None or not (run / "data.json").exists():
        return None
    return sess.ReportSession.load(run)


def _require_active(agent: str | None = None):
    """Return this agent's open report, or None after emitting the error.

    Reports are keyed by --agent token, so two agents hold open reports at once without seeing
    each other's. The failure modes are named instead of arriving as a bare `no active report`:
    several reports open and no token (refused, never guessed), a report this token lost by
    restarting under it, or none started at all.
    """
    token = _agent_token(agent)
    try:
        s = _load_active(token)
    except sess.ReportAmbiguous as exc:
        _emit({"ok": False, "error": str(exc), "ambiguous": True,
               "open_reports": [{"agent": r.get("agent"), "run_dir": r.get("run_dir")}
                                for r in exc.slots]})
        return None
    if s is None:
        body = {"ok": False, "error": (
            f"no active report for agent {token!r}; run `uap report start --agent {token}` first"
            if token else "no active report; run `uap report start` first")}
        lost = sess.find_superseded_run(token or None)
        if lost:
            by = lost.get("superseded_by") or {}
            body["error"] = (
                f"no active report for agent {token or '(no token)'!r}. NOTE: run "
                f"{lost['run_dir']} (task {lost.get('task')!r}, agent {lost.get('agent')!r}) was "
                f"CLOSED as superseded at {by.get('at')} by a `report start` from agent "
                f"{by.get('agent')!r}. If that was your report, its evidence up to that point is "
                f"in that directory; anything after it was never recorded. Start a fresh report "
                f"and keep passing --agent <your-token>.")
            body["superseded"] = lost
        _emit(body)
        return None
    return s


# Output mode for THIS invocation (or batch step). Brief is opt-in -- `--brief` or
# $UAP_OUTPUT=brief, with `--full` forcing the old shape back -- because a dozen agents' scripts
# parse today's keys. Default output is byte-for-byte what it always was.
_OUT: dict = {"brief": False, "verb": ("", ""), "agent": ""}


def _want_brief(args) -> bool:
    if getattr(args, "full", False):
        return False
    if getattr(args, "brief", False):
        return True
    return os.environ.get("UAP_OUTPUT", "").strip().lower() == "brief"


def _set_output_mode(args) -> None:
    cmd = getattr(args, "cmd", "") or ""
    sub = ""
    for attr in ("lease_cmd", "log_cmd", "pie_cmd", "rcmd", "timing_cmd"):
        if getattr(args, attr, None):
            sub = getattr(args, attr)
            break
    _OUT["brief"] = _want_brief(args)
    _OUT["verb"] = (cmd, sub)
    _OUT["agent"] = getattr(args, "agent", None) or os.environ.get("UAP_AGENT_ID", "") or ""


def _holder_brief(h) -> dict | None:
    if not isinstance(h, dict):
        return None
    out = {"agent": h.get("agent"), "reason": h.get("reason", "")}
    if h.get("task"):
        out["task"] = h.get("task")
    if h.get("acquired_at"):
        try:
            out["age_s"] = round(time.time() - float(h["acquired_at"]))
        except (TypeError, ValueError):
            pass
    return out


# Correctness signals a brief log answer must never drop: they say the sweep did not see the
# whole window, which is exactly when "count 0" is not "nothing happened".
_LOG_BRIEF_KEYS = ("ok", "cursor", "count", "dropped", "truncated", "stale_cursor",
                   "scan_incomplete", "omitted", "head_cursor", "warning", "error")


def _briefen(obj):
    """The compact shape of `obj` for the verb being run (brief mode only)."""
    if not isinstance(obj, dict):
        return obj
    cmd, sub = _OUT["verb"]
    if cmd == "log" and sub in ("tail", "since") and obj.get("count") == 0:
        return {k: obj[k] for k in _LOG_BRIEF_KEYS if k in obj}
    if cmd == "lease" and sub in ("acquire", "wait"):
        out = {"ok": obj.get("ok"), "held": bool(obj.get("granted") or obj.get("held"))}
        out["state"] = "HELD" if out["held"] else "WAITING"
        # The caller's OWN token, from the answer's agent (never the holder's): a resume hint
        # naming another agent would make the caller resume -- or release -- the wrong place.
        me = obj.get("agent") or _OUT.get("agent") or ""
        if out["held"] and obj.get("ttl_note"):
            out["ttl_note"] = obj["ttl_note"]
        if obj.get("still_waiting"):
            out.update({"still_waiting": True,
                        "position": obj.get("position", obj.get("queue_position")),
                        "holder": (obj.get("holder") or {}).get("agent")
                        if isinstance(obj.get("holder"), dict) else obj.get("holder"),
                        "resume": f"uap lease wait --agent {me}" if me else obj.get("resume")})
        elif not out["held"]:
            if "queue_position" in obj or "position" in obj:
                out["position"] = obj.get("position", obj.get("queue_position"))
            h = obj.get("holder")
            if h:
                out["holder"] = h.get("agent") if isinstance(h, dict) else h
        for k in ("mode", "requeued", "not_queued", "busy", "coordination_unsafe", "error"):
            if obj.get(k):
                out[k] = obj[k]
        if out["held"] and obj.get("queued_seconds"):
            out["waited_s"] = obj["queued_seconds"]
        return out
    if cmd == "lease" and sub == "release":
        out = {"ok": obj.get("ok"), "released": obj.get("released")}
        for k in ("pie_live", "busy", "coordination_unsafe", "error"):
            if obj.get(k):
                out[k] = obj[k]
        if obj.get("lease_evicted"):
            out["lease_evicted"] = (obj["lease_evicted"] or {}).get("why", True)
        return out
    if cmd == "lease" and sub == "status" and "queue" in obj:
        agent = _OUT.get("agent") or ""
        queue = list(obj.get("queue") or [])
        mh = ((obj.get("machine") or {}).get("holder")) or None
        out = {"ok": obj.get("ok", True), "holder": _holder_brief(obj.get("exclusive")),
               "queue": queue,
               "my_position": (queue.index(agent) + 1) if agent in queue else 0,
               "machine_holder": (f"{mh.get('agent')}@{mh.get('project')}"
                                  if isinstance(mh, dict) else None)}
        if obj.get("shared"):
            out["shared"] = [h.get("agent") for h in obj["shared"] if isinstance(h, dict)]
        return out
    if obj.get("busy") and "blocked_by" in obj:
        # The guard's "another agent holds the editor" answer: the names are the information,
        # the 300-byte hint is the same every time.
        return {k: v for k, v in obj.items() if k not in ("hint", "blocked_task")}
    return obj


def _emit(obj: dict) -> None:
    if _OUT["brief"]:
        print(json.dumps(_briefen(obj), separators=(",", ":")))
    else:
        print(json.dumps(obj))


def _err(exc: Exception) -> dict:
    """Uniform failure body. Carries the machine-readable code (and whether a retry is
    worth it) so a caller can tell a transient transport blip from a dead editor instead
    of string-matching a message -- or, worse, getting a raw traceback."""
    body: dict = {"ok": False, "error": str(exc)}
    if isinstance(exc, AgentError):
        body["code"] = exc.code.value
        body["retryable"] = exc.recoverable
        if exc.retry_hint:
            body["retry_hint"] = exc.retry_hint
    return body


# --- report verbs ---

def _report_start(args) -> int:
    """Open this agent's report. Reports are keyed by --agent token (or $UAP_AGENT_ID), so
    two agents hold open reports at once and neither sees the other's notes, steps or shots.

    Starting again under the SAME token closes that agent's previous running report as
    `incomplete` (rendered, never abandoned). A start with NO token while other agents'
    reports are open is refused: it would have no slot anyone could address afterwards, and
    superseding a stranger's run is the bug this design removed. --takeover overrides that
    for a report left behind by a session that is gone.
    """
    token = _agent_token(args.agent)
    try:
        s = sess.start_session(task=args.task, project=args.project,
                               requires_screenshot=args.require_screenshot,
                               agent=token or None, takeover=getattr(args, "takeover", False))
    except sess.ReportSlotConflict as exc:
        _emit({"ok": False, "error": str(exc), "busy": True,
               "held_by": exc.holder.get("agent"), "run_dir": exc.holder.get("run_dir")})
        return 1
    out = {"ok": True, "run_dir": str(s.run_dir),
           "requires_screenshot": s.requires_screenshot, "agent": s.agent}
    displaced = getattr(s, "displaced", None)
    if displaced:
        out["displaced"] = displaced
        out["warning"] = (
            f"this start closed a still-running report ({displaced['run_dir']}, task "
            f"{displaced.get('task')!r}, agent {displaced.get('agent')!r}) as `incomplete` and "
            f"rendered it, so its evidence so far is kept. Reports are one per --agent token; "
            f"it was closed because it held the slot this start claims.")
    if not s.agent:
        out["hint"] = ("no --agent token on this report: it lives in the shared anonymous slot, "
                       "and once another agent opens a report your tokenless calls are refused "
                       "as ambiguous. Pass --agent <token> (or set $UAP_AGENT_ID) on every "
                       "report call.")
    _emit(out)
    return 0


def _report_assert(args) -> int:
    s = _require_active(getattr(args, "agent", None))
    if s is None:
        return 2
    s.add_assertion(args.label, args.verdict == "pass", args.evidence)
    _emit({"ok": True})
    return 0


def _report_note(args) -> int:
    s = _require_active(getattr(args, "agent", None))
    if s is None:
        return 2
    s.add_note(args.text)
    _emit({"ok": True})
    return 0


def _device_shot(args, platform: str, ident: str, file: str | None) -> tuple[dict, int]:
    """Capture a device screenshot ITSELF (adb / ssh), stamp its source, refuse a blank frame,
    attach to this agent's report. Shared by `uap device screenshot` and
    `uap report screenshot --source device:...`."""
    from unreal_agent_player import device_capture as dc
    from unreal_agent_player.png_stats import png_blank_stats

    body: dict = {"ok": False, "platform": platform, "device": ident}
    s, refusal = _report_for_attach(getattr(args, "agent", None))
    if not file:
        if s is None:
            body["error"] = ("no output file and no open report: pass an ABSOLUTE <file.png>, "
                             "or `report start` first")
            return body, 1
        file = str(s.run_dir / f"device_{int(time.time() * 1000)}.png")
    if not os.path.isabs(file):
        body["error"] = f"pass an ABSOLUTE path for the image, got {file!r}"
        return body, 1
    try:
        png, stamp = dc.capture(platform, ident)
    except dc.DeviceError as exc:
        body["error"] = f"device capture failed: {exc}"
        return body, 1
    os.makedirs(os.path.dirname(file) or ".", exist_ok=True)
    imaging.set_png_mode(bool(getattr(args, "png", False)))
    file = imaging.resolve_target(file, imaging.PNG_MODE)
    raw = file if not imaging.is_jpeg_path(file) else imaging.raw_png_path(file)
    with open(raw, "wb") as fh:
        fh.write(png)
    stats = png_blank_stats(raw)
    if raw != file and stats.get("blank") is not True:
        imaging.finish_jpeg({}, raw, file)
    body.update({"path": file, "exists": True, "source": dc.describe(stamp), "stamp": stamp,
                 "provenance": dc.provenance(stamp), "blank": stats.get("blank")})
    if stats.get("blank") is True:
        body["error"] = (f"BLANK device capture ({stats.get('reason')}): screen off, headset asleep "
                         f"or app not presenting. NOT attached as proof.")
        return body, 1
    if refusal:
        body["report"] = refusal
    elif s is not None:
        rel = s.add_screenshot(file, getattr(args, "caption", "") or "",
                               provenance=dc.provenance(stamp), source=stamp,
                               keep_png=imaging.PNG_MODE)
        body["attached"] = rel
        try:
            s.add_tool_call("device screenshot", {"platform": platform, "device": ident, "file": file},
                            ok=True, ms=0, error=None)
        except Exception:
            pass
    body["ok"] = True
    return body, 0


def _device(args) -> int:
    """`uap device screenshot <abs.png> --quest <serial> | --frame <host>`."""
    if bool(args.quest) == bool(args.frame):
        _emit({"ok": False, "error": "pass exactly one of --quest <adb serial> or --frame <ssh host>"})
        return 2
    plat, ident = ("quest", args.quest) if args.quest else ("frame", args.frame)
    body, rc = _device_shot(args, plat, ident, args.file)
    _emit(body)
    return rc


def _report_screenshot(args) -> int:
    """Attach an image to the active report. With --source device:quest:<serial> (or
    device:frame:<host>) uap CAPTURES it itself and stamps the device as the source; a plain
    file attach carries no source and is never pass proof."""
    if getattr(args, "source", None):
        from unreal_agent_player import device_capture as dc
        try:
            plat, ident = dc.parse_source(args.source)
        except dc.DeviceError as exc:
            _emit({"ok": False, "error": str(exc)})
            return 2
        body, rc = _device_shot(args, plat, ident, args.file)
        _emit(body)
        return rc
    if not args.file:
        _emit({"ok": False, "error": "report screenshot needs <file> (or --source device:...)"})
        return 2
    s = _require_active(getattr(args, "agent", None))
    if s is None:
        return 2
    imaging.set_png_mode(bool(getattr(args, "png", False)))
    rel = s.add_screenshot(args.file, args.caption, keep_png=imaging.PNG_MODE)
    body = {"ok": rel is not None, "attached": rel, "file": args.file}
    if rel is not None:
        # A file attach has provenance=None; `report finish pass` downgrades a pass whose only
        # screenshots are such attaches. Say so now, not at finish.
        body["warning_provenance"] = (
            "attached from disk, provenance=None: this will NOT count as pass proof and "
            "`report finish pass` will downgrade to fail if it is the only screenshot. "
            "Capture with `uap screenshot` during the run instead.")
    _emit(body)
    return 0 if rel is not None else 1


def _parse_rhi(rhi_text: str) -> dict:
    """Parse GetStatGroupText('rhi') into {available, draw_calls, primitives, gpus, rhi, platform,
    frame, reason}. The counts are None (never 0) when the plugin says "unavailable", when the
    plugin predates the group (empty text), or when a line does not parse."""
    out: dict = {"available": False, "draw_calls": None, "primitives": None}
    for line in (rhi_text or "").splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip().lower(), v.strip()
        if k in ("draw calls", "primitives", "gpus", "frame"):
            key = {"draw calls": "draw_calls", "primitives": "primitives", "gpus": "gpus",
                   "frame": "frame"}[k]
            try:
                out[key] = int(v)
            except ValueError:
                out[key] = None
        elif k in ("rhi", "platform", "reason"):
            out[k] = v
    out["available"] = out["draw_calls"] is not None and out["primitives"] is not None
    if not rhi_text:
        out["reason"] = "plugin has no 'rhi' stat group (older plugin copy: rebuild)"
    return out


def _parse_perf(unit_text: str, fps_text: str, rhi_text: str = "") -> dict:
    """Parse the plugin's GetStatGroupText output into a perf dict for the report.
    unit_text is like 'Frame: 11.20 ms\\nGame: 5.10 ms\\nDraw: 3.40 ms\\nGPU: 8.90 ms';
    fps_text is like 'FPS: 60.0'; rhi_text (optional) is the 'rhi' group, see _parse_rhi.
    draw_calls / primitives are the string "unavailable" when the engine counters are not compiled
    in, never 0; with no rhi_text at all the keys are simply absent."""
    perf: dict = {}
    if rhi_text:
        r = _parse_rhi(rhi_text)
        perf["draw_calls"] = r["draw_calls"] if r["draw_calls"] is not None else "unavailable"
        perf["primitives"] = r["primitives"] if r["primitives"] is not None else "unavailable"
    for line in (unit_text or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            try:
                perf[k.strip().lower() + "_ms"] = round(float(v.replace("ms", "").strip()), 2)
            except ValueError:
                pass
    if fps_text and ":" in fps_text:
        try:
            perf["fps"] = round(float(fps_text.split(":", 1)[1].strip()), 1)
        except ValueError:
            pass
    return perf


def _diag_loads(raw) -> dict | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    return raw if isinstance(raw, dict) else None


def _diag_from_game(tgt: dict, project: str | None) -> dict | None:
    """`report diag --instance <standalone -game client>`: world and perf from THAT process,
    over its own RC port. One synchronous read per value, no polling."""
    _RC_TARGET[0] = tgt
    try:
        ver = _rc_call("GetPluginVersion", {}, project)
        clients = _rc_json("ListClients", {}, project,
                           needs="reading the world of a -game client")
        rows = [c for c in (clients.get("clients") or []) if isinstance(c, dict)]
        row = next((c for c in rows if c.get("default")), rows[0] if rows else None)
        diag: dict = {"plugin_version": ver if isinstance(ver, str) else None,
                      "world": (row or {}).get("world"), "is_in_pie": False,
                      "unit": "", "fps": "", "rhi": ""}
        try:
            for grp in ("unit", "fps", "rhi"):
                raw = _rc_call("GetStatGroupText", {"GroupName": grp}, project)
                diag[grp] = raw if isinstance(raw, str) else ""
        except AgentError as exc:
            diag["unit"] = diag["fps"] = diag["rhi"] = ""
            diag["perf_unavailable"] = (f"this -game client's runtime preset has no stat route "
                                        f"({exc}); no perf was recorded, not the editor's")
        if not diag["world"]:
            return None
        return diag
    finally:
        _RC_TARGET[0] = None


def _report_diag(args) -> int:
    """Capture editor diagnostics (env + perf/frame timing) into the active report. Sourced
    via `exec` (targets the editor by project name) so it is accurate even when another editor
    squats the RC port -- unlike `status`, which only ever reaches whatever holds :30010. Call
    it while PIE is live to record the game's frame rate, not the idle editor's."""
    s = _require_active(getattr(args, "agent", None))
    if s is None:
        return 2
    # Read back through the command RESULT in a private namespace (quiet_expr), not print():
    # a print is a LogPython line in the editor log, and the old top-level `ss`/`ws`/`w`
    # bindings left a UWorld rooted in the shared remote-exec globals -- exactly what kills the
    # editor on the next level load (ClickUp 17tm466jt8t, 17tm466g07m).
    code = (
        "import unreal, json\n"
        "ss = unreal.get_editor_subsystem(unreal.UAPAgentSubsystem)\n"
        "ws = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)\n"
        "w = ws.get_game_world() or ws.get_editor_world()\n"
        "_uap_out = json.dumps({"
        "'plugin_version': ss.get_plugin_version(),"
        "'world': (w.get_name() if w else None),"
        "'is_in_pie': ss.is_in_pie(),"
        "'unit': ss.get_stat_group_text('unit'),"
        "'fps': ss.get_stat_group_text('fps'),"
        "'rhi': ss.get_stat_group_text('rhi')})\n"
    )
    body: dict = {"ok": True}
    sel = (getattr(args, "instance", None) or "").strip()
    target_note: dict = {"instance": sel or "editor", "process": "editor"}
    try:
        diag = None
        if sel and sel.lower() != "editor":
            # --instance names a process. Resolve it with the verbs' own resolver; never fall
            # back to the editor (ClickUp 17tm466v5z2: Map_Boot / 60 fps recorded for a client
            # that ran L_DevTest at 144+ Hz).
            tgt = _resolve_instance_target(sel, args.project,
                                           _agent_token(getattr(args, "agent", None)),
                                           getattr(args, "any_agent", False))
            target_note.update({"pid": tgt.get("pid"), "process": tgt.get("role") or "game"})
            if tgt.get("role") == "game":
                diag = _diag_from_game(tgt, args.project)
            else:
                client = PythonRemoteExecClient(node_project_substr=args.project, node_instance=sel,
                                                agent=_agent_token(getattr(args, "agent", None)),
                                                any_agent=getattr(args, "any_agent", False))
                diag = _diag_loads(client.eval_quiet(code))
        else:
            client = PythonRemoteExecClient(node_project_substr=args.project)
            diag = _diag_loads(client.eval_quiet(code))
        if diag is None:
            body = {"ok": False, "error": "no diagnostics returned from editor"}
        else:
            env = {
                "plugin_version": diag.get("plugin_version"),
                "world": diag.get("world"),
                "is_in_pie": diag.get("is_in_pie"),
                "project": args.project,
                "bridge": {"remote_exec_reachable": True},
                "target": target_note,
            }
            if diag.get("perf_unavailable"):
                env["perf_unavailable"] = diag["perf_unavailable"]
            perf = _parse_perf(diag.get("unit", ""), diag.get("fps", ""), diag.get("rhi", ""))
            env["rhi"] = _parse_rhi(diag.get("rhi", ""))
            s.set_env(env)
            if perf:
                s.set_perf(perf)
            body["env"] = env
            body["perf"] = perf
            body["target"] = target_note
            if diag.get("perf_unavailable"):
                body["perf_unavailable"] = diag["perf_unavailable"]
            # A ~3 fps reading is the editor's not-foreground throttle, not the game. Say so
            # HERE, in the output the agent is reading. The HTML report says it too, but
            # render.py re-derives it from these same numbers rather than us writing a note --
            # so it also fires for reports captured before this existed, and the agent's own
            # notes stay its own evidence instead of carrying a tool warning twice.
            body.update(_throttle.throttle_annotation(perf))
    except AgentError as exc:
        body = _err(exc)
    _capture("report:diag", {"project": args.project}, body, 0)
    _emit(body)
    return 0 if body["ok"] else 1


_FINISH_NOT_DONE = "The report was NOT finished, it is still open."
_FINISH_USAGE = ('usage: uap report finish pass|fail ("<summary>" | --summary TEXT | '
                 '--summary-file PATH, - for stdin) [--agent TOKEN] [--keep-pie] [--no-open]')


def _read_summary_file(path: str) -> str:
    """The summary from a file, or stdin for '-'. Honours a BOM: Windows PowerShell 5.1 writes
    UTF-16 with `>` and UTF-8-with-BOM with Set-Content -Encoding utf8."""
    if path == "-":
        raw = sys.stdin.buffer.read()
    else:
        with open(path, "rb") as fh:
            raw = fh.read()
    bom16 = raw.startswith((b"\xff\xfe", b"\xfe\xff"))
    text = raw.decode("utf-16" if bom16 else "utf-8-sig").strip()
    if not text:
        raise ValueError("it is empty")
    return text


def _finish_summary(args) -> str:
    """The one summary `report finish` was given; ValueError names what is wrong."""
    path = getattr(args, "summary_file", None)
    given = [v for v in (args.summary, getattr(args, "summary_flag", None), path) if v is not None]
    if len(given) != 1:
        raise ValueError("give the summary exactly once: the positional, --summary TEXT or "
                         "--summary-file PATH")
    if path is None:
        return given[0]
    try:
        return _read_summary_file(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot use --summary-file {path}: {exc}") from exc


def _parse_argv(parser: argparse.ArgumentParser, argv: list[str]) -> argparse.Namespace:
    """parse_args, except that leftovers on `report finish` are handled here. argparse fills an
    optional positional as soon as it has passed `verdict`, so a summary written AFTER an option
    (`finish pass --agent x "text"`) comes back as a leftover. A real leftover is reported under
    `report finish`, not as the top-level `usage: uap` (ClickUp 17tm466gr3g)."""
    args, extra = parser.parse_known_args(argv)
    if not extra:
        return args
    if getattr(args, "rcmd", None) != "finish":
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    if args.summary is None and len(extra) == 1 and not extra[0].startswith("--"):
        args.summary = extra[0]
        return args
    shown = ", ".join(repr(e if len(e) <= 60 else e[:60] + "...") for e in extra[:4])
    more = f" (+{len(extra) - 4} more)" if len(extra) > 4 else ""
    print(f"report finish: unrecognized argument(s): {shown}{more}. A long or quoted summary "
          f"that the shell split apart goes in --summary-file. {_FINISH_NOT_DONE}\n"
          f"{_FINISH_USAGE}", file=sys.stderr)
    raise SystemExit(2)


def _report_finish(args) -> int:
    try:
        summary = _finish_summary(args)
    except ValueError as exc:
        print(f"report finish: {exc}. {_FINISH_NOT_DONE}", file=sys.stderr)
        return 2
    s = _require_active(getattr(args, "agent", None))
    if s is None:
        return 2

    # Clean up the editor: a finished test must not leave PIE running forever. Stop PIE if it is
    # still live (idempotent, best-effort -- a failure here must never block rendering the report).
    # Targets the report's own project so we stop the right editor. Opt out with --keep-pie for the
    # rare case you want to keep inspecting the running game after finish.
    #
    # Goes through the CONFIRMED stop: this used to be `IsInPIE -> StopPIE -> pie_stopped = True`,
    # which reported a stop it never verified. `pie_stopped` now means the teardown was observed,
    # and a stop that did not take says so loudly instead of leaving the next agent a live session.
    pie_stopped = False
    pie_stop_error = None
    pie_left_running = None
    if not getattr(args, "keep_pie", False):
        proj = getattr(s, "project", None) or None
        # Shared editor: only the session's owner stops PIE (ClickUp 17tm466wp41). Same identity
        # the lease uses -- the --agent token. Anyone else leaves it running and says so.
        who = _agent_token(getattr(args, "agent", None)) or _coord.default_agent_id()
        own = _coord.pie_ownership(proj, who)
        can_stop = bool(own["owner"])
        if not can_stop:
            try:
                live = _pie_in_progress(proj, degraded=False)
            except Exception:
                live = False       # editor gone / RC unreachable -- nothing to leave running
            if live:
                pie_left_running = (f"PIE left running: caller {who!r} does not own it "
                                    f"({own['reason']}). Pass the owner's --agent token, or stop "
                                    "it with `uap pie stop`.")
                try:
                    s.add_note(pie_left_running)
                except Exception:
                    pass
        try:
            if not can_stop:
                raise RuntimeError("not the PIE owner")
            res = _pie_stop(proj, _pie_stop_timeout())
            pie_stopped = bool(res.get("stopped"))
            pie_stop_error = None if pie_stopped else res.get("error")
        except Exception:
            pass  # not owner / editor gone / RC unreachable -- still render the report
        if pie_stopped:
            # A confirmed stop ends the session the machine-wide hold was for, exactly as
            # `uap pie stop` does; otherwise the other project waits out the hold's TTL.
            _release_machine_quiet(agent=getattr(args, "agent", None) or _coord.default_agent_id(),
                                   project=proj or _env_project())
        try:
            if pie_stopped:
                s.add_note("PIE auto-stopped on report finish (teardown confirmed).")
            elif pie_stop_error:
                s.add_note(f"PIE stop NOT confirmed on report finish: {pie_stop_error}")
        except Exception:
            pass

    s.finish(args.verdict, summary)
    html_path = s.run_dir / "index.html"
    try:
        html_path.write_text(render(s.to_dict()), encoding="utf-8")
    except Exception as exc:
        sess.clear_active_run(run_dir=s.run_dir)
        _emit({"ok": False, "error": f"render failed: {exc}"})
        return 1
    sess.clear_active_run(run_dir=s.run_dir)
    # One window per testing session, not one tab per report: this REPLACES the window the
    # previous report opened instead of adding another (see reporting/viewer.py). `html` below
    # still names the per-run file -- agents quote that path, and nothing about it moved.
    shown = _viewer.open_report(html_path, no_open=getattr(args, "no_open", False) or None,
                                open_=getattr(args, "open_report", False) or None)
    out = {"ok": True, "html": str(html_path), "verdict": s.status,
           "downgraded": s.status != args.verdict, "pie_stopped": pie_stopped,
           "opened": shown.get("opened", False)}
    if pie_stop_error:
        out["pie_stop_error"] = pie_stop_error
    if pie_left_running:
        out["pie_left_running"] = pie_left_running
    if not s.env:
        out["warning"] = ("no diagnostics in report (env empty) -- run `uap report diag` "
                          "after `report start` to capture editor version/level/PIE state")
    _emit(out)
    return 0


def _rcport_cache_dir() -> pathlib.Path:
    root = os.environ.get("UAP_REPORTS_DIR")
    base = pathlib.Path(root) if root else (pathlib.Path.home() / ".uap-reports")
    return base / ".rcports"


def _port_cache_file(project: str) -> pathlib.Path:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", project).strip("-").lower() or "default"
    return _rcport_cache_dir() / f"{slug}.txt"


def _read_port_cache(project: str) -> int:
    try:
        return int(_port_cache_file(project).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def _write_port_cache(project: str, port: int) -> None:
    try:
        f = _port_cache_file(project)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(str(port), encoding="utf-8")
    except OSError:
        pass


def _exec_rc_port(project: str) -> int:
    """Ask the editor matching `project` (over Python remote-exec, which is addressed
    per-editor) for the RC HTTP port it actually bound. 0 if unreachable / no match."""
    # Read back through the command RESULT, never print(): a print is a LogPython line in the
    # editor's log on every call (ClickUp 17tm466jt8t). See PythonRemoteExecClient.quiet_expr.
    code = ("import unreal\n"
            "_uap_out = int("
            "unreal.get_editor_subsystem(unreal.UAPAgentSubsystem).get_remote_control_port())\n")
    try:
        port = PythonRemoteExecClient(node_project_substr=project).eval_quiet(code)
    except AgentError:
        return 0
    return port if isinstance(port, int) and not isinstance(port, bool) else 0


def _exec_rc_port_of(pid, project: str | None) -> int:
    """RC HTTP port bound by the editor with this exact pid (0 if unreachable)."""
    code = ("import unreal\n"
            "_uap_out = int("
            "unreal.get_editor_subsystem(unreal.UAPAgentSubsystem).get_remote_control_port())\n")
    try:
        port = PythonRemoteExecClient(node_project_substr=project or "",
                                      node_instance=f"pid:{pid}").eval_quiet(code)
    except AgentError:
        return 0
    return port if isinstance(port, int) and not isinstance(port, bool) else 0


def _exec_project_name(project: str | None) -> str | None:
    """The project name of the editor matching `project` (via exec). Used to stamp a
    screenshot's provenance so a pass can't be proven with a shot of another editor."""
    # Result, not print() -- see _exec_rc_port. This runs on every `uap screenshot`.
    code = ("import unreal\n"
            "_uap_out = unreal.Paths.get_project_file_path()"
            ".rsplit('/',1)[-1].rsplit('.',1)[0]\n")
    try:
        name = PythonRemoteExecClient(node_project_substr=(project or "")).eval_quiet(code)
    except AgentError:
        return None
    return name.strip() if isinstance(name, str) and name.strip() else None


def _rc_port_for(project: str | None) -> int:
    """Resolve the RC HTTP port. UAP_RC_PORT env overrides everything; else resolve the
    editor's advertised port by project (cached), so two editors are each addressed on their
    own port. Falls back to 30010."""
    env = os.environ.get("UAP_RC_PORT")
    if env:
        try:
            return int(env)
        except ValueError:
            pass
    # Resolve the editor's advertised port (by project, or first responder if project is empty).
    # Editors no longer use the default 30010 -- each binds a per-project port -- so we must ask.
    key = project or "_default"
    cached = _read_port_cache(key)
    if cached:
        return cached
    resolved = _exec_rc_port(project or "")
    if resolved:
        _write_port_cache(key, resolved)
        return resolved
    return 30010


# Set (only) by _status_probe for the duration of its call: a short RC timeout for a liveness
# probe. Kept out of _rc_call's signature so every caller and test double stays as it was.
_RC_PROBE_TIMEOUT: list = [None]


# Which PIE client of a multi-client session the verbs act on (--client / $UAP_CLIENT) [17tm466z4a6].
# Set once per CLI process by _run_parsed, like _RC_PROBE_TIMEOUT, so no verb has to thread it
# through. Empty = the plugin's historical default (the first game world).
_CLIENT: list = [None]

# Every plugin verb whose last parameter is `Client`: the ones that inject input, hold, release,
# or read the UI of a game world. Anything else is not per-client and never gets the field.
_CLIENT_VERBS = frozenset({
    "InjectKey", "InjectMouseMove", "InjectMouseButton", "SetMousePosition", "ClickMouse",
    "ClickWorldWidget",
    "InjectAxis", "InjectGamepad", "InjectXRButton", "HoldKey", "HoldAxis", "ReleaseHeldInput",
    "GetHeldInput", "DumpViewportUI", "RunInputSequence", "GetInputSequenceLog",
    # The Slate key route [17tm467crcd]: the plugin checks that THIS client's viewport holds the
    # Slate focus, so the selector is what makes it refuse a key that would land on a sibling.
    "PressKeySlate", "HoldKeySlate",
    # The injected XR hands are per client too [17tm466zwx5]: a pose with no --client reaches client 0
    # ONLY (it used to reach every PIE player).
    "InjectXRControllerPose", "ClearXRControllerOverride", "SetXRAimEmulation", "GetXRControllerState",
    "ThrowXRController",
    # `screenshot --client N` captures THAT client's own game viewport; it used to always return
    # the first client's (the host's) view [17tm466zx5y].
    "CaptureViewportWithUI",
    # An actor NAME is looked up in that client's world (it used to always be the host's).
    "StartPropertySample",
    # A console command runs in THAT client's world on its own PlayerController, with or without
    # a leading DEFER (which used to run on the host and, undeferred, in the editor world) [17tm4677wbv].
    "ExecuteConsoleCommand",
})


def _with_client(func: str, params: dict, project: str | None) -> dict:
    """Add `Client` to a client-capable verb's params when --client was given.

    An OLDER plugin copy has the verb but not the parameter, and RemoteControl would take the
    call and silently DROP the unknown argument -- the input would go to the first client while
    the caller believes it went to the one it named. That is the silent wrong answer this whole
    feature exists to end, so check the live contract and refuse instead. An unreadable contract
    proceeds, like every other skew check here."""
    client = _CLIENT[0]
    if client is None or str(client).strip() == "" or func not in _CLIENT_VERBS \
            or "Client" in params:
        return params
    gap = _missing_arg(func, "Client", project)
    if gap:
        raise _skew_error(func, project,
                          f"targeting client {client!r}; without it the input would silently go "
                          f"to the FIRST client")
    return {**params, "Client": str(client).strip()}


# A STANDALONE `-game` client chosen with --instance (a second process: launch_2p_standalone.ps1).
# It has no editor subsystem, so its verbs live on the runtime subsystem's own preset, on the RC
# port it was started with (`-RCWebControlEnable -UAPRCPort=<n>`). {port, preset, pid} or None.
_RC_TARGET: list = [None]
# Resolved once in _run_parsed, made live (as _RC_TARGET) only around the verb itself, so the lease /
# machine-lock bookkeeping around it keeps talking to the EDITOR.
_INSTANCE_TARGET: list = [None]
_RUNTIME_PRESET = "UAP_RuntimePreset"
_UAPRCPORT_RE = re.compile(r"-UAPRCPort=(\d+)", re.IGNORECASE)
# The verbs the runtime subsystem serves, i.e. the ones a standalone client can be driven with.
_INSTANCE_RC_CMDS = frozenset({"input", "xr", "pawn", "actor", "click", "tab", "nav", "read-ui", "stat", "rc", "sample", "log", "screenshot",
                                "game", "helpers", "rc-batch", "console", "net", "status", "pie", "level", "audio",
                                "viewport"})
# Verbs that only exist on the EDITOR subsystem. They accept the global --instance flag, but a
# standalone `-game` client cannot serve them, so a selector that resolves to one is REFUSED
# rather than silently answered by the editor (ticket 86akjdaq0). `--instance pid:<editor>` still
# pins that editor like every other verb.
_EDITOR_ONLY_CMDS = frozenset({"status", "pie", "level", "viewport"})


def _resolve_instance_target(instance: str | None, project: str | None,
                             agent: str | None = None, any_agent: bool = False) -> dict | None:
    """Where --instance <sel> points: the RC port + preset of that standalone client.

    None for no selector / 'editor' (the editor, as always). Raises AgentError, naming the fix,
    when the selector matches nothing, matches several, or matches a client that was not started
    with -UAPRCPort (nothing can reach it in-engine, and the only alternative -- real OS input --
    is banned). Owner rule 2026-11-11: uap never drives a client through the OS.
    """
    sel = (instance or "").strip()
    if not sel or sel.lower() == "editor":
        return None
    probe = PythonRemoteExecClient(node_project_substr=project or "", node_instance=sel)
    nodes = [n for n in probe.list_nodes()
             if probe._matches_project(n) and probe._matches_instance(n)]
    for n in nodes:
        _instance_scope.check_owner(n, sel, agent, any_agent)
    if not nodes:
        # A PACKAGED client has no Python, so it never answers discovery. Find it by its RC port
        # on the OS command line instead [17tm467d432].
        packaged = _packaged_scan.select_packaged(_packaged_scan.scan_packaged_clients(), sel)
        for r in packaged:
            _instance_scope.check_owner(r, sel, agent, any_agent)
        if len(packaged) == 1:
            return {"port": packaged[0]["port"], "preset": _RUNTIME_PRESET,
                    "pid": packaged[0]["pid"], "role": "game", "discovery": "os-process-scan"}
        if len(packaged) > 1:
            raise AgentError(ErrorCode.INSTANCE_NOT_FOUND,
                             f"--instance {sel!r} matches {len(packaged)} packaged clients "
                             f"({', '.join(str(r['pid']) for r in packaged)}); use pid:<n> or port:<n>.")
        raise AgentError(ErrorCode.INSTANCE_NOT_FOUND,
                         f"--instance {sel!r} matches no running Unreal process of this project. "
                         f"`uap instances` lists what is answering.")
    if len(nodes) > 1:
        raise AgentError(ErrorCode.INSTANCE_NOT_FOUND,
                         f"--instance {sel!r} matches {len(nodes)} processes "
                         f"({', '.join(str(n.get('pid')) for n in nodes)}); use pid:<n>.")
    node = nodes[0]
    if node.get("role") == "editor":
        # An EDITOR pinned by pid. It is not started with -UAPRCPort (it advertises its own
        # per-project port), so ask THAT process over remote-exec, addressed by pid, for the
        # port it bound. Same editor preset as the no-flag path, but pinned to this process.
        # [17tm466zy8h]
        port = _exec_rc_port_of(node.get("pid"), project)
        if not port:
            raise AgentError(
                ErrorCode.INSTANCE_NOT_FOUND,
                f"editor pid {node.get('pid')} did not report its RemoteControl port over "
                f"remote-exec, so uap cannot reach it by pid.", recoverable=False)
        return {"port": port, "preset": _contract.DEFAULT_PRESET, "pid": node.get("pid"),
                "role": "editor"}
    m = _UAPRCPORT_RE.search(str(node.get("cmdline") or ""))
    if not m:
        raise AgentError(
            ErrorCode.INSTANCE_NOT_FOUND,
            f"process {node.get('pid')} was not started with -UAPRCPort=<n> -RCWebControlEnable, so "
            f"uap has no in-engine way to reach it. Relaunch it with launch_2p_standalone.ps1 (which "
            f"now passes them) -- do NOT drive it with real OS input or by focusing its window; "
            f"both are banned.", recoverable=False)
    return {"port": int(m.group(1)), "preset": _RUNTIME_PRESET, "pid": node.get("pid"),
            "role": node.get("role")}


def _editor_only_refusal(cmd: str, instance: str | None, target: dict | None) -> AgentError | None:
    """An AgentError when `cmd` is editor-only but --instance resolved to a standalone client."""
    if cmd in _EDITOR_ONLY_CMDS and target is not None and target.get("role") == "game":
        return AgentError(
            ErrorCode.INSTANCE_NOT_FOUND,
            f"`uap {cmd}` only exists on the editor; --instance {instance!r} is a standalone -game "
            f"client and cannot serve it. Drop --instance (or use pid:<editor>) to target the "
            f"editor.", recoverable=False)
    return None


def _level_screenshot_refusal(args, target: dict | None) -> AgentError | None:
    """An AgentError when `screenshot` asks a -game client for the level viewport [17tm467n6v3].

    `screenshot` itself works on a client, so it is not in _EDITOR_ONLY_CMDS; only the flags
    served by CaptureLevelViewport do not. `--window` captures from the OS side and is exempt."""
    if (args.cmd == "screenshot" and target is not None and target.get("role") == "game"
            and not getattr(args, "window", None) and _wants_level_viewport(args)):
        return AgentError(
            ErrorCode.INSTANCE_NOT_FOUND,
            f"a -game client cannot do this: --editor/--pane/--location/--rotation/--look-at/--fov "
            f"capture the LEVEL EDITOR viewport, and --instance {args.instance!r} is a game client "
            f"with none. Drop those flags to capture the client's own view, or drop --instance (or "
            f"use pid:<editor>) to capture the editor.", recoverable=False)
    return None


def _asset_rename_refusal(args) -> AgentError | None:
    """An AgentError when `asset rename --instance` names a -game client [17tm467n6v4].

    Rename is editor-only Python sent over remote-exec, so it does not go through
    _resolve_instance_target (which wants an RC port). A packaged client never answers
    discovery and is found by the OS process scan instead."""
    sel = (getattr(args, "instance", None) or "").strip()
    if args.cmd != "asset" or sel.lower() in ("", "editor"):
        return None
    probe = PythonRemoteExecClient(node_project_substr=getattr(args, "project", "") or "",
                                   node_instance=sel)
    nodes = [n for n in probe.list_nodes()
             if probe._matches_project(n) and probe._matches_instance(n)]
    if nodes:
        is_game = all(n.get("role") == "game" for n in nodes)
    else:
        is_game = bool(_packaged_scan.select_packaged(_packaged_scan.scan_packaged_clients(), sel))
    if not is_game:
        return None
    return AgentError(
        ErrorCode.INSTANCE_NOT_FOUND,
        f"`uap asset rename` needs an editor; --instance {sel!r} is a game client and cannot "
        f"rename assets. Nothing was sent. Drop --instance (or use pid:<editor>).",
        recoverable=False)


def _standalone_instance_selected(args, target: dict | None) -> bool:
    """Is --instance pointing at a standalone `-game` client (not the editor)?

    A standalone client is its own process: nothing it does touches the editor, its PIE session or
    the foreground, so the editor's rebuild wait, exclusive project lease and the machine turn have
    nothing to protect. Queueing behind them made a standalone drive hang for as long as ANOTHER
    agent held `lease acquire exclusive --reason pie` on the editor (measured: `uap input clients
    --instance pid:N` blocked on a different agent's PIE lease). `screenshot --window` is exempt for
    the same reason. [17tm466fxv7]
    """
    sel = (getattr(args, "instance", None) or "").strip()
    if sel.lower() in ("", "editor"):
        return False
    if target is not None:                       # an input/click/read-ui/rc target we resolved
        return target.get("role") == "game"
    # exec / exec-file reach the process over Python remote-exec, not a resolved RC target.
    try:
        probe = PythonRemoteExecClient(node_project_substr=getattr(args, "project", "") or "",
                                       node_instance=sel)
        nodes = [n for n in probe.list_nodes()
                 if probe._matches_project(n) and probe._matches_instance(n)]
    except Exception:
        return False
    return len(nodes) == 1 and nodes[0].get("role") == "game"


def _rc_call(func: str, params: dict, project: str | None = None):
    params = _with_client(func, params, project)
    target = _RC_TARGET[0]
    port = target["port"] if target else _rc_port_for(project)
    preset = target["preset"] if target else None
    timeout = _RC_PROBE_TIMEOUT[0]

    def _call(p: int):
        async def _go():
            rc = RemoteControlClient(port=p) if timeout is None else \
                RemoteControlClient(port=p, timeout=timeout)
            try:
                if preset:
                    return await rc.call_preset(func, params, preset=preset)
                return await rc.call_preset(func, params)
            finally:
                await rc.aclose()
        return asyncio.run(_go())

    try:
        return _call(port)
    except AgentError as exc:
        # A short-timeout PROBE that timed out reached a live listener whose game thread is
        # busy: the port is right, and re-resolving it over remote-exec would only add seconds.
        if timeout is not None and _is_timeout(exc):
            raise
        # The cached/default port may be stale (editor restarted on a different port).
        # Re-resolve once via exec and retry -- unless an explicit env override pins the port.
        if project and not os.environ.get("UAP_RC_PORT") and not target:
            fresh = _exec_rc_port(project)
            if fresh and fresh != port:
                _write_port_cache(project, fresh)
                return _call(fresh)
        raise


# --- CLI / plugin version skew ----------------------------------------------------------
# Every project vendors its OWN copy of the uap plugin, but they all share THIS CLI (each
# project's uap.ps1 resolves this one repo). The CLI therefore updates the moment it is
# pulled, while a project's plugin copy only catches up when that project syncs and
# REBUILDS -- so CLI/plugin skew is permanent and expected, not a transient state.
#
# A verb the plugin does not export is not a preset field, and RemoteControl answers
# 404 "Unable to resolve the preset field", which reads like a broken editor rather than a
# tooling version gap (that cost a teammate an afternoon on `pie start`). Rule for anyone
# adding a plugin verb: never call it bare from here. Either route it through _rc_require,
# saying what the verb is FOR, or -- when an OLDER verb does the same job honestly -- fall
# back to that verb. Never fall back to a verb that answers a DIFFERENT question.


def _is_missing_verb(exc: Exception) -> bool:
    """True when RemoteControl could not RESOLVE the function -- i.e. this editor's plugin
    copy predates the verb. That is the ONLY case in which a fallback may fire.

    A verb that exists and fails answers HTTP 200 carrying its own result (a JSON envelope,
    or false), so a real failure never reaches here and can never be masked by a fallback.
    We key on the 404 STATUS rather than on RemoteControl's wording: the preset-call endpoint
    404s only when the preset or the field is unresolvable, never because the UFUNCTION
    itself refused.
    """
    return isinstance(exc, AgentError) and "returned 404" in str(exc)


def _skew_error(func: str, project: str | None, needs: str) -> AgentError:
    """The refusal for "this editor's plugin is too old to serve that request". Same shape as
    the ListTestHelpersJson message below: name the missing verb, say what is lost, and give
    the one action that fixes it."""
    return AgentError(
        ErrorCode.UE_OBJECT_NOT_FOUND,
        f"this editor's plugin has no {func} ({needs}). The CLI is shared by every project "
        f"while each project vendors its own plugin copy, so this one is behind the CLI: "
        f"sync and rebuild {project or 'that project'} (Restart-Editor.ps1) to get the verb.",
        recoverable=False,
    )


def _live_contract(project: str | None) -> dict | None:
    """What this project's editor ACTUALLY exports right now: {verb: {arg: declared_type}},
    read from its RemoteControl preset. None when it cannot be read.

    This is the proactive half of the skew story. `_rc_require` below still catches a missing
    verb REACTIVELY, after a call has already failed; this answers the same question up front,
    and answers the question a 404 cannot -- "the verb is there, but does it have the parameter
    I am about to send?". See contract.py for why neither side is a hand-bumped number.

    One localhost GET. Every failure is None, so a call that would have worked still does.
    """
    target = _RC_TARGET[0]
    if target:
        return _contract.fetch_live_contract(target["port"], preset=target["preset"])
    return _contract.fetch_live_contract(_rc_port_for(project))


def _contract_report(project: str | None) -> dict:
    """Compare what this checkout's plugin header declares against what the editor exports."""
    live = _live_contract(project)
    report = _contract.compare(_contract.expected_contract(), live)
    msg = _contract.skew_message(report, project)
    if msg:
        report["message"] = msg
    return report


def _missing_arg(func: str, arg: str, project: str | None) -> str | None:
    """The refusal text when this editor's plugin copy cannot receive `arg`, else None.

    None means "send it": either the parameter is there, or the contract could not be read at
    all and the CLI must not block a call that would otherwise have worked.
    """
    live = _live_contract(project)
    if live is None:
        return None
    args = live.get(func)
    if args is None or arg in args:
        return None     # verb missing entirely -> let the 404 path name it; it says more
    return _contract.arg_skew_message(func, arg, project)


def _rc_require(func: str, params: dict, project: str | None, needs: str):
    """_rc_call for a verb an older plugin copy may not have: turns RemoteControl's raw 404
    into the version-skew refusal above. Every other failure passes through untouched."""
    try:
        return _rc_call(func, params, project)
    except AgentError as exc:
        if _is_missing_verb(exc):
            raise _skew_error(func, project, needs) from None
        raise


def _rc_json(func: str, params: dict, project: str | None = None,
             *, needs: str | None = None) -> dict:
    """Call a UFUNCTION that returns a JSON string and decode it to a dict.

    Plugin verbs that can fail for more than one reason return a JSON envelope so the refusal
    carries its own explanation; the CLI relays that verbatim rather than guessing. Pass
    `needs` for a verb older plugin copies lack, so a 404 is named as skew instead of leaking.
    """
    raw = _rc_require(func, params, project, needs) if needs else _rc_call(func, params, project)
    if isinstance(raw, str):
        return json.loads(raw)
    return raw if isinstance(raw, dict) else {"ok": False, "error": f"{func}: unexpected result {raw!r}"}


# Verbs that live on a class DEFAULT OBJECT rather than the subsystem preset (so no preset
# re-expose is needed): called straight through /remote/object/call.
_INPUT_ACTION_OBJ = "/Script/UnrealAgentPlayerRuntime.Default__UAPInputActionLibrary"


def _rc_object_json(object_path: str, func: str, params: dict, project: str | None = None,
                    *, needs: str) -> dict:
    """Call a UFUNCTION on a CDO via /remote/object/call and decode its JSON-string result.
    A 404 means this project's plugin copy predates the verb: named as skew, not leaked."""
    target = _RC_TARGET[0]
    port = target["port"] if target else _rc_port_for(project)

    async def _go():
        rc = RemoteControlClient(port=port)
        try:
            return await rc.call_function(object_path, func, parameters=params)
        finally:
            await rc.aclose()

    try:
        resp = asyncio.run(_go())
    except AgentError as exc:
        if _is_missing_verb(exc) or "404" in str(exc):
            raise _skew_error(func, project, needs) from None
        raise
    raw = resp.get("ReturnValue") if isinstance(resp, dict) else None
    if isinstance(raw, str):
        return json.loads(raw)
    return {"ok": False, "error": f"{func}: unexpected result {resp!r}"}


def _capture(tool: str, args: dict, body: dict, ms: int) -> None:
    # Auto-capture records into THIS call's agent report only. Tokenless with several reports
    # open is ambiguous, so it records nowhere rather than into whichever is first.
    try:
        s = _load_active(_OUT.get("agent"))
    except sess.ReportAmbiguous:
        return
    if s is None:
        return
    try:
        ok = bool(body.get("ok", True)) and "error" not in body
        s.add_tool_call(tool, args, ok=ok, ms=ms, error=body.get("error"))
        if tool == "screenshot" and body.get("path") and body.get("exists"):
            prov = body.get("provenance")
            s.add_screenshot(body["path"], body.get("caption", ""), provenance=prov,
                             source={"kind": "editor", "project": prov} if prov else None,
                             keep_png=imaging.PNG_MODE)
    except Exception:
        pass


def _is_timeout(exc: Exception) -> bool:
    cause = getattr(exc, "__cause__", None)
    return type(cause).__name__.endswith("Timeout") or "timed out" in str(exc).lower()


# The `status` liveness probe. It used the 10s RC default, so a busy editor made `status` take
# 10-11.5s at p90 before saying anything. A probe answers in milliseconds or not at all: 3s, one
# quick retry. $UAP_STATUS_TIMEOUT overrides.
_STATUS_PROBE_TIMEOUT = 3.0


def _status_probe(project: str | None):
    _RC_PROBE_TIMEOUT[0] = _float_env("UAP_STATUS_TIMEOUT", _STATUS_PROBE_TIMEOUT) or None
    try:
        try:
            return _rc_call("GetPluginVersion", {}, project)
        except AgentError as exc:
            if not _is_timeout(exc):
                raise
        return _rc_call("GetPluginVersion", {}, project)    # one quick retry
    finally:
        _RC_PROBE_TIMEOUT[0] = None


def _attach_down_note(out: dict, only_if=None) -> None:
    """Editor unreachable: say why when Restart-Editor.ps1 left it down on purpose (17tm46708ew).
    `only_if` is a probe run after the note is found (it must say the editor is unreachable)."""
    from unreal_agent_player import rebuild_broker as _rb
    try:
        note = _rb.down_note()
    except Exception:
        note = None
    if note and only_if is not None and not only_if():
        note = None
    if note:
        out["restart_failure_note"] = note


def _with_down_note(message, out: dict):
    note = out.get("restart_failure_note")
    if not message or not note:
        return message
    return f"{message} | editor left DOWN by Restart-Editor.ps1, see {note['path']}"


def _status(args) -> int:
    """Preflight. Also the ONE place the CLI/plugin skew check runs by default, because it is
    the call every documented workflow starts with -- so a project whose plugin copy is behind
    finds out here, in a verb that is meant to diagnose, rather than three steps later inside a
    verb that silently did the wrong thing.

    `plugin_version` is a BUILD STAMP, not a capability signal: it is a hardcoded literal in the
    plugin that has never been bumped. `contract` is the real answer -- see contract.py.
    """
    t0 = time.monotonic()
    out = {"ok": True, "rc_reachable": False, "plugin_version": None, "rc_port": _rc_port_for(args.project)}
    try:
        ver = _status_probe(args.project)
        out["rc_reachable"] = True
        out["plugin_version"] = ver
    except AgentError as exc:
        out["ok"] = False
        out["error"] = str(exc)
        _attach_down_note(out)
    # Brief mode skips the contract fetch unless asked (--contract); the default shape keeps it.
    brief = _OUT["brief"]
    if out["rc_reachable"] and (not brief or getattr(args, "contract", False)):
        out["contract"] = _contract_report(args.project)
    _capture("status", {}, out, int((time.monotonic() - t0) * 1000))
    if brief:
        c = out.get("contract")
        _emit({"ok": out["ok"], "rc_port": out["rc_port"],
               "contract_ok": (c.get("state") == "current") if isinstance(c, dict) else None,
               "message": (_with_down_note(out.get("error"), out) or (c or {}).get("message")
                           or ("" if c else "contract not checked (pass --contract)"))})
    else:
        _emit(out)
    return 0 if out["rc_reachable"] else 1


def _coerce(v: str):
    """Coerce a key=value string value to bool/int/float, else leave as string.

    A GUESS, and only correct by luck. `uap rc` sees shell text with no types, so this used to
    be the only rule -- and it silently broke a whole CLASS of call: RemoteControl binds the
    argument struct BY JSON TYPE, so a value guessed into a number cannot bind to an FString
    parameter. RemoteControl does not refuse; it leaves that field at its zero-initialised
    default and the plugin runs its "argument omitted" path, reporting success
    (`rc InjectGamepad ... SlateUser=9` -> plugin reads "" -> auto route; ClickUp 86ak7kcm7).
    Every FString parameter with a numeric-looking value has the same hole.

    So this is now the FALLBACK, used only where the declared type is unknown, and the caller
    is told which values were guessed. `_coerce_declared` below is the primary path.
    """
    low = v.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        pass
    return v


_STRUCT_SHORTHAND = {
    "FVector": ("X", "Y", "Z"), "FVector3f": ("X", "Y", "Z"), "FVector3d": ("X", "Y", "Z"),
    "FRotator": ("Pitch", "Yaw", "Roll"), "FVector2D": ("X", "Y"),
    "FQuat": ("X", "Y", "Z", "W"), "FLinearColor": ("R", "G", "B", "A"),
}


def _bare_type(type_name: str | None) -> str:
    return re.sub(r"^\s*const\s+", "", type_name or "").strip().rstrip("&*").strip()


def _is_struct_type(type_name: str | None) -> bool:
    """True for a declared UHT struct type: `F`-prefixed, not a scalar/string kind."""
    if not type_name or _contract.kind_of(type_name) != "unknown":
        return False
    t = _bare_type(type_name)
    return bool(re.match(r"^F[A-Z]\w*$", t))


def _parse_ue_struct(text: str, pos: int = 0):
    """Parse UE struct text `(X=1,Y=2,Z=3)` (nesting allowed) into (dict, next_pos)."""
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    if pos >= n or text[pos] != "(":
        raise ValueError(f"expected '(' at offset {pos}")
    pos += 1
    out: dict = {}
    while True:
        while pos < n and text[pos].isspace():
            pos += 1
        if pos < n and text[pos] == ")":
            return out, pos + 1
        m = re.compile(r"\s*([A-Za-z_]\w*)\s*=\s*").match(text, pos)
        if not m:
            raise ValueError(f"expected Name=Value at offset {pos}")
        key, pos = m.group(1), m.end()
        if pos < n and text[pos] == "(":
            val, pos = _parse_ue_struct(text, pos)
        elif pos < n and text[pos] == '"':
            end = text.find('"', pos + 1)
            if end < 0:
                raise ValueError("unterminated string")
            val, pos = text[pos + 1:end], end + 1
        else:
            m2 = re.compile(r"[^,)]*").match(text, pos)
            val, pos = _coerce(m2.group(0).strip()), m2.end()
        out[key] = val
        while pos < n and text[pos].isspace():
            pos += 1
        if pos < n and text[pos] == ",":
            pos += 1
        elif pos < n and text[pos] == ")":
            return out, pos + 1
        else:
            raise ValueError(f"expected ',' or ')' at offset {pos}")


def _encode_struct(v: str, type_name: str | None):
    """Encode struct text as the JSON object RemoteControl binds, or raise ValueError.

    Accepts a JSON object, UE text `(X=1,Y=2,Z=3)`, or for the common math structs a
    comma list `1,2,3`. Anything else is REFUSED so a dropped argument cannot look like success.
    """
    text = v.strip()
    label = _bare_type(type_name) or "struct"
    try:
        if text.startswith("{"):
            val = json.loads(text)
        elif text.startswith("("):
            val, end = _parse_ue_struct(text)
            if text[end:].strip():
                raise ValueError(f"trailing text after struct: {text[end:]!r}")
        else:
            fields = _STRUCT_SHORTHAND.get(label)
            parts = [p.strip() for p in text.split(",")]
            if not fields or len(parts) != len(fields):
                raise ValueError("not a recognised struct form")
            val = {f: float(p) for f, p in zip(fields, parts)}
        if not isinstance(val, dict):
            raise TypeError(f"needs a JSON object, got {type(val).__name__}")
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"cannot encode {text!r} as {label}: {exc}. Remote Control would drop it and the "
            "struct would arrive zeroed while the call reports success, so it was NOT sent. "
            'Use UE text (X=1,Y=2,Z=3) or a JSON object like {"X":1,"Y":2,"Z":3}.') from exc
    return val


def _coerce_declared(v: str, type_name: str | None):
    """Encode a key=value string as the parameter's DECLARED type actually needs.

    Returns (value, guessed). `guessed` is True when the declared type gives no answer (enum,
    struct, or no contract at all) and the heuristic had to run -- reported, never hidden.
    """
    kind = _contract.kind_of(type_name)
    if kind == "string":
        return v, False                      # "9" stays "9"; this is the whole bug
    if kind == "bool":
        return v.strip().lower() not in ("false", "0", "no", ""), False
    if kind == "int":
        try:
            return int(v, 0), False
        except ValueError:
            return _coerce(v), True
    if kind == "float":
        try:
            return float(v), False
        except ValueError:
            return _coerce(v), True
    # Struct (FVector, FRotator, FTransform, project structs): RemoteControl binds a struct
    # only from a JSON OBJECT. Shell text such as `(X=1,Y=2,Z=3)` used to go out as a bare
    # string, bind to nothing and leave the struct zeroed while the call answered ok:true
    # (`InjectXRControllerPose Position=...` put the hand at the origin; ClickUp 17tm466fxx8).
    # Encode it, or refuse -- never send text the encoder cannot represent.
    if _is_struct_type(type_name) or v.lstrip().startswith(("(", "{")):
        return _encode_struct(v, type_name), False
    # Enum / no contract. The risk in this whole class is text being silently
    # RETYPED, so flag it only when that actually happened: `Button=FaceBottom` goes out as
    # the caller's own string and carries no risk, while `Button=3` became a number on a guess
    # and the caller deserves to know.
    val = _coerce(v)
    return val, not isinstance(val, str)


def _parse_rc_params(tokens: list[str], types: dict | None = None) -> tuple[dict, list[str]]:
    """Parse rc params from CLI tokens. Returns (params, guessed_keys).

    Two forms (the first dodges Windows shell quoting, which mangles embedded
    double-quotes in a JSON string arg):
      - key=value pairs:  Command=stat\\ fps   KeyName=E   bPressed=true
      - a single JSON object token:  '{"Command":"stat fps"}'  (when the caller
        can pass quotes through intact). This form already carries real JSON types, so it is
        passed through untouched and is the escape hatch when no contract can be read.

    `types` is {arg_name: declared_type} for the target UFUNCTION, read live from the editor.
    None means no contract could be read, so every value falls back to the heuristic -- and a
    key lands in `guessed` when that heuristic actually RETYPED the caller's text, which is the
    only way this can go silently wrong.
    """
    if not tokens:
        return {}, []
    if len(tokens) == 1 and tokens[0].lstrip().startswith("{"):
        return json.loads(tokens[0]), []
    out: dict = {}
    guessed: list[str] = []
    for tok in tokens:
        if "=" not in tok:
            raise ValueError(f"param must be key=value or a single JSON object, got: {tok!r}")
        k, v = tok.split("=", 1)
        out[k], was_guess = _coerce_declared(v, types.get(k) if types else None)
        if was_guess:
            guessed.append(k)
    return out, guessed


# UFUNCTIONs whose declared return type cannot survive RemoteControl's preset-call route:
# it serializes the return through a filter that only admits the function's own out/return
# params, which empties any nested struct. The plugin exposes a JSON-string twin; `uap rc`
# transparently uses it so the documented incantation keeps working and keeps its data.
_RC_JSON_TWINS = {"ListTestHelpers": "ListTestHelpersJson"}


# `quit` / `exit` sent as a console command is queued by the engine and the process is still alive
# afterwards, yet the RC call returns ok [86akc8b29]: an acknowledgement of a request that was not
# carried out, and the way stray -game clients get left running. Refuse it and name the verb that
# does close a client (and that the caller can then confirm by pid).
_QUIT_CONSOLE_RE = re.compile(r"^\s*(?:quit|exit|quit_editor|quitapp)\b", re.IGNORECASE)


def _quit_console_refusal(command: str) -> str | None:
    """None when `command` may be sent; else why a quit-style console command is refused."""
    if not _QUIT_CONSOLE_RE.match(command or ""):
        return None
    return ("refusing: a `quit`/`exit` console command through Remote Control is acknowledged "
            "(`ok: true`) but does NOT end the process, so it reports success for work that was "
            "never done and leaves a stray client running. To close a standalone -game client use "
            "`uap game close --instance <pid:N|name>` (in-engine window close) and confirm the pid "
            "is gone. The command was NOT sent.")


def _rc_batch(args) -> int:
    """`uap rc-batch "cmd1" "cmd2" ...`: N ExecuteConsoleCommand calls in one same-frame PUT.

    The engine does not split `a | b` in a console command, so this is the way to land several
    commands on one frame. The transport always sends a non-empty Passphrase header (a missing
    one crashes a -game client, ClickUp 17tm467bk4x).
    """
    cmds = list(args.commands)
    for c in cmds:
        net = (_quit_console_refusal(str(c)) or _net_emulation_refusal(str(c), args.project, scan=False)
               or _automation_pie_refusal(str(c), args.project, scan=False)
               or _game_console_py_refusal(str(c), getattr(args, "instance", None)))
        if net:
            _emit({"ok": False, "error": net})
            return 1
    target = _RC_TARGET[0]
    port = target["port"] if target else _rc_port_for(args.project)
    preset = target["preset"] if target else _contract.DEFAULT_PRESET
    url = f"/remote/preset/{preset}/function/ExecuteConsoleCommand"
    reqs = [{"URL": url, "Body": {"Parameters": _with_client(
        "ExecuteConsoleCommand", {"Command": c}, args.project)}} for c in cmds]

    async def _go():
        rc = RemoteControlClient(port=port)
        try:
            return await rc.call_batch(reqs)
        finally:
            await rc.aclose()

    try:
        responses = asyncio.run(_go())
    except AgentError as exc:
        _emit(_err(exc))
        return 1
    codes = [r.get("ResponseCode") if isinstance(r, dict) else None for r in responses]
    ok = len(codes) == len(cmds) and all(isinstance(c, int) and c < 400 for c in codes)
    _emit({"ok": ok, "sent": len(cmds), "response_codes": codes, "responses": responses})
    return 0 if ok else 1


def _console(args) -> int:
    """`uap console <command...> [--client N]`: send ONE console command through the plugin's
    ExecuteConsoleCommand, the first-class spelling of `uap rc ExecuteConsoleCommand Command=...`
    [86akfq7mb]. It does not go through Python remote-exec (no editor script guard, no game-thread
    Python just to type a console command). It delegates to `_rc`, so every console guard `rc`
    has applies here too. `uap rc ExecConsole` / `uap rc ExecuteConsole` / `uap rc Console`
    (names people reach for) are redirected here instead of surfacing a raw RC 404."""
    cmd = " ".join(args.console_cmd).strip()
    if not cmd:
        _emit({"ok": False, "error": "console needs a command, e.g. `uap console stat fps`"})
        return 2
    args.rc_func = "ExecuteConsoleCommand"
    args.params = [json.dumps({"Command": cmd})]
    return _rc(args)


# Net emulation verb: `uap net lag|loss|timeout|off`. Each maps to NetEmulation.* console commands
# sent through the same path as `uap console`, so --instance pid:N reaches a standalone -game
# client in-engine (no OS input, no focus). `timeout` is 100% loss both ways: the client hears
# nothing, so the engine raises its own ConnectionTimeout net failure after the driver timeout.
_NET_VERBS = {
    "lag": lambda v: [f"NetEmulation.PktLag {v}"],
    "loss": lambda v: [f"NetEmulation.PktLoss {v}", f"NetEmulation.PktIncomingLoss {v}"],
    "timeout": lambda v: ["NetEmulation.PktLoss 100", "NetEmulation.PktIncomingLoss 100"],
    "off": lambda v: ["NetEmulation.Off"],
}


def _net(args) -> int:
    """`uap net lag <ms> | loss <pct> | timeout | off [--instance pid:N]`."""
    verb, val = args.net_verb, args.net_value
    if verb in ("lag", "loss") and val is None:
        _emit({"ok": False, "error": f"`uap net {verb}` needs a number ({'ms' if verb == 'lag' else 'percent 0-100'})"})
        return 2
    if verb == "loss" and not 0 <= val <= 100:
        _emit({"ok": False, "error": "`uap net loss` takes a percent 0-100"})
        return 2
    if verb == "lag" and val < 0:
        _emit({"ok": False, "error": "`uap net lag` takes milliseconds >= 0"})
        return 2
    cmds = _NET_VERBS[verb](val)
    for c in cmds:
        refusal = _net_emulation_refusal(c, args.project, scan=False)
        if refusal:
            _emit({"ok": False, "error": refusal})
            return 1
    results = []
    try:
        for c in cmds:
            results.append({"command": c,
                            "result": _rc_call("ExecuteConsoleCommand", {"Command": c}, args.project)})
    except (AgentError, json.JSONDecodeError) as exc:
        _emit(_err(exc))
        return 1
    errors = [r for r in results if isinstance(r["result"], str) and r["result"].startswith("ERROR")]
    body = {"ok": not errors, "sent": results}
    if verb == "timeout":
        body["hint"] = "100% loss: watch `uap log` for ConnectionTimeout / NetworkFailure"
    _emit(body)
    return 1 if errors else 0


_CONSOLE_ALIASES = frozenset({"execconsole", "execute_console", "executeconsole", "console",
                              "execconsolecommand", "consolecommand"})


_HELPER_UNKNOWN_HINT = ("helper not found: use Class::Function; list them with `uap helpers` "
                        "(a bare function name works when exactly one helper has it)")


def _resolve_helper_name(name: str, helpers: list) -> tuple:
    """Map a bare helper function name onto its full `Class::Function` name.

    Returns (kind, value): ("full", name) when the name already has `::` or nothing matched
    (the plugin decides), ("resolved", full) for exactly one match, ("ambiguous", [full, ...])
    for several. Only the part after the last `::` is compared, exactly (case-sensitive) first,
    then case-insensitively when the exact pass found nothing.
    """
    if "::" in name:
        return "full", name
    fulls = [str(h.get("name") or "") for h in helpers]
    for fold in (False, True):
        key = name.lower() if fold else name
        hits = [f for f in fulls
                if f and (f.rsplit("::", 1)[-1].lower() if fold else f.rsplit("::", 1)[-1]) == key]
        if len(hits) == 1:
            return "resolved", hits[0]
        if hits:
            return "ambiguous", sorted(hits)
    return "full", name


def _decorate_helper_unknown(result):
    """Give the plugin's terse HELPER_UNKNOWN the same actionable text (older plugins say only
    'helper not found'). Leaves every other result untouched."""
    raw = result
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return raw
    if (isinstance(result, dict) and result.get("ok") is False
            and isinstance(result.get("error"), dict)
            and result["error"].get("code") == "HELPER_UNKNOWN"):
        result["error"]["message"] = _HELPER_UNKNOWN_HINT
        return result
    return raw


def _rc(args) -> int:
    """The raw UFUNCTION passthrough -- and the one verb whose parameters arrive as untyped
    shell text, so it is where a mistyped argument gets silently dropped by RemoteControl. It
    now asks the editor for the target function's DECLARED parameter types first and encodes
    against them, instead of guessing from the text (see `_coerce` / ClickUp 86ak7kcm7)."""
    func = args.rc_func
    if func.lower() in _CONSOLE_ALIASES:
        _emit({"ok": False, "error": (
            f"`{func}` is not a plugin function (Remote Control would answer 404 'Unable to "
            "resolve the preset field'). To run a console command use `uap console <command>` "
            "(or `uap rc ExecuteConsoleCommand Command=\"<command>\"`)." )})
        return 2
    types = None
    if any("=" in t for t in args.params):
        live = _live_contract(args.project)
        if live is not None:
            types = live.get(func)
    try:
        params, guessed = _parse_rc_params(args.params, types)
    except (ValueError, json.JSONDecodeError) as exc:
        _emit({"ok": False, "error": f"bad rc params: {exc}"})
        return 2

    # A parameter the function does not declare is dropped by RemoteControl exactly as silently
    # as a mistyped one -- so a typo'd key today "succeeds" having sent nothing. Refuse instead,
    # and only when the contract was actually read (never on a guess).
    if types is not None:
        unknown = [k for k in params if k not in types]
        if unknown:
            _emit({"ok": False, "error": (
                f"`{func}` has no parameter(s) {', '.join(sorted(unknown))}. RemoteControl "
                f"would accept the call and DROP them, so it would report success having sent "
                f"nothing. Declared parameters: "
                f"{', '.join(f'{k}: {v}' for k, v in types.items()) or '(none)'}.")})
            return 2

    if func == "ExecuteConsoleCommand":
        net = (_quit_console_refusal(str(params.get("Command", "")))
               or _net_emulation_refusal(str(params.get("Command", "")), args.project, scan=False)
               or _automation_pie_refusal(str(params.get("Command", "")), args.project, scan=False)
               or _game_console_py_refusal(str(params.get("Command", "")),
                                           getattr(args, "instance", None)))
        if net:
            _emit({"ok": False, "error": net})
            return 1

    if func == "CallTestHelper" and isinstance(params.get("Name"), str):
        try:
            kind, val = _resolve_helper_name(params["Name"], _helpers_payload(args.project))
        except (AgentError, json.JSONDecodeError):
            kind, val = "full", params["Name"]  # cannot list: send as given, plugin decides
        if kind == "ambiguous":
            _emit({"ok": False, "error": {
                "code": "HELPER_AMBIGUOUS", "domain": "cli", "recoverable": True,
                "message": (f"`{params['Name']}` matches {len(val)} helpers; use the full "
                            "Class::Function name: " + ", ".join(val)),
                "candidates": val}})
            return 1
        if kind == "resolved":
            params["Name"] = val

    t0 = time.monotonic()
    body: dict = {"ok": True}
    twin = _RC_JSON_TWINS.get(func) if not params else None
    try:
        if twin:
            body["result"] = {"helpers": _helpers_payload(args.project)}
            body["via"] = twin
        else:
            body["result"] = _rc_call(func, params, args.project)
            if func == "CallTestHelper":
                body["result"] = _decorate_helper_unknown(body["result"])
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    if guessed and body.get("ok"):
        # Say so. A guessed encoding is the failure mode that produces an `ok` with the wrong
        # behaviour, and the reader has no other way to know it happened.
        body["coercion"] = {
            "guessed": sorted(guessed),
            "note": ("no declared type for these; their JSON type was inferred from the text. "
                     "If the plugin behaved as though the value were absent, pass the whole "
                     "parameter set as one JSON object instead: "
                     "uap rc " + func + " '{\"Name\": \"value\"}'"),
        }
    if func == "InjectGamepad" and body.get("ok"):
        # Say which route a gamepad call took. A BUTTON is Slate-routed by design and silently
        # does nothing for gameplay unless the viewport holds Slate focus (ClickUp 86ak7xhtp).
        from unreal_agent_player.tools.input import gamepad_route
        su = str(params.get("SlateUser", "")).strip()
        body.update(gamepad_route(str(params.get("Button", "")),
                                  int(su) if su.lstrip("-").isdigit() else None))
    _capture(f"rc:{args.rc_func}", {"params": params}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


# --- exec vs PIE start/stop -------------------------------------------------------------
# An editor-Python call that lands while PIE is STARTING (play world being built) or STOPPING
# (being torn down) re-enters TaskGraph and crashes the shared editor [17tm466kmjv]. The engine's
# remote-exec channel is not ours, so the plugin cannot veto it; the CLI therefore asks the plugin
# for the transition state first and waits it out. A human pressing Play is covered too, because
# the state comes from the editor, not from what this CLI did. Residual: the check and the exec
# are two calls, so a Play pressed in between still gets through (OPEN, see the PR).
_PIE_TRANSITION_WAIT_S = 30.0
_PIE_TRANSITION_BACKOFF = (0.25, 0.5, 1.0, 2.0)


def _pie_transition_state(project: str | None) -> str | None:
    """"idle" | "starting" | "live" | "stopping", or None when it cannot be asked (editor down,
    RC unreachable: the exec then reports its own, better error -- fail OPEN, never block)."""
    try:
        state = _rc_call("GetPIETransitionState", {}, project)
        if isinstance(state, str) and state:
            return state.strip().lower()
        return None
    except AgentError as exc:
        if not _is_missing_verb(exc):
            return None
    except Exception:
        return None
    # Older plugin copy: a start is queued exactly when PIE is "in progress" with no live world.
    # (A stop in flight is invisible to this fallback; it needs the plugin rebuild.)
    try:
        if bool(_rc_call("IsPIEInProgress", {}, project)) and not bool(_rc_call("IsInPIE", {}, project)):
            return "starting"
        return "idle"
    except Exception:
        return None


def _exec_pie_transition_refusal(project: str | None, wait_s: float | None = None) -> dict | None:
    """None when exec may run; else a PIE_TRANSITION_BUSY error body after waiting wait_s."""
    if wait_s is None:
        try:
            wait_s = float(os.environ.get("UAP_PIE_TRANSITION_WAIT", _PIE_TRANSITION_WAIT_S))
        except ValueError:
            wait_s = _PIE_TRANSITION_WAIT_S
    deadline = time.monotonic() + max(0.0, wait_s)
    attempt = 0
    state = _pie_transition_state(project)
    while state in ("starting", "stopping"):
        if time.monotonic() >= deadline:
            exc = AgentError(
                ErrorCode.PIE_TRANSITION_BUSY,
                f"refusing: PIE is {state} and still was after {wait_s:g}s. Editor Python run "
                "during a PIE start/stop re-enters TaskGraph and crashes the shared editor. The "
                "script was NOT run.",
                retry_hint="Wait for PIE to finish starting/stopping (`uap pie status`), then re-run. "
                           "Override only if you accept the crash risk: --allow-pie-transition.")
            body = _err(exc)
            body["pie_transition_state"] = state
            return body
        time.sleep(_PIE_TRANSITION_BACKOFF[min(attempt, len(_PIE_TRANSITION_BACKOFF) - 1)])
        attempt += 1
        state = _pie_transition_state(project)
    return None


_DEFER_PYTHON_RE = re.compile(r"(^|\n)\s*(import |from \w+ import |unreal\.)|\bunreal\.\w|\bprint\(")


_BUSY_PING_TIMEOUT = 2.0


def _tcp_alive(port: int) -> bool:
    """Does something accept TCP on 127.0.0.1:port? The kernel accepts into the listen backlog
    even while the owning process's game thread is busy, so True means "process alive"."""
    import socket as _socket
    try:
        with _socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _exec_editor_busy_refusal(project: str | None) -> dict | None:
    """None when exec may proceed; else an UE_EDITOR_BUSY body, WITHOUT sending the editor anything.

    Every RemoteControl HTTP call this CLI makes has a client timeout. When the editor's game
    thread is held (a long automation test, an import, a level load) the call times out, the
    client closes the socket, and when the engine finally gets to the request it fails to write
    the reply: `socket_send_failure`, logged as an ERROR -- which fails any automation spec that
    counts errors although it never asserted this one [17tm467c0tw]. `uap exec` made up to four
    such calls (transition state, IsPIEInProgress, IsInPIE, nav checks) BEFORE it ever ran code.

    A remote-exec ping is a UDP datagram, not an HTTP request: nothing to abandon, nothing for
    the engine to fail to answer. No pong from a process whose RC port still accepts TCP =
    alive but busy, so refuse here instead of provoking the error. Fails OPEN when it cannot tell
    (no cached RC port, nothing listening): the normal path then reports its own error."""
    if os.environ.get("UAP_BUSY_GATE", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    try:
        if PythonRemoteExecClient(node_project_substr=project).responds_to_ping(
                _float_env("UAP_BUSY_PING_TIMEOUT", _BUSY_PING_TIMEOUT)):
            return None
        env = os.environ.get("UAP_RC_PORT")
        port = int(env) if env and env.isdigit() else _read_port_cache(project or "_default")
    except Exception:
        return None
    if not port or not _tcp_alive(int(port)):
        return None
    exc = AgentError(
        ErrorCode.UE_EDITOR_BUSY,
        f"refusing: the editor process is alive (RemoteControl port {port} accepts connections) "
        f"but did not answer a remote-exec ping within "
        f"{_float_env('UAP_BUSY_PING_TIMEOUT', _BUSY_PING_TIMEOUT):g}s, so its game thread is "
        "occupied (a long automation test, import, level load or shader wait) or Remote "
        "Execution is off. Nothing was sent to it: no HTTP poll, no script. A poll the editor "
        "answers after we gave up is logged by the engine as an ERROR (socket_send_failure) and "
        "fails any automation spec that counts errors.",
        retry_hint="Wait for the editor to be free (Saved/Logs shows the test or import ending), "
                   "then re-run; do not loop retries. Override: UAP_BUSY_GATE=0.")
    return _err(exc)


def _exec_defer(args) -> int:
    """`uap exec --defer "<console cmd>"`: queue a CONSOLE command for the next game tick.

    Python cannot escape FEditorScriptExecutionGuard (it is taken around every UFunction call made
    from Python, on any tick), so a deferred Python snippet would still run its Server RPCs locally.
    The only path that does escape it is the plugin's console DEFER ticker (FAgentWorld::
    ExecConsoleOnClient), which runs the command in the target client's world from a core ticker,
    outside any Python frame. So --defer takes a console command (e.g. `ke <actor> <func>`), not
    Python, and goes through ExecuteConsoleCommand with the client's index (default 0 = host).
    With --instance it goes to that process (_run_parsed resolved it into _RC_TARGET)."""
    code = args.code
    t0 = time.monotonic()
    cmd = code.strip()
    if cmd[:6].upper() == "DEFER ":
        cmd = cmd[6:].lstrip()
    sel = (getattr(args, "instance", None) or "").strip()
    try:
        # Never default to the editor when the caller named another process [17tm467jxhw].
        if sel.lower() not in ("", "editor") and _RC_TARGET[0] is None:
            raise AgentError(ErrorCode.INSTANCE_NOT_FOUND,
                             f"--instance {sel!r} was not resolved to a process, so nothing was queued. "
                             f"`uap instances` lists what is answering.")
        if not cmd:
            raise AgentError(ErrorCode.SCHEMA_VALIDATION, "--defer needs a console command, got nothing.")
        if _DEFER_PYTHON_RE.search(cmd):
            raise AgentError(
                ErrorCode.SCHEMA_VALIDATION,
                "--defer takes a CONSOLE command (e.g. `ke <actor> <func>`), not Python: Python cannot "
                "escape the editor script guard, so a deferred Python snippet would still run its RPCs "
                "locally. The command was NOT queued. Use `uap input` / `uap click` for gameplay input.")
        client = _client_tag() or "0"
        gap = _missing_arg("ExecuteConsoleCommand", "Client", args.project)
        if gap:
            raise _skew_error("ExecuteConsoleCommand", args.project,
                              "--defer needs the per-client console path (it ticks in the target world)")
        raw = _rc_call("ExecuteConsoleCommand", {"Command": "DEFER " + cmd, "Client": client}, args.project)
        text = raw if isinstance(raw, str) else json.dumps(raw)
        body = {"ok": not text.startswith("ERROR"), "deferred": True, "client": client,
                "command": cmd, "result": text}
        if not body["ok"]:
            body["error"] = text
    except AgentError as exc:
        body = _err(exc)
    _capture("exec", {"code": code[:200], "defer": True}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


def _exec(args) -> int:
    if getattr(args, "defer", False):
        return _exec_defer(args)
    code = args.code
    t0 = time.monotonic()
    body: dict = {"ok": True}
    refusal = None if getattr(args, "unsafe_level_load", False) else _exec_level_load_refusal(code)
    level_warning = None
    if getattr(args, "level_guard", "refuse") == "warn" and not getattr(args, "unsafe_level_load", False):
        # exec-file only WARNS about load_level (builders open their own map) but NEVER lets a
        # new_level through [ClickUp 17tm467fq2x].
        refusal = _exec_new_level_refusal(code) or refusal
    if refusal and not refusal.startswith(_NEW_LEVEL_REFUSAL_PREFIX) \
            and getattr(args, "level_guard", "refuse") == "warn":
        # exec-file: the map-builder scripts open their own map first, so it is a warning there.
        level_warning = refusal.replace("refusing: ", "WARNING (ran anyway, exec-file): ")                                .replace(" The script was NOT run.", "")
        refusal = None
    if refusal:
        body = {"ok": False, "error": refusal}
        _capture("exec", {"code": code[:200]}, body, int((time.monotonic() - t0) * 1000))
        _emit(body)
        return 1
    # Before anything that talks to the editor. No override flag: the editor does not survive it.
    source = getattr(args, "scan_code", None) or code
    dm = delete_expression_refusal(source, _exec_included_source(source, getattr(args, "script_path", None)))
    if dm:
        body = {"ok": False, "error": dm}
        _capture("exec", {"code": code[:200]}, body, int((time.monotonic() - t0) * 1000))
        _emit(body)
        return 1
    # No override flag: the editor does not survive the assert [17tm467jywx].
    pulled = _exec_included_chunks(source, getattr(args, "script_path", None))
    rt = render_target_read_refusal(source, *pulled)
    if rt:
        body = {"ok": False, "error": rt}
        _capture("exec", {"code": code[:200]}, body, int((time.monotonic() - t0) * 1000))
        _emit(body)
        return 1
    picture = any("uap_picture" in s for s in (source, *pulled))
    if not getattr(args, "allow_pie_transition", False):
        busy_ed = _exec_editor_busy_refusal(args.project)
        if busy_ed:
            _capture("exec", {"code": code[:200]}, busy_ed, int((time.monotonic() - t0) * 1000))
            _emit(busy_ed)
            return 1
    nav = _exec_nav_cdo_refusal(code, args.project)
    if nav:
        body = {"ok": False, "error": nav}
        _capture("exec", {"code": code[:200]}, body, int((time.monotonic() - t0) * 1000))
        _emit(body)
        return 1
    from unreal_agent_player.asset_rename import exec_rename_refusal as _exec_rename_refusal
    rn = _exec_rename_refusal(getattr(args, "scan_code", None) or code)
    if rn:
        body = {"ok": False, "error": rn}
        _capture("exec", {"code": code[:200]}, body, int((time.monotonic() - t0) * 1000))
        _emit(body)
        return 1
    mp = _exec_matprop_loop_refusal(code)
    if mp:
        body = {"ok": False, "error": mp}
        _capture("exec", {"code": code[:200]}, body, int((time.monotonic() - t0) * 1000))
        _emit(body)
        return 1
    # exec-file hands over a repr()-wrapped copy when the text has ".py" in it; scan the real source.
    orig = getattr(args, "scan_code", None) or code
    included = _exec_included_source(orig, getattr(args, "script_path", None))
    scan = orig + ("\n" + included if included else "")
    if getattr(args, "allow_pie_writes", False):
        if _EXEC_PIE_WRITE_RE.search(scan) and (_client_tag() or _EXEC_PIE_WORLD_RE.search(scan)):
            print("!!! WARNING: --allow-pie-writes: running property/transform writes on a live PIE "
                  "world. This can crash the SHARED editor (CRASH-0BD72FF1). You own the fallout.",
                  file=sys.stderr)
    else:
        allow = _pie_write_allowlisted(getattr(args, "script_path", None))
        if allow and _EXEC_PIE_WRITE_RE.search(scan):
            print("note: PIE-write guard relaxed for allowlisted script "
                  f"{getattr(args, 'script_path', '')} (attach/rebuild calls still refused)",
                  file=sys.stderr)
        pw = _exec_pie_write_refusal(orig, _client_tag(), allowlisted=allow, included=included)
        if pw:
            body = {"ok": False, "error": pw}
            _capture("exec", {"code": code[:200]}, body, int((time.monotonic() - t0) * 1000))
            _emit(body)
            return 1
    from unreal_agent_player.tools import console as _console
    net = _console.NONE_WORLD_REFUSAL if _console.none_world_console_call(code) else None
    net = net or _net_emulation_refusal(code, args.project, scan=True)
    net = net or _automation_pie_refusal(code, args.project, scan=True)
    if not net and not getattr(args, "unsafe_level_load", False)             and getattr(args, "level_guard", "refuse") != "warn":
        net = _exec_travel_refusal(code)
    if not net and _EXEC_EDITOR_ONLY_RE.search(scan) and _standalone_instance_selected(args, None):
        net = _exec_editor_only_refusal(scan, getattr(args, "instance", None))
    if net:
        body = {"ok": False, "error": net}
        _capture("exec", {"code": code[:200]}, body, int((time.monotonic() - t0) * 1000))
        _emit(body)
        return 1
    if not getattr(args, "allow_pie_transition", False)             and not _standalone_instance_selected(args, None):
        busy = _exec_pie_transition_refusal(args.project)
        if busy:
            _capture("exec", {"code": code[:200]}, busy, int((time.monotonic() - t0) * 1000))
            _emit(busy)
            return 1
    client = PythonRemoteExecClient(node_project_substr=args.project,
                                    node_instance=getattr(args, "instance", None),
                                    agent=_agent_token(getattr(args, "agent", None)),
                                    any_agent=getattr(args, "any_agent", False))
    try:
        # --client N: run with client N's PIE world as the target world. It used to be IGNORED
        # here, so a 2-client "client reads" script read the host twice [17tm466zztw].
        sel = _client_tag()
        auto = not sel
        if auto:
            # No --client: pick the server world explicitly (and log it) instead of whatever
            # get_game_world() answers in a multi-client PIE [CRASH-64FF6CF8]. A standalone `-game`
            # instance has no editor Python, so it is left alone.
            sel = "auto"
        wrapped = False
        if not (auto and _standalone_instance_selected(args, None))                 and not _exec_client_is_noop(args, sel):
            from unreal_agent_player import exec_client as _xc
            try:
                code = _xc.build_client_code(code, sel, _agent_token(getattr(args, "agent", None)),
                                             _script_file(args),
                                             shared_globals=bool(getattr(args, "shared_globals", False)),
                                             picture=picture)
            except ValueError as exc:
                raise AgentError(ErrorCode.SCHEMA_VALIDATION, str(exc)) from exc
            wrapped = True
        else:
            # -game standalone client: no client preamble, but the shared console dict is the same
            # one, so isolate the run [17tm466r7xu].
            from unreal_agent_player import exec_client as _xc
            code = _xc.build_isolated_code(code, _script_file(args),
                                           shared_globals=bool(getattr(args, "shared_globals", False)),
                                           picture=picture)
        res = client.exec_python(code)
        body["result"] = res.get("result")
        body["output"] = [o.get("output", "") for o in (res.get("output") or [])]
        body["ok"] = bool(res.get("success", True))
        if not body["ok"]:
            body["error"] = "exec returned success=false; see output"
        if wrapped:
            from unreal_agent_player import exec_client as _xc
            body["output"], info, refusal = _xc.parse_client_output(body["output"])
            if refusal:
                body["ok"] = False
                body["error"] = f"--client {sel}: {refusal} The script was NOT run."
            elif info is None and auto:
                # Implicit default only: no preamble report (no editor Python, a fake node). The
                # script ran as it always did; say the world was not pinned rather than fail.
                level_warning = ((level_warning + " | ") if level_warning else "") + (
                    "default server-world selection did not report; the script ran against the "
                    "editor's own play world, not a pinned one.")
            elif info is None:
                # The preamble never reported: it did not run (or its output was lost). Handing
                # back the script's answer would be the silent host read this exists to stop.
                body["ok"] = False
                body["error"] = (f"--client {sel} could not be honoured: the client-world preamble "
                                 "did not report, so the script may have run against the wrong "
                                 "world. See output; do not trust this result.")
            else:
                if info.get("index", 0) >= 0:
                    body["client"] = info
                # The preamble already ran inside this exec, so the NetMode costs no extra round trip.
                nw = _xc.net_warning(info.get("net_mode"))
                if info.get("net_mode"):
                    body["net_mode"] = info["net_mode"]
                if nw:
                    body["warning_code"] = nw[0]
                    level_warning = ((level_warning + " | ") if level_warning else "") + nw[1]
                    print("!!! " + nw[1], file=sys.stderr)
    except AgentError as exc:
        body = _err(exc)
    # Always say WHICH process answered. The failure this exists for was an exec that landed on
    # a `-game` standalone client of the same project and answered `None` for every editor
    # subsystem; the reader had no way to tell that from a real editor answering `None`.
    if _target_of(client) is not None:
        body["target"] = _target_of(client)
    if level_warning:
        body["warning"] = level_warning
    _capture("exec", {"code": code[:200]}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


def _script_file(args) -> str | None:
    """Absolute path of the script `exec-file` runs (its `__file__`), None for inline code."""
    path = getattr(args, "script_path", None)
    return os.path.abspath(path) if path else None


def _exec_client_is_noop(args, sel: str) -> bool:
    """`--client 0` against a `-game` standalone client: that process has exactly one game world
    (and no editor Python), so there is nothing to select and the preamble would not work."""
    if sel != "0":
        return False
    return _standalone_instance_selected(args, None)


def _target_of(client: PythonRemoteExecClient) -> dict | None:
    """The {pid, role, project} of the node an exec ran on, trimmed for the response."""
    info = getattr(client, "last_target", None)
    if not info:
        return None
    return {"pid": info.get("pid"), "role": info.get("role"), "project": info.get("project")}


def _instances(args) -> int:
    """Every Unreal process answering Python remote-exec discovery, and which one a bare
    command would select. Run this when an answer looks like it came from the wrong place."""
    t0 = time.monotonic()
    body: dict = {"ok": True}
    try:
        client = PythonRemoteExecClient(node_project_substr=args.project)
        nodes = client.list_nodes()
        rows = []
        for info in nodes:
            rows.append({
                "pid": info.get("pid"),
                "role": info.get("role"),
                "project": info.get("project"),
                "cmdline": info.get("cmdline"),
                "gc_fix": info.get("gc_fix"),      # py_type_fix: "fixed" or "not needed" is healthy
                "selected_by_default": (client._matches_project(info)
                                        and info.get("role") == "editor"),
                "describe": PythonRemoteExecClient.describe_node(info),
            })
        # Packaged clients never answer discovery (no Python); list them from the OS [17tm467d432].
        for pk in _packaged_scan.scan_packaged_clients():
            rows.append({"pid": pk["pid"], "role": "packaged", "project": None,
                         "cmdline": pk["cmdline"], "rc_port": pk["port"],
                         "selected_by_default": False,
                         "describe": f"packaged client pid={pk['pid']} rc_port={pk['port']} "
                                     f"(found by OS process scan; use --instance pid:{pk['pid']})"})
        body["instances"] = rows
        body["project_filter"] = args.project or None
        if not any(r["selected_by_default"] for r in rows):
            body["note"] = ("no EDITOR matches the project filter, so editor verbs will refuse "
                            "rather than answer from one of these. Use --instance pid:<n> or "
                            "--instance <cmdline-substring> to target one deliberately.")
    except AgentError as exc:
        body = _err(exc)
    _capture("instances", {"project": args.project}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


def _release_exec_callbacks(project: str | None, agent: str | None) -> int | None:
    """Drop the tick/delegate callbacks this agent's `uap exec` calls left in the editor
    (exec_callbacks.py). Best effort: an unreachable editor or a missing guard is not an error.
    Callbacks are keyed by the --agent token (or $UAP_AGENT_ID); tokenless execs share owner ""."""
    try:
        from unreal_agent_player import exec_callbacks as _ecb
        client = PythonRemoteExecClient(node_project_substr=project)
        res = client.exec_python(_ecb.release_code(_agent_token(agent)))
        text = " ".join(str(o.get("output", "")) for o in (res.get("output") or []))
        m = re.search(r"@@UAP_CB_RELEASED@@ (\d+)", text)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def _exec_file(args) -> int:
    with open(args.path, encoding="utf-8") as f:
        code = f.read()
    # UE's ExecuteFile mode reads the FIRST ".py" in the text as a script path, so a `# foo.py`
    # comment line made the whole file "not found" [17tm466zx66].
    from unreal_agent_player.transport import guard_py_path_trigger
    scan_code = code
    code = guard_py_path_trigger(code)
    return _exec(argparse.Namespace(code=code, scan_code=scan_code, project=args.project,
                                    instance=getattr(args, "instance", None),
                                    unsafe_level_load=getattr(args, "unsafe_level_load", False),
                                    level_guard="warn", agent=getattr(args, "agent", None),
                                    script_path=args.path,
                                    allow_pie_writes=getattr(args, "allow_pie_writes", False),
                                    allow_pie_transition=getattr(args, "allow_pie_transition", False),
                                    shared_globals=getattr(args, "shared_globals", False)))


def _pie_net_wanted(args) -> tuple[str, int, bool] | None:
    """(net_mode, clients, one_process) when the caller asked for a multi-client layout, else None.

    `--clients N` alone means a listen server + N-1 clients (the editor's own multi-client default);
    `--net-mode` alone means 2 clients. `--net-mode standalone` is the one that matters for
    Photon / EOS: each client is its OWN standalone game, so each signs in separately, whereas a
    listen-server client is a net client that never runs the login flow.
    """
    clients = getattr(args, "clients", None)
    net_mode = getattr(args, "net_mode", None)
    if clients is None and net_mode is None:
        return None
    if clients is not None and not 1 <= clients <= 16:
        raise AgentError(ErrorCode.SCHEMA_VALIDATION, "--clients must be 1..16", recoverable=False)
    if (getattr(args, "mode", "flat") or "flat") == "vr":
        raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                         "--clients / --net-mode need flat PIE; VR Preview drives one HMD",
                         recoverable=False)
    return (net_mode or "listen", clients if clients is not None else 2,
            not getattr(args, "separate_processes", False))


def _devauth_credentials(net_mode: str, clients: int) -> list[str]:
    """The DevAuthTool credential NAMES Redpoint EOS will look up for each PIE client.

    Redpoint's FTryPIEDeveloperAuthenticationEASCredentialsNode asks the DevAuthTool for
    `Context_<PIEInstance + 1>` (a dedicated server hosted in the editor shifts the numbering so
    the first client is still Context_1). A client with no such credential falls back to
    DevAuthToolDefaultCredentialName, so every client signs in as the SAME account and the second
    is rejected. Create one credential per name in the DevAuthTool (port 6300), logged in to a
    DIFFERENT account each. No setting makes this automatic.
    """
    return [f"Context_{i + 1}" for i in range(clients)]


def _pie_configure_net(wanted: tuple[str, int, bool], project: str | None) -> dict:
    net_mode, clients, one_process = wanted
    try:
        raw = _rc_call("ConfigurePIENet", {"NetMode": net_mode, "Clients": clients,
                                           "bRunUnderOneProcess": one_process}, project)
    except AgentError as exc:
        if _is_missing_verb(exc):
            raise _skew_error("ConfigurePIENet", project,
                              "`pie start --clients/--net-mode` sets the multiplayer layout; "
                              "without it the session would start with whatever layout the "
                              "editor last had") from None
        raise
    res = json.loads(raw) if isinstance(raw, str) else (raw or {})
    if not res.get("ok", False):
        raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                         res.get("error", "ConfigurePIENet failed"), recoverable=False)
    return res


def _pie_restore_net(project: str | None) -> dict | None:
    """Put the editor's play layout back to Standalone / 1 client. None when the plugin predates the
    verb (then nothing was ever changed). Never raises: a stop must not fail on its own cleanup."""
    try:
        raw = _rc_call("RestorePIENet", {}, project)
    except AgentError:
        return None
    try:
        return json.loads(raw) if isinstance(raw, str) else (raw or {})
    except json.JSONDecodeError:
        return None


def _log_net_restored(res: dict | None, why: str) -> None:
    """One stderr line when the play layout really was changed back (stdout stays pure JSON)."""
    if not res or not res.get("restored") or res.get("changed") is False:
        return
    print(f"[uap] play settings restored to Standalone / 1 client "
          f"(was {res.get('was_net_mode', '?')} / {res.get('was_clients', '?')} clients) - {why}",
          file=sys.stderr)


def _enforce_standalone_net(project: str | None, why: str) -> dict | None:
    """Reset Level Editor Play settings to Standalone / 1 client and log it. Called when an agent
    hands the editor back (lease release, lease TTL reap), so a multi-client test layout cannot
    outlive the agent that set it. Never raises; None when the editor/plugin cannot answer."""
    try:
        res = _pie_restore_net(project)
    except Exception:
        return None
    _log_net_restored(res, why)
    return res


def _pie_start(mode: str, project: str | None) -> dict:
    """Start PIE in `mode`, tolerating a plugin copy that predates StartPIEMode -- for FLAT
    only.

    --mode vr uses the editor's VR Preview, i.e. the HMD code path: OpenXR input and every
    IsHeadMountedDisplayEnabled() branch. Flat PIE takes neither, so an HMD-only bug is
    invisible there. StartPIEMode refuses "vr" with a concrete reason when no headset is
    connected rather than silently starting flat PIE.

    StartPIEMode is newer than StartPIE, so a project whose vendored plugin has not been
    rebuilt 404s on it. For flat that is pure skew -- the old StartPIE verb starts exactly the
    same session -- so fall back and say so. For vr there is nothing honest to fall back to:
    StartPIE can only start FLAT PIE, and quietly giving flat when vr was asked for is the
    precise failure StartPIEMode exists to prevent, so refuse with the rebuild instruction.
    """
    try:
        raw = _rc_call("StartPIEMode", {"Mode": mode}, project)
    except AgentError as exc:
        if not _is_missing_verb(exc):
            raise                      # the verb exists and genuinely failed -- never mask it
        if mode == "vr":
            raise _skew_error(
                "StartPIEMode", project,
                "VR Preview needs it; the legacy StartPIE verb can only start FLAT PIE, and "
                "starting flat when you asked for vr would hide every HMD-only bug",
            ) from None
        started = bool(_rc_call("StartPIE", {}, project))
        out = {"ok": started, "mode": "flat", "via": "StartPIE",
               "note": ("this editor's plugin predates StartPIEMode; started flat PIE with the "
                        "legacy StartPIE verb. Sync and rebuild "
                        f"{project or 'that project'} for `--mode vr`.")}
        if not started:
            out["error"] = "StartPIE returned false (no editor world?)"
        return out
    res = json.loads(raw) if isinstance(raw, str) else (raw or {})
    out = {"ok": bool(res.get("ok", False)), "mode": res.get("mode", mode), "result": res}
    if not out["ok"]:
        out["error"] = res.get("error", "StartPIEMode failed")
    return out


# --- PIE stop: CONFIRMED, not merely acked ------------------------------------------------
# `uap pie stop` used to answer {"ok":true,"result":true} the instant RemoteControl returned --
# and PIE went on running. A PIE start is QUEUED work: GEditor->RequestPlaySession only sets
# PlaySessionRequest, and the editor tick creates the play world one or more frames later. The
# engine's end-play request is a NO-OP unless that play world already exists
# (`if (PlayWorld) { bRequestEndPlayMapQueued = true; }`), so a stop landing in the gap did
# nothing at all -- observed live: the stop "succeeded", then `Creating play world package`
# appeared ~4s LATER and the session ran on. A second stop genuinely tore it down.
#
# That ok:true is a silent false signal, and the lease system is built on top of it: an agent
# that believes the stop releases its lease and hands the next agent an editor still in PIE.
#
# Two halves, neither optional:
#   1. SERIALISE (plugin, StopPIEEx): cancel a queued play-session request before asking for
#      end-play, so the stop consumes the pending start instead of racing it.
#   2. CONFIRM (here): do not return until IsPIEInProgress() -- live OR queued -- reads false,
#      within a bounded timeout; on timeout say ok:false and that the editor is NOT free.
# (1) without (2) still returns before teardown finishes; (2) without (1) can only observe the
# race, not prevent it.
# --- how often to ask "has it happened yet?" ----------------------------------------------
# Both PIE waits polled on a flat 0.5s. A start or a stop that the engine finishes in 0.2s was
# still reported ~0.5s later, and an agent running start/stop around each check paid that twice
# per iteration for nothing (ClickUp 17tm466ft35). The wait itself is correct and stays -- `pie
# stop` confirming teardown rather than acking a queued request is NOT negotiable, and none of
# this shortens the engine's actual work. It only stops rounding it up.
#
# So: ask often while the answer is plausibly about to change, then back off. RC is a separate
# channel from the game-thread Python exec (which must NOT be tight-looped during a transition --
# it re-enters the task graph and hard-crashes the editor), and each poll is a synchronous
# request/response, so a faster interval cannot pile up requests.
_PIE_POLL_FAST_SECONDS = 0.1
_PIE_POLL_FAST_WINDOW = 3.0
_PIE_POLL_SLOW_SECONDS = 0.5


def _pie_poll_interval(elapsed: float) -> float:
    return _PIE_POLL_FAST_SECONDS if elapsed < _PIE_POLL_FAST_WINDOW else _PIE_POLL_SLOW_SECONDS


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _pie_stop_timeout() -> float:
    """Seconds to wait for teardown to complete. $UAP_PIE_STOP_TIMEOUT overrides. Bounded, so a
    wedged teardown becomes a clear ok:false rather than a hang."""
    return _float_env("UAP_PIE_STOP_TIMEOUT", 30.0)


def _pie_start_timeout() -> float:
    """Seconds `uap pie start` waits for the play world to go LIVE before it fails.

    A start normally takes 1-5 seconds. The bound is generous because a cold map load is the
    slow case, not because the call is expected to be long: `waited_seconds` in the result is
    what tells the caller which of the two they got.
    $UAP_PIE_START_TIMEOUT overrides.
    """
    return _float_env("UAP_PIE_START_TIMEOUT", 60.0)


def _pie_stop_settle() -> float:
    """DEGRADED path only (see _pie_stop): how long IsInPIE must read false CONTINUOUSLY before
    a stop is believed. IsInPIE cannot see a queued start, so a single false reading is exactly
    the false signal we are fixing; the window is a heuristic, not a proof, and is reported as
    such. $UAP_PIE_STOP_SETTLE overrides."""
    return _float_env("UAP_PIE_STOP_SETTLE", 5.0)


def _pie_in_progress(project: str | None, *, degraded: bool) -> bool:
    """True while a play session is live OR queued.

    `degraded` selects the older, WEAKER verb. IsInPIE only sees a live play world, so it reads
    false while a start is queued -- the exact window this bug lives in. It is used only when the
    plugin copy predates IsPIEInProgress, and every result built on it is labelled degraded.
    """
    return bool(_rc_call("IsInPIE" if degraded else "IsPIEInProgress", {}, project))


_DEGRADED_NOTE = (
    "this editor's plugin predates StopPIEEx/IsPIEInProgress: the stop could not cancel a QUEUED "
    "start, and the confirmation polled IsInPIE, which cannot see one. Confirmed by a settle "
    "window instead of a proof -- sync and rebuild this project for the exact check."
)


def _pie_stop(project: str | None, timeout: float) -> dict:
    """Stop PIE and do not return ok:true until the world is actually gone."""
    t0 = time.monotonic()
    degraded = False
    try:
        raw = _rc_call("StopPIEEx", {}, project)
        res = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except AgentError as exc:
        if not _is_missing_verb(exc):
            raise                      # the verb exists and genuinely failed -- never mask it
        # Skew: an older plugin copy has only the bool StopPIE. Same question ("stop PIE"), weaker
        # guarantee -- it cannot cancel a queued start -- so fall back and SAY the result is weaker
        # rather than passing a heuristic off as the exact check.
        degraded = True
        res = {"ok": bool(_rc_call("StopPIE", {}, project)), "via": "StopPIE"}

    out: dict = {"ok": True, "result": bool(res.get("ok", False)), "stopped": False,
                 "was_playing": res.get("was_playing"),
                 "cancelled_queued_start": res.get("cancelled_queued_start"),
                 "confirmed_with": "IsInPIE" if degraded else "IsPIEInProgress"}
    if res.get("via"):
        out["via"] = res["via"]
    if res.get("net_restored"):
        out["net_restored"] = res["net_restored"]   # play layout put back to Standalone / 1
        _log_net_restored(res["net_restored"], "pie stop")
    if degraded:
        out["degraded"] = True
        out["note"] = _DEGRADED_NOTE
    if not res.get("ok", False):
        out["ok"] = False
        out["error"] = res.get("error", "the stop request was refused (no editor world?)")
        return out

    # Clamped to the timeout so a short --timeout cannot make the settle window itself the reason
    # the stop "fails" while PIE is in fact gone.
    settle = min(_pie_stop_settle(), max(0.0, timeout)) if degraded else 0.0
    deadline = t0 + max(0.0, timeout)
    clear_since: float | None = None
    restops = 0
    while True:
        live = _pie_in_progress(project, degraded=degraded)
        now = time.monotonic()
        if live:
            if clear_since is not None:
                # It read clear and then came back: a queued start we could not cancel has just
                # created the play world. Stop THAT session too. Degraded path only -- against a
                # current plugin the queued request was cancelled, so this cannot happen.
                _rc_call("StopPIE", {}, project)
                restops += 1
            clear_since = None
        else:
            if clear_since is None:
                clear_since = now
            if now - clear_since >= settle:
                out["stopped"] = True
                break
        if now >= deadline:
            out["ok"] = False
            out["error"] = (
                f"PIE still in progress {round(now - t0, 1)}s after the stop request -- the editor "
                "is NOT free. Do NOT release the editor lease or hand it to another agent. Retry "
                "`uap pie stop`, or stop it in the editor by hand."
            )
            break
        time.sleep(_pie_poll_interval(now - t0))
    out["waited_seconds"] = round(time.monotonic() - t0, 2)
    if restops:
        out["restops"] = restops
    if out["stopped"]:
        _note_pie_stopped(project)       # nothing uap started is running here any more
        sim = _vr_sim_end(project)       # the Meta XR Simulator a `--mode vr` start caused (17tm467dex0)
        if sim:
            out["vr_simulator"] = sim
    return out


def _vr_sim_holders(project: str | None) -> list[str]:
    """Agents holding a lease on this project (exclusive or shared). Raises if unreadable."""
    state = _coord._load(project)
    held = [state.get("exclusive")] + list(state.get("shared") or [])
    return [str(h.get("agent")) for h in held if isinstance(h, dict) and h.get("agent")]


def _vr_sim_end(project: str | None) -> dict:
    try:
        return _vr_sim.end(project, other_holders=lambda: _vr_sim_holders(project))
    except Exception:
        return {}


# --- PIE start: LIVE, not merely queued ---------------------------------------------------
# One implementation of "is PIE live", shared by `pie wait` and by the blocking `pie start`.
# Two notions of it would drift, and the whole class of bug here is a caller acting on a
# weaker signal than the one it thinks it has.


def _pie_wait_for_live(project: str | None, seconds: float) -> dict:
    """Block until the play world is LIVE, bounded.

    `IsInPIE` (a live play world), NOT `IsPIEInProgress` (live OR queued): this asks whether the
    world EXISTS, and a queued-but-not-yet-created session is precisely what it must keep waiting
    through. This is the one place the narrower verb is the right question.

    It polls over RemoteControl and never through `uap exec`. Python remote-exec runs on the GAME
    THREAD, and calling it repeatedly during a PIE transition re-enters the engine task graph and
    HARD-CRASHES the editor (docs/known-issues.md #12). RC is a separate channel; polling it here
    is what makes "do not tight-loop exec during a transition" survivable advice rather than a
    reason to invent a waiting strategy of your own.
    """
    t0 = time.monotonic()
    deadline = t0 + max(0.0, seconds)
    playing = bool(_rc_call("IsInPIE", {}, project))
    while not playing and time.monotonic() < deadline:
        time.sleep(_pie_poll_interval(time.monotonic() - t0))
        playing = bool(_rc_call("IsInPIE", {}, project))
    return {"playing": playing, "waited_seconds": round(time.monotonic() - t0, 2)}


def _pie_start_timed_out(seconds: float) -> str:
    return (
        f"PIE was requested but the play world was not live {round(seconds, 1)}s later -- IsInPIE "
        "still reads false, so nothing is playing yet. A start is QUEUED work, so it may still "
        "come up AFTER this returns: the editor is NOT idle, NOT yours to hand over, and NOT safe "
        "to end a turn on. Run `uap pie stop` (it cancels a queued start and confirms the "
        "teardown), then retry -- or raise the bound with `--timeout <sec>` / "
        "$UAP_PIE_START_TIMEOUT if this map is simply slow to load. A normal start is 1-5s."
    )


# A VR pawn in PIE with no headset has its HMD at the tracking origin, so the camera sits ON THE
# FLOOR and every screenshot / editor view shows the floor. `pie start` therefore places a standing
# head for every PIE client once the world is live. The plugin re-applies the head each frame and
# re-targets after possession / respawn, and drops it when the session ends, so this one call
# lasts the whole session. A test overrides it with `uap xr pose head ...`, or stops it with
# `uap xr clear head` / `pie start --no-head`.
_DEFAULT_EYE_HEIGHT_CM = 170.0


def _default_head_height(args) -> float:
    explicit = getattr(args, "head_height", None)
    if explicit is not None:
        return float(explicit)
    return _float_env("UAP_HEAD_HEIGHT", _DEFAULT_EYE_HEIGHT_CM)


def _pie_default_head(args) -> dict:
    """Best-effort standing head for a flat PIE session. Never fails the start: reports instead."""
    z = _default_head_height(args)
    info: dict = {"eye_height_cm": z}
    try:
        _xr_require_head_support(args.project)
        params = {"Hand": "Head", "Position": {"X": 0.0, "Y": 0.0, "Z": z},
                  "Orientation": {"Pitch": 0.0, "Yaw": 0.0, "Roll": 0.0}, "bTracked": True,
                  "Client": "all"}
        try:
            applied = bool(_rc_call("InjectXRControllerPose", params, args.project))
        except AgentError:
            params.pop("Client")
            applied = bool(_rc_call("InjectXRControllerPose", params, args.project))
        info["applied"] = applied
    except AgentError as exc:
        info["applied"] = False
        info["note"] = f"default head not placed: {exc}"
    return info


def _pie(args) -> int:
    """Start/stop PIE via the plugin's version-correct RC verbs, so agents never touch the raw,
    version-fragile engine subsystem.

    `start` and `stop` are now the SAME shape: both block until the state they name is real, and
    both fail loudly if it never arrives. `start` used to return the instant the session was
    QUEUED, labelled `queued: true, confirmed: false, next: uap pie wait <seconds>`.

    That default cost three incidents in one day (2026-08-28), the worst of which left a Project
    Broken Wings aircraft flying unattended into a building. The mechanism was not that agents
    missed the hint -- the hint shipped that morning and the incidents happened after it. It is
    that the fields BESIDE the hint implied a SHAPE: `queued` implies a queue you come back to and
    `confirmed: false` implies confirmation arriving on its own schedule, so an agent did the
    correct thing for async work -- registered a watcher and ended its turn -- for an operation
    that takes 1-5 SECONDS. The wrong behaviour followed logically from an accurate response.

    So the async vocabulary is gone from the default path, not merely supplemented: a blocking
    start answers `playing: true` + `waited_seconds`, exactly as `stop` answers `stopped: true` +
    `waited_seconds`. `queued`/`confirmed` survive only where they are TRUE -- under `--no-wait`,
    and on the timeout path, where a ticket really is outstanding.

    `--no-wait` keeps fire-and-forget for a caller that genuinely wants to work while PIE comes
    up. It is opt-in because the safe path has to be the DEFAULT path; a hint is not a default.
    """
    sub = args.pie_cmd
    t0 = time.monotonic()
    body: dict = {"ok": True}
    try:
        if sub == "start":
            requested_at = _coord._now()
            net = _pie_net_wanted(args)
            if net:
                body["net"] = _pie_configure_net(net, args.project)
                body["devauth_credentials"] = _devauth_credentials(net[0], net[1])
            if (getattr(args, "mode", "flat") or "flat") == "vr":
                _vr_sim.begin(args.project, getattr(args, "agent", None))   # pre-start tool snapshot
            body.update(_pie_start(getattr(args, "mode", "flat") or "flat", args.project))
            if net and not body.get("ok"):
                _pie_restore_net(args.project)   # the start never happened; undo the layout
            if body.get("ok"):
                # Recorded BEFORE the wait: a start that times out is still queued, and still ours.
                _note_pie_started(args.project, getattr(args, "agent", None), requested_at, None,
                                  "pie start")
                timeout = getattr(args, "timeout", None)
                timeout = _pie_start_timeout() if timeout is None else timeout
                if getattr(args, "no_wait", False):
                    # Opt-in fire-and-forget: here the async vocabulary is the truth. It is
                    # confined to this path on purpose -- see the docstring.
                    body["queued"] = True
                    body["confirmed"] = False
                    body["next"] = "uap pie wait <seconds>   # blocks until the game world is live"
                    body["warning"] = (
                        "--no-wait: this is an ack of a QUEUED start, not a live world. PIE may "
                        "come up AFTER this returns. Do not read game state, capture a frame, or "
                        "END YOUR TURN on it -- run `uap pie wait <seconds>` first, and stop PIE "
                        "(`uap pie stop`) before you finish."
                    )
                else:
                    waited = _pie_wait_for_live(args.project, timeout)
                    body["playing"] = waited["playing"]
                    body["waited_seconds"] = waited["waited_seconds"]
                    if waited["playing"]:
                        _note_pie_started(args.project, getattr(args, "agent", None),
                                          requested_at, _coord._now(), "pie start")
                        if (getattr(args, "mode", "flat") or "flat") == "vr":
                            sim = _vr_sim.record(args.project)
                            if sim:
                                body["vr_simulator_pids"] = sim   # closed again by `uap pie stop`
                        if (getattr(args, "mode", "flat") or "flat") == "flat" \
                                and not getattr(args, "no_head", False):
                            body["default_head"] = _pie_default_head(args)
                    if not waited["playing"]:
                        # A start we could not confirm IS still queued -- say so here, where it is
                        # true, and never as a cheerful ok.
                        body["ok"] = False
                        body["queued"] = True
                        body["confirmed"] = False
                        body["error"] = _pie_start_timed_out(timeout)
        elif sub == "stop":
            timeout = getattr(args, "timeout", None)
            body.update(_pie_stop(args.project,
                                  _pie_stop_timeout() if timeout is None else timeout))
            if body.get("ok"):
                body["exec_callbacks_released"] = _release_exec_callbacks(
                    args.project, getattr(args, "agent", None))
        elif sub == "wait":
            # The SAME implementation `pie start` blocks on -- see _pie_wait_for_live. `wait`
            # remains for the `--no-wait` path and for waiting on a session someone else started.
            waited = _pie_wait_for_live(args.project, args.seconds)
            body.update(waited)
            body["ok"] = waited["playing"]
            if not waited["playing"]:
                body["error"] = (
                    f"PIE was not live {round(args.seconds, 1)}s after the wait began -- IsInPIE "
                    "still reads false. The editor is NOT playing, and a queued start may still "
                    "come up later, so do not read game state, capture a frame, or end your turn "
                    "here. Run `uap pie stop` to clear any queued start, then `uap pie start`, "
                    "which now waits for you. A normal start is 1-5s."
                )
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture(f"pie:{sub}", {}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


# What each newer verb is FOR, quoted back to the caller when the plugin lacks it. No older
# verb does any of these jobs, so the answer is always "rebuild", never a fallback: a single
# InjectKey is not a hold, and an exec round-trip cannot sample per frame.
_NEEDS_HOLD = "sustained in-engine input; a single injected event is not a hold"
_NEEDS_SAMPLE = "per-frame property sampling; an exec round-trip cannot see a sub-second window"
_NEEDS_LOG = "reading the editor log ring buffer through the plugin"
# No older verb answers this: InjectKey/HoldKey enter BELOW Slate, which is the whole gap, and
# NavigateUI only knows six keys and checks no focus. So a behind plugin is refused, never
# silently downgraded to the viewport route [17tm467crcd].
_NEEDS_SLATE_KEY = ("a key on the SLATE route (FSlateApplication::ProcessKeyDownEvent), the only "
                    "one Slate input pre-processors and focused widgets' key handlers see; "
                    "InjectKey/HoldKey enter below Slate and cannot stand in for it")


def _slate_key_refusal(args) -> dict | None:
    """Refuse flag combinations the Slate key route cannot honour, before any RC call.

    --user without --slate: a user index only exists on the Slate layer, and the viewport route
    would silently ignore it. --client all with --slate: Slate keeps ONE focus per user, not one
    per world, so the same key would reach the same focused widget once per client."""
    slate = getattr(args, "slate", False)
    if getattr(args, "user", None) is not None and not slate:
        return {"ok": False, "pressed": False, "route": "viewport",
                "error": "--user picks a SLATE user, but without --slate this key takes the game-"
                         "viewport route, which has no user and would silently ignore it. Add "
                         "--slate (the route input pre-processors and focused widgets see)."}
    if slate and str(_CLIENT[0] or "").strip().lower() == "all":
        return {"ok": False, "pressed": False, "route": "slate",
                "error": "--client all is refused on the Slate route: Slate keeps ONE focus per "
                         "user, not one per world, so the same key would be delivered once per "
                         "client to the SAME focused widget. Name one client (--client 0 / 1; "
                         "`uap input clients` lists them)."}
    return None


def _slate_key_params(args, **extra) -> dict:
    """KeyName (+ Seconds) + SlateUser for PressKeySlate / HoldKeySlate. SlateUser is a STRING
    on the wire ("" = resolve), for the RemoteControl zero-init reason in known-issues #26."""
    return {"KeyName": args.key, **extra,
            "SlateUser": "" if args.user is None else str(args.user)}


def _press_key_viewport(key: str, project) -> dict:
    """`input key <Key>` WITHOUT --slate: one InjectKey down + up, the pre-existing route.

    Below Slate (UGameViewportClient::InputKey): gameplay / Enhanced Input sees it, an input
    pre-processor or a focused widget's key handler never does. The result says so, because
    "ok" from this route is exactly what made the Slate gap look like a broken feature."""
    down = _rc_call("InjectKey", {"KeyName": key, "bPressed": True, "bRepeat": False}, project)
    up = _rc_call("InjectKey", {"KeyName": key, "bPressed": False, "bRepeat": False}, project) \
        if down else False
    body = {"key": key, "action": "press", "route": "viewport",
            "delivered": bool(down), "up_delivered": bool(up), "pressed": bool(down),
            "note": "viewport route (UGameViewportClient::InputKey): BELOW Slate. Gameplay / "
                    "Enhanced Input sees it; Slate input pre-processors and focused widgets' "
                    "OnKeyDown / OnPreviewKeyDown never do. Use --slate for those."}
    if not down:
        body["ok"] = False
        body["error"] = ("the plugin did not deliver the key: not a key in this engine's FKey "
                         "registry, or no live game viewport accepting input (start PIE). "
                         "`uap log since` has the plugin's reason.")
    return body


def _hold_ledger_path(project) -> pathlib.Path:
    """Where the CLI records its own outstanding holds, per project.

    A hold outlives the process that started it, and every CLI call is a fresh process, so the
    only way one call can know about another's hold is on disk. Lives beside the leases, which
    solve the same cross-process problem for the editor itself.
    """
    return _coord.hold_ledger_path(project)


def _hold_ledger_read(project) -> dict:
    try:
        return json.loads(_hold_ledger_path(project).read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError, TypeError):
        return {}


def _client_tag() -> str:
    """The --client this process targets, as a ledger/compare tag ('' = the default client)."""
    return str(_CLIENT[0] or "").strip().lower()


def _hold_ledger_id(key: str) -> str:
    """Ledger entry id: the same key held on two clients is two holds, not one."""
    tag = _client_tag()
    return f"{str(key).lower()}@{tag}" if tag else str(key).lower()


def _hold_ledger_note(project, key: str, seconds: float, agent: str | None) -> None:
    led = _hold_ledger_read(project)
    led[_hold_ledger_id(key)] = {"key": key, "ends_at": time.time() + float(seconds),
                                 "agent": agent or None, "client": _client_tag()}
    try:
        p = _hold_ledger_path(project)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(led), encoding="utf-8")
    except OSError:
        pass        # the ledger is an advisory optimisation; losing it must not fail a hold


def _hold_ledger_clear(project, key: str = "") -> None:
    led = _hold_ledger_read(project)
    if key:
        led.pop(_hold_ledger_id(key), None)
    elif _client_tag():
        # `release` scoped to one client clears only that client's entries.
        led = {k: e for k, e in led.items() if str(e.get("client") or "") != _client_tag()}
    else:
        led = {}
    try:
        _hold_ledger_path(project).write_text(json.dumps(led), encoding="utf-8")
    except OSError:
        pass


def _hold_conflict(key: str, project, *, allow: bool) -> dict | None:
    """Refuse a hold that would OVERLAP one already running, unless it was asked for.

    `hold` / `axis` return as soon as the plugin has latched the input -- deliberately, because
    the whole point is to read game state WHILE it is held, and the CLI round-trip is ~1s. What
    was NOT deliberate is that consecutive holds then overlap in silence: the plugin keeps a
    hold per FKey (`UAPFindOrAddHold`, AgentInput.cpp) and a second `hold` on a different key
    simply starts alongside the first. A caller reading the docs as "hold W for 3s, then hold A
    for 3s" gets 3 seconds of W+A, and the pawn keeps moving after the caller believes the hold
    ended. That contaminated a session -- a pawn drifted ~3500 cm off the plaza and the run was
    discarded -- and it looks like the pawn being odd, not like a tool fault.

    Re-issuing the SAME key is not a conflict: `UAPFindOrAddHold` finds the existing entry and
    pushes its EndRealTime out, which is a re-assert and is what `input hold` is for. Only a
    DIFFERENT key already held is the silent-overlap case.

    Two stages, so the common path costs NOTHING. The on-disk ledger says whether a hold could
    still be running; only if it might does this pay for one `GetHeldInput` to check engine
    ground truth, because the ledger can be stale in the safe-to-proceed direction (PIE stopped,
    a FlushPressedKeys, another agent's `input release`) and a refusal on a hold that is not
    really there would be its own false failure.

    Returns a refusal body, or None to proceed. A plugin too old to report held state (or an
    unreadable answer) is not a reason to refuse: proceed rather than invent a conflict.
    """
    if allow:
        return None
    now = time.time()
    suspects = [e for k, e in _hold_ledger_read(project).items()
                if k != _hold_ledger_id(key) and float(e.get("ends_at") or 0) > now
                and str(e.get("client") or "") == _client_tag()]
    if not suspects:
        return None
    try:
        state = _rc_json("GetHeldInput", {}, project, needs=_NEEDS_HOLD)
    except (AgentError, json.JSONDecodeError):
        return None
    # With --client N the plugin already answers for that one client; with --client all (or none)
    # it lists every client's holds, so compare only the ones on the client this call targets.
    held = state.get("held")
    if held is None and isinstance(state.get("clients"), list):
        held = [h for c in state["clients"] for h in (c.get("held") or [])]
    tag = _client_tag()
    others = [h for h in (held or [])
              if str(h.get("key", "")).lower() != str(key).lower()
              and float(h.get("remaining_seconds") or 0) > 0
              and (not tag or tag == "all" or str(h.get("client", "")) == tag)]
    if not others:
        _hold_ledger_clear(project)     # the ledger was stale; do not keep refusing on it
        return None
    listed = ", ".join(f"{h.get('key')} ({float(h.get('remaining_seconds') or 0):.2f}s left, "
                       f"route {h.get('route')})" for h in others)
    return {
        "ok": False, "pressed": False, "held": others, "overlap_refused": True,
        "error": (f"another hold is still running, so this one would OVERLAP it: {listed}. "
                  f"`input hold`/`axis` return as soon as the input is latched -- the hold "
                  f"itself keeps running in-engine -- so a hold issued back-to-back with "
                  f"another one runs ON TOP of it and the pawn keeps moving after you think "
                  f"it stopped. Wait for it (`--wait` blocks for the duration, `uap input "
                  f"status` shows remaining_seconds), end it (`uap input release <Key>`), or say "
                  f"you meant them simultaneous with `--overlap`."),
    }


_NEEDS_SEQUENCE = ("timed input scripts played in-engine against world time, so the CLI round trip "
                   "cannot move a step")


def _sequence_summary(log: dict, seq_id) -> dict:
    """Condense GetInputSequenceLog for ONE sequence: its state and the playback error."""
    for s in log.get("sequences") or []:
        if s.get("sequence") == seq_id:
            steps = s.get("steps") or []
            errs = [float(x["start_error_ms"]) for x in steps if "start_error_ms" in x]
            errs += [float(x["end_error_ms"]) for x in steps if "end_error_ms" in x]
            return {"state": s.get("state"), "max_error_ms": s.get("max_error_ms"),
                    "errors_ms": [round(e, 2) for e in errs],
                    "failures": [x for x in steps if x.get("failure")], "steps": steps,
                    "note": s.get("note")}
    return {"state": "unknown", "note": "the engine no longer has this sequence in its log"}


def _input_sequence(args) -> int:
    """`input sequence "<script>"`: the whole timed script in ONE call, played in-engine.

    `hold` / `axis` start counting when the call ARRIVES, and the CLI-to-engine hop adds 0.2-0.6 s
    of jitter to that, so nothing under ~1.5 s could be timed from outside. Here the script is
    parsed on this side, shipped as JSON, and the plugin plays it from a core ticker against the
    client's WORLD time: every offset is relative to arrival (or to --at), so the round trip stops
    mattering. Returns as soon as the script is scheduled; --wait blocks until it has played out
    and reports how far from the script each step actually fired."""
    from . import input_script

    t0 = time.monotonic()
    text = args.script
    if args.file:
        try:
            with open(args.file, encoding="utf-8") as fh:
                text = fh.read()
        except OSError as exc:
            _emit({"ok": False, "action": "sequence", "error": f"cannot read --file: {exc}"})
            return 1
    try:
        steps = input_script.parse_script(text)
    except (ValueError, json.JSONDecodeError) as exc:
        _emit({"ok": False, "action": "sequence", "pressed": False, "error": str(exc)})
        return 1
    total = max(s["end"] for s in steps)
    body: dict = {"ok": True, "action": "sequence", "steps": steps}
    if args.dry_run:
        body["dry_run"] = True
        body["total_seconds"] = total
        _emit(body)
        return 0
    try:
        body.update(_rc_json("RunInputSequence",
                             {"ScriptJson": json.dumps({"steps": steps}), "StartAt": args.at or ""},
                             args.project, needs=_NEEDS_SEQUENCE))
        if body.get("ok"):
            for s in steps:     # so a plain `hold` right after sees the keys as taken
                _hold_ledger_note(args.project, s["key"], float(s["end"]) + 1.0,
                                  getattr(args, "agent", None))
            if args.wait:
                lead = float(body.get("starts_in_seconds") or 0.0)
                deadline = time.monotonic() + lead + total + 5.0
                time.sleep(lead + total)
                summary: dict = {"state": "running"}
                while True:
                    log = _rc_json("GetInputSequenceLog", {}, args.project, needs=_NEEDS_SEQUENCE)
                    summary = _sequence_summary(log, body.get("sequence"))
                    if summary.get("state") != "running" or time.monotonic() > deadline:
                        break
                    time.sleep(0.1)
                body["playback"] = summary
                body["waited"] = True
                _hold_ledger_clear(args.project)
                if summary.get("state") != "done" or summary.get("failures"):
                    body["ok"] = False
                    body["error"] = f"the script did not play out cleanly: {summary.get('state')}"
            else:
                body["note"] = (f"{body.get('note', '')} Scheduled for ~{total:.2f}s; it is NOT "
                                f"blocking. --wait blocks and reports playback error; `uap input "
                                f"sequence-status` reads it any time.").strip()
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture("input:sequence", {"script": text, "at": args.at}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _input(args) -> int:
    """Sustained input. A single injected event cannot drive locomotion: the CLI round-trip is
    ~1s and a latched key is silently dropped by any FlushPressedKeys, so the plugin re-asserts
    the input every frame in-engine for the requested duration. `axis` is the VR locomotion
    verb -- thumbsticks are analog axis FKeys, not buttons.

    Returning before the hold expires is deliberate (read state WHILE it is held), but it is no
    longer silent: the result carries `ends_in_seconds` / `ends_at_epoch` so the end is
    knowable, and a hold that would overlap one already running is REFUSED unless --overlap.
    See _hold_conflict."""
    sub = args.input_cmd
    if sub == "sequence":
        return _input_sequence(args)
    t0 = time.monotonic()
    body: dict = {"ok": True, "action": sub}
    # `input key <Key> --seconds N` is the hold form of `input key`; it IS a hold (ledger, overlap
    # refusal, --wait), on whichever route --slate picks.
    is_hold = sub == "hold" or (sub == "key" and getattr(args, "seconds", None) is not None)
    if sub in ("hold", "key"):
        refusal = _slate_key_refusal(args)
        if refusal is not None:
            refusal["action"] = sub
            _capture(f"input:{sub}", {"key": args.key}, refusal, int((time.monotonic() - t0) * 1000))
            _emit(refusal)
            return 1
    try:
        if is_hold or sub == "axis":
            clash = _hold_conflict(args.key, args.project,
                                   allow=getattr(args, "overlap", False))
            if clash is not None:
                clash["action"] = sub
                _capture(f"input:{sub}", {"key": args.key}, clash,
                         int((time.monotonic() - t0) * 1000))
                _emit(clash)
                return 1
        # The plugin returns a JSON envelope carrying the REAL reason for a refusal. The CLI
        # must not invent one: a guessed "unknown key name" (for a key that was in fact valid,
        # and had already been pressed) sent a live investigation after a validation table
        # that does not exist. Pass the plugin's own message through.
        if is_hold and getattr(args, "slate", False):
            body.update(_rc_json("HoldKeySlate", _slate_key_params(args, Seconds=args.seconds),
                                 args.project, needs=_NEEDS_SLATE_KEY))
        elif is_hold:
            body.update(_rc_json("HoldKey", {"KeyName": args.key, "Seconds": args.seconds},
                                 args.project, needs=_NEEDS_HOLD))
        elif sub == "key" and args.slate:
            body.update(_rc_json("PressKeySlate", _slate_key_params(args), args.project,
                                 needs=_NEEDS_SLATE_KEY))
        elif sub == "key":
            body.update(_press_key_viewport(args.key, args.project))
        elif sub == "axis":
            # SlateUser goes on the wire ONLY when --user was given. Two reasons: an older
            # plugin copy has no such parameter, and "" is what the plugin reads as "resolve
            # it yourself / keep the game-viewport route", which is the historical behaviour.
            params = {"AxisKeyName": args.key, "Value": args.value, "Seconds": args.seconds}
            if args.user is not None:
                # An older plugin copy HAS HoldAxis but without the SlateUser parameter, so
                # there is no 404 for `_rc_require` to catch: RemoteControl would take the call,
                # drop the argument, and the hold would go out the viewport route reporting ok
                # -- the silent discard of #26 all over again, one layer up. Check the live
                # contract first and refuse. Unreadable contract -> proceed as before.
                gap = _missing_arg("HoldAxis", "SlateUser", args.project)
                if gap:
                    _emit({"ok": False, "action": sub, "pressed": False, "error": gap})
                    return 1
                params["SlateUser"] = str(args.user)
            body.update(_rc_json("HoldAxis", params, args.project, needs=_NEEDS_HOLD))
        elif sub == "action":
            # The OpenXR path: Enhanced Input InjectInputForAction on the local player. A key
            # (hold/axis) stops at the PlayerController's key mappings; an action-driven game
            # (the VR pawn's jump stick) is only reachable this way.
            seconds = getattr(args, "seconds", None)
            if seconds is not None:
                # Held mode: the plugin re-injects every engine tick for `seconds`, then injects 0.
                body.update(_rc_object_json(
                    _INPUT_ACTION_OBJ, "HoldInputAction",
                    {"ActionPath": args.path, "Value": args.value, "Seconds": seconds,
                     "Client": str(_CLIENT[0] or "").strip()},
                    args.project,
                    needs="holding an Enhanced Input action (uap input action --seconds); rebuild the plugin"))
            else:
                body.update(_rc_object_json(
                    _INPUT_ACTION_OBJ, "InjectInputAction",
                    {"ActionPath": args.path, "Value": args.value,
                     "Client": str(_CLIENT[0] or "").strip()},
                    args.project,
                    needs="driving an Enhanced Input action (uap input action); rebuild the plugin"))
        elif sub == "release":
            if not (args.key or getattr(args, "all", False)):
                # A bare release used to drop EVERY hold and flush every pressed key, so a caller
                # that meant "let go of the left trigger" also dropped the right grip.
                body = {"ok": False, "action": "release", "released": 0,
                        "error": "name the key to release (`uap input release <Key>`, or "
                                 "`uap xr release <hand> grip|trigger`). Releasing EVERYTHING "
                                 "(every hold + a flush of every pressed key, the stuck-key "
                                 "recovery) now needs an explicit `uap input release --all`."}
                _capture("input:release", {"key": ""}, body, int((time.monotonic() - t0) * 1000))
                _emit(body)
                return 1
            body.update(_rc_json("ReleaseHeldInput", {"KeyName": args.key or ""}, args.project,
                                 needs=_NEEDS_HOLD))
            _hold_ledger_clear(args.project, args.key or "")
            # A grip/trigger _Axis hold is paired with a _Click key (`uap xr grip` presses both).
            # Letting go of only the axis left the click held: the hand stayed closed [17tm4670dm4].
            pair = None if getattr(args, "no_pair", False) else _paired_click_key(args.key or "")
            if pair:
                body["also_released"] = pair
                body["also_released_result"] = _rc_json(
                    "ReleaseHeldInput", {"KeyName": pair}, args.project, needs=_NEEDS_HOLD)
                _hold_ledger_clear(args.project, pair)
        elif sub == "sequence-status":
            body.update(_rc_json("GetInputSequenceLog", {}, args.project, needs=_NEEDS_SEQUENCE))
        elif sub == "clients":
            body.update(_rc_json("ListClients", {}, args.project,
                                 needs="listing the PIE clients you can target with --client"))
        else:  # status
            body.update(_rc_json("GetHeldInput", {}, args.project, needs=_NEEDS_HOLD))

        # Non-blocking by default: the hold runs IN-ENGINE, so the point is to sample game
        # state while it is still held. --wait blocks until it expires instead.
        #
        # Either way the caller is told WHEN it ends. Before this the result said only
        # `seconds`, which reads as "it took that long" rather than "it is still going", and
        # nothing in the answer was awaitable -- so back-to-back holds overlapped and the
        # overlap was invisible until the pawn ended up somewhere it should not be.
        if body.get("ok") and (is_hold or sub == "axis"):
            if getattr(args, "wait", False):
                time.sleep(args.seconds)
                body["waited"] = True
                body["ends_in_seconds"] = 0.0
                _hold_ledger_clear(args.project, args.key)
            else:
                _hold_ledger_note(args.project, args.key, args.seconds,
                                  getattr(args, "agent", None))
                body["ends_in_seconds"] = round(float(args.seconds), 3)
                body["ends_at_epoch"] = round(time.time() + float(args.seconds), 3)
                body["note"] = (f"STILL HELD for ~{float(args.seconds):.2f}s after this call "
                                f"returned -- that is the point (read state while it holds). "
                                f"Do not issue another hold until it ends: use --wait to block, "
                                f"`uap input status` to poll remaining_seconds, or `uap input "
                                f"release` to end it now.")
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture(f"input:{sub}", {k: v for k, v in vars(args).items()
                              if k in ("key", "value", "seconds", "user", "slate")},
             body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    # .get: the body is merged from the plugin's envelope, so never assume the key is there.
    return 0 if body.get("ok") else 1


# --- XR: the injected motion controllers, as verbs -----------------------------------------
# The plugin has always been able to place a fake Quest controller (FAgentMotionController, a
# registered IMotionController), but there was NO verb for it -- only MCP, `rc` with a JSON struct
# and editor Python -- so agents verifying a grab reached for the flat pawn instead, and hand poses
# shipped wrong (left hand flipped, plane nose down). These wrap the plugin calls one-to-one.
# Grip and trigger are not new plugin calls: on a Quest pawn they are the analog FKeys
# OculusTouch_<Hand>_Grip_Axis / _Trigger_Axis, so they ride `input axis` (same ledger, same
# overlap refusal, same --wait) under a name that says which hand.

_XR_AIM_EPS = 0.001      # cm / degrees; above the plugin's IsNearlyZero (1e-4) "unset" test
_NEEDS_XR_AIM = ("opt-in aim-pose emulation for the injected XR controllers -- without it the "
                 "'<Hand>Aim' source answers the GRIP pose, so aim == grip")
_NEEDS_XR_STATE = "reading back what the injected XR controllers answer (grip AND aim pose)"
_XR_HANDS = {"left": "Left", "right": "Right", "head": "Head"}
_NEEDS_XR_HEAD = ("placing the HEAD (HMD) of a PIE client, so the server's copy of that player's head "
                  "moves as it would with a real headset")
_NEEDS_XR_THROW = ("driving a controller along a velocity over a few frames in-engine and releasing the grip "
                   "on the last one (`uap xr throw`)")
_THROW_WAIT_S = 12.0
_XR_AXES = {"grip": "Grip_Axis", "trigger": "Trigger_Axis"}
_XR_CLICKS = {"grip": "Grip_Click", "trigger": "Trigger_Click"}
_XR_CLICK_THRESHOLD = 0.5


_PAIRED_AXIS_RE = re.compile(r"^(OculusTouch_(?:Left|Right)_(?:Grip|Trigger))_Axis$", re.IGNORECASE)


def _paired_click_key(key: str) -> str | None:
    """The `_Click` key that rides with a Touch grip/trigger `_Axis` key, else None."""
    m = _PAIRED_AXIS_RE.match((key or "").strip())
    return f"{m.group(1)}_Click" if m else None


def _xr_hands(which: str) -> list[str]:
    if which == "both":
        return ["Left", "Right"]          # the two controllers; the head is its own target
    if which == "all":
        return ["Left", "Right", "Head"]
    return [_XR_HANDS[which]]


def _xr_require_head_support(project: str | None) -> None:
    """Refuse a head verb on a plugin copy that predates it.

    An older plugin has InjectXRControllerPose but its EAgentXRHand has no Head, and RemoteControl
    may coerce the unknown enum name to the FIRST value -- which would move the LEFT HAND while the
    caller believes it placed the head. A head-aware plugin reports a `head` block in
    GetXRControllerState, so look for it first and refuse otherwise."""
    state = _rc_json("GetXRControllerState", {}, project, needs=_NEEDS_XR_HEAD)
    if state.get("ok") is False:
        # The plugin refused the QUERY itself (e.g. --client 7: no such PIE client). That says nothing
        # about head support, and the call that follows is refused for the same reason with the
        # plugin's own wording, so let it speak.
        return
    blocks = state.get("clients") if isinstance(state.get("clients"), list) else [state]
    if not any(isinstance(b, dict) and "head" in b for b in blocks):
        raise _skew_error("head pose support (EAgentXRHand::Head)", project, _NEEDS_XR_HEAD)


def _xr_rotation(args) -> tuple[float, float, float]:
    """--rotation P,Y,R (pitch,yaw,roll) wins over --pitch/--yaw/--roll when given."""
    rot = getattr(args, "rotation", None)
    if rot is None:
        return args.pitch, args.yaw, args.roll
    parts = [p for p in re.split(r"[,\s]+", str(rot).strip()) if p]
    if len(parts) != 3:
        raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                         f"--rotation wants PITCH,YAW,ROLL (three numbers), got {rot!r}",
                         recoverable=False)
    try:
        return float(parts[0]), float(parts[1]), float(parts[2])
    except ValueError:
        raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                         f"--rotation wants PITCH,YAW,ROLL (three numbers), got {rot!r}",
                         recoverable=False) from None


def _xr_grip_status(project, hand: str) -> dict:
    """What the grip hold on this hand is doing, read from the hold ledger (no editor call).

    `xr pose` only stores a pose; it never touches input, so it cannot drop a grip. The grip is a
    TIMED hold (`xr grip --seconds`, default 1.0) that ends in-engine by itself, and every CLI call
    is a ~1 s round trip, so a grip started before a reach/pose is usually already gone when the
    pose lands (17tm467f0a7: Chair Race lets go of the throttle below its grip threshold and the
    lever then follows the hand). Say so instead of leaving the caller to guess."""
    key = f"OculusTouch_{hand}_Grip_Axis"
    e = _hold_ledger_read(project).get(_hold_ledger_id(key))
    if not e:
        return {}
    left = float(e.get("ends_at") or 0) - time.time()
    if left > 0:
        return {"grip_hold_remaining_seconds": round(left, 2)}
    return {"grip_hold_remaining_seconds": 0.0,
            "grip_warning": (f"the {hand.lower()} grip hold ended {-left:.1f}s ago (`xr grip` is a timed "
                             f"hold, default 1s): this pose moved a hand that is no longer squeezing. "
                             f"Start the grip with `uap xr grip {hand.lower()} --seconds N` N long enough "
                             f"to cover every following pose, or re-issue it before the pose.")}


def _xr_vec3(raw, what: str) -> tuple[float, float, float]:
    parts = [p for p in re.split(r"[,\s]+", str(raw).strip()) if p]
    try:
        if len(parts) == 3:
            return float(parts[0]), float(parts[1]), float(parts[2])
    except ValueError:
        pass
    raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                     f"{what} wants X,Y,Z (three numbers), got {raw!r}", recoverable=False)


def _xr_throw(args) -> int:
    """`uap xr throw --hand left|right --vel x,y,z [--frames N] [--tracking]` [17tm467f25u].

    The plugin moves the injected controller along the velocity over N game frames IN-ENGINE (a CLI
    pose call costs ~1 s, so `xr pose` cannot give a released item any speed) and lets go of the
    grip on the last motion frame; the grab/release path computes the release velocity from that
    motion, as for a player. The actor's physics are never set. The grip must already be held
    (`uap xr grip <hand> --seconds 6`) and the hand posed on the item (`uap xr reach`). The verb
    returns when the run is done and reports what the hand did; read the ITEM from the game."""
    t0 = time.monotonic()
    body: dict = {"ok": True, "action": "xr throw", "hand": args.hand}
    try:
        vx, vy, vz = _xr_vec3(args.vel, "--vel")
        frames = int(args.frames)
        if frames < 2:
            raise AgentError(ErrorCode.SCHEMA_VALIDATION, "--frames must be at least 2 (velocity needs two poses)",
                             recoverable=False)
        params = {"Hand": _XR_HANDS[args.hand], "Velocity": {"X": vx, "Y": vy, "Z": vz},
                  "Frames": frames, "bWorldSpace": not args.tracking}
        started = _rc_json("ThrowXRController", params, args.project, needs=_NEEDS_XR_THROW)
        body.update(started)
        body["velocity_space"] = "tracking" if args.tracking else "world"
        if started.get("ok"):
            deadline = time.monotonic() + _THROW_WAIT_S
            run = None
            while time.monotonic() < deadline:
                st = _rc_json("GetXRControllerState", {}, args.project, needs=_NEEDS_XR_STATE)
                blocks = st.get("clients") if isinstance(st.get("clients"), list) else [st]
                runs = [r for b in blocks if isinstance(b, dict) for r in (b.get("throws") or [])
                        if r.get("hand") == args.hand]
                run = runs[0] if runs else None
                if run and run.get("status") != "running":
                    break
                time.sleep(0.2)
            body["throw"] = run
            if not run or run.get("status") != "done":
                body["ok"] = False
                body["error"] = f"the throw did not finish: {(run or {}).get('status', 'no run reported')}"
            else:
                body["note"] = ("the hand moved and the grip was released in-engine; read the ITEM's own "
                                "velocity / position afterwards (`uap sample`, `uap exec`) to see what the "
                                "grab/release path made of it")
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture("xr:throw", {k: v for k, v in vars(args).items() if k in ("hand", "vel", "frames", "tracking")},
             body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _xr(args) -> int:
    """`uap xr pose|clear|aim|state|grip|trigger|throw`. See the block comment above."""
    sub = args.xr_cmd
    if sub == "aim" and args.mode is None:
        return _xr_aim_at(args)
    if sub == "aim" and (args.hand or args.at):
        _emit({"ok": False, "action": "xr aim",
               "error": f"`uap xr aim {args.mode}` switches the aim emulation; --hand/--at point a hand. "
                        "Use one or the other"})
        return 1
    if sub == "throw":
        return _xr_throw(args)
    if sub == "release":
        # ONE hand's squeeze: its axis key and its click key, nothing else (the bare `input
        # release` used to drop every hold, the other hand's grip included).
        rc = 0
        for tbl in (_XR_AXES, _XR_CLICKS):
            ns = argparse.Namespace(**vars(args))
            ns.input_cmd = "release"
            ns.key = f"OculusTouch_{_XR_HANDS[args.hand]}_{tbl[args.control]}"
            ns.all = False
            ns.no_pair = True          # this loop names the click itself
            rc = _input(ns) or rc
        return rc
    if sub == "reach":
        return _xr_reach(args)
    if sub in ("grip", "trigger"):
        # Delegate wholesale to `input axis`: one hold implementation, one ledger, one refusal
        # rule. Only the key name is derived here.
        ns = argparse.Namespace(**vars(args))
        ns.input_cmd = "axis"
        ns.key = f"OculusTouch_{_XR_HANDS[args.hand]}_{_XR_AXES[sub]}"
        ns.user = None
        rc = _input(ns)
        if rc != 0 or args.value < _XR_CLICK_THRESHOLD or args.no_click:
            return rc
        # A real Touch controller reports the squeeze as BOTH the analog axis and the digital
        # _Click key (the OpenXR runtime thresholds the value). Games bind either - this project's
        # "use held object" is Trigger_Click - so holding only the axis would leave every _Click
        # binding dead and read as a broken feature. Press the click for the same window.
        click = argparse.Namespace(**vars(args))
        click.input_cmd = "hold"
        click.key = f"OculusTouch_{_XR_HANDS[args.hand]}_{_XR_CLICKS[sub]}"
        click.overlap = True
        click.user = None
        return _input(click)

    t0 = time.monotonic()
    body: dict = {"ok": True, "action": f"xr {sub}"}
    try:
        if sub == "pose":
            hand = _XR_HANDS[args.hand]
            pitch, yaw, roll = _xr_rotation(args)
            if hand == "Head":
                _xr_require_head_support(args.project)
                if getattr(args, "keep_lean", False):
                    # Opt-in (17tm467e9u6): VRE zeroes the camera's X/Y on a pawn that does not retain
                    # roomscale; this makes the plugin write the full pose back after its OnRep.
                    _rc_call("ExecuteConsoleCommand", {"Command": "uap.XRHeadKeepLean 1"}, args.project)
            params = {"Hand": hand,
                      "Position": {"X": args.x, "Y": args.y, "Z": args.z},
                      "Orientation": {"Pitch": pitch, "Yaw": yaw, "Roll": roll},
                      "bTracked": not args.untracked}
            applied = _rc_call("InjectXRControllerPose", params, args.project)
            body.update({"hand": hand, "applied": bool(applied),
                         "position": [args.x, args.y, args.z],
                         "orientation": {"pitch": pitch, "yaw": yaw, "roll": roll},
                         "tracked": not args.untracked,
                         "note": "TRACKING-SPACE pose (relative to the pawn's tracking origin, cm). "
                                 "It stays applied until `uap xr clear`."})
            if hand == "Head":
                body["note"] = ("HEAD pose, TRACKING-SPACE (cm, like a real HMD: z is eye height above the "
                                "tracking origin). Written into this client's VRExpansion camera every "
                                "frame, which sends it to the server, so the SERVER's copy of the head "
                                "moves like it does with a real headset. `uap xr state` shows "
                                "head.applied_to / head.apply_count; `uap xr clear head` stops it "
                                "(the head stays where it was last put).")
            if hand == "Head" and getattr(args, "keep_lean", False):
                body["keep_lean"] = True
            if hand in ("Left", "Right"):
                body.update(_xr_grip_status(args.project, hand))
            if not applied:
                body["ok"] = False
                body["error"] = "InjectXRControllerPose returned false (no such PIE client - `uap input clients` lists them - or the agent motion controller is missing; the log names which)"
        elif sub == "clear" and args.hand in ("head", "all"):
            _xr_require_head_support(args.project)
            # Back to VRE's own camera placement (the --keep-lean opt-in is per head injection).
            _rc_call("ExecuteConsoleCommand", {"Command": "uap.XRHeadKeepLean 0"}, args.project)
            cleared = {}
            for hand in _xr_hands(args.hand):
                cleared[hand] = bool(_rc_call("ClearXRControllerOverride", {"Hand": hand}, args.project))
            body["cleared"] = cleared
            body["ok"] = all(cleared.values())
        elif sub == "clear":
            cleared = {}
            for hand in _xr_hands(args.hand):
                cleared[hand] = bool(_rc_call("ClearXRControllerOverride", {"Hand": hand}, args.project))
            body["cleared"] = cleared
            body["ok"] = all(cleared.values())
        elif sub == "aim":
            enabled = args.mode == "on"
            loc = list(args.loc) if args.loc is not None else [0.0, 0.0, 0.0]
            rot = list(args.rot) if args.rot is not None else [0.0, 0.0, 0.0]
            # The plugin reads an all-zero delta as "unset" and applies the Quest default. A flag
            # the caller PASSED must win, zeros included (17tm4670a3v), so an explicit all-zero
            # delta is sent as a sub-micron epsilon the plugin does not treat as zero.
            zero_explicit = (args.loc is not None or args.rot is not None) \
                and not any(abs(v) > _XR_AIM_EPS for v in loc + rot)
            if zero_explicit:
                loc[0] = rot[0] = _XR_AIM_EPS
            if args.mode == "status":
                body.update(_rc_json("GetXRControllerState", {}, args.project, needs=_NEEDS_XR_STATE))
            else:
                body.update(_rc_json("SetXRAimEmulation",
                                     {"bEnabled": enabled,
                                      "GripToAimLocation": {"X": loc[0], "Y": loc[1], "Z": loc[2]},
                                      "GripToAimRotation": {"Pitch": rot[0], "Yaw": rot[1],
                                                            "Roll": rot[2]}},
                                     args.project, needs=_NEEDS_XR_AIM))
        else:  # state
            body.update(_rc_json("GetXRControllerState", {}, args.project, needs=_NEEDS_XR_STATE))
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture(f"xr:{sub}", {k: v for k, v in vars(args).items()
                           if k in ("hand", "x", "y", "z", "pitch", "yaw", "roll", "rotation", "mode")},
             body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _game_close_prewait() -> list[str]:
    """17tm467bnqy: never close a client mid seamless travel (engine crash on exit). Wait on the client's
    own log markers for the travel to finish; the bounded timeout is only the fallback that closes anyway."""
    from unreal_agent_player import client_shutdown as _cs
    from unreal_agent_player.coordination import _pid_alive
    from unreal_agent_player.tools import game as _game_tools
    target = _RC_TARGET[0] or _INSTANCE_TARGET[0] or {}
    pid = target.get("pid")
    log = _cs.find_client_log(target.get("port"), _game_tools.client_logs_dir())
    # shutdown_timeout=0: a close request is about to START the shutdown, so only travel is waited on.
    return asyncio.run(_cs.settle_before_stop(log, lambda: _pid_alive(int(pid)) if pid else True,
                                              shutdown_timeout=0))


def _game(args) -> int:
    """`uap game close --instance <pid:N|name>`: close a standalone -game client's window IN-ENGINE.

    The runtime plugin calls SWindow::RequestDestroyWindow on the game viewport's window (the path
    a player's X takes) on the next game-thread tick. No OS input, no WM_CLOSE from outside, no
    window activation. Refuses the editor (the plugin refuses it too). After it answers ok the
    process exits on its own; poll the pid to confirm."""
    t0 = time.monotonic()
    body: dict = {"ok": True, "action": "game close"}
    try:
        sel = (getattr(args, "instance", None) or "").strip()
        if sel.lower() in ("", "editor"):
            body = {"ok": False, "action": "game close",
                    "error": "game close needs --instance <pid:N|name> naming a standalone -game client "
                             "(`uap instances` lists them); it never closes the editor"}
        else:
            notes = _game_close_prewait()
            body.update(_rc_json("CloseGameWindow", {}, args.project,
                                 needs="in-engine window close for a -game client"))
            if notes:
                body["notes"] = notes
    except AgentError as exc:
        body = _err(exc)
    _capture("game:close", {"instance": getattr(args, "instance", None)}, body,
             int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _pawn(args) -> int:
    """`uap pawn teleport <x> <y> <z> [--yaw D] [--player N]` / `uap pawn place <actor> --dist CM`.

    Moves a PIE pawn IN-ENGINE (K2_TeleportTo on the pawn, controller rotation for yaw) from an
    internal probe, in the PIE world of --client only. It is the PIE-safe replacement for
    `set_actor_location` in `uap exec`, which the PIE-write guard refuses (CRASH-0BD72FF1). No
    property is written, so no PostEditChange fires. Refuses outside a PIE world; logs to the UE log."""
    from unreal_agent_player import pawn_move as _pm
    t0 = time.monotonic()
    sub = args.pawn_cmd
    body: dict = {"ok": True, "action": f"pawn {sub}"}
    try:
        if sub == "teleport":
            code = _pm.teleport_code(args.x, args.y, args.z, args.yaw, args.player)
        else:
            code = _pm.place_code(args.actor, args.dist, args.bearing, args.player)
        res = _exec_probe(code, args)
        body.update(res)
        if str(res.get("error", "")).startswith("the editor-side probe printed nothing"):
            body["error"] = ("no PIE world to move a pawn in (start PIE first: `uap pie start`); probe said: "
                             + str(res["error"])[:200])
        if not res.get("ok"):
            body["ok"] = False
            body.setdefault("error", "pawn move failed")
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture(f"pawn:{sub}", {k: v for k, v in vars(args).items()
                             if k in ("x", "y", "z", "yaw", "player", "actor", "dist", "bearing")},
             body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _actor(args) -> int:
    """`uap actor teleport <name|label|class> [--x --y --z] [--yaw D] [--world server|client] [--all]`.

    Moves ANY actor of the PIE world (default: the server world) IN-ENGINE with K2_TeleportTo, then
    stops its pawn/controller movement and AI path. The PIE-safe replacement for `set_actor_location`
    in `uap exec`, which the PIE-write guard refuses. No property write; PIE world only; logged."""
    from unreal_agent_player import actor_move as _am
    t0 = time.monotonic()
    body: dict = {"ok": True, "action": "actor teleport", "actor": args.actor}
    try:
        if args.x is None and args.y is None and args.z is None and args.yaw is None:
            raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                             "actor teleport wants at least one of --x --y --z --yaw", recoverable=False)
        world = args.world
        if world == "server":
            _CLIENT[0] = "0"
        elif world == "client" and not _CLIENT[0]:
            _CLIENT[0] = "1"
        body["world"] = world
        res = _exec_probe(_am.teleport_code(args.actor, args.x, args.y, args.z, args.yaw, args.all), args)
        body.update(res)
        if str(res.get("error", "")).startswith("the editor-side probe printed nothing"):
            body["error"] = ("no PIE world to move an actor in (start PIE first: `uap pie start`); probe said: "
                             + str(res["error"])[:200])
        if not res.get("ok"):
            body["ok"] = False
            body.setdefault("error", "actor teleport failed")
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture("actor:teleport", {k: v for k, v in vars(args).items()
                                if k in ("actor", "x", "y", "z", "yaw", "world", "all")},
             body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _exec_probe(code: str, args) -> dict:
    """Run an editor-side probe (xr_reach) in the --client world and return its JSON."""
    from unreal_agent_player import exec_client as _xc
    from unreal_agent_player import xr_reach as _xrr
    client = PythonRemoteExecClient(node_project_substr=args.project,
                                    node_instance=getattr(args, "instance", None),
                                    agent=_agent_token(getattr(args, "agent", None)),
                                    any_agent=getattr(args, "any_agent", False))
    wrapped = _xc.build_client_code(code, _client_tag() or "auto",
                                    _agent_token(getattr(args, "agent", None)))
    res = client.exec_python(wrapped)
    lines = [o.get("output", "") for o in (res.get("output") or [])]
    lines, _info, refusal = _xc.parse_client_output(lines)
    if refusal:
        return {"ok": False, "error": refusal}
    return _xrr.parse_probe(lines)


def _reach_probe(args, offset, is_game: bool) -> dict:
    """The reach geometry. A -game client has no editor world for the Python probe, so it is asked
    through the runtime plugin's C++ ReachProbe (same JSON); the editor still uses xr_reach.py."""
    from unreal_agent_player import xr_reach as _xrr
    if is_game:
        csv = "" if offset is None else ",".join(repr(float(v)) for v in offset)
        return _rc_json("ReachProbe", {"Hand": args.hand, "Target": args.target, "OffsetCsv": csv},
                        args.project, needs="runtime reach probe for a -game client")
    return _exec_probe(_xrr.reach_code(args.hand, args.target, offset), args)


_REACH_SETTLE_S = 0.4
_REACH_STALL_CM = 1.0  # a correction that moves the grab sphere less than this did not land
_REACH_STABLE_CM = 0.5  # two reads this close = the hand has stopped moving
_REACH_MAX_POLLS = 6


def _vdist(a, b) -> float:
    return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5


def _reach_settled_probe(args, offset, is_game: bool) -> dict:
    """Probe after a pose, repeating until two consecutive reads agree (the hand has stopped)."""
    time.sleep(_REACH_SETTLE_S)
    probe = _reach_probe(args, offset, is_game)
    for _ in range(_REACH_MAX_POLLS):
        if not probe.get("ok"):
            return probe
        time.sleep(_REACH_SETTLE_S / 2)
        nxt = _reach_probe(args, offset, is_game)
        if not nxt.get("ok") or _vdist(nxt["grab"], probe["grab"]) <= _REACH_STABLE_CM:
            return nxt
        probe = nxt
    return probe


def _reach_offset(args) -> tuple[float, float, float] | None:
    """--offset X,Y,Z (cm, target component local space), or None."""
    raw = getattr(args, "offset", None)
    if raw is None:
        return None
    parts = [p for p in re.split(r"[,\s]+", str(raw).strip()) if p]
    try:
        if len(parts) == 3:
            return float(parts[0]), float(parts[1]), float(parts[2])
    except ValueError:
        pass
    raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                     f"--offset wants X,Y,Z (three numbers, cm), got {raw!r}", recoverable=False)


def _xr_reach(args) -> int:
    """`uap xr reach <hand> <actor[.component]>`: put the hand's GRAB SPHERE on the item.

    Closed loop: probe (item grip/socket point or bounds centre, the grab sphere, the tracking
    transform), pose the controller, wait a frame or two, read the sphere back, move the pose by
    the remaining error. A following `uap xr grip` then grabs it. Returns distance hand->target."""
    t0 = time.monotonic()
    body: dict = {"ok": True, "action": "xr reach", "hand": args.hand, "target": args.target}
    try:
        hand = _XR_HANDS[args.hand]
        offset = _reach_offset(args)
        tgt = _INSTANCE_TARGET[0]
        is_game = bool(tgt and tgt.get("role") == "game")
        probe = _reach_probe(args, offset, is_game)
        if not probe.get("ok"):
            body.update({"ok": False, "error": probe.get("error", "probe failed")})
        else:
            pose = list(probe["ctrl_rel_loc"])
            rot = _xr_rotation(args) if getattr(args, "rotation", None) else probe["ctrl_rel_rot"]
            tried = 0
            stalls = 0
            stall_note = None
            while True:
                dist = _vdist(probe["target"], probe["grab"])
                done = dist <= args.tolerance
                if tried and (done or tried >= args.iterations):
                    break
                if not tried and done and getattr(args, "rotation", None) is None:
                    break
                step = list(probe["delta_tracking"])
                pose = [p + d for p, d in zip(pose, step)]
                ok = _rc_call("InjectXRControllerPose",
                              {"Hand": hand,
                               "Position": {"X": pose[0], "Y": pose[1], "Z": pose[2]},
                               "Orientation": {"Pitch": rot[0], "Yaw": rot[1], "Roll": rot[2]},
                               "bTracked": True}, args.project)
                if not ok:
                    body.update({"ok": False, "error": "InjectXRControllerPose returned false "
                                 "(no such PIE client, or the agent motion controller is missing)"})
                    break
                tried += 1
                before = probe["grab"]
                # Read the grab sphere only once it has STOPPED moving: the hand follows the pose
                # with lag, and a mid-flight read makes the next correction add the part of the
                # last one that has not landed yet (integrator wind-up: the pose drifts).
                probe = _reach_settled_probe(args, offset, is_game)
                if not probe.get("ok"):
                    body.update({"ok": False, "error": probe.get("error", "probe failed")})
                    break
                moved = _vdist(before, probe["grab"])
                if dist > 2 * args.tolerance and moved < _REACH_STALL_CM:
                    # Commanded a move, the sphere did not. Undo the step so the reported pose is
                    # not a wound-up number, and stop after two such rounds.
                    pose = [p - d for p, d in zip(pose, step)]
                    stalls += 1
                    if stalls >= 2:
                        stall_note = (f"the grab sphere moved {moved:.1f} cm after the pose was moved "
                                      f"{_vdist([0, 0, 0], step):.1f} cm (twice): the hand is not following "
                                      "InjectXRControllerPose (flat pawn: use a VR pawn / --mode vr; or the "
                                      "hand is blocked by collision), so something is clamping the hand.")
                        break
                else:
                    stalls = 0
            if body["ok"]:
                dist = sum(c * c for c in (a - b for a, b in zip(probe["target"], probe["grab"]))) ** 0.5
                body.update({"distance_cm": round(dist, 2), "reached": dist <= args.tolerance,
                             "iterations": tried, "pose": [round(p, 2) for p in pose],
                             "target_point": probe["target"], "target_how": probe["target_how"],
                             "actor": probe["actor"], "grab_point": probe["grab"],
                             "grab_component": probe["grab_component"],
                             "grab_radius_cm": probe["grab_radius"],
                             "note": "grab sphere moved onto the item; now `uap xr grip "
                                     f"{args.hand}`. Read the grip back from the pawn, not from "
                                     "this result."})
                if not body["reached"]:
                    body["ok"] = False
                    body["error"] = (f"grab sphere is still {dist:.1f} cm from the target after "
                                     f"{tried} correction(s) (tolerance {args.tolerance} cm): "
                                     + (stall_note or "something is clamping the hand (arm reach / collision)."))
    except (AgentError, json.JSONDecodeError, ValueError) as exc:
        body = _err(exc) if isinstance(exc, AgentError) else {"ok": False, "error": str(exc)}
    _capture("xr:reach", {"hand": args.hand, "target": args.target}, body,
             int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


_AIM_CORRECTIONS = 2
_AIM_POLL_S = 0.15
_AIM_MAX_POLLS = 10
_AIM_STILL_DEG = 0.05
_AIM_STILL_CM = 0.05


def _aim_probe(args, point, uv, offset) -> dict:
    from unreal_agent_player import xr_aim as _xa
    return _exec_probe(_xa.aim_code(args.hand, "" if point else args.at, point, uv, offset), args)


def _aim_settled(args, point, uv, offset) -> dict:
    """Read the ray after a pose once the hand AND the laser's own trace have caught up: at least two
    game frames later, and the same ray twice."""
    from unreal_agent_player import xr_aim as _xa
    first = prev = _aim_probe(args, point, uv, offset)
    for _ in range(_AIM_MAX_POLLS):
        if not prev.get("ok"):
            return prev
        time.sleep(_AIM_POLL_S)
        cur = _aim_probe(args, point, uv, offset)
        if not cur.get("ok"):
            return cur
        frames = 2 if cur["frame"] is None else cur["frame"] - first["frame"]
        if (frames >= 2 and _vdist(cur["origin_t"], prev["origin_t"]) <= _AIM_STILL_CM
                and _xa.angle_deg(cur["direction_t"], prev["direction_t"]) <= _AIM_STILL_DEG):
            return cur
        prev = cur
    return {"ok": False, "error": "the hand never came to rest after the pose (the game draws no new "
                                  "frames, or something keeps moving the hand)"}


def _xr_injected_pose(project, hand: str) -> tuple[list[float], list[float]] | None:
    """(position, (pitch, yaw, roll)) this hand is injected at now, tracking space; None = none."""
    st = _rc_json("GetXRControllerState", {}, project, needs=_NEEDS_XR_STATE)
    blocks = st.get("clients") if isinstance(st.get("clients"), list) else [st]
    entry = next(((b.get("hands") or {}).get(hand) for b in blocks if isinstance(b, dict)), None) or {}
    grip = entry.get("grip") or {}
    if not entry.get("active") or entry.get("world") or "pos" not in grip or "rot" not in grip:
        return None
    return list(grip["pos"]), [grip["rot"][k] for k in ("pitch", "yaw", "roll")]


def _xr_aim_at(args) -> int:
    """`uap xr aim --hand H --at TARGET [--uv U,V]`: turn a hand so its laser hits the target.

    Reads where the laser really starts and points, works out the pose, sets it ONCE, reads back what
    the laser hits and corrects at most twice. ok only when the target is really hit; otherwise the
    result says what was hit instead. In-engine only [17tm467jtn1]."""
    from unreal_agent_player import xr_aim as _xa
    t0 = time.monotonic()
    body: dict = {"ok": True, "action": "xr aim", "hand": args.hand, "at": args.at}
    try:
        if not args.hand or not args.at:
            raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                             "xr aim wants --hand left|right AND --at TARGET (or on|off|status for the "
                             "aim emulation)", recoverable=False)
        if _client_tag() == "all":
            raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                             "xr aim points one player's hand: pass --client N, not all", recoverable=False)
        tgt = _INSTANCE_TARGET[0]
        if tgt and tgt.get("role") == "game":
            raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                             "xr aim reads the laser with editor Python, which a standalone -game client "
                             "does not have: use a PIE client", recoverable=False)
        point = _xr_vec3(args.at, "--at") if _NUMBER_RUN.match(args.at.strip()) else None
        offset = _reach_offset(args)
        uv = None
        if args.uv is not None:
            try:
                uv = [float(v) for v in re.split(r"[,\s]+", args.uv.strip()) if v]
            except ValueError:
                uv = []
            if len(uv) != 2 or not all(0.0 <= v <= 1.0 for v in uv):
                raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                                 f"--uv wants U,V, two fractions 0..1 (0,0 = top left), got {args.uv!r}",
                                 recoverable=False)
        if (uv or offset) and point or (uv and offset):
            raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                             "--uv is for a panel, --offset for an actor or component; a world point "
                             "takes neither", recoverable=False)
        known = _xr_injected_pose(args.project, args.hand)
        probe = _aim_probe(args, point, uv, offset)
        if not probe.get("ok"):
            raise ValueError(probe.get("error", "probe failed"))
        # No injected pose yet: the controller's own placement stands in for it. If a profile offset
        # makes that inexact, the first correction (from the pose we then know) removes the error.
        pos, rot = known or (probe["ctrl_loc_t"], probe["ctrl_rot_t"])
        laser_frame = _xa.calibrate(pos, rot, probe["origin_t"], probe["direction_t"])
        if args.from_ and args.from_.strip().lower() != "rest":
            pos = list(_xr_vec3(args.from_, "--from"))
        elif args.from_ or not known:
            pos = probe["rest_t"] or pos
        poses = 0
        while True:
            aim = _xa.solve(pos, probe["target_t"], *laser_frame, probe["up_t"])
            laser = probe.get("laser")
            if probe["kind"] == "panel" and laser and aim["distance"] > laser["range_cm"]:
                raise ValueError(f"the panel spot is {aim['distance']:.0f} cm from the hand and the laser "
                                 f"is {laser['range_cm']:.0f} cm long: move the pawn closer (`uap pawn "
                                 "place`) or the hand (--from X,Y,Z)")
            before = probe
            rot = aim["rot"]
            if not _rc_call("InjectXRControllerPose",
                            {"Hand": _XR_HANDS[args.hand],
                             "Position": {"X": pos[0], "Y": pos[1], "Z": pos[2]},
                             "Orientation": {"Pitch": rot[0], "Yaw": rot[1], "Roll": rot[2]},
                             "bTracked": True}, args.project):
                raise ValueError("InjectXRControllerPose returned false (no such PIE client, no enabled "
                                 "HMD, or the agent motion controller is missing; the log names which)")
            poses += 1
            probe = _aim_settled(args, point, uv, offset)
            if not probe.get("ok"):
                raise ValueError(probe.get("error", "probe failed"))
            hit, why = _xa.judge(probe, args.tolerance)
            miss = _xa.ray_miss(probe["origin_t"], probe["direction_t"], probe["target_t"])
            if hit or poses > _AIM_CORRECTIONS or miss <= 0.25 * args.tolerance:
                break       # on target, out of corrections, or aimed right and something else is wrong
            asked = (_xa.angle_deg(before["direction_t"], aim["direction"]) > 1.0
                     or _vdist(before["origin_t"], aim["origin"]) > 1.0)
            moved = (_xa.angle_deg(before["direction_t"], probe["direction_t"]) > 0.2
                     or _vdist(before["origin_t"], probe["origin_t"]) > 0.2)
            if asked and not moved:
                why = ("the hand did not follow the pose at all: this pawn does not take injected hands "
                       "(use the VR pawn), or the game is paused")
                break
            laser_frame = _xa.calibrate(pos, rot, probe["origin_t"], probe["direction_t"])
        if probe["kind"] == "panel":
            hits = (probe.get("laser") or {}).get("hit")
        else:
            hits = probe.get("trace")
        body.update({"ok": hit, "hits": hits, "kind": probe["kind"], "corrections": poses - 1,
                     "miss_cm": round(miss, 2), "distance_cm": round(aim["distance"], 1),
                     "pose": {"position": [round(v, 3) for v in pos],
                              "pitch_yaw_roll": [round(v, 3) for v in rot]},
                     "target_point": [round(v, 2) for v in probe["target"]],
                     "target_how": probe["target_how"], "ray": probe["ray"]})
        body.update({k: probe[k] for k in ("actor", "component", "uv") if probe.get(k) is not None})
        body.update(_xr_grip_status(args.project, _XR_HANDS[args.hand]))
        if not hit:
            body["error"] = why
    except (AgentError, json.JSONDecodeError, ValueError) as exc:
        body = _err(exc) if isinstance(exc, AgentError) else {**body, "ok": False, "error": str(exc)}
    _capture("xr:aim", {k: v for k, v in vars(args).items() if k in ("hand", "at", "uv", "offset")},
             body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _screenshot_head(args) -> dict | None:
    """--look-at / --head: place the HEAD before a VR-pawn capture (else it shows the floor)."""
    from unreal_agent_player import xr_reach as _xrr
    target = getattr(args, "head_at", None) or ""
    if not (target or getattr(args, "head", False)):
        return None
    # Level the head first: the probe reads the camera world position and the pawn yaw.
    _xr_require_head_support(args.project)
    _rc_call("InjectXRControllerPose",
             {"Hand": "Head", "Position": {"X": 0.0, "Y": 0.0, "Z": args.eye_height},
              "Orientation": {"Pitch": 0.0, "Yaw": 0.0, "Roll": 0.0}, "bTracked": True}, args.project)
    time.sleep(_REACH_SETTLE_S)
    probe = _exec_probe(_xrr.look_code(target, args.eye_height), args)
    if not probe.get("ok"):
        raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                         f"--head-at/--head: {probe.get('error')}", recoverable=False)
    _xr_require_head_support(args.project)
    ok = _rc_call("InjectXRControllerPose",
                  {"Hand": "Head", "Position": {"X": 0.0, "Y": 0.0, "Z": args.eye_height},
                   "Orientation": {"Pitch": probe["pitch"], "Yaw": probe["yaw"], "Roll": 0.0},
                   "bTracked": True}, args.project)
    if not ok:
        raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                         "head pose refused (no such PIE client / no VR pawn)", recoverable=False)
    time.sleep(_REACH_SETTLE_S)
    return {"eye_height_cm": args.eye_height, "pitch": round(probe["pitch"], 1),
            "yaw": round(probe["yaw"], 1), "looking_at": probe.get("actor")}


_NEEDS_MOUSE = ("positioning the mouse INSIDE a captured PIE viewport; the OS cursor cannot be "
                "moved while PIE holds the mouse, so this has to happen engine-side")

_MOUSE_BUTTONS = {"left": "Left", "right": "Right", "middle": "Middle",
                  "xbutton1": "XButton1", "xbutton2": "XButton2"}


def _mouse_standalone_refusal(args, target: dict | None) -> str | None:
    """`input mouse move|click` takes ABSOLUTE SCREEN pixels. Against a `-game` standalone client
    (a foreground-capable window of its own) that is the one verb whose coordinates can mean the
    human's desktop, so it is refused there. Use `uap click <label>` or `vrmenu.dev.press`."""
    if not _standalone_instance_selected(args, target):
        return None
    return ("refusing `input mouse` against a -game standalone client: it sends ABSOLUTE SCREEN "
            "coordinates through Slate and can reach the human's real desktop (owner rule "
            "2026-11-11, report 2026-11-24). Nothing was sent. Press menu buttons in-engine: "
            "`uap click <label> --instance pid:<n>` or `uap rc ExecuteConsoleCommand "
            "Command=\"vrmenu.dev.press <label>\" --instance pid:<n>`.")


def _input_mouse(args) -> int:
    """Position and click the mouse inside a viewport that holds mouse capture.

    Why this is not just SetCursorPos: while the PIE viewport has the mouse, the pointer cannot
    be moved AT ALL. Win32 SetCursorPos is inert, and so is FSlateApplication::SetCursorPos --
    measured live, SetCursorPos(1754, 989) left GetCursorPos() reading 0,0 while the call
    reported success. The engine cannot cache a different position either: FSlateUser reads the
    cursor straight back out of the platform cursor.

    So the plugin does not move the cursor. Slate routes a pointer event by the position carried
    ON THE EVENT, and that is what it stamps -- an "agent cursor". The old chain
    (InjectMouseMove + InjectMouseButton) took its click position from GetCursorPos(), so every
    injected click landed at 0,0 on nothing while reporting ok:true. ClickUp 17tm466fbyj.

    x/y are ABSOLUTE SCREEN PIXELS -- the same space `read-ui` reports, so read-ui output feeds
    straight in. The result carries `hit`: the Slate widgets actually found under the point. An
    empty `hit` on a click is reported as a FAILURE, not a success, because clicking nothing is
    exactly the outcome this verb exists to stop reporting as ok."""
    sub = args.mouse_cmd
    t0 = time.monotonic()
    body: dict = {"ok": True, "action": f"mouse {sub}"}
    refusal = _mouse_standalone_refusal(args, _INSTANCE_TARGET[0])
    if refusal:
        # Zero side effects: nothing is sent. Owner report 2026-11-24 (agents seemed to click on
        # the real desktop during a two-client run that used this verb on -game standalones).
        body = {"ok": False, "action": f"mouse {sub}", "clicked": False, "error": refusal}
        _emit(body)
        return 1
    try:
        if sub == "move":
            body.update(_rc_json("SetMousePosition", {"X": args.x, "Y": args.y},
                                 args.project, needs=_NEEDS_MOUSE))
        else:  # click
            if (args.x is None) != (args.y is None):
                _emit({"ok": False, "action": "mouse click", "clicked": False,
                       "error": "give BOTH x and y or neither"})
                return 1
            # Strings on the wire, empty for "omitted". RemoteControl zero-initialises the
            # argument struct, so an omitted float would arrive as 0.0 -- a valid position, and
            # the top-left corner: the exact silent miss this verb replaces.
            params = {"Button": _MOUSE_BUTTONS[args.button],
                      "X": "" if args.x is None else str(args.x),
                      "Y": "" if args.y is None else str(args.y)}
            body.update(_rc_json("ClickMouse", params, args.project, needs=_NEEDS_MOUSE))
            if body.get("ok") and not str(body.get("hit") or ""):
                # The plugin delivered the events and says so; what it did NOT do is hit a
                # widget. Reporting that as ok:true is the bug, not the click.
                body["ok"] = False
                body.setdefault("error", body.get("warning")
                                or "the click landed on no Slate widget")
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture(f"input:mouse:{sub}", {k: v for k, v in vars(args).items()
                                    if k in ("x", "y", "button")},
             body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _sample_stats(samples: list) -> dict:
    """Frame-to-frame movement of the sampled value: what a judder test actually asserts on.
    Works for numbers and for the {x,y,z} / {pitch,yaw,roll} objects the sampler emits."""
    def flat(v):
        if isinstance(v, (int, float)):
            return [float(v)]
        if isinstance(v, dict):
            out = []
            for key in sorted(v):
                out.extend(flat(v[key]))
            return out
        return []

    vecs = [flat(s.get("v")) for s in samples]
    vecs = [v for v in vecs if v]
    if len(vecs) < 2 or len({len(v) for v in vecs}) != 1:
        return {}
    deltas = []
    for a, b in itertools.pairwise(vecs):
        deltas.append(sum((y - x) ** 2 for x, y in zip(a, b)) ** 0.5)
    deltas.sort()
    n = len(deltas)
    times = [s.get("t", 0.0) for s in samples]
    span = (times[-1] - times[0]) if len(times) > 1 else 0.0
    return {
        "delta_mean": round(sum(deltas) / n, 6),
        "delta_max": round(deltas[-1], 6),
        "delta_p95": round(deltas[min(n - 1, int(n * 0.95))], 6),
        "hz": round((len(samples) - 1) / span, 1) if span > 0 else None,
    }


def _series_name(args) -> str:
    """The --name of a sample series; "" is the legacy single (unnamed) series."""
    name = getattr(args, "name", None) or ""
    if "*" in name:
        raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                         "a series name may not contain '*' (it is the stop-all wildcard)")
    return name


def _name_params(args, project) -> dict:
    """{"SeriesName": name} only when a name was given, so an unnamed call is byte-for-byte what
    it always was. A NAMED call on a plugin copy without the parameter is REFUSED: RemoteControl
    would drop the argument and run the unnamed series, which REPLACES the one you meant to
    keep -- the exact silent loss this flag exists to prevent."""
    name = _series_name(args)
    if not name:
        return {}
    for func in ("StartPropertySample", "ReadPropertySample", "StopPropertySample"):
        msg = _missing_arg(func, "SeriesName", project)
        if msg:
            raise AgentError(ErrorCode.UE_OBJECT_NOT_FOUND, msg)
    return {"SeriesName": name}


def _sample(args) -> int:
    """Record a property once per frame IN-ENGINE for a bounded window, then return the series.
    The finest granularity an exec round-trip can reach is ~1s, which cannot see judder, a 0.6s
    wind-up, or a one-frame pop. `--name` keeps several series running at once."""
    t0 = time.monotonic()
    body: dict = {"ok": True, "object": args.object, "property": args.property}
    try:
        named = _name_params(args, args.project)
        if named:
            body["name"] = named["SeriesName"]
        raw = _rc_require("StartPropertySample",
                          {"ObjectPath": args.object, "PropertyPath": args.property,
                           "Seconds": args.seconds, "MaxSamples": args.max_samples, **named},
                          args.project, _NEEDS_SAMPLE)
        start = json.loads(raw) if isinstance(raw, str) else (raw or {})
        if not start.get("ok"):
            body = {"ok": False, "error": start.get("error", "StartPropertySample failed"),
                    "object": args.object, "property": args.property}
        elif args.no_wait:
            body["started"] = True
            if start.get("replaced"):
                body["replaced"] = True
                body["warning"] = ("a series with this name was already held and has been "
                                   "REPLACED; use a different --name to keep both")
            read_hint = "uap sample read" + (f" --name {named['SeriesName']}" if named else "")
            body["hint"] = f"sampling in-engine; read it with `{read_hint}`"
        else:
            time.sleep(args.seconds + 0.25)
            raw = _rc_require("ReadPropertySample", dict(named), args.project, _NEEDS_SAMPLE)
            body.update(json.loads(raw) if isinstance(raw, str) else (raw or {}))
            body["stats"] = _sample_stats(body.get("samples") or [])
            body.update(_throttle.sampler_annotation(body["stats"].get("hz")))
            if args.summary:
                body.pop("samples", None)
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture("sample", {"object": args.object, "property": args.property,
                        "seconds": args.seconds}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


def _sample_warnings(body: dict) -> list:
    """Reasons a series that read back `ok` may still be the WRONG answer [17tm466fv0v]. The
    payload of a stale series is well-formed (right name, plausible count, t starting at 0), so
    the caller needs to be told, loudly, when the series cannot be trusted as a live reading."""
    out = []
    if body.get("world_ended"):
        out.append("STALE: the PIE world this series sampled has ended; these samples are from a "
                   "previous session, not the live world. Start a new series.")
    samples = body.get("samples") or []
    if len(samples) >= 10:
        vals = [json.dumps(s.get("v"), sort_keys=True) for s in samples]
        if len(set(vals)) == 1:
            out.append(f"CONSTANT: all {len(samples)} samples read the identical value "
                       f"({vals[0]}). Either the property did not change or this series is stale; "
                       "cross-check with a live read (`uap exec`) before trusting a 'did not "
                       "move' result.")
    if not body.get("active", True) and body.get("count", 1) == 0:
        out.append("EMPTY: the series holds no samples.")
    return out


def _sample_read(args) -> int:
    t0 = time.monotonic()
    body: dict = {"ok": True}
    try:
        raw = _rc_require("ReadPropertySample", _name_params(args, args.project),
                          args.project, _NEEDS_SAMPLE)
        body.update(json.loads(raw) if isinstance(raw, str) else (raw or {}))
        if body.get("ok"):
            body["stats"] = _sample_stats(body.get("samples") or [])
            body.update(_throttle.sampler_annotation(body["stats"].get("hz")))
            warns = _sample_warnings(body)
            if warns:
                body["warnings"] = warns
            if args.summary:
                body.pop("samples", None)
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture("sample:read", {"name": getattr(args, "name", None)}, body,
             int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _sample_stop(args) -> int:
    """Stop a series early, keeping what it collected (`sample read` still returns it).
    --name X stops that series, --all stops every series, neither stops the unnamed one."""
    t0 = time.monotonic()
    body: dict = {"ok": True}
    try:
        if args.all and getattr(args, "name", None):
            raise AgentError(ErrorCode.SCHEMA_VALIDATION, "--all and --name are mutually exclusive")
        if args.all:
            params = {"SeriesName": "*"}
            msg = _missing_arg("StopPropertySample", "SeriesName", args.project)
            if msg:
                raise AgentError(ErrorCode.UE_OBJECT_NOT_FOUND, msg)
        else:
            params = _name_params(args, args.project)
        raw = _rc_require("StopPropertySample", params, args.project, _NEEDS_SAMPLE)
        body["stopped"] = (params.get("SeriesName") or "(default)") if not args.all else "all"
        body["result"] = raw
    except AgentError as exc:
        body = _err(exc)
    _capture("sample:stop", {"name": getattr(args, "name", None), "all": args.all}, body,
             int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


#: A cursor that is AHEAD of the capture's head did not come from this capture. The ring is
#: rebuilt from scratch on every editor start, so a cursor taken before a restart (or from a
#: different instance) points past the end of the current one -- and `log since` then answers
#: `count: 0, ok: true`, which is the same false "clean log" shape by another route. The editor
#: is shared and any agent may rebuild it via Restart-Editor.ps1 mid-task, so this is not exotic.
_LOG_STALE_CURSOR_NOTE = (
    "STALE CURSOR: {after} is ahead of this capture's head ({head}), so it was not taken from "
    "the editor process now running -- the log ring is rebuilt on every editor start, and the "
    "editor is shared, so a restart by another agent resets it. This read covered NONE of the "
    "window you meant; count=0 says nothing about it. Take a fresh `uap log cursor`, or read "
    "Saved/Logs/<Project>.log (and its SchoolsOut-backup-*.log for the pre-restart process)."
)

#: What a caller must be told when the window it asked for no longer exists in full. The
#: point of the wording is that `count: 0` is NOT evidence of a clean log -- see _log_dropped.
_LOG_TRUNCATED_NOTE = (
    "log window TRUNCATED: the plugin's capture is a fixed-size ring buffer and the oldest "
    "{dropped} record(s) of the range you asked for had already been evicted when this read "
    "ran, so they were NOT searched. A low count -- and count=0 in particular -- is UNPROVEN "
    "here, not a clean log. Either re-read a narrower window ending sooner after the action, "
    "raise LogBufferCapacity under [/Script/UnrealAgentPlayer.UAPAgentSettings] in the "
    "project's Config/DefaultEditor.ini and restart the editor, or read "
    "Saved/Logs/<Project>.log for the evicted span."
)

#: `--lines` used to bound the PLUGIN read, and the plugin fills its quota from the OLDEST
#: surviving record forward -- so the cap threw away the NEWEST end of the window, which is
#: exactly the end holding the records the agent had just caused. It is now a display cap
#: applied AFTER the whole window has been scanned and filtered, so `count` is complete and
#: only the listing is shortened. Say which end was dropped, because that is the part that
#: silently produced wrong answers.
_LOG_OMITTED_NOTE = (
    "listing shortened by --lines: {total} record(s) matched and the {listed} {kept_end} "
    "are listed; {omitted} {dropped_end} one(s) are NOT shown. `count` above is the COMPLETE "
    "match count for the window -- the whole window was scanned and filtered before this cap "
    "was applied, so nothing was missed by the search, only by the listing. Raise --lines to "
    "see the rest."
)

#: A scan that hit its own record bound examined only part of the window, so `count` is a
#: floor rather than a total. Distinct from ring eviction: the records exist, we stopped.
_LOG_SCAN_BOUND_NOTE = (
    "scan BOUND at {scanned} record(s) before reaching the head of the log, so the window was "
    "only partly examined and `count` is a FLOOR, not a total. Re-read a narrower window, or "
    "raise --max-scan."
)

#: Records pulled per RC round-trip while paging a window. The plugin's ReadSince fills its
#: MaxLines quota from the oldest surviving record forward, so one call can never return the
#: newest end of a long window -- the window has to be paged. 4096 was the ring's own original
#: capacity and is a comfortable single payload.
_LOG_SCAN_CHUNK = 4096

#: Hard bound on a single `log since` scan. The ring cannot hold more than its capacity, so in
#: practice this is never reached; it exists so a runaway cannot page forever.
_LOG_SCAN_MAX = 200000


def _log_scan(after: int, category: str, verbosity: str, project,
              chunk: int, max_records: int) -> tuple[list, bool]:
    """Every retained record past `after` that passes the plugin-side filters, oldest first.

    One `GetLogsSince` cannot answer this. `FAgentLogCapture::ReadSince`
    (Plugins/UnrealAgentPlayer/Source/UnrealAgentPlayerRuntime/Private/AgentLogCapture.cpp)
    walks the ring from the OLDEST surviving record forward and stops the moment it has
    collected `MaxLines` matches -- so a cap smaller than the window silently returns the
    OLDEST slice of it and drops the newest. Measured over a 667-record window: `--lines 200`
    answered 1870..2131, `--lines 500` answered 1870..2527, and a `--grep` whose 10 matches
    all sat past 2131 answered `count: 0`. The window is therefore paged here, and the caller's
    `--lines` becomes a display cap applied afterwards.

    Termination is exact, not a heuristic: ReadSince scans the entire ring and only breaks
    early on a filled quota, so a page holding FEWER than `chunk` records proves the scan
    reached the newest record. Returns (records, scan_complete, resume_cursor) -- the resume
    cursor is the plugin's OWN reported cursor from the last page, which is what a follow-up
    `log since` should be given, not something re-derived from the records.
    """
    records: list = []
    cursor = after
    while True:
        raw = _rc_require("GetLogsSince",
                          {"AfterCursor": cursor, "MaxLines": chunk,
                           "CategoryFilter": category, "MinVerbosity": verbosity},
                          project, _NEEDS_LOG)
        parsed = json.loads(raw) if isinstance(raw, str) else (raw or {})
        page = parsed.get("lines") or []
        records.extend(page)
        reported = int(parsed.get("cursor") or cursor)
        if len(page) < chunk:
            return records, True, reported
        if reported <= cursor:
            # No forward progress -- a plugin that does not advance OutCursor would spin here.
            # Bail rather than loop, and report the scan as incomplete so the count is a floor.
            return records, False, reported
        cursor = reported
        if len(records) >= max_records:
            return records, False, reported


def _log_dropped(after: int, first_returned: int | None, project) -> tuple[int, int | None]:
    """How many records between `after` and the oldest SURVIVING record were evicted.

    Capture cursors are handed out by a single `NextCursor++` per log record, so they are
    contiguous: if the oldest retained record with cursor > `after` is K, then exactly
    K - after - 1 records were dropped. That is an exact count, not an estimate.

    `first_returned` is the lowest cursor the main read gave back. When it is already
    after + 1 the window is provably intact and this costs nothing; otherwise it takes ONE
    extra RC call, unfiltered and MaxLines=1, to find the true floor -- the main read cannot
    reveal it because its own verbosity/category filter also skips records.

    An empty probe means dropped=0 and is not a blind spot: eviction only ever removes the
    OLDEST records, so if anything at all had been logged past `after` the newest of it would
    still be there. No lines past the cursor therefore means nothing was logged past it.
    """
    if first_returned is not None and first_returned <= after + 1:
        return 0, first_returned
    probe = _rc_require("GetLogsSince",
                        {"AfterCursor": after, "MaxLines": 1,
                         "CategoryFilter": "", "MinVerbosity": "VeryVerbose"},
                        project, _NEEDS_LOG)
    parsed = json.loads(probe) if isinstance(probe, str) else (probe or {})
    probe_lines = parsed.get("lines") or []
    if not probe_lines:
        return 0, None
    oldest = int(probe_lines[0].get("cursor", after + 1))
    return max(0, oldest - after - 1), oldest


def _parse_log_cursor(text) -> int:
    """Accept a log cursor as a bare int, the JSON `uap log cursor` prints
    (`{"ok": true, "cursor": 42}`), or `-` to read either form from stdin.

    `uap log cursor | uap log since -` is the AGENTS.md sweep recipe; before this, `log since`
    took only a bare int and the pipe failed (ClickUp 17tm467cj1c)."""
    raw = str(text).strip()
    if raw == "-":
        raw = sys.stdin.read().strip()
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        obj = json.loads(raw)
    except ValueError:
        obj = None
    if isinstance(obj, dict):
        obj = obj.get("cursor")
    if isinstance(obj, int) and not isinstance(obj, bool):
        return obj
    raise argparse.ArgumentTypeError(
        f"bad log cursor {raw[:60]!r}: want an integer, the JSON from `uap log cursor`, "
        "or '-' to read one from stdin")


_AUDIO_WATCH_OBJ = "/Script/UnrealAgentPlayerRuntime.Default__UAPAudioWatchLibrary"


def _audio(args) -> int:
    """`uap audio cursor` / `uap audio played --since <cursor> --name <substr>`: confirm that a
    one-shot sound STARTED. The engine logs nothing when a sound starts, an active-sound dump
    polled from the CLI misses a sub-second cue, and the au.Debug overlay is not in screenshots,
    so the plugin keeps a ring of every sound start (FUAPAudioWatch) and this reads it back
    (ClickUp 17tm46749xn). Take a cursor BEFORE the action under test, then ask what started."""
    t0 = time.monotonic()
    needs = "reading the sound-start ring (uap audio); sync + rebuild the plugin"
    try:
        if args.audio_cmd == "cursor":
            body = _rc_object_json(_AUDIO_WATCH_OBJ, "AudioCursor", {}, args.project, needs=needs)
            if getattr(args, "raw", False):
                print(int(body.get("cursor", 0)))
                return 0
        else:
            body = _rc_object_json(
                _AUDIO_WATCH_OBJ, "AudioStartedSince",
                {"AfterCursor": int(args.since or 0), "NameFilter": args.name or "",
                 "MaxEntries": int(args.lines)},
                args.project, needs=needs)
            if body.get("ok") and body.get("dropped"):
                body["warning"] = ("the sound-start ring no longer holds the whole window "
                                   f"(oldest retained cursor {body.get('oldest_cursor')}); "
                                   "`count` is a floor. Take the cursor closer to the action.")
            if body.get("ok") and args.expect is not None:
                body["expected"] = args.expect
                body["matched"] = body.get("count", 0) >= args.expect
                if not body["matched"]:
                    body["ok"] = False
                    body["error"] = (f"expected at least {args.expect} sound start(s) matching "
                                     f"{args.name!r}, saw {body.get('count', 0)}")
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture(f"audio:{args.audio_cmd}", {"since": getattr(args, "since", None),
                                         "name": getattr(args, "name", "")}, body,
             int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _log(args) -> int:
    """Read the editor's log through the plugin's in-process capture, so log evidence lands in
    the report instead of being tailed out-of-band with shell tools -- and so it targets the
    SAME editor as every other verb (this machine runs two).

    Note: this is the plugin's ring buffer (LogBufferCapacity, 4096 records by default),
    populated from subsystem init onward. It is not Saved/Logs/<Project>.log; for a
    whole-session history read that file directly.

    The ring is why a sweep over a long window used to lie. A PIE session logs far more than
    4096 records, so `log since <old cursor> --verbosity Error` searched only the surviving
    tail and answered `count: 0, ok: true` -- indistinguishable from a clean log, while the
    startup errors the caller was told to sweep for had been overwritten hours earlier. Every
    read now reports `oldest_cursor` / `dropped`, and sets `truncated` + `warning` when the
    requested window is not retained in full, so silence is provable rather than assumed.

    `--lines` is a DISPLAY cap, not a read bound. It used to be passed straight through as
    MaxLines, and the plugin fills that quota from the oldest surviving record forward, so the
    cap silently discarded the newest end of the window -- the end holding whatever the agent
    had just caused. The window is now paged in full (see _log_scan), filtered, and only then
    shortened for display, so `count` is the complete match count and `--grep` can no longer
    miss a match that a small `--lines` had thrown away."""
    sub = args.log_cmd
    t0 = time.monotonic()
    body: dict = {"ok": True}
    try:
        if sub == "cursor":
            body["cursor"] = int(_rc_require("GetLogCursor", {}, args.project, _NEEDS_LOG) or 0)
        else:
            # `log since <cursor>` and `log since --since <cursor>` both work: the docs and
            # every natural reading use the positional form, so rejecting it was a trap.
            positional = getattr(args, "cursor", None)
            after = positional if positional is not None else args.since
            # `log tail 400` and `log tail --lines 400` are the same request.
            count = getattr(args, "count", None)
            limit = count if count is not None else args.lines
            if sub == "tail":
                current = int(_rc_require("GetLogCursor", {}, args.project, _NEEDS_LOG) or 0)
                after = max(0, current - limit)
            max_scan = max(1, getattr(args, "max_scan", None) or _LOG_SCAN_MAX)
            # `tail N` asks for a window exactly N records wide, so one page of N covers it and
            # the general chunk would only make the payload bigger than the request.
            # limit + 1 for tail so a window that is full to the brim still proves itself
            # exhausted in ONE call (a page of exactly `chunk` cannot).
            chunk = min(max(limit, 1) + 1, _LOG_SCAN_CHUNK) if sub == "tail" \
                else max(_LOG_SCAN_CHUNK, limit)
            scanned, scan_complete, resume = _log_scan(after, args.category, args.verbosity,
                                                       args.project, chunk, max_scan)
            cursors = [int(ln.get("cursor", 0)) for ln in scanned
                       if ln.get("cursor") is not None]
            lines = scanned
            if args.grep:
                try:
                    rx = re.compile(args.grep, re.IGNORECASE)
                except re.error as exc:
                    _emit({"ok": False, "error": f"bad --grep regex: {exc}"})
                    return 2
                # Match the record, not just its message text. `--grep "Error|Warning"` is the
                # documented broad sweep and it used to match only `message`, so a record whose
                # VERBOSITY is Error but whose text does not contain the word was missed: over
                # one real window, 15 of 19 Error records were invisible to it. Verbosity and
                # category are part of what an agent means when it greps for "Error" or for
                # "LogJanitorAI", so they are part of what is searched. Over-matching a prose
                # "error" is harmless in a sweep; under-matching a real one is the whole defect.
                lines = [ln for ln in lines
                         if rx.search(f"{ln.get('verbosity', '')} {ln.get('category', '')}: "
                                      f"{ln.get('message', '')}")]
            total = len(lines)
            # Keep the NEWEST by default. An agent asking "what happened since cursor X" means
            # the records its own action produced, which are the most recent ones; the old
            # behaviour handed back the oldest slice, which is the opposite.
            keep_end = getattr(args, "keep", "newest") or "newest"
            listed = lines if total <= limit else (
                lines[-limit:] if keep_end == "newest" else lines[:limit])
            warnings: list[str] = []
            body["cursor"] = resume
            body["count"] = total
            body["listed"] = len(listed)
            body["lines"] = listed
            body["scanned"] = len(scanned)
            if total > len(listed):
                body["omitted"] = total - len(listed)
                body["listed_end"] = keep_end
                warnings.append(_LOG_OMITTED_NOTE.format(
                    total=total, listed=len(listed), omitted=total - len(listed),
                    kept_end="newest" if keep_end == "newest" else "oldest",
                    dropped_end="oldest" if keep_end == "newest" else "newest"))
            if not scan_complete:
                body["truncated"] = True
                body["scan_incomplete"] = True
                warnings.append(_LOG_SCAN_BOUND_NOTE.format(scanned=len(scanned)))
            dropped, oldest = _log_dropped(after, min(cursors) if cursors else None,
                                           args.project)
            body["oldest_cursor"] = oldest
            body["dropped"] = dropped
            if dropped:
                body["truncated"] = True
                warnings.append(_LOG_TRUNCATED_NOTE.format(dropped=dropped))
            elif oldest is None and not scanned:
                # Nothing at all past the cursor. Honest when the cursor is at the head, a lie
                # when it is past it -- so only here, where it can matter, pay for the head.
                head = int(_rc_require("GetLogCursor", {}, args.project, _NEEDS_LOG) or 0)
                body["head_cursor"] = head
                if after > head:
                    body["stale_cursor"] = True
                    warnings.append(_LOG_STALE_CURSOR_NOTE.format(after=after, head=head))
            if warnings:
                body["warning"] = "\n\n".join(warnings)
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture(f"log:{sub}", {"grep": getattr(args, "grep", None)}, body,
             int((time.monotonic() - t0) * 1000))
    if sub == "cursor" and getattr(args, "raw", False) and body["ok"]:
        print(body["cursor"])
        return 0
    _emit(body)
    return 0 if body["ok"] else 1


def _helpers_payload(project: str | None) -> list:
    """Helper descriptors with their fields intact.

    ListTestHelpers returns TArray<FAgentHelperDescriptor>, and RemoteControl's preset-call
    route serializes a returned struct through a property filter that only admits the
    function's own out/return params -- so every nested field is dropped and the call comes
    back as [{},{},...]. The plugin exposes a JSON-string twin for exactly this reason.
    """
    try:
        raw = _rc_call("ListTestHelpersJson", {}, project)
    except AgentError as exc:
        # Plugin predates the JSON twin (CLI pulled, editor not rebuilt yet). Fall back so the
        # verb still runs, and say plainly why the fields are missing. Only on an unresolvable
        # verb: an unreachable editor has to stay an unreachable editor, not "old plugin".
        if not _is_missing_verb(exc):
            raise
        legacy = _rc_call("ListTestHelpers", {}, project)
        raise AgentError(
            ErrorCode.UE_OBJECT_NOT_FOUND,
            f"this editor's plugin has no ListTestHelpersJson, and the legacy "
            f"ListTestHelpers returns {len(legacy) if isinstance(legacy, list) else '?'} "
            "entries with every field stripped by RemoteControl's preset-call serializer. "
            "Rebuild the plugin (Restart-Editor.ps1) to get helper names back.",
            recoverable=False,
        ) from None
    parsed = json.loads(raw) if isinstance(raw, str) else (raw or {})
    return parsed.get("helpers") or []


def _helpers(args) -> int:
    t0 = time.monotonic()
    body: dict = {"ok": True}
    try:
        helpers = _helpers_payload(args.project)
        if args.grep:
            try:
                rx = re.compile(args.grep, re.IGNORECASE)
            except re.error as exc:
                _emit({"ok": False, "error": f"bad --grep regex: {exc}"})
                return 2
            helpers = [h for h in helpers
                       if rx.search(str(h.get("name", ""))) or rx.search(str(h.get("category", "")))]
        if args.names:
            body["helpers"] = [h.get("name") for h in helpers]
        else:
            body["helpers"] = helpers
        body["count"] = len(helpers)
    except (AgentError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture("helpers", {"grep": args.grep}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


_NEEDS_UI = "reading/driving on-screen UI (read-ui, click, tab, nav)"


def _find_clickable(elements: list, label: str) -> list:
    """Every on-screen element a label can mean: the exact (case-insensitive) matches, or if
    there are none the substring matches. Screen order (top-to-bottom, then left-to-right),
    each with the `index` `read-ui` prints; a plugin too old to send one gets its position in
    that same order [17tm466g08h]. An element the plugin marks `on_screen: false` (inactive menu
    page, world-space widget) is never a match; its index stays taken [17tm467j4uz]."""
    ordered = sorted(elements, key=lambda e: (round(e.get("y", 0)), round(e.get("x", 0)),
                                              str(e.get("text", ""))))
    ordered = [{**e, "index": e.get("index", i)} for i, e in enumerate(ordered)]
    ordered = [e for e in ordered if e.get("on_screen", True)]
    low = label.strip().lower()
    exact = [e for e in ordered if str(e.get("text", "")).strip().lower() == low]
    return exact or [e for e in ordered if low in str(e.get("text", "")).lower()]


_NEEDS_WORLD_CLICK = ("pressing a world-space (VR menu) widget with no headset: `click --world` needs "
                      "the ClickWorldWidget verb [17tm467hjmt]")


def _click_world(args) -> int:
    """Press a WORLD-SPACE widget (a VR menu kiosk chip) on the flat pawn, in-engine.

    `click` aims the 2D Slate viewport layer, so a UWidgetComponent menu is invisible to it
    (hit=""). This verb has the plugin aim its own UWidgetInteractionComponent at the control
    that reads LABEL and send the laser press/release -- the same route a trigger pull takes, no
    headset, no OS input, no window focus. `--list` prints every addressable text first."""
    t0 = time.monotonic()
    action = "list" if args.list_world else ("hover" if args.hover else "click")
    label = args.label or ""
    if action != "list" and not label:
        body = {"ok": False, "clicked": False, "error": "give the LABEL of the control (or --list)"}
    elif _client_tag() == "all":
        body = {"ok": False, "clicked": False,
                "error": "--client all makes no sense for a click: name one client (--client 0 / 1)"}
    elif action == "click" and _social.guarded_label(label):
        # The social guard needs the on-screen frame to count seeded rows; a world-space
        # widget has no such frame to check, so the guarded buttons are not pressed here.
        body = {"ok": False, "clicked": False, "refused": "social-guard",
                "error": f"{label!r} is a guarded social button; `click --world` cannot verify the "
                         "seeded rows, so nothing was sent."}
    else:
        try:
            params = {"Label": label, "Index": "" if args.index is None else str(args.index),
                      "Action": action}
            body = _rc_json("ClickWorldWidget", params, args.project, needs=_NEEDS_WORLD_CLICK)
        except (AgentError, json.JSONDecodeError) as exc:
            body = _err(exc)
    _capture("click", {"label": label, "world": True}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _click(args) -> int:
    """Click an on-screen UMG element by its visible text -- read-ui to find it, then inject a
    real mouse move+down+up at its position. The easy path that used to require composing
    read-ui + InjectMouse* by hand. (Clicks the element's reported position; a future read-ui
    center coord will improve precision for large widgets -- see docs/agent-discoverability.md.)"""
    if getattr(args, "world", False):
        return _click_world(args)
    if not args.label:
        _emit({"ok": False, "clicked": False, "error": "give the LABEL of the element to click"})
        return 1
    t0 = time.monotonic()
    body: dict = {"ok": True, "label": args.label}
    if _client_tag() == "all":
        _emit({"ok": False, "label": args.label, "clicked": False,
               "error": "--client all makes no sense for a click: it would press the same label on "
                        "every client. Name one client (--client 0 / 1; `uap input clients` lists them)."})
        return 1
    try:
        ui_raw = _rc_require("DumpViewportUI", {}, args.project, _NEEDS_UI)
        ui = json.loads(ui_raw) if isinstance(ui_raw, str) else (ui_raw or {})
        elements = ui.get("texts") or []
        found = _find_clickable(elements, args.label)
        listed = [{k: e[k] for k in ("index", "text", "x", "y", "enabled") if k in e} for e in found]
        match = next((e for e in found if args.index in (None, e["index"])), None)
        if not found:
            hidden = any(args.label.strip().lower() in str(e.get("text", "")).lower()
                         for e in elements if not e.get("on_screen", True))
            why = (" (it is in read-ui but not on screen; for a world-space menu use "
                   "`click --world`)" if hidden else "")
            body = {"ok": False, "error": f"no on-screen element matching {args.label!r}{why}",
                    "seen": [e.get("text") for e in elements]}
        elif match is None:
            body = {"ok": False, "label": args.label, "clicked": False, "matches": listed,
                    "error": f"index {args.index} is not one of the matches for {args.label!r}; "
                             "nothing was sent"}
        else:
            if len(listed) > 1:
                body.update({"index": match["index"], "matches": listed})
            # Checked on the SAME dump the click position comes from: a guarded social button
            # (Accept / Accept all / Decline all / Remove / Block) goes out only for seeded rows.
            seeded = _social.parse_seeded_ids(getattr(args, "seeded_ids", None))
            refused = _social.refusal(elements, match.get("text"), seeded)
            if refused:
                body = {"ok": False, "label": args.label, "matched": match.get("text"),
                        "clicked": False, "refused": "social-guard", "error": refused}
                _capture("click", {"label": args.label}, body,
                         int((time.monotonic() - t0) * 1000))
                _emit(body)
                return 1
            x, y = float(match["x"]), float(match["y"])
            body.update({"matched": match.get("text"), "x": x, "y": y})
            if seeded and _social.guarded_label(match.get("text")):
                body["seeded_ids"] = seeded
            # ClickMouse stamps the position onto the pointer events. The old chain below took
            # its click position from the OS cursor, which cannot be moved while the PIE
            # viewport holds the mouse -- so it clicked 0,0 and reported ok (ClickUp
            # 17tm466fbyj). Degrade to it only on a plugin too old to have the new verb, and
            # SAY SO, because on that path a success is not evidence of a click.
            try:
                res = _rc_json("ClickMouse", {"Button": "Left", "X": str(x), "Y": str(y)},
                               args.project, needs=_NEEDS_MOUSE)
                body.update({k: v for k, v in res.items() if k != "ok"})
                if not str(res.get("hit") or ""):
                    body["ok"] = False
                    body.setdefault("error", res.get("warning")
                                    or "the click landed on no Slate widget")
            except AgentError as exc:
                if not _is_missing_verb(exc) and "sync and rebuild" not in str(exc):
                    raise
                _rc_call("InjectMouseMove", {"X": x, "Y": y, "bAbsolute": True}, args.project)
                _rc_call("InjectMouseButton", {"Button": "Left", "bPressed": True}, args.project)
                _rc_call("InjectMouseButton", {"Button": "Left", "bPressed": False}, args.project)
                body["degraded"] = (
                    "this editor's plugin has no ClickMouse, so the click went out on the legacy "
                    "chain, which takes its position from the OS cursor. If that viewport holds "
                    "mouse capture the cursor cannot be moved and the click landed at 0,0 -- "
                    "ok here is NOT evidence of a click. Rebuild the plugin for this project.")
    except (AgentError, ValueError, KeyError, json.JSONDecodeError) as exc:
        body = _err(exc)
    _capture("click", {"label": args.label}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


def _tab(args) -> int:
    """Select a CommonUI tab by its TabNameID -- menus are tab-driven, this is the #1
    navigation primitive."""
    t0 = time.monotonic()
    body: dict = {"ok": True, "tab": args.tab_id}
    try:
        ok = bool(_rc_require("SelectTab", {"TabId": args.tab_id}, args.project, _NEEDS_UI))
        body["ok"] = ok
        if not ok:
            body["error"] = (f"no tab '{args.tab_id}' on a live CommonUI tab list "
                             "(is PIE running and the menu open?)")
    except AgentError as exc:
        body = _err(exc)
    _capture("tab", {"tab": args.tab_id}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


def _nav(args) -> int:
    """Move UI focus / activate through Slate (up|down|left|right|accept|back) -- the path
    menus actually use, distinct from game input."""
    t0 = time.monotonic()
    body: dict = {"ok": True, "direction": args.direction}
    try:
        body["handled"] = bool(_rc_require("NavigateUI", {"Direction": args.direction},
                                           args.project, _NEEDS_UI))
    except AgentError as exc:
        body = _err(exc)
    _capture("nav", {"direction": args.direction}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


def _read_ui(args) -> int:
    t0 = time.monotonic()
    body: dict = {"ok": True}
    try:
        body["ui"] = _rc_require("DumpViewportUI", {}, args.project, _NEEDS_UI)
    except AgentError as exc:
        body = _err(exc)
    _capture("read-ui", {}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


def _stat(args) -> int:
    """`uap stat <group>`: one stat group from the plugin, parsed. Groups: unit, fps, gpu, draw, rhi."""
    t0 = time.monotonic()
    group = args.group.lower()
    body: dict = {"ok": True, "group": group}
    try:
        raw = _rc_call("GetStatGroupText", {"GroupName": group}, args.project)
        text = raw if isinstance(raw, str) else str(raw or "")
        body["raw"] = text
        if group == "rhi":
            body["rhi"] = _parse_rhi(text)
            if not text:
                body["ok"] = False
                body["error"] = ("empty answer: this plugin copy has no 'rhi' stat group "
                                 "(rebuild the editor against a current uap)")
        elif not text:
            body["ok"] = False
            body["error"] = f"unknown stat group {group!r} (supported: unit, fps, gpu, draw, rhi)"
        else:
            body["parsed"] = _parse_perf(text if group != "fps" else "", text if group == "fps" else "")
    except AgentError as exc:
        body = _err(exc)
    _capture("stat", {"group": group}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


def _screenshot_body(file: str, exists: bool) -> dict:
    """Build the screenshot result. A missing file after the poll window is a hard FAIL
    with a concrete reason -- not a silent ok:true/exists:false (which reads like a
    transient and let false positives through)."""
    if exists:
        return {"ok": True, "exists": True, "path": file}
    return {
        "ok": False, "exists": False, "path": file,
        "error": ("screenshot not written: the editor never produced the file. In PIE that means "
                  "no frame rendered (check `uap sample` hz); with no PIE the level viewport is "
                  "captured by `CaptureLevelViewport`, so this plugin copy is probably older than "
                  "this CLI: sync and rebuild the project (Restart-Editor.ps1). If the path was "
                  "relative, pass an ABSOLUTE .png path."),
    }


_MAX_FRAMES = 60


def _add_level_pose_args(p) -> None:
    """The level-viewport pose flags shared by `screenshot` and `viewport pose`."""
    p.add_argument("--pane", default=None,
                   help="level viewport pane: omitted/auto = the ACTIVE pane if perspective, else the "
                        "first perspective one; active; first-perspective (the pane Python "
                        "set_level_viewport_camera_info moves); or a pane key / unique suffix (Viewport1)")
    p.add_argument("--location", default=None, help="camera location X,Y,Z (cm)")
    p.add_argument("--rotation", default=None,
                   help="camera rotation PITCH,YAW,ROLL in degrees (NOT unreal.Rotator order)")
    p.add_argument("--look-at", dest="look_at", default=None,
                   help="aim the camera at world X,Y,Z from --location (or the current location)")
    p.add_argument("--fov", type=float, default=None, help="horizontal field of view, degrees")
    p.add_argument("--draw-frames", dest="draw_frames", type=int, default=None,
                   help="frames to draw before the readback (default 3; 1..30)")


def _window_frame_paths(file: str, frames: int) -> list[str]:
    """`shot.png` for one frame; `shot_f01.png`..`shot_fNN.png` for a burst."""
    if frames <= 1:
        return [file]
    stem, ext = os.path.splitext(file)
    ext = ext or ".png"
    width = max(2, len(str(frames)))
    return [f"{stem}_f{i:0{width}d}{ext}" for i in range(1, frames + 1)]


def _report_for_attach(agent: str | None):
    """The report to attach a capture to: this agent's own. Returns (session|None, refusal|None).

    Stricter than the editor path on purpose: a tokenless capture never drops frames into a
    report that belongs to a TOKENED agent. Two-client tests are exactly when several agents
    are working."""
    mine = _agent_token(agent)
    try:
        rec = sess.get_active_owner(mine) if mine else None
        if not mine:
            rec = next((r for r in sess.list_active_slots() if not (r.get("agent") or "").strip()),
                       None)
    except sess.ReportAmbiguous:
        rec = None
    if rec is None:
        others = [r for r in sess.list_active_slots() if (r.get("agent") or "").strip()]
        if not mine and others:
            held = others[0].get("agent")
            return None, (f"not attached: the open report belongs to agent {held!r} and this "
                          f"capture has no --agent token. Pass --agent <your-token>; the image "
                          f"files are still written.")
        return None, None
    run = pathlib.Path(rec["run_dir"])
    if not (run / "data.json").exists():
        return None, None
    return sess.ReportSession.load(run), None


def _window_screenshot(args) -> int:
    """`uap screenshot <file> --window <sel>`: capture a standalone game client's window from
    the OS side (PrintWindow), stamp its source, refuse a blank frame, attach to the report.
    Touches no editor -- see window_capture.py for why this exists."""
    from unreal_agent_player import window_capture as wc

    t0 = time.monotonic()
    frames = getattr(args, "frames", None)
    frames = 1 if frames is None else int(frames)
    interval_ms = getattr(args, "interval_ms", None)
    interval_ms = 500 if interval_ms is None else int(interval_ms)
    call_args = {"file": args.file, "window": args.window, "frames": frames,
                 "interval_ms": interval_ms}
    body: dict = {"ok": False, "window": args.window}

    def _done(b: dict) -> int:
        s, _ = _report_for_attach(getattr(args, "agent", None))
        if s is not None:
            try:
                s.add_tool_call("screenshot", call_args, ok=bool(b.get("ok")),
                                ms=int((time.monotonic() - t0) * 1000), error=b.get("error"))
            except Exception:
                pass
        _emit(b)
        return 0 if b.get("ok") else 1

    if not os.path.isabs(args.file):
        body["error"] = f"pass an ABSOLUTE path for the image, got {args.file!r}"
        return _done(body)
    imaging.set_png_mode(bool(getattr(args, "png", False)))
    args.file = imaging.resolve_target(args.file, imaging.PNG_MODE)
    if frames < 1 or frames > _MAX_FRAMES:
        body["error"] = f"--frames must be 1..{_MAX_FRAMES}, got {frames}"
        return _done(body)
    if interval_ms < 0:
        body["error"] = f"--interval-ms must be >= 0, got {interval_ms}"
        return _done(body)

    try:
        cands = wc.list_candidates()
        target, matched_by = wc.select(cands, args.window)
    except wc.SelectError as exc:
        body["error"] = str(exc)
        body["candidates"] = [c.summary() for c in exc.candidates]
        return _done(body)
    except wc.CaptureError as exc:
        body["error"] = str(exc)
        return _done(body)

    # Grab every frame FIRST and encode afterwards, so PNG encoding (~100 ms a frame) does not
    # stretch the interval -- a motion burst is only evidence if its spacing is what was asked.
    raw: list[tuple[int, int, bytes, datetime_cls, int]] = []
    start = time.monotonic()
    try:
        for i in range(frames):
            due = start + i * interval_ms / 1000.0
            delay = due - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            at = datetime_cls.now(timezone.utc).astimezone()
            off = int((time.monotonic() - start) * 1000)
            w, h, px = wc.capture_bgra(target.hwnd)
            raw.append((w, h, px, at, off))
    except wc.CaptureError as exc:
        body["error"] = f"{exc} (after {len(raw)} of {frames} frame(s))"
        body["target"] = target.summary()
        return _done(body)

    paths = _window_frame_paths(args.file, frames)
    out_frames = []
    blank_frames = []
    prev = None
    for i, ((w, h, px, at, off), path) in enumerate(zip(raw, paths), start=1):
        stats = wc.image_stats(w, h, px)
        stamp = wc.make_stamp(target, matched_by=matched_by, selector=args.window,
                              width=w, height=h, frame=i, frames=frames, offset_ms=off,
                              captured_at=at)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        if imaging.is_jpeg_path(path):
            imaging.bgra_to_jpeg(w, h, px, path)
        else:
            with open(path, "wb") as fh:
                fh.write(wc.bgra_to_png(w, h, px))
        row = {"path": path, "frame": i, "offset_ms": off, "size": [w, h],
               "blank": stats["blank"], "stats": stats, "source": stamp}
        if stats["blank"]:
            row["reason"] = stats.get("reason")
            blank_frames.append(i)
        if prev is not None and prev[0] == w and prev[1] == h:
            row["changed_from_previous"] = wc.frame_difference(w, h, prev[2], px)
        prev = (w, h, px)
        out_frames.append(row)

    body.update({"target": target.summary(), "matched_by": matched_by,
                 "provenance": target.info.get("project"),
                 "source": wc.describe_source(out_frames[0]["source"]),
                 "frames": out_frames, "path": out_frames[0]["path"],
                 "exists": True})
    if frames > 1:
        diffs = [f["changed_from_previous"] for f in out_frames if "changed_from_previous" in f]
        body["motion"] = {"max_changed": max(diffs) if diffs else None,
                          "identical_pairs": sum(1 for d in diffs if d == 0.0)}
        if diffs and max(diffs) == 0.0:
            body["warning"] = ("every frame in the burst is IDENTICAL -- no motion was captured. "
                               "If you meant to show animation, the client may be paused, "
                               "frozen or not rendering.")
    if frames > 1:
        offs = [f["offset_ms"] for f in out_frames]
        gaps = sorted(b - a for a, b in itertools.pairwise(offs))
        achieved = gaps[len(gaps) // 2]
        body["requested_interval_ms"] = interval_ms
        body["achieved_interval_ms"] = achieved
        if achieved > interval_ms * 1.25 and achieved - interval_ms > 10:
            body["warning_interval"] = (
                f"achieved interval {achieved} ms > requested {interval_ms} ms: capturing one "
                f"frame of this window takes longer than the interval, so the burst cannot keep "
                f"the pace. Raise --interval-ms or shrink the window. Spacing is in "
                f"frames[].offset_ms, not file mtimes.")
    if not target.info.get("project"):
        body["warning_provenance"] = (
            "could not tell which project this window belongs to (no .uproject on its command "
            "line), so these frames are attached but do NOT count as pass proof.")

    # Attach every non-blank frame; a blank frame is never proof of anything.
    s, refusal = _report_for_attach(getattr(args, "agent", None))
    attached = []
    if refusal:
        body["report"] = refusal
    elif s is not None:
        for row in out_frames:
            if row["blank"]:
                continue
            cap = args.caption or ""
            if frames > 1:
                cap = f"{cap} (frame {row['frame']}/{frames}, +{row['offset_ms']} ms)".strip()
            rel = s.add_screenshot(row["path"], cap, provenance=target.info.get("project"),
                                   source=row["source"], keep_png=imaging.PNG_MODE)
            if rel:
                attached.append(rel)
        body["attached"] = attached

    if blank_frames:
        body["ok"] = False
        body["blank_frames"] = blank_frames
        body["error"] = (
            f"BLANK capture: frame(s) {blank_frames} of {frames} came back black or one flat "
            f"colour ({out_frames[blank_frames[0] - 1].get('reason')}), so they were NOT attached "
            f"as proof. The window may be minimised, still loading, or not presenting frames. "
            f"Look at the file, fix the cause, and capture again.")
    else:
        body["ok"] = True
    return _done(body)


def _csv_floats(text: str, n: int, what: str) -> list[float]:
    try:
        vals = [float(p) for p in str(text).replace(";", ",").split(",")]
    except ValueError:
        vals = []
    if len(vals) != n:
        raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                         f"{what} must be {n} comma-separated numbers, got {text!r}",
                         recoverable=False)
    return vals


def _level_pose_json(args) -> dict:
    """The level-viewport pose request the plugin takes (see CaptureLevelViewport).

    Rotation is PITCH,YAW,ROLL in degrees. NOT `unreal.Rotator(a, b, c)`, whose positional order
    is (roll, pitch, yaw) -- that mix-up aimed a whole pose set at the sky (17tm466ft2k)."""
    req: dict = {}
    if getattr(args, "location", None):
        req["location"] = _csv_floats(args.location, 3, "--location")
    if getattr(args, "rotation", None):
        req["rotation"] = _csv_floats(args.rotation, 3, "--rotation")
    if getattr(args, "look_at", None):
        req["look_at"] = _csv_floats(args.look_at, 3, "--look-at")
    if getattr(args, "rotation", None) and getattr(args, "look_at", None):
        raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                         "--rotation and --look-at both set the camera direction; pass one",
                         recoverable=False)
    if getattr(args, "fov", None) is not None:
        req["fov"] = float(args.fov)
    if getattr(args, "pane", None):
        req["pane"] = args.pane
    if getattr(args, "draw_frames", None):
        req["frames"] = int(args.draw_frames)
    return req


def _wants_level_viewport(args) -> bool:
    return bool(getattr(args, "editor", False) or getattr(args, "pane", None)
                or getattr(args, "location", None) or getattr(args, "rotation", None)
                or getattr(args, "look_at", None) or getattr(args, "fov", None) is not None)


def _screenshot_level_viewport(args, out_path: str) -> dict:
    """Capture the LEVEL EDITOR viewport (no PIE needed, no focus needed).

    The plugin draws the pane itself and reads the pixels back in one call, so nothing waits for
    a frame an idle or unfocused editor never renders. The pose (if any) is applied, read back and
    captured on ONE pane inside that single call -- never as two calls an active-pane change could
    split (17tm466fv84)."""
    pose = _level_pose_json(args)
    body = _rc_json("CaptureLevelViewport",
                    {"Filename": out_path, "PoseJson": json.dumps(pose) if pose else ""},
                    args.project,
                    needs="capturing the LEVEL EDITOR viewport with no PIE (the plugin draws the "
                          "pane itself; an older plugin only queues a frame an idle editor never renders)")
    body["path"] = body.get("path") or out_path
    body["exists"] = bool(body.get("ok")) and os.path.exists(out_path)
    if body.get("ok") and not body["exists"]:
        body["ok"] = False
        body["error"] = f"plugin reported ok but {out_path} does not exist"
    return body


_LIGHT_CLASSES = ("DirectionalLight", "SkyLight", "SkyAtmosphere", "PostProcessVolume",
                  "ExponentialHeightFog")


def _blank_scene_diagnosis(project: str | None) -> str | None:
    """Count light/sky actors in the world the editor shows; say so when there are none.

    A lit world with no DirectionalLight/SkyLight/SkyAtmosphere/PostProcessVolume/fog renders
    black while unlit UI still draws (a map opened alone whose light lives in the hub/persistent
    level). One exec call, no timers. None when the world cannot be read."""
    code = ("import unreal, json\n"
            "_n = {}\n"
            f"for _c in {list(_LIGHT_CLASSES)!r}:\n"
            "    _k = getattr(unreal, _c, None)\n"
            "    _n[_c] = len(unreal.GameplayStatics.get_all_actors_of_class("
            "unreal.EditorLevelLibrary.get_editor_world(), _k)) if _k else -1\n"
            "_uap_out = json.dumps(_n)\n")
    try:
        raw = PythonRemoteExecClient(node_project_substr=(project or "")).eval_quiet(code)
        counts = json.loads(raw)
    except (AgentError, ValueError, TypeError):
        return None
    if not isinstance(counts, dict):
        return None
    shown = ", ".join(f"{k}={v}" for k, v in counts.items())
    if all(v == 0 for v in counts.values()):
        return ("DIAGNOSIS: map has 0 light/sky actors (" + shown + "): its light lives elsewhere. "
                "Open its persistent/hub level instead of this map alone.")
    return "DIAGNOSIS: light/sky actor counts: " + shown + " (the map has some, so look at the 2-window case)."


def _refuse_blank_frame(body: dict, file: str, allow_blank: bool, project: str | None = None) -> dict:
    """A PIE capture that is all black / one flat colour is NOT a screenshot [17tm466zztw].

    The engine rendered that frame (an OS PrintWindow of the same window was black too), so it is
    the game view that is blank, not the capture. It used to come back `ok:true, exists:true` and
    read as proof. Now the file is moved aside (`<name>.BLANK.png`) so the path the caller asked
    for never holds an untrustworthy picture, and the answer says why. `--allow-blank` keeps it
    (a deliberate fade-to-black test), flagged `blank:true`."""
    from unreal_agent_player.png_stats import png_blank_stats
    stats = png_blank_stats(file)
    body["blank_check"] = {k: v for k, v in stats.items() if k != "blank"}
    body["blank"] = stats.get("blank")
    if stats.get("blank") is not True:
        return body
    if allow_blank:
        body["warning"] = ("BLANK FRAME kept because of --allow-blank: " + str(stats.get("reason"))
                           + ". It is not proof of anything.")
        return body
    stem, ext = os.path.splitext(file)
    kept = f"{stem}.BLANK{ext or '.png'}"
    try:
        os.replace(file, kept)
        body["blank_file"] = kept
    except OSError:
        pass
    body["ok"] = False
    body["exists"] = False
    body["error"] = (f"BLANK frame refused: {stats.get('reason')}. The game view rendered blank (the "
                     "capture itself worked), so this is not a screenshot of the feature under "
                     "test. Do not treat it as proof. Known cause: a lit scene renders black in a "
                     "PIE session with 2+ game windows until dynamic shadows are off "
                     "(docs/known-issues.md #50). The rejected image is kept at blank_file; "
                     "`--allow-blank` returns it anyway.")
    diag = _blank_scene_diagnosis(project)
    if diag:
        body["diagnosis"] = diag
        body["error"] += " " + diag
    return body


def _editor_project_dir(project: str | None) -> str | None:
    """The project directory of the editor matching `project` (via exec), or None."""
    code = "import unreal\n_uap_out = unreal.Paths.project_dir()\n"
    try:
        d = PythonRemoteExecClient(node_project_substr=(project or "")).eval_quiet(code)
    except AgentError:
        return None
    return d.strip() if isinstance(d, str) and d.strip() else None


def _screenshot_out_path(file: str, project: str | None, agent: str | None) -> str:
    """Absolute path the screenshot is written to.

    An absolute `file` is returned unchanged. A RELATIVE one lands in
    `<project>/Saved/AgentWork/shots/<agent>/<file>` so loose PNGs stop piling up in the project
    root (stray-files rule, ClickUp 17tm467dk6t). If the editor's project dir cannot be read, the
    old behaviour (relative to this process's cwd) is kept."""
    if os.path.isabs(file):
        return os.path.abspath(file)
    pdir = _editor_project_dir(project)
    if not pdir:
        return os.path.abspath(file)
    who = re.sub(r"[^A-Za-z0-9._-]", "_", _agent_token(agent)) or "shared"
    out = os.path.abspath(os.path.join(pdir, "Saved", "AgentWork", "shots", who, file))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    return out


def _screenshot(args) -> int:
    if getattr(args, "window", None):
        return _window_screenshot(args)
    t0 = time.monotonic()
    try:
        # The ENGINE writes this file relative to ITS working directory, while this process polls
        # relative to ITS OWN: a relative path is checked in the wrong place and reads as "no
        # frame rendered" (ClickUp 17tm466ft2k, Prom report). Always hand the engine an absolute path.
        args.file = _screenshot_out_path(args.file, args.project, getattr(args, "agent", None))
        imaging.set_png_mode(bool(getattr(args, "png", False)))
        final_file = imaging.resolve_target(args.file, imaging.PNG_MODE)
        # The engine writes a PNG; it is encoded to JPEG here once the frame is judged non-blank.
        args.file = imaging.raw_png_path(final_file) if imaging.is_jpeg_path(final_file) else final_file
        head_info = None
        if getattr(args, "head_at", None) or getattr(args, "head", False):
            head_info = _screenshot_head(args)
        level = _wants_level_viewport(args)
        if not level:
            # No flags: PIE -> the PIE game viewport (unchanged). No PIE -> the level viewport,
            # because the PIE path would have queued a frame the idle editor never draws.
            try:
                level = not bool(_rc_call("IsInPIE", {}, args.project))
            except AgentError:
                level = False
        if level:
            body = _screenshot_level_viewport(args, args.file)
        else:
            if _client_tag() == "all":
                raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                                 "--client all makes no sense for a screenshot: it is one image. "
                                 "Name one client (--client 0 / 1; `uap input clients` lists them).")
            sent = _rc_require("CaptureViewportWithUI", {"Filename": args.file}, args.project,
                               "capturing the viewport WITH its UMG/Slate UI")
            if _client_tag() and sent is False:
                # The plugin refuses a client that does not exist (or has no viewport) rather
                # than hand back another client's view; its log line names the clients.
                raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                                 f"the plugin refused to capture client {_client_tag()!r} (no such "
                                 f"PIE client, or it has no game viewport). `uap input clients` "
                                 f"lists the clients; the editor log names the reason.")
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not os.path.exists(args.file):
                time.sleep(0.25)
            body = _screenshot_body(args.file, os.path.exists(args.file))
            if body.get("exists"):
                body = _refuse_blank_frame(body, args.file, bool(getattr(args, "allow_blank", False)), args.project)
        if body.get("exists") and body.get("ok") and args.file != final_file:
            body = imaging.finish_jpeg(body, args.file, final_file)
            args.file = body["path"]
        body["caption"] = args.caption
        if head_info:
            body["head_pose"] = head_info
        if body.get("exists"):
            # Stamp which editor this shot came from, so report finish can reject a pass whose
            # proof is a screenshot of a DIFFERENT editor.
            body["provenance"] = _exec_project_name(args.project)
    except AgentError as exc:
        body = _err(exc)
    _capture("screenshot", {"file": args.file}, body, int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body["ok"] else 1


def _viewport(args) -> int:
    """`uap viewport pose ...`: set (and always read back) the LEVEL EDITOR viewport pose, on the
    SAME pane `uap screenshot` captures. `unreal.get_editor_subsystem(UnrealEditorSubsystem)
    .set_level_viewport_camera_info` moves the FIRST PERSPECTIVE pane while a capture takes the
    ACTIVE one, so in a multi-pane layout the two silently disagree (17tm466fv84)."""
    t0 = time.monotonic()
    try:
        pose = _level_pose_json(args)
        body = _rc_json("LevelViewportPose", {"PoseJson": json.dumps(pose) if pose else ""},
                        args.project, needs="reading/setting the LEVEL EDITOR viewport pose")
    except AgentError as exc:
        body = _err(exc)
    _capture("viewport", {k: v for k, v in vars(args).items() if k not in ("func",)}, body,
             int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


# --- level: the SAFE way to change the open level --------------------------------------------
#
# `ULevelEditorSubsystem.load_level` (and load_map / new_level ...) called from editor Python runs the
# whole map load, GC included, NESTED INSIDE a live Python frame. Whatever that frame holds -- locals,
# temporaries, wrappers of the outgoing world -- is rooted by FPyReferenceCollector while the old world
# is torn down. It has killed the SHARED editor repeatedly: "World Memory Leaks: 1 leaks objects and
# packages" (EditorServer.cpp:1938) and, 2026-11-13, "Assertion failed: IsValidLowLevel()
# [Obj.cpp:1312]" from the GC inside Map_Load with python311 frames on the stack. [ClickUp 86akezbrp]
# `uap level open` hands the load to the plugin, which runs it from the editor's own ticker, outside any
# Python frame, after sweeping the remote-exec globals and Python's garbage.

_NEEDS_LEVEL = ("changing the open level SAFELY (the alternative, load_level from Python, has "
                "killed the shared editor)")

# The Python spellings of "swap the open level". Matched on the code an `exec` / `exec-file` is about
# to run; `--unsafe-level-load` is the deliberate override.
_EXEC_LEVEL_LOAD_RE = re.compile(
    r"\b(load_level|load_map|open_level|new_level|new_level_from_template|new_blank_map|"
    r"new_map_from_template|LoadLevel|LoadMap|OpenLevel|NewLevel|NewBlankMap)\b")


# Console / Python spellings of a map change or server travel. `open <map>` and `servertravel` run
# through execute_console_command against whichever world exec resolved, and in a multi-client PIE
# that asserted the editor (CRASH-64FF6CF8). Matched inside string literals on purpose: the console
# command is text.
_EXEC_TRAVEL_RE = re.compile(
    r"(?i)(?:[\"'`]\s*(?:open|servertravel|clienttravel|travel)\s+\S|"
    r"\b(?:server_travel|client_travel|seamless_travel|open_level_by_soft_object_ptr)\b|"
    r"\b(?:ServerTravel|ClientTravel|SeamlessTravel|OpenLevelBySoftObjectPtr)\b)")


# Creating a level from Python tears the current world down the same nested way load_level does.
# 2026-12-15 an exec-file `new_level` crashed the shared editor ("World Memory Leaks: 1 leaks objects
# and packages"), because exec-file only warned. [ClickUp 17tm467fq2x]
_EXEC_NEW_LEVEL_RE = re.compile(
    r"\b(new_level|new_level_from_template|new_blank_map|new_map_from_template|"
    r"NewLevel|NewLevelFromTemplate|NewBlankMap|NewMapFromTemplate)\b")
_NEW_LEVEL_REFUSAL_PREFIX = "refusing: this Python creates a level with"


def _exec_new_level_refusal(code: str) -> str | None:
    """Refusal for Python that creates a level (EditorLevelLibrary.new_level, LevelEditorSubsystem
    .new_level / new_level_from_template ...), or None. Refused in exec-file too; only
    --unsafe-level-load overrides."""
    m = _EXEC_NEW_LEVEL_RE.search(code or "")
    if not m:
        return None
    return (f"{_NEW_LEVEL_REFUSAL_PREFIX} `{m.group(1)}`. Creating a level from editor Python (exec "
            "AND exec-file) tears the current world down inside a Python frame and crashed the SHARED "
            "editor on 2026-12-15 (World Memory Leaks, ClickUp 17tm467fq2x). Open an existing map "
            "with `uap level open <map>`, or build in a scratch map: duplicate a template map asset "
            "into Content/Developers/_AgentScratch/<token>/ (AssetTools.duplicate_asset), "
            "`uap level open` it, and build into that. Override only on a throwaway editor with "
            "--unsafe-level-load. The script was NOT run.")


def _exec_level_load_refusal(code: str) -> str | None:
    """The refusal for Python that swaps the editor level, or None. A level swap from Python is the
    crash this verb exists to end, so it is refused BY DEFAULT -- a doc agents may not read does not
    stop the next one."""
    m = _EXEC_LEVEL_LOAD_RE.search(code or "")
    if not m:
        return None
    return (f"refusing: this Python calls `{m.group(1)}`. Swapping the open level from editor "
            "Python runs the map load nested inside a Python frame and has killed the SHARED editor "
            "(World Memory Leaks / IsValidLowLevel, ClickUp 86akezbrp). Use `uap level open <map>` "
            "instead -- it loads outside Python, refuses during PIE and on a dirty map, and reads "
            "the result back. Override only on a throwaway editor with --unsafe-level-load. "
            "The script was NOT run.")


# Property / transform / attach WRITES on a live PIE object. A Python `set_editor_property` fires
# PostEditChange on the PIE component; on a camera/scene component that runs RerunConstructionScripts
# on the owning PIE actor, and with items attached the engine asserts
# (AttachedActor->ParentComponent->GetOwner()==this) -> SHARED EDITOR CRASH 0BD72FF1, 2026-11-23.
_EXEC_PIE_WRITE_RE = re.compile(
    r"\b(set_editor_propert(?:y|ies)|set_relative_(?:location|rotation|scale3d|transform)|"
    r"set_world_\w+|set_actor_(?:location|rotation|transform|scale3d)\w*|k2_set_\w+|"
    r"(?:k2_)?attach_to_(?:component|actor)|rerun_construction_scripts)\s*\(")
# Code that itself resolves a PIE world (no --client needed to be aimed at one).
_EXEC_PIE_WORLD_RE = re.compile(r"UEDPIE_|\bget_game_world\b|\b_uap_world\b|\bpie_world\b|\bclient_world\b")

_PIE_WRITE_SAFE = ("`uap input` (in-engine input injection), `uap xr pose` (HMD/controller pose), "
                   "or a dev console command (`uap rc ExecuteConsoleCommand Command=<cmd>`) that the game owns")


# Scripts that may run property/transform writes against PIE from `uap exec-file`, matched by the
# END of their path (forward slashes, lower case). Grip View's editor half is the one entry: it writes
# only to the VR pawn it possessed, actors it summoned itself, the match clock and the pawn's
# movement mode, and has no set_editor_property on a scene component (the CRASH-0BD72FF1 trigger).
# Add a project script with $UAP_PIE_WRITE_ALLOW (os.pathsep-separated path suffixes), not by
# editing this tuple. An allowlisted script is STILL refused attach_* / rerun_construction_scripts.
_PIE_WRITE_ALLOWLIST = ("/scripts/gripview/gv_rig.py",)
_EXEC_PIE_ATTACH_RE = re.compile(r"\b((?:k2_)?attach_to_(?:component|actor)|rerun_construction_scripts)\s*\(")


def _pie_write_allowlisted(path: str | None) -> bool:
    """True when `path` (an exec-file script) ends with an allowlisted suffix."""
    if not path:
        return False
    norm = os.path.abspath(path).replace("\\", "/").lower()
    extra = [e.strip().replace("\\", "/").lower()
             for e in os.environ.get("UAP_PIE_WRITE_ALLOW", "").split(os.pathsep) if e.strip()]
    return any(norm.endswith(sfx) for sfx in (*_PIE_WRITE_ALLOWLIST, *extra))


# The guard above only saw the text it was handed. A staging script that keeps the PIE marker
# (`get_game_world`, `UEDPIE_`) in one file and the teleports (`set_actor_location`) in another,
# joined by an import / exec(open(..)) / run_path, slipped through (verify job a7612d5d, 2026-12-07).
# Scan the local source the script pulls in as well, so a split script is judged as one.
_INCLUDE_IMPORT_RE = re.compile(r"^[ \t]*(?:from[ \t]+([.\w]+)[ \t]+import[ \t]+([\w, \t*]+)|import[ \t]+([\w., \t]+))",
                                re.MULTILINE)
_INCLUDE_PYFILE_RE = re.compile(r"""["']([^"'\r\n]+?\.py)["']""")
_INCLUDE_IMPORT_MODULE_RE = re.compile(r"""import_module\(\s*["']([.\w]+)["']""")
_INCLUDE_SYSPATH_RE = re.compile(r"""sys\.path\.(?:insert|append)\((?:[^,()]+,)?\s*r?["']([^"'\r\n]+)["']""")
_INCLUDE_MAX_FILES = 24
_INCLUDE_MAX_BYTES = 2_000_000


def _exec_included_source(code: str, script_path: str | None = None) -> str:
    """`_exec_included_chunks` joined, for the guards that only search the text."""
    return "\n".join(_exec_included_chunks(code, script_path))


def _exec_included_chunks(code: str, script_path: str | None = None) -> list[str]:
    """Source of the local .py files `code` imports or exec()s, followed recursively (bounded).

    Search roots: the script's directory, the working directory and literal `sys.path.insert/append`
    paths. Only files that exist are read; stdlib / site-packages never match, so they are skipped.
    """
    roots: list[str] = []
    if script_path:
        roots.append(os.path.dirname(os.path.abspath(script_path)))
    roots.append(os.getcwd())
    seen: set[str] = set()
    chunks: list[str] = []
    total = 0

    def _find(rel: str, base: str, roots_: list[str]) -> str | None:
        rel = rel.replace("\\", "/")
        cands = [rel] if os.path.isabs(rel) else [os.path.join(r, rel) for r in (base, *roots_)]
        for c in cands:
            c = os.path.abspath(c)
            if os.path.isfile(c):
                return c
        return None

    def _module_files(mod: str, base: str, roots_: list[str]) -> list[str]:
        dots = len(mod) - len(mod.lstrip("."))
        parts = [x for x in mod.lstrip(".").split(".") if x]
        found: list[str] = []
        search = [base] if dots else roots_
        for r in search:
            if dots > 1:
                r = os.path.normpath(os.path.join(r, *[".."] * (dots - 1)))
            for sub in (os.path.join(r, *parts) + ".py", os.path.join(r, *parts, "__init__.py")):
                if parts and os.path.isfile(sub):
                    found.append(sub)
        return found

    def _walk(text: str, base: str, roots_: list[str], depth: int) -> None:
        nonlocal total
        if depth > 6:
            return
        extra = [m.group(1) for m in _INCLUDE_SYSPATH_RE.finditer(text)]
        roots2 = [*roots_, *[e if os.path.isabs(e) else os.path.join(base, e) for e in extra]]
        paths: list[str] = []
        for m in _INCLUDE_IMPORT_RE.finditer(text):
            if m.group(1):
                mods = [m.group(1)]
                if m.group(1).strip(".") == "":      # `from . import a, b`: the names are modules
                    mods = [m.group(1) + n.strip() for n in m.group(2).split(",") if n.strip() != "*"]
                else:
                    mods += [m.group(1).rstrip(".") + "." + n.strip() for n in m.group(2).split(",")
                             if n.strip() not in ("", "*")]
            else:
                mods = [x.strip().split(" as ")[0].strip() for x in m.group(3).split(",")]
            for mod in mods:
                if mod:
                    paths += _module_files(mod, base, roots2)
        for m in _INCLUDE_IMPORT_MODULE_RE.finditer(text):
            paths += _module_files(m.group(1), base, roots2)
        for m in _INCLUDE_PYFILE_RE.finditer(text):
            f = _find(m.group(1), base, roots2)
            if f:
                paths.append(f)
        for f in paths:
            f = os.path.abspath(f)
            if f in seen or len(seen) >= _INCLUDE_MAX_FILES:
                continue
            seen.add(f)
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    src = fh.read()
            except OSError:
                continue
            total += len(src)
            if total > _INCLUDE_MAX_BYTES:
                return
            chunks.append(src)
            _walk(src, os.path.dirname(f), roots2, depth + 1)

    _walk(code or "", roots[0], roots, 0)
    return chunks


def _exec_pie_write_refusal(code: str, client_tag: str = "", allowlisted: bool = False,
                            included: str = "") -> str | None:
    """Refusal for Python that WRITES properties/transforms/attachments while aimed at a PIE world
    (any --client exec, or code that resolves a UEDPIE_ world), or None. Reads (get_*) pass.
    `allowlisted` (an exec-file script on the allowlist) narrows it to attach / rebuild calls.
    `included` is the source of local files the script imports / exec()s, scanned with it."""
    full = (code or "") + ("\n" + included if included else "")
    m = (_EXEC_PIE_ATTACH_RE if allowlisted else _EXEC_PIE_WRITE_RE).search(full)
    if not m:
        return None
    if not (client_tag or _EXEC_PIE_WORLD_RE.search(full)):
        return None
    return (f"refusing: this Python calls `{m.group(1)}(` while targeting a live PIE world. A write "
            "on a PIE component fires PostEditChange -> RerunConstructionScripts on the PIE actor "
            "and asserted the SHARED editor with attached items (CRASH-0BD72FF1, 2026-11-23). "
            f"Use {_PIE_WRITE_SAFE} instead; reads (get_*) stay allowed. "
            "Override only for a rare, understood case with --allow-pie-writes. "
            "The script was NOT run.")


# ANY `NavigationSystemV1.<static>(` call from Python while PIE is live ensures, whatever the
# arguments. Engine PlayLevel.cpp:2296: UEditorEngine::OnScriptExecutionStart calls
# GetWorldFromContextObject on the object ProcessEvent runs on (the class default object for a static),
# and UNavigationSystemV1::GetWorld ensures on its CDO (`!HasAnyFlags(RF_ClassDefaultObject)`,
# NavigationSystem.h:293) -> crash report + editor incident (2026-11-23, jobs e0072e28 / 022041e5).
# Passing a PIE world does NOT help. The no-world spelling is refused even with no PIE (always wrong).

_EXEC_NAV_NOWORLD_RE = re.compile(r"\bNavigationSystemV1\s*\.\s*[A-Za-z_]\w*\s*\(\s*(?:\)|None\b|,)")


def _exec_nav_cdo_refusal(code: str, project: str | None = None) -> str | None:
    """Refusal for `unreal.NavigationSystemV1.<static>(` while PIE is live (any arguments, also via an
    alias / getattr), or with an empty/None world at any time. Points at `unreal.SONavDevLibrary`."""
    m = _EXEC_NAV_STATIC_RE.search(code or "")
    if not m:
        if not _EXEC_NAV_ALIAS_RE.search(code or ""):
            return None
        fn = "<alias>"
    else:
        fn = m.group("fn")
    if m is None or not _EXEC_NAV_NOWORLD_RE.search(code or ""):
        try:
            if not _rc_call("IsInPIE", {}, project):
                return None
        except (AgentError, json.JSONDecodeError):
            return None  # editor unreachable: nothing to crash, the real call will report that
    return nav_refusal_message(fn)


# `MaterialEditingLibrary.get_material_property_input_node` on a property the material does not expose
# dereferences null in the native thunk: ACCESS_VIOLATION reading 0x0 in
# `UMaterialEditingLibrary::execGetMaterialPropertyInputNode` -> SHARED EDITOR CRASH 2026-11-29 22:41
# (UECC-Windows-DAA299E6..._0001) when an agent looped it over every MaterialProperty value.
_EXEC_MATPROP_CALL_RE = re.compile(r"\bget_material_property_input_node\s*\(")
_EXEC_MATPROP_LOOP_RE = re.compile(
    r"\bfor\b[^\n:]*\bMaterialProperty\b|\bdir\s*\(\s*(?:unreal\s*\.\s*)?MaterialProperty\b"
    r"|\bMaterialProperty\s*\.\s*__(?:members|dict)__"
    r"|\b(?:list|tuple|set|vars)\s*\(\s*(?:unreal\s*\.\s*)?MaterialProperty\b")


def _exec_matprop_loop_refusal(code: str) -> str | None:
    """Refusal for `get_material_property_input_node` driven by a loop over the MaterialProperty enum."""
    if not _EXEC_MATPROP_CALL_RE.search(code or "") or not _EXEC_MATPROP_LOOP_RE.search(code or ""):
        return None
    return ("refusing: `get_material_property_input_node` inside a loop over `MaterialProperty`. A "
            "property the material does not expose makes the native call dereference null "
            "(ACCESS_VIOLATION in execGetMaterialPropertyInputNode) and kills the SHARED editor "
            "(2026-11-29 22:41). Call it only for the specific properties this material is known to "
            "use (e.g. MP_BASE_COLOR, MP_NORMAL), one explicit call each. The script was NOT run.")


# What to call INSTEAD on a standalone -game client, per group of editor-only names [17tm467ju8a].
# {i} is the --instance selector the caller used.
_USE_GAME_STATE = ("read game state with `uap rc CallTestHelper Name=<Class::Function> --instance {i}` "
                   "(list: `uap helpers --instance {i}`), `uap read-ui --instance {i}` or "
                   "`uap log tail --instance {i}`; run a command in its world with "
                   "`uap console <command> --instance {i}`")
_USE_ACTORS = ("watch an actor with `uap sample start <actor> <property> --instance {i}`, move one "
               "with `uap actor teleport <actor> ... --instance {i}`, or call a test helper with "
               "`uap rc CallTestHelper`")
_USE_ASSETS = ("`unreal.load_asset(<path>)` to read an asset in the client; to edit or save one, run "
               "the script on the editor")
_USE_LEVEL = ("`uap console open <map> --instance {i}` to travel the client (`uap level` is editor "
              "only)")
_EDITOR_ONLY_USE_INSTEAD = {
    "EditorLevelLibrary": _USE_GAME_STATE,
    "UnrealEditorSubsystem": _USE_GAME_STATE,
    "EditorUtilitySubsystem": _USE_GAME_STATE,
    "EditorUtilityLibrary": _USE_GAME_STATE,
    "get_editor_subsystem": _USE_GAME_STATE,
    "EditorActorSubsystem": _USE_ACTORS,
    "EditorFilterLibrary": _USE_ACTORS,
    "LayersSubsystem": _USE_ACTORS,
    "LevelEditorSubsystem": _USE_LEVEL,
    "EditorLevelUtils": _USE_LEVEL,
    "EditorLoadingAndSavingUtils": _USE_LEVEL,
    "EditorAssetLibrary": _USE_ASSETS,
    "EditorStaticMeshLibrary": _USE_ASSETS,
    "StaticMeshEditorSubsystem": _USE_ASSETS,
    "SkeletalMeshEditorSubsystem": _USE_ASSETS,
    "AssetEditorSubsystem": _USE_ASSETS,
    "MaterialEditingLibrary": _USE_ASSETS,
}
_EXEC_EDITOR_ONLY_RE = re.compile(
    r"\b(" + "|".join(n for n in _EDITOR_ONLY_USE_INSTEAD if n != "get_editor_subsystem") + r")\b|"
    r"\b(get_editor_subsystem)\s*\(\s*(?!(?:unreal\s*\.\s*)?UAP)\w")


def _exec_editor_only_refusal(code: str, instance: str | None = None) -> str | None:
    """Refusal for editor-only Python modules aimed at a `-game` client [17tm466fbe0]. The classes
    exist there (WITH_EDITOR is true) so a getattr guard passes, but the call dereferences editor
    state that is absent and ends the client (EXCEPTION_ACCESS_VIOLATION in EvalString)."""
    m = _EXEC_EDITOR_ONLY_RE.search(code or "")
    if not m:
        return None
    name = m.group(1) or m.group(2)
    use = _EDITOR_ONLY_USE_INSTEAD[name].format(i=instance or "pid:<n>")
    return ("refusing: editor-only module `" + name + "` on a -game client crashes it "
            "(access violation in FPythonScriptPlugin::EvalString, 17tm466fbe0). Use instead: "
            + use + ". Or run this script on the editor (no --instance, or --instance editor). "
            "The script was NOT run.")


# The `py` console command runs Python in the process that receives it: the same crash, by a
# route that never passes through `uap exec` [17tm467ju8a].
_CONSOLE_PY_RE = re.compile(r"^\s*(?:defer\s+)?py\s+(?P<body>.+)$", re.IGNORECASE | re.DOTALL)
_CONSOLE_PY_FILE_RE = re.compile(r'^(?:"(?P<quoted>[^"]+\.py)"|(?P<bare>\S+\.py))(?:\s|$)',
                                 re.IGNORECASE)


def _game_console_py_refusal(command: str, instance: str | None) -> str | None:
    """Refusal for a `py <code|file.py>` console command naming editor-only modules, when the
    resolved --instance target is a standalone -game client. A .py file the CLI cannot read (a
    path only the engine can resolve) is not scanned."""
    tgt = _RC_TARGET[0]
    m = _CONSOLE_PY_RE.match(command or "")
    if not m or not (tgt and tgt.get("role") == "game"):
        return None
    source = m.group("body").strip()
    script = None
    fm = _CONSOLE_PY_FILE_RE.match(source)
    if fm:
        path = fm.group("quoted") or fm.group("bare")
        if os.path.isfile(path):
            script = path
            with open(path, encoding="utf-8", errors="replace") as fh:
                source = fh.read()
    included = _exec_included_source(source, script)
    refusal = _exec_editor_only_refusal(source + "\n" + (included or ""), instance)
    return refusal and refusal.replace("The script was NOT run.", "The command was NOT sent.")


def _exec_travel_refusal(code: str) -> str | None:
    """Refusal for `open <map>` / `servertravel` console commands and their Python spellings."""
    tm = _EXEC_TRAVEL_RE.search(code or "")
    if not tm:
        return None
    return ("refusing: this Python runs a level open / travel (`" + tm.group(0).strip() + "`). "
            "`open <map>` / `servertravel` from editor Python lands in whichever PIE world exec "
            "resolved and killed the SHARED editor in a multi-client PIE (CRASH-64FF6CF8). Use "
            "`uap level open <map>` (editor level) or `uap pie` (PIE session) instead. "
            "Override only on a throwaway editor with --unsafe-level-load. "
            "The script was NOT run.")


def _net_emulation_refusal(text: str, project: str | None, *, scan: bool) -> str | None:
    """Refusal for a net-emulation console command (NetEmulation.Off, PktLag ...) sent while no
    PIE/game world is live: the engine asserts in HandleInvalidWorldContext and the SHARED editor
    dies (2026-11-15). `scan` searches inside Python text; otherwise `text` is the command."""
    from unreal_agent_player.tools import console as _console
    tgt = _RC_TARGET[0]
    if tgt and tgt.get("role") == "game":
        # A standalone -game client always has its game world and no editor to take down. The
        # PIE check below asks the EDITOR (or 404s on the runtime preset): the wrong process.
        # The runtime subsystem answers "ERROR: No active game world" if it has none.
        return None
    rx = _console.NET_EMULATION_SCAN_RE if scan else _console._WORLD_COMMAND_RE
    if not rx.search(text or ""):
        return None
    try:
        if _rc_call("IsInPIE", {}, project):
            return None
    except (AgentError, json.JSONDecodeError):
        return None  # editor unreachable: nothing to crash, the real call will report that
    return _console.NET_EMULATION_REFUSAL if scan else _console.WORLD_COMMAND_REFUSAL


def _automation_pie_refusal(text: str, project: str | None, *, scan: bool) -> str | None:
    """Refusal for an `Automation RunTests ...` console command while PIE is live in the target
    editor (Iris teardown crash 17tm467hhep). `scan` searches inside Python text. A standalone
    -game target has no editor PIE, so it is never refused. Editor unreachable: not refused (the
    real call reports that)."""
    from unreal_agent_player.tools import console as _console
    tgt = _RC_TARGET[0]
    if tgt and tgt.get("role") == "game":
        return None
    hit = _console.AUTOMATION_SCAN_RE.search(text or "") if scan else _console.is_automation_run_command(text)
    if not hit:
        return None
    in_pie, _how = _pie_state_for_lease(project)
    return _console.AUTOMATION_PIE_REFUSAL if in_pie else None


_LEVEL_OPEN_TIMEOUT = 180.0
_LEVEL_POLL_PROBE_TIMEOUT = 8.0  # 3.0 -> abandoned polls -> editor socket_send_failure Error


def _level_open(args) -> dict:
    """Queue a safe level change, wait for it, read the open map back."""
    project = args.project
    t0 = time.monotonic()
    queued = _rc_json("OpenLevel", {"Map": args.map, "bDiscard": bool(args.discard)}, project,
                      needs=_NEEDS_LEVEL)
    if not queued.get("ok"):
        return queued
    request = queued.get("request")
    timeout = float(getattr(args, "timeout", None) or _LEVEL_OPEN_TIMEOUT)
    deadline = t0 + timeout
    status: dict | None = None
    silent = 0
    # The editor's game thread is busy for the whole load, so RemoteControl does not answer: a
    # short probe timeout keeps each poll cheap and a timeout is "still loading", not a failure.
    _RC_PROBE_TIMEOUT[0] = _LEVEL_POLL_PROBE_TIMEOUT
    try:
        time.sleep(0.5)
        while time.monotonic() < deadline:
            try:
                st = _rc_json("GetLevelOpenStatus", {}, project, needs=_NEEDS_LEVEL)
                silent = 0
            except AgentError as exc:
                if _is_timeout(exc):
                    time.sleep(0.5)
                    continue
                silent += 1
                if silent >= 6:
                    return {"ok": False, "request": request, "map": queued.get("map"),
                            "error": f"the editor stopped answering during the level open ({exc}). "
                                     "It may have crashed: check Saved/Logs and Saved/Crashes. "
                                     "Do not retry blindly."}
                time.sleep(1.0)
                continue
            if st.get("request") == request and st.get("state") in ("done", "failed"):
                status = st
                break
            time.sleep(0.5)
    finally:
        _RC_PROBE_TIMEOUT[0] = None
    if status is None:
        return {"ok": False, "request": request, "map": queued.get("map"), "pending": True,
                "waited_seconds": round(time.monotonic() - t0, 1),
                "error": f"the level load did not finish within {timeout:.0f}s. It may still "
                         "complete: run `uap level current` before doing anything else."}

    out: dict = {"ok": bool(status.get("ok")), "map": status.get("map"),
                 "map_before": status.get("map_before"), "map_after": status.get("map_after"),
                 "load_seconds": status.get("load_seconds"), "discard": bool(args.discard),
                 "waited_seconds": round(time.monotonic() - t0, 1)}
    if queued.get("mounted_plugin"):
        out["mounted_plugin"] = queued["mounted_plugin"]
    if status.get("cleared_globals"):
        out["cleared_globals"] = status["cleared_globals"]
    if status.get("error"):
        out["error"] = status["error"]
    # Read it back from the live editor rather than trusting the load's own report.
    try:
        cur = _rc_json("GetCurrentLevel", {}, project, needs=_NEEDS_LEVEL)
    except AgentError as exc:
        cur = {"ok": False, "error": str(exc)}
    out["readback"] = cur
    if out["ok"] and not (cur.get("ok") and str(cur.get("map", "")).lower() == str(out["map"]).lower()):
        out["ok"] = False
        out["error"] = (f"load reported success but the editor reads back "
                        f"{cur.get('map')!r}, not {out['map']!r}")
    return out


def _asset_rename_body(args) -> dict:
    from unreal_agent_player import asset_rename as _ar
    for label, path in (("old", args.old), ("new", args.new)):
        if not str(path).startswith("/"):
            raise AgentError(ErrorCode.SCHEMA_VALIDATION,
                             f"{label} must be a /Game/... asset path, got {path!r}.")
    client = PythonRemoteExecClient(node_project_substr=args.project,
                                    node_instance=getattr(args, "instance", None),
                                    agent=_agent_token(getattr(args, "agent", None)),
                                    any_agent=getattr(args, "any_agent", False))
    res = client.exec_python(_ar.build_rename_code(args.old, args.new))
    lines = [o.get("output", "") for o in (res.get("output") or [])]
    body = _ar.rename_body(_ar.parse_marker(lines))
    if not res.get("success", True) and body.get("ok"):
        body.update(ok=False, renamed=False, error="exec returned success=false; see output")
    return body


def _asset(args) -> int:
    """`uap asset rename <old> <new>`: rename with a read-back; never ok:true on a no-op."""
    t0 = time.monotonic()
    try:
        body = _asset_rename_body(args)
    except AgentError as exc:
        body = _err(exc)
    _capture("asset", {k: v for k, v in vars(args).items() if k not in ("func",)}, body,
             int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


def _level(args) -> int:
    """`uap level open <map> [--discard]` / `uap level current`."""
    t0 = time.monotonic()
    try:
        if args.level_cmd == "open":
            body = _level_open(args)
        else:
            body = _rc_json("GetCurrentLevel", {}, args.project, needs=_NEEDS_LEVEL)
    except AgentError as exc:
        body = _err(exc)
    _capture("level", {k: v for k, v in vars(args).items() if k not in ("func",)}, body,
             int((time.monotonic() - t0) * 1000))
    _emit(body)
    return 0 if body.get("ok") else 1


_HELP_CATALOG = r"""uap -- drive the Unreal editor for agent testing. Commands target the
editor named by --project (default $UAP_PROJECT, pinned by this project's uap.ps1 launcher).

COMMON MISTAKES (don't)
  * Screenshots: use `uap screenshot <abs.png>` (composites 3D + UMG + CommonUI + Slate).
    With NO PIE it captures the LEVEL EDITOR viewport (drawn in-engine: no PIE, no focus, no
    waiting for a frame). Aim it in the SAME call: `--location X,Y,Z --look-at X,Y,Z` or
    `--location ... --rotation PITCH,YAW,ROLL`; `uap viewport pose` sets/reads the same pane.
    NEVER set the pose with Python `set_level_viewport_camera_info` and shoot in another call:
    that moves the first perspective pane, the shot takes the ACTIVE one.
    HighResShot and most MCP screenshot tools capture the 3D SCENE ONLY (no UI). Missing UI
    in a shot = wrong tool, not "UI can't be captured."
  * Targeting: run via this project's uap.ps1 (it pins UAP_PROJECT). Calling the venv python
    directly with no --project cross-targets another open editor (e.g. PIE in the wrong project).
  * read-ui x/y are screen pixels for screen-space UMG/CommonUI; for a WORLD-SPACE VR menu
    (WidgetComponent) they're render-target coords -> a screen click misses (needs the laser).
  * Not done until `uap report finish` emits the HTML report. Read concrete state, not pixels.
  * Standalone `-game` clients (launch_2p_standalone.ps1) are NOT in the editor viewport: capture
    them with `uap screenshot <abs.png> --window Context_2` (or pid:<n> / a title substring);
    `--frames 8 --interval-ms 250` saves a stamped burst as motion proof. Read spacing from
    frames[].offset_ms / achieved_interval_ms, NOT file mtimes (frames are encoded after capture).
  * A PASS requires a screenshot FROM THE EDITOR UNDER TEST -- `uap screenshot <abs.png>` via this
    project's uap.ps1 (it stamps the source editor). A shot of ANOTHER editor, or a manual attach
    of unknown origin, auto-FAILS the pass. And pixels aren't proof unless you read what they show
    (`uap read-ui`/state) and assert on it. Opt out (headless only): report start --no-require-screenshot.
  * NEVER tight-loop `uap exec` / RC while PIE is still initializing or transitioning -- Python
    remote-exec runs on the GAME THREAD and re-enters the engine task graph, HARD-CRASHING the editor
    (`RecursionGuard`, TaskGraph.cpp). Wait for PIE via the OS window (title has the project + "Preview")
    + a short settle delay, THEN exec/inject. Do NOT poll get_game_world() in a loop during startup.
  * A frame rate at or below 5 fps is NOT a game measurement -- the editor throttles to exactly
    3.0 fps whenever it is not the foreground window, and every timing taken then is void. uap
    now says so on the number itself (`throttled`/`warning` on report diag, perf stats, baselines
    and sample). NEVER take focus or raise a window to fix it (banned): uap turns the editor's
    bThrottleCPUWhenNotForeground off for the PIE session itself and restores it at the end; a
    ~3 fps reading means the plugin copy predates that -- set it in-engine (docs/agents/uap-traps.md)
    and re-measure. `Slate.bAllowThrottling 0` does NOT lift it. If the rate cannot be confirmed,
    report the timing as unmeasurable -- `uap sample` and `uap input hold`/`axis` still measure
    correctly, since they run in-engine with no CLI calls during the window.
  * Multiple agents share ONE editor. Rebuild ONLY via Restart-Editor.ps1 (it takes the exclusive
    lease); never kill/msbuild the editor by hand. `uap` editor ops auto-WAIT through another agent's
    rebuild (they block then resume -- a slow call is not an error). Hold PIE/level across calls with
    `uap lease acquire exclusive --reason pie --agent <tok>` ... `uap lease release --agent <tok>`.
  * The CLI is SHARED by every project; each project vendors its OWN plugin copy, so a project
    that has not synced+rebuilt is behind this CLI. A verb its plugin lacks now answers "this
    editor's plugin has no <Verb> ... sync and rebuild <project>" -- that is a TOOLING version
    gap, not a broken editor and not a product bug. Flat `pie start` degrades to the legacy
    verb automatically; `--mode vr`, `input hold/axis`, `sample` and `helpers` cannot and say so.
  * `uap exec` runs IN-PROCESS: a bad call can HARD-CRASH the editor (taking RC + your run down).
    Known landmine: the engine's `DataTableFunctionLibrary.ExportDataTableToJSONString` check()-
    crashes on some row-struct shapes (JsonWriter assert "Stack.Top() == EJson::Object"). To read a
    DataTable, iterate rows -- `get_editor_property('row_names')` / row handles + per-row reads --
    NEVER ExportDataTableToJSONString. Treat any whole-asset "...ToJSONString" exporter as unsafe.

PREFLIGHT
  uap status                      liveness + resolved RC port + CLI/plugin CONTRACT
                                  READ `contract`. This project vendors its own plugin copy
                                  while the CLI is shared, so the CLI runs ahead of it until
                                  it syncs + rebuilds. state: current | behind (with a
                                  `message` saying what is unavailable and the remedy) |
                                  unknown (could not check -- never reported as current).
                                  A `behind` copy can 404 a verb, and can also ACCEPT a call
                                  and silently drop a parameter it lacks -- ok, wrong result.
                                  `plugin_version` is a stale build stamp; it decides nothing.
  uap report diag                 capture editor/level/PIE + frame perf into the report
                                  A rate <= 5 fps comes back `throttled:true` + a `warning`:
                                  that is the editor's NOT-FOREGROUND throttle (it pins ~3.0
                                  fps), not the game. Never take focus (banned); uap turns the
                                  throttle off per PIE session - re-measure; timing already
                                  taken is void. Same flag on `sample` (its own
                                  `hz`) and in the HTML report. Never report a sub-5-fps number
                                  as a performance finding -- it is a tooling state.

REPORT (a verification is NOT done until `report finish` emits the HTML report; cite its path)
  uap report start "<question>" [--no-require-screenshot]   # screenshot REQUIRED for pass by default
  uap report assert "<label>" pass|fail "<evidence>"
  uap report note "<text>"
  uap report finish pass|fail "<summary>"   # pass w/o screenshot -> FAIL; also auto-stops PIE (--keep-pie to skip)
    long or quoted summary: --summary-file <path>  (- = stdin)
  -> attach proof: `uap screenshot <abs.png>` (auto-attaches), or `uap report screenshot <file>`
  -> finish opens the report in the browser by default (a browser page is fine; uap never
     activates a GAME or EDITOR window). Each run REPLACES the window the previous report
     opened instead of leaving a tab behind. `--no-open` (or UAP_REPORT_NO_OPEN=1 /
     UAP_NO_BROWSER=1) opts out. The path is printed either way.

PLAY-IN-EDITOR
  uap pie start --clients 2 --net-mode standalone   N clients, each its OWN standalone game (separate
                                  Photon/EOS sign-in); `pie stop` restores the editor layout. See docs/capabilities.md
  uap pie start                   start PIE and BLOCK until the play world is live (default; a
                                  normal start is 1-5s). Answers playing:true + waited_seconds,
                                  the same shape `pie stop` answers with. On timeout (60s,
                                  --timeout / $UAP_PIE_START_TIMEOUT) it FAILS and says the
                                  session may still be queued -- never a cheerful ok.
                                  (Version-correct; do NOT use PlayWorldEditorSubsystem.)
                                  Flat PIE also places a standing HEAD (170 cm, every client,
                                  kept across respawn) so a VR pawn's camera is not on the floor;
                                  --head-height CM / $UAP_HEAD_HEIGHT, --no-head, or override with
                                  `uap xr pose head`.
  uap pie start --no-wait         fire-and-forget: return as soon as the session is QUEUED
                                  (queued:true, confirmed:false). The world does NOT exist when it
                                  returns -- follow with `pie wait` and never end a turn on it.
  uap pie start --mode vr         start VR PREVIEW instead -- the HMD code path (OpenXR input,
                                  IsHeadMountedDisplayEnabled branches). Flat PIE takes neither,
                                  so an HMD-only bug looks absent there. Needs a connected headset,
                                  and a plugin copy new enough to have StartPIEMode -- it REFUSES
                                  on an older one rather than quietly giving you flat PIE. Waits
                                  for the live world exactly like flat does.
  uap pie wait <seconds>          block until the game world is live. Plain `pie start` now does
                                  this for you; reach for `wait` after `--no-wait`, or to wait on
                                  a session someone else started. Poll PIE through THIS, never a
                                  tight `uap exec` loop -- exec runs on the game thread and
                                  re-entering it during a PIE transition HARD-CRASHES the editor.
  uap pie stop [--timeout 30]     stop PIE and WAIT until the teardown is confirmed. ok:true means
                                  the world is gone; on timeout it FAILS and says the editor is
                                  not free. Never treat a stop as done without ok:true+stopped:true.
  NEVER END A TURN WITH PIE RUNNING. Stop PIE and release your lease first -- `uap report finish`
  does the stop for you unless you pass --keep-pie. A live PIE session nobody is driving is how a
  PBW aircraft flew unattended into a building on 2026-08-28.

MULTI-AGENT COORDINATION (several agents sharing one editor; see docs/agent-coordination.md)
  NEVER run the restart script (Restart-Editor.ps1) yourself, never bounce the editor by hand.
  Ask the REBUILD BROKER: one restart serves every pending request (fires ~4 min after the first,
  at once if the editor is down; waits for the current lease holder, never preempts PIE).
  uap rebuild request --agent <tok> --task "<ticket> <title>" [--reason "..."]   returns at once
  uap rebuild wait --agent <tok> [--seconds 110]   blocks until a rebuild that STARTED AFTER your
                                            request finished: ok, or failed + `note` (file, line,
                                            owning CL; editor_up:true = the compile preflight
                                            stopped it and nobody lost the editor).
                                            still_waiting = call again, nothing is lost.
  uap rebuild cancel --agent <tok> [--request <id>]   withdraw a stale request; none left = no restart
                                            (not possible once its restart is running)
  uap rebuild status                        pending requests, runner, last runs
  Editor-touching verbs auto-wait through another agent's rebuild (block then resume, not fail).
  uap lease status                          who holds the editor + why (and their --task)
  --task "<what you are doing>" / $UAP_TASK   human label shown beside your --agent token in the
                                            lease, the wait queue and the editor's uap overlay.
                                            SET IT: a bare token like `pcgprof` tells the person
                                            watching the screen nothing about what you are for.
  uap lease acquire exclusive --reason pie --agent <tok> [--wait 900]   # hold PIE/level across calls
  uap lease release --agent <tok>           # ...then release (pass the SAME token every call).
                                            REFUSES while PIE is still in progress -- stop PIE
                                            first (`uap pie stop`), or --force to hand over a
                                            live session on purpose.
  A pie/level lease is VOID when the project's editor process is gone (and it is not
  mid-rebuild): it is evicted at once and a queued Restart-Editor goes first. The holder's next
  call answers `lease_evicted: editor_not_running`; `uap lease status` shows `last_eviction`.

TWO PROJECTS ON ONE MACHINE (a second lock, above the per-project lease)
  A project lease covers that project's editor. It says nothing about the OTHER editor open on
  this workstation -- and there is only one keyboard, one foreground window and one GPU. So
  `pie` / `input` / `screenshot` / `click` / `tab` / `nav` / `read-ui` also take a MACHINE-wide
  turn: if the other project is playing, yours WAITS (same block-then-`busy` as the lease) and
  the busy answer names the project holding it. Automatic -- nothing to remember.
  Calls from your own project pass straight through, so working alone never waits.
  `pie start` holds the machine until `pie stop`; everything else holds it for one call.
  `lease acquire exclusive` takes it too, for ANY reason except rebuild*/relaunch* (a `2p`
  two-client test included), and keeps it until `lease release`.
  Running standalone/packaged game clients (launch_2p_standalone.ps1, a packaged build) hold it
  for their project on their own, until the last one exits.
  `rc` StartPIE*/StopPIE*/input functions and `exec` Python that starts PIE are gated like
  `pie start` / `pie stop` / `input`.
  uap lease machine-status                  which project owns the foreground right now
  uap lease machine-release [--force]       hand it back / break a hold left by a dead session
  Read-only verbs (status, log, sample, helpers) and ordinary rc/exec never take it.
  $UAP_MACHINE_LOCK=0 disables it entirely (escape hatch, not a setting).

DRIVE + OBSERVE
  uap rc <Func> [key=value ...]   call a plugin UFUNCTION (one-shot input injection lives here)
                                  Values are encoded against the function's DECLARED parameter
                                  type, read from the editor -- so `SlateUser=9` goes out as the
                                  string "9" rather than the number 9, which would not bind and
                                  would be dropped in silence. A parameter the function does not
                                  declare is REFUSED, not dropped. If the result carries
                                  `coercion.guessed`, those types were inferred from your text:
                                  pass them as one JSON object instead --
                                  uap rc <Func> '{"Name": "value"}'
  uap console <command...>        run a console command in the game world (no Python); same as
                                  `uap rc ExecuteConsoleCommand Command="<command>"`
  uap exec "<python>"             run `import unreal; ...` in the editor (escape hatch)
                                  REFUSED on a -game --instance when it names editor-only modules
                                  (EditorLevelLibrary, UnrealEditorSubsystem ...): they crash the client.
                                  The refusal names what to call instead. `py ...` sent with
                                  console / rc / rc-batch to that client is refused the same way.
  uap read-ui                     dump on-screen UMG: [{text, x, y}, ...] + focused
                                  A hit means the widget EXISTS and its own visibility is on, NOT
                                  that it is drawn: a widget inside a Collapsed/Hidden parent can
                                  still be listed, at the x/y it last had. Never conclude "the
                                  panel is still showing" (or "hidden") from read-ui alone --
                                  confirm with `uap screenshot` [17tm466fdp7]
  uap click "<label>"             click an on-screen UMG element by its visible text
                                  (Accept / Accept all / Decline all / Remove / Block on a
                                  friends / requests / party / crew screen is REFUSED unless
                                  --seeded-ids <id,id> names every fake row on screen: those
                                  buttons change a real account)
  uap click "<label>" --index N   SEVERAL controls read <label> (stepper arrows, one button per
                                  row): N is that control's `index` in `uap read-ui`. A plain
                                  click on a repeated label takes the top-left one and lists
                                  every candidate (index, x, y) in `matches`; the same y as a
                                  row's name means the same row
  uap tab "<TabId>"               select a CommonUI tab by id (menus are tab-driven)
  uap nav up|down|left|right|accept|back   move UI focus / activate (Slate nav path)
  uap screenshot <file>           capture composited game+UMG frame (needs live PIE)
  uap screenshot <abs.png> --window <Context_2|pid:N|title> [--frames N --interval-ms M]
                                  capture a STANDALONE -game client's window (PrintWindow; works
                                  unfocused/paused), stamped with its process/project/context;
                                  blank frames refused; counts as pass proof for its project
  uap device screenshot <abs.png> --quest <adb-serial> | --frame <ssh-host>
                                  capture a HEADSET build (Quest adb screencap / Frame ssh) with
                                  verified provenance (source=device:quest:<serial>, time,
                                  foreground app); counts as pass proof. Same via
                                  `uap report screenshot --source device:quest:<serial>`
  uap helpers [--grep RE] [--names]   list the project's test helpers with their arg schemas

LEVEL (change the open map SAFELY -- never load_level from `uap exec`)
  uap level current                    the open map, dirty state, PIE state, read from the editor
  uap level open <map> [--discard]     open a map and WAIT; ok:true means the editor reads the map back.
                                       <map> = /Game/Maps/L_X | /Game/Maps/L_X.L_X | a unique bare name |
                                       a Dream map /<Plugin>/Maps/<Map> (its content-only plugin is
                                       mounted for you). Refuses during PIE, while another open is
                                       pending, and on a DIRTY map unless --discard. It NEVER saves.
  WHY: load_level / load_map from editor Python runs the map load (and its GC) nested inside a live
  Python frame; whatever that frame references is rooted while the old world is destroyed, and the
  SHARED editor dies ("World Memory Leaks", "Assertion failed: IsValidLowLevel()" -- ClickUp 86akezbrp).
  `level open` queues the load in the plugin, which runs it from the editor ticker OUTSIDE any Python
  frame after dropping the exec globals and collecting Python garbage. `uap exec` / `exec-file` now
  REFUSE code that calls load_level / load_map / new_level (--unsafe-level-load overrides, throwaway
  editors only). Hold the lease (`uap lease acquire exclusive --reason pie`) if others share the editor:
  a level change takes the editor away from whatever they were doing.

PIE WRITES FROM EXEC (refused -- CRASH-0BD72FF1, 2026-11-23)
  `uap exec` / `exec-file` REFUSE set_editor_property(ies), set_relative_*, set_world_*, set_actor_*,
  k2_set_*, attach_to_component/actor and rerun_construction_scripts when the run targets PIE (any
  --client exec, or code naming UEDPIE_ / get_game_world). A write fires PostEditChange ->
  RerunConstructionScripts on the PIE actor and asserts the SHARED editor when items are attached.
  Use `uap input`, `uap xr pose`, or a game dev console command. Reads (get_*) are fine.
  Rare, understood case only: --allow-pie-writes (prints a loud warning to stderr).
  Move the PIE pawn with `uap pawn teleport <x> <y> <z> [--yaw D] [--player N]` or
  `uap pawn place <actor> --dist CM [--bearing D]` (in-engine K2_TeleportTo, PIE world only, logged).
  Move ANY PIE actor (e.g. a janitor between floors): `uap actor teleport <name|label|class> --x --y --z
  [--yaw D] [--world server|client] [--all]` (in-engine, stops the actor's movement + AI path, logged).
  Allowlist: `exec-file` of Scripts/GripView/gv_rig.py (Grip View's rig) may write; more scripts via
  $UAP_PIE_WRITE_ALLOW (path suffixes). attach_* / rerun_construction_scripts stay refused there.

SUSTAINED INPUT (a single injected event CANNOT drive locomotion -- see below)
  uap input hold <Key> --seconds N     hold a digital key; returns at once, held in-engine
                                       The hold OUTLIVES the call by design (read state while
                                       it holds), so the result carries `ends_in_seconds` +
                                       `ends_at_epoch` and a `note` saying it is still down.
                                       `--wait` blocks for the duration instead. A hold on a
                                       DIFFERENT key while one is still running is REFUSED --
                                       back-to-back holds used to overlap in silence and the
                                       pawn kept moving after the caller thought it had
                                       stopped (one session was discarded over a ~3500 cm
                                       drift). `--overlap` says you meant them simultaneous.
  uap input axis <AxisKey> <v> --seconds N   drive an analog axis -- THE VR LOCOMOTION VERB
                                       Two axes at once (stick X + Y) needs `--overlap`.
  uap input axis <AxisKey> <v> --user N      ...on the SLATE route as Slate user N, which is
                                       the only route an analog/virtual cursor or any
                                       RegisterInputPreProcessor handler can see. Without it
                                       the sample goes to the game viewport, BELOW Slate
  uap input sequence "<script>"        a whole TIMED script in ONE call, played IN-ENGINE against
                                       world time -- THE WAY TO HIT A TIMING WINDOW (< ~1.5 s: a
                                       vanishing platform, an obstacle gap, a jump 0.85 s into a run).
                                       `hold`/`axis` start when the call ARRIVES, and the CLI hop
                                       adds 0.2-0.6 s of jitter to that; a sequence does not, every
                                       offset is relative to arrival. Statements split on ; or newline:
                                         hold <Key> 0-2.0s | hold <Key> at 0 for 2
                                         press <Key> at 0.85s [for 0.1s]   (0.1 s down by default)
                                         axis <Key> <v> 0-2s
                                       e.g.  uap input sequence "hold W 0-2.0s; press SpaceBar at 0.85s"
                                       --at +1.5 starts 1.5 s after arrival (pinned in-engine), --at
                                       412.7 at that absolute world time, --wait blocks and reports
                                       playback.max_error_ms, --dry-run only parses. Returns at once
                                       otherwise. Same keys, same hold registry: `input status` shows
                                       the steps, `input release` cancels the rest of the script.
                                       One key cannot overlap itself; a key already held is refused.
                                       Needs a plugin build that has RunInputSequence.
  uap input sequence-status            when each step of recent scripts ACTUALLY fired: world time,
                                       frame, start_error_ms (0 .. one frame, never early)
  uap input release --all              RECOVERY: release every hold AND flush any key the
                                       engine still has down (clears a stuck key without a
                                       PIE restart). Run it if input starts behaving oddly.
  uap input release <Key>              force-release ONLY that key, held or not (bare
                                       `release` is refused: it used to drop every hold)
  uap xr release <hand> grip|trigger   release one hand's axis + click keys, nothing else
  uap xr reach <hand> <actor[.comp]> [--offset x,y,z]   pose the hand so its grab sphere sits on
                                       the item (offset: cm in the component's local space)
  uap screenshot f.png --head-at <actor>|--head   VR pawn: set a head pose first
  uap input status                     what is held, for how long, and whether it is really
                                       down in the engine (`down`)
  Why: `rc InjectKey bPressed=true` is ONE event. The CLI round-trip is ~1s, so re-injecting
  per poll cannot cover a sub-second window, and any FlushPressedKeys (input-mode change,
  focus loss, PC recreation) silently drops a latched key. `input hold/axis` re-asserts the
  input every frame INSIDE the engine, then releases. VR sticks are AXES, not buttons.
  Key names are exact FKeys from the engine's own registry (W, C, LeftControl, SpaceBar,
  Gamepad_LeftY, OculusTouch_Left_Thumbstick_Y). A refused hold presses NOTHING.
  GAMEPAD BUTTONS (Gamepad_FaceButton_Bottom, Gamepad_LeftTrigger, DPad...): use
  `input hold <GamepadKey>` -- it takes the VIEWPORT route and reaches Enhanced Input.
  `rc InjectGamepad` routes BUTTONS through Slate BY DESIGN, because a face/DPad press is
  also how UMG focus navigation is driven -- so a button injected that way reaches gameplay
  input only while the PIE viewport holds Slate focus, and looks like a dead feature when it
  does not. Sticks and keyboard keys are unaffected: both already take the viewport route.
  Reaching for `rc InjectGamepad` to drive gameplay, failing, and concluding "uap cannot
  reach Enhanced Input" has already cost another project several sessions -- it was the
  wrong verb, not a missing capability.

VR HANDS (the injected Quest controllers -- drive the REAL VR pawn's hands with no headset)
  uap xr pose left|right X Y Z [--pitch P --yaw Y --roll R]   place a hand, TRACKING space (cm)
  uap xr pose head X Y Z [--rotation P,Y,R] --client N   place the HEAD (HMD), TRACKING space (cm). A PIE
                                       client never sends a tracked head, so the SERVER's copy of that
                                       player's head sits at the floor and every server-side head check
                                       (grab line of sight, looks, comfort, voice position) is wrong.
                                       This feeds VRExpansion's replicated camera path every frame, so the
                                       server's copy moves as with a real headset. Z is eye height (~170).
  uap xr grip left|right [v] --seconds N   hold OculusTouch_<Hand>_Grip_Axis + _Grip_Click (`input axis`
                                       hold: same ledger, same overlap refusal, same --wait)
  uap xr trigger left|right [v] --seconds N   ...OculusTouch_<Hand>_Trigger_Axis + _Trigger_Click
                                       (a real Touch sends both; --no-click for the axis alone)
  uap xr aim on|off|status [--loc X Y Z --rot P Y R]   OPT-IN aim-pose emulation. OFF by default,
                                       '<Hand>Aim' answers the GRIP pose, so aim == grip and a
                                       check of "does it point where I point" is meaningless.
                                       ON (default delta = Quest: pitch -60, loc 7.35 0 -6.73)
                                       makes lasers / distance grab see a real aim ray
  uap xr aim --hand left|right --at TARGET [--uv U,V]   POINT the laser at TARGET in one call; never
                                       guess angles. TARGET = X,Y,Z (world cm) | Actor | Actor.Component
                                       (name or class). --uv = spot on a widget panel, 0,0 top left:
                                         uap xr aim --hand left --at VRMenuKioskActor.MenuPanelWidget --uv 0.3,0.6
                                       ok ONLY when the laser really hits it; `hits` says what it hit.
                                       The hand stays there: `uap xr trigger` next. PIE only.
  uap xr state                         grip + aim pose per hand, and whether aim is emulated
  uap xr clear [left|right|both|head|all]   drop the injected pose(s) (head stays where it was last put)
  --client N|all on any `uap xr` verb: the hands are PER PIE CLIENT. Default = client 0 ONLY (pose,
                                       grip, trigger, aim, state, clear), never every player.
  Rig recipe (possess the VR pawn in flat PIE, camera as the head): the project's own docs.
  What this cannot be: real OpenXR input, an interaction profile, a stereo/Quest render, feel.
  Worked example (VR pawn possessed, poses are TRACKING space, cm):
    uap xr grip right 1 --seconds 60 --agent <tok>     # long hold first: the default is 1 s
    uap xr pose right 30 20 100 --pitch -30 --agent <tok>
    uap xr state --agent <tok>                         # what the injected controller answers
    uap xr release right grip --agent <tok>
    uap xr clear --agent <tok>
  The buttons are separate from the pose: `xr grip|trigger`, or `rc InjectXRButton` for one raw
  key event. A pose is InjectXRControllerPose; the plugin refuses it with XR_POSE_NO_EFFECT when
  the XR system reports no enabled HMD. ok:true is not proof: read the hand or the game state.

MOUSE (a captured viewport pins the pointer -- the POSITION is the hard part, not the click)
  uap input mouse move <x> <y>         put the agent cursor at an ABSOLUTE screen point
  uap input mouse click [x y] [--button left]   press+release there (omit x y to use the
                                       position `mouse move` left)
  x/y are ABSOLUTE SCREEN PIXELS -- exactly what `read-ui` prints, so its output feeds in
  unchanged. Read the element's x,y, move, click, then `read-ui` AGAIN to prove the UI
  changed. A screenshot is not proof; a different read-ui is.
  Why a verb at all: while PIE holds mouse capture the pointer CANNOT BE MOVED. Win32
  SetCursorPos is inert and so is FSlateApplication::SetCursorPos (FSlateUser reads the
  position straight back out of the platform cursor), so `SetCursorPos(1754,989)` then
  `GetCursorPos()` still reads 0,0 -- while both calls report success. The plugin therefore
  does not move the cursor: Slate routes a pointer event by the position carried ON THE EVENT,
  so it stamps that instead. The legacy chain (`rc InjectMouseMove` + `rc InjectMouseButton`)
  read the pinned OS cursor for its click position, so every click landed at 0,0, hit nothing
  and reported ok:true. That is the whole of ClickUp 17tm466fbyj -- the LAYER was right all
  along, the POSITION was the corner of the screen.
  The result carries `hit`: the Slate widgets really found under the point. A click whose
  `hit` is empty FAILS instead of returning ok. It also reports `os_cursor_moved` (usually
  false, and that is fine) and `game_mouse_set` -- the separate PlayerController-side cache
  that GetMousePosition / GetHitResultUnderCursor read, which IS settable under capture.

SAMPLING + LOGS (sub-second truth; a ~1s exec round-trip cannot see judder or a 0.6s wind-up)
  uap sample start <object> <property> --seconds N   per-frame series + delta stats
      object: /Game/... path | actor name in the live world | PlayerPawn | PlayerController
              | PlayerCameraManager
      property: dot path (CharacterMovement.Velocity) or a computed leaf
              (WorldLocation|WorldRotation|WorldScale|WorldTransform|ForwardVector|Velocity)
              Velocity reads the physics body when the root simulates physics.
  uap sample read [--summary]          read the series (use with `sample start --no-wait`)
  uap sample start ... --name pawn --no-wait      SEVERAL series at once: name each one
  uap sample start ... --name fps  --no-wait      (no --name = one unnamed series, as before)
  uap sample read --name pawn ; uap sample stop --name fps | --all
      A start REPLACES only the series of the same name (result says `replaced`); a stopped
      series keeps its samples until the editor restarts. Max 16 held. Named calls need a
      plugin build with `SeriesName`; an older copy is refused as skew, never run unnamed.
  uap sample start <actor name> ... --client N     an actor NAME (or PlayerPawn etc) is looked up in
      PIE client N's world, not the host's; the reply carries `world` (e.g. UEDPIE_1_L_DevTest) so
      you can see which world was read. --client all is refused (a series watches one object). A
      full /Game/... path is not world-scoped. With NO --client, an actor name found in 2+ PIE worlds
      is refused as ambiguous (worlds listed), never resolved to the first. A plugin copy without
      `Client` is refused as skew.
  uap log cursor                       grab a cursor BEFORE driving the condition
  uap log since <cursor> --grep RE     what the editor logged since then
  uap log tail 200 [--grep RE]         the last N captured lines (or --lines 200)
  uap audio cursor                     grab a sound-start cursor BEFORE the action under test
  uap audio played --since <cursor> --name <substr> [--expect N]   which sounds STARTED since then
      (asset path, owner, location, volume). The engine logs no sound start and a polled dump misses
      a sub-second cue; the plugin diffs every audio device's active sounds each frame into a ring.
      A start inside one frame is still seen. `dropped`/`warning` mean the ring lost the window.
      Needs a plugin build with UAPAudioWatchLibrary; an older copy is refused as skew.
    The capture is a fixed-size ring (LogBufferCapacity, 4096 records), so a long window does
    not fit and a low count can mean "not looked at" rather than "not there". Every read now
    carries `dropped` / `oldest_cursor`, and sets `truncated` + `warning` when part of the
    window you asked for had already been evicted, or `stale_cursor` when the cursor predates
    an editor restart. Treat either one as a sweep that did not happen.
    `--grep` matches verbosity + category + message, so `--grep "Error|Warning"` finds records
    CLASSIFIED that way, not just ones whose text happens to say the word.
    On `log since`, `--lines` is a DISPLAY cap (default 2000), not a read bound: the whole
    window is paged and filtered first, so `count` is the complete match count and `--grep`
    cannot miss a match. If more matched than are listed you get `omitted` + a warning, and
    the NEWEST are the ones kept (`--keep oldest` to flip it). Before this, `--lines` went
    straight to the plugin, which fills its quota from the OLDEST record forward -- so the
    default 200 discarded the newest end of the window and a grep over it answered `count: 0`
    while 10 matches sat in it.

RECIPES
  Click an on-screen button by label (one call):
    uap click "VR TRAINING"
  ...or the underlying chain (what `uap click` does), e.g. to click a precise spot, and to
  PROVE it landed -- the second read-ui showing different content is the evidence:
    uap read-ui                                   # find the element's x,y
    uap input mouse move <x> <y>                  # `hit` names the widget really under it
    uap input mouse click
    uap read-ui                                   # MUST now show the new screen
  Do NOT use `rc InjectMouseMove` + `rc InjectMouseButton` for this. Those take the click
  position from the OS cursor, which a captured PIE viewport pins -- they report ok and click
  the top-left corner (ClickUp 17tm466fbyj).
  Press a key once (routes through the real input path):
    uap rc InjectKey KeyName=E bPressed=true ; uap rc InjectKey KeyName=E bPressed=false
  WALK for 3 seconds and read state WHILE moving (this is what one-shot injection cannot do):
    uap input hold W --seconds 3
    uap rc CallTestHelper Name=... JsonArgs={}      # runs while the key is still held
  VR locomotion -- push the left stick forward for 3s (thumbstick is an AXIS):
    uap input axis OculusTouch_Left_Thumbstick_Y 1.0 --seconds 3

  Drive a SLATE analog/virtual cursor (a pre-processor, not gameplay input). Without --user
  the sample takes the viewport route, below Slate, and the cursor never moves -- with no
  error, which reads as a broken cursor. The result says which route it took:

    uap input axis Gamepad_LeftX 1.0 --seconds 2 --user 0
    uap input status               # route: slate / user_index: 0 while it is held

  VR controller button:
    uap rc InjectXRButton Hand=Right ButtonKeyName=OculusTouch_Right_Trigger_Click bPressed=true
  Prove something is smooth (or juddering) at frame rate:
    uap sample start PlayerCameraManager WorldLocation --seconds 2
    # -> stats.delta_max / delta_p95 are the per-frame movement; a spiky p95 IS the judder
  Tie a log line to an action:
    C=$(uap log cursor | ...)      # grab the cursor first
    uap input hold W --seconds 2
    uap log since $C --grep "Janitor|Catch"
  Input acting up (pawn stuck crouched, movement that won't stop)? Clear it without a restart:
    uap input status               # what the registry thinks is held + engine `down` truth
    uap input release --all        # release all holds AND flush any key still down
  Select a CommonUI tab / move focus:
    uap tab "VRTraining"            # select tab by id
    uap nav down ; uap nav accept   # focus nav + activate
  Read game-truth (preferred over screenshots): uap rc CallTestHelper Name=... JsonArgs={}
    list helpers: uap helpers --names

SPEED: a uap call costs ~0.6s before it reaches the editor (PowerShell host + the launcher's
engine resolve + Python imports), and `exec` used to re-run the whole node-discovery handshake
every time on top of that. Two things to know:
  * `uap batch` runs many commands in ONE process and pays that once. 20 steps measured 11.0s as
    separate calls and 0.75s as a batch. Same verbs, same lease/machine-lock guards, one JSON
    line streamed per step plus a summary. Reach for it for any multi-step sequence.
        uap batch "pie start --mode vr" "exec print(1)" "rc GetPIEPhase" "pie stop"
        uap batch --file steps.txt      # one command per line, or a JSON array of arg arrays
  * the editor `exec` talks to is remembered between calls, so discovery is one ping instead of
    a ~1s handshake plus an identity probe per answering process. $UAP_NODE_CACHE=0 disables it.
  Neither changes what any verb PROVES: `pie stop` still does not return until teardown is
  confirmed, and `exec` still refuses to run against a process that does not match --project.

FLAGS: --project <name>, --instance <sel>, --agent <token> and --task <text> are accepted by
EVERY verb (ignored by the ones that don't touch the editor), so you can pass the same set on
every call. --task / $UAP_TASK is a short label of what you are doing; the overlay shows it.
  --project picks the PROJECT; --instance picks WHICH PROCESS of it. Every verb targets that
  project's EDITOR by default. A `-game` standalone client (launch_2p_standalone.ps1) answers
  the same discovery under the same project name, so it used to be selectable by accident --
  it answered `None` for every editor subsystem, which reads as a broken editor. It is now
  refused by name unless you ask for it: --instance Context_2 / --instance pid:53164.
  `uap instances` lists every process that answers and says which one verbs will select.
  DRIVING A SECOND CLIENT, IN-ENGINE (never through the OS -- real OS input and window focus are
  BANNED: they steal the human's mouse and keyboard):
    * several PIE clients in ONE process (PlayNumberOfClients > 1): `--client N|all` on input / xr /
      click / read-ui / rc, and `--client N` on screenshot (that client's own viewport). `uap input clients` lists them. A hold belongs to the client it started on.
    * a `-game` standalone client (launch_2p_standalone.ps1 starts each with -UAPRCPort=<n>):
      `--instance Context_2` (or pid:<n>) sends input / click / read-ui / rc to THAT process's own RC
      port. A client started without -UAPRCPort is refused with the fix, not driven another way.

MORE: docs/agent-testing.md (usage), docs/capabilities.md (every tool), docs/known-issues.md.
Per-verb flags: uap <verb> --help
"""


# `uap help` used to print all of _HELP_CATALOG (27 KB) and agents called it 2-6 times a run.
# Now it prints this index; `uap help <verb|topic>` prints just that part of the catalog, and
# `uap help --all` prints the whole catalog exactly as before (plus the NEW section below).
_HELP_INDEX = r"""uap -- drive the Unreal editor for agent testing. This is the SHORT index.
  uap help <verb|topic>   detail for one verb      uap help --all   everything (the old text)
  uap <verb> --help       that verb's flags

RULES THAT BITE
  * Run via this project's uap.ps1 (pins the editor). Pass the SAME --agent <tok> on every call.
  * Done = `uap report finish` wrote the HTML report (cite its path), with a screenshot taken
    by `uap screenshot <abs.png>` from THIS editor. Assert on state you read, not on pixels.
  * Never restart the editor yourself: `uap rebuild request` + `wait`. Editor verbs
    auto-wait through another agent's rebuild or exclusive lease -- slow is not failed.
  * <= 5 fps means the editor is NOT FOREGROUND (throttled); timings taken then are void.
  * Never tight-loop exec/rc while PIE is starting: it can hard-crash the editor.

SAVE TOKENS AND TIME
  $env:UAP_OUTPUT='brief'    compact JSON (~300 B) on lease/status/log; --full = old shape
  uap lease acquire exclusive --reason pie --agent <tok> --max-block 110
                             returns within 110s: held:true, or still_waiting:true + position
                             (your queue place is KEPT -- the harness kill no longer loses it)
  uap lease wait --agent <tok> --seconds 110      resume from that place. NEVER poll
                             `lease status` + sleep. $UAP_MAX_BLOCK caps every auto-wait too.
  uap batch "pie start" "exec print(1)" "pie stop"   many verbs, ONE process (11.0s -> 0.75s)

VERBS (uap help <verb>)
  status                         liveness, RC port, plugin contract (--contract in brief mode)
  report start|assert|note|screenshot|diag|finish     the verification record
  pie start|stop|wait            play-in-editor; start blocks until the world is live
  lease acquire|wait|release|status|heartbeat|machine-status|machine-release
  rebuild request|wait|cancel|status  one shared restart
  exec "<py>" | exec-file <p>    Python in the editor (read state; never drive RPCs from it)
                                  --client N runs it against client N's PIE world (UAP_WORLD, UAP_CLIENT;
                                  get_game_world() too); a missing client is REFUSED, never the host
  level open <map> | level current   change/read the open level; never load_level via exec
  rc <Func> k=v ...              a plugin UFUNCTION over Remote Control
  read-ui | click <text> [--index N] | tab <id> | nav <dir>   on-screen UI
  screenshot <abs.png> [--window <client>]   3D + UI composite
  device screenshot <png> --quest|--frame
  input hold|axis|release|status|mouse              sustained / analog / mouse input
  sample start|read|stop         per-frame property series, --name for several at once
  log cursor|tail|since          editor log ring; --grep, cursor-based sweeps
  helpers | instances            project test helpers | which processes answer
  batch "<cmd>" ... | --file f   many verbs in one process
  timing report [--agent X] [--since 1h]   per-agent uap time, waits, think-time gaps
TOPICS: mistakes, coordination, machine, mouse, xr, recipes, speed, flags, output
MORE: docs/agent-testing.md, docs/capabilities.md, docs/known-issues.md
"""

_HELP_NEW = r"""NEW: BRIEF OUTPUT, HARNESS-SAFE WAITS, TIMING
  Brief output is OPT-IN: --brief or $UAP_OUTPUT=brief; --full forces the default shape back.
    lease status   {ok, holder{agent,reason,task,age_s}, queue:[names], my_position, machine_holder}
    lease acquire|wait|release   one compact line (held / still_waiting / position / resume)
    status         {ok, rc_port, contract_ok, message}; the contract fetch is skipped unless
                   --contract (contract_ok is then null)
    log tail|since with count 0  counts only -- dropped / truncated / stale_cursor / warning are
                   ALWAYS kept: they say the sweep was blind, which is when 0 means nothing.
  Waiting without losing your place (an agent harness kills a call after 120-600s):
    uap lease acquire exclusive --reason pie --agent <tok> --max-block 110 [--wait 900]
      -> {"held":true,...} or {"held":false,"still_waiting":true,"position":3,"holder":"x",
          "resume":"uap lease wait --agent <tok>"}. The place is PARKED for 180s
          ($UAP_WAITER_PARK_TTL) between calls; --wait stays the TOTAL budget across resumes.
    uap lease wait --agent <tok> --seconds 110      resume. Same answers. `not_queued` if you
          never queued; `requeued:true` if your park expired and you went to the back.
    --max-block / $UAP_MAX_BLOCK also caps the automatic waits (another agent's exclusive
    lease, a rebuild, the machine lock): the call returns busy + still_waiting instead of
    being killed mid-wait. Re-run the same command to keep waiting.
  Timing log: one JSONL line per uap call in <reports>/.timing/<project>.jsonl (verb only, no
    args; $UAP_TIMING_LOG=0 turns it off). `uap timing report [--agent X] [--since 1h]` sums
    calls, uap time, wait time and the gaps between one agent's calls (its think time).
"""

_HELP_SECTIONS = {
    "mistakes": ("COMMON MISTAKES",),
    "status": ("PREFLIGHT",),
    "preflight": ("PREFLIGHT",),
    "report": ("REPORT",),
    "pie": ("PLAY-IN-EDITOR",),
    "lease": ("MULTI-AGENT COORDINATION", "TWO PROJECTS", "NEW:"),
    "coordination": ("MULTI-AGENT COORDINATION", "NEW:"),
    "rebuild": ("MULTI-AGENT COORDINATION",),
    "machine": ("TWO PROJECTS",),
    "rc": ("DRIVE + OBSERVE",), "exec": ("DRIVE + OBSERVE",),
    "exec-file": ("DRIVE + OBSERVE",), "read-ui": ("DRIVE + OBSERVE",), "stat": ("DRIVE + OBSERVE",),
    "click": ("DRIVE + OBSERVE",), "tab": ("DRIVE + OBSERVE",), "nav": ("DRIVE + OBSERVE",),
    "screenshot": ("DRIVE + OBSERVE",), "helpers": ("DRIVE + OBSERVE",),
    "viewport": ("DRIVE + OBSERVE",), "device": ("DRIVE + OBSERVE",),
    "level": ("LEVEL (",),
    "instances": ("DRIVE + OBSERVE", "FLAGS:"),
    "input": ("SUSTAINED INPUT", "VR HANDS", "MOUSE"),
    "xr": ("VR HANDS",),
    "mouse": ("MOUSE",),
    "sample": ("SAMPLING + LOGS",), "log": ("SAMPLING + LOGS",), "audio": ("SAMPLING + LOGS",),
    "recipes": ("RECIPES",),
    "batch": ("SPEED:",), "speed": ("SPEED:",),
    "flags": ("FLAGS:",),
    "output": ("NEW:",), "brief": ("NEW:",), "timing": ("NEW:",), "wait": ("NEW:",),
}
_HELP_HEADS = ("COMMON MISTAKES", "PREFLIGHT", "REPORT", "PLAY-IN-EDITOR",
               "MULTI-AGENT COORDINATION", "TWO PROJECTS", "DRIVE + OBSERVE", "LEVEL (", "SUSTAINED INPUT",
               "VR HANDS", "MOUSE", "SAMPLING + LOGS", "RECIPES", "SPEED:", "FLAGS:", "MORE:", "NEW:")


def _help_sections(text: str) -> dict:
    """Split the catalog into {header-prefix: section text} on its top-level headers."""
    out: dict = {}
    cur = None
    for line in text.splitlines():
        head = next((h for h in _HELP_HEADS if line.startswith(h)), None)
        if head:
            cur = head
            out[cur] = [line]
        elif cur:
            out[cur].append(line)
    return {k: "\n".join(v).rstrip() for k, v in out.items()}


def _help(args) -> int:
    full = _HELP_CATALOG.rstrip() + "\n\n" + _HELP_NEW
    if getattr(args, "all", False):
        print(full)
        return 0
    topic = (getattr(args, "topic", None) or "").strip().lower()
    if not topic:
        print(_HELP_INDEX)
        return 0
    heads = _HELP_SECTIONS.get(topic)
    if heads is None:
        print(f"uap help: no topic {topic!r}. Verbs and topics are listed by `uap help`; "
              f"`uap help --all` prints everything.")
        return 2
    sections = _help_sections(full)
    print("\n\n".join(sections[h] for h in heads if h in sections))
    print(f"\n(flags: uap {topic} --help   everything: uap help --all)")
    return 0


# Editor-touching verbs auto-wait while another agent is rebuilding this editor (see main()).
_REBUILD_GUARDED = {"status", "rc", "rc-batch", "exec", "exec-file", "pie", "level", "asset",
                    "read-ui", "click", "tab", "nav", "stat", "screenshot", "viewport",
                    "input", "xr", "pawn", "actor", "sample", "log", "audio", "helpers"}

# ...and additionally wait out ANY other agent's exclusive lease (pie / level / rebuild).
# `status` is deliberately exempt: it is the health probe you reach for WHILE diagnosing a
# stuck editor, so it must always answer instead of blocking behind the thing you are probing.
_LEASE_GUARDED = _REBUILD_GUARDED - {"status"}

# ...and, on top of that, wait out the OTHER PROJECT on this machine -- but only for the verbs
# that contend for something the whole workstation shares: PIE, real input injection, and the
# foreground window (a screenshot of a background editor is a 3fps stale frame, and `read-ui`
# needs focus to answer at all on this setup).
#
# Deliberately NOT here: `status`, `log`, `helpers`, `sample` (read-only -- they must answer while
# you diagnose), and `rc` / `exec` / `exec-file`. Those last three CAN do anything, but they are
# the generic transport for ordinary project-scoped work; gating every one of them on the other
# project's PIE session would make two projects serialize almost completely, which is a far bigger
# behaviour change than the clash being fixed. They remain governed by the per-project lease --
# except for the `rc` functions and `exec` Python that ARE one of these verbs by another name
# (start / stop PIE, inject input); see `_machine_guard`.
_MACHINE_GUARDED = {"pie", "input", "xr", "pawn", "actor", "screenshot", "click", "tab", "nav", "read-ui"}

# `uap rc <func>` reaches the same plugin verbs the guarded verbs use, so the functions that start
# PIE, stop it, or inject input / need the foreground are gated exactly like `pie start`,
# `pie stop` and `input`. Read-only functions (GetPIEPhase, IsInPIE, GetLogsSince ...) are not.
_RC_PIE_START = {"StartPIE", "StartPIEMode"}
_RC_PIE_STOP = {"StopPIE", "StopPIEEx"}
_RC_FOREGROUND = {"InjectKey", "InjectAxis", "InjectGamepad", "InjectMouseButton",
                  "InjectMouseMove", "SetMousePosition", "ClickMouse", "HoldKey", "HoldAxis",
                  "InjectXRButton", "InjectXRControllerPose", "ThrowXRController", "NavigateUI", "SelectTab",
                  "PressKeySlate", "HoldKeySlate",
                  "CaptureViewportWithUI", "CaptureLevelViewport", "DumpViewportUI"}

# `uap exec` / `exec-file` stay ungated (they are the generic transport), EXCEPT for Python that
# requests a play session: that is a `pie start` by another name and holds the machine the same
# way. Matched on the editor APIs that start (or stop) PIE, including the plugin's own.
_EXEC_PIE_START_RE = re.compile(
    r"\b(editor_request_begin_play|editor_play_simulate|editor_request_play_session|"
    r"request_play_session|start_pie(_mode)?|StartPIE(Mode)?|RequestPlaySession)\b")
_EXEC_PIE_STOP_RE = re.compile(
    r"\b(editor_request_end_play|stop_pie(_ex)?|StopPIE(Ex)?|RequestEndPlayMap)\b")


def _pie_state_for_lease(project: str | None) -> tuple[bool | None, str]:
    """Best-effort "is this editor still in PIE", for the release guard.

    Returns (in_progress, how). `None` means the question could not be asked at all (editor down /
    RC unreachable) -- a dead editor has no PIE session, so the caller proceeds. Prefers the exact
    verb and degrades to IsInPIE on an older plugin copy; either answer is enough to refuse.
    """
    for func in ("IsPIEInProgress", "IsInPIE"):
        try:
            return bool(_rc_call(func, {}, project)), func
        except AgentError as exc:
            if _is_missing_verb(exc):
                continue        # older plugin copy: try the narrower verb
            return None, "unreachable"
        except Exception:
            return None, "unreachable"
    return None, "unreachable"


def _task_label(args, reason=None) -> str:
    """The human task label for this call: --task, else $UAP_TASK, else the agent's open report
    title, else "<reason> (<agent>)" -- so the overlay never shows "none set" for a tokened agent."""
    explicit = _coord.sanitize_label(getattr(args, "task_label", None)) or _coord.default_task()
    if explicit:
        return explicit
    agent = getattr(args, "agent", None) or os.environ.get("UAP_AGENT_ID")
    return _coord.fallback_task(agent, reason) if agent else ""


def _requested_by(args, agent: str) -> str:
    """Who a mechanical lease token is really acting for.

    `--requested-by` wins. Otherwise $UAP_AGENT_ID, when it names somebody OTHER than `agent`:
    `Restart-Editor.ps1` takes its lease as `rebuild-<pid>`, so without this a director looking
    at the queue sees a bare pid and no owner. The agent that ran the script has its own token in
    the environment, which the script's child `uap` processes inherit.
    """
    explicit = _coord.sanitize_label(getattr(args, "requested_by", None))
    if explicit:
        return explicit
    env = _coord.sanitize_label(os.environ.get("UAP_AGENT_ID"))
    return env if env and env != agent else ""


def _lease(args) -> int:
    """Multi-agent coordination lease for a shared editor. See docs/agent-coordination.md."""
    try:
        return _lease_inner(args)
    except _coord.CoordinationError as exc:
        # The lease could not be decided safely, so it was not decided. Say that as a structured
        # refusal rather than a traceback: a traceback through a PowerShell tool comes back as
        # NativeCommandError with the message stripped, which reads as a silent failure.
        _emit({"ok": False, "coordination_unsafe": True, "cmd": f"lease {args.lease_cmd}",
               "busy": isinstance(exc, _coord.LeaseUnavailable),      # True = just retry
               "error": str(exc),
               "hint": "nothing was granted or released. Retry; if it persists, `uap lease "
                       "status` and check no agent is wedged holding the editor."})
        return 1


def _lease_inner(args) -> int:
    proj = getattr(args, "project", "") or _env_project()
    cmd = args.lease_cmd
    if cmd in ("acquire", "wait"):
        if getattr(args, "progress", False):
            os.environ["UAP_LEASE_PROGRESS"] = "1"
        task = _task_label(args, getattr(args, "reason", None))
        mb = _max_block(args)
        if cmd == "acquire":
            res = _coord.acquire(proj, args.mode, reason=args.reason, agent=args.agent,
                                 pid=args.pid, wait=args.wait, ttl=args.ttl, task=task,
                                 requested_by=_requested_by(
                                     args, args.agent or _coord.default_agent_id()),
                                 max_block=mb)
            mode, reason, pid, ttl, wait = args.mode, args.reason, args.pid, args.ttl, args.wait
        else:
            secs = args.seconds if args.seconds is not None else (mb if mb is not None else 110.0)
            res = _coord.wait_turn(proj, agent=args.agent, seconds=secs, mode=args.mode,
                                   reason=args.reason, task=task or None)
            mode, reason = res.get("mode") or "exclusive", res.get("reason") or ""
            pid, ttl, wait, mb = 0, None, secs, secs
        # A declared foreground hold (pie / level / input ...) is a claim on the whole
        # workstation, not just this project's editor, so take the machine turn as well. If the
        # OTHER project has it, give the project lease straight back rather than sitting on a
        # half-held claim that blocks this project's other agents for nothing.
        if res.get("granted") and not res.get("already_held") \
                and _lease_takes_machine(mode, reason) and _coord.machine_lock_enabled():
            mach = _coord.acquire_machine(proj, reason=reason, agent=res["agent"],
                                          pid=pid, wait=wait if mb is None else min(wait, mb),
                                          ttl=ttl, task=task)
            if mach.get("busy"):
                res = dict(mach)
                res["hint"] = ("another PROJECT on this machine holds the foreground; your "
                               "project lease was released again so it does not block your own "
                               "team. `uap lease machine-status` names the holder.")
                try:
                    _coord.release(proj, agent=res["agent"])
                except _coord.LeaseUnavailable as exc:
                    res["error"] = str(exc)
                    res["hint"] = ("another PROJECT holds the machine and your project lease "
                                   "could NOT be given back. Run `uap lease release`.")
            else:
                res["machine"] = mach
    elif cmd == "machine-status":
        res = _coord.machine_status()
    elif cmd == "machine-release":
        # "Only if it is yours": a teammate on the same project is not you. `pie stop` and the
        # exclusive holder's `lease release` are the project-wide ways out; --force the override.
        res = _coord.release_machine(agent=args.agent, project=None if args.force else proj,
                                     force=args.force, project_wide=False)
    elif cmd == "release":
        # Releasing says "the editor is free"; the next agent takes the lease on that word alone.
        # A release granted while PIE is still live is therefore worse than a stop that lies: by
        # the time anyone notices, a DIFFERENT agent is already driving an editor mid-session, and
        # nothing in the system will ever tell either of them. So check, and refuse.
        # Fail-open on an unreachable editor (nothing to protect) and --force for a deliberate
        # handover of a live session.
        # A WAITER (queued, not holding) owns no editor session: the live PIE is the holder's.
        # Dropping its queue slot frees nothing, so it is never refused -- else a dead agent's slot
        # sits ahead of live work until its heartbeat/park expires.
        _waiter_only = _coord.is_waiter_only(proj, agent=args.agent or _coord.default_agent_id())
        if _waiter_only:
            live, how = None, "skipped (waiter, holds nothing)"
        else:
            live, how = (None, "skipped (--force)") if args.force else _pie_state_for_lease(proj)
        if live:
            res = {"ok": False, "released": False, "pie_live": True, "checked_with": how,
                   "agent": args.agent or _coord.default_agent_id(),
                   "error": ("refusing to release the editor lease: PIE is still in progress, so "
                             "the editor is NOT free. Run `uap pie stop` (it now waits for the "
                             "teardown and fails if it does not happen), then release. Pass "
                             "--force only if you deliberately mean to hand over a live session.")}
        else:
            # The agent that held the editor hands it back on Standalone / 1 client, whatever test
            # layout it set. Before the release: afterwards the next agent may already be driving.
            _net = None
            if not _waiter_only and not args.force and _coord.holds_exclusive(
                    proj, agent=args.agent or _coord.default_agent_id()):
                _net = _enforce_standalone_net(proj, "lease release")
            res = _coord.release(proj, agent=args.agent)
            if _net is not None:
                res["play_settings"] = _net
            res["pie_live"] = live
            if not _waiter_only and res.get("ok", True):
                res["exec_callbacks_released"] = _release_exec_callbacks(proj, args.agent)
            if _waiter_only:
                res["released_from_queue"] = True
                res["released"] = True
            res["checked_with"] = how
            # Releasing the editor also gives the machine back: the agent has just proved PIE is
            # down, which is the whole reason the other project was waiting. Project-wide only
            # for the agent that actually held the project's exclusive turn (whose session a
            # teammate's `pie start` hold belongs to); anyone else frees only its OWN hold. It was
            # project-wide for every caller, so a bystander's `lease release` -- with the editor
            # too busy to answer the PIE check -- freed the holder's machine turn mid-session.
            # An evicted note (`lease_evicted`) means the caller's lease was already voided, so it
            # owns no project turn: it frees only its own hold, never another agent's (a restart
            # evicted `highlight`, whose release then freed `carryjitter`'s machine turn).
            try:
                res["machine"] = _coord.release_machine(
                    agent=res["agent"], project=proj,
                    project_wide=bool(res.get("was_exclusive")))
            except _coord.LeaseUnavailable as exc:
                res.update({"ok": False, "busy": True, "coordination_unsafe": True,
                            "error": str(exc),
                            "hint": "the project lease was released but the machine hold was "
                                    "not. Run the same `uap lease release` again."})
    elif cmd == "heartbeat":
        res = _coord.heartbeat(proj, agent=args.agent, task=_task_label(args))
        # ...and the machine hold that went with the lease. A `2p` session is driven through
        # `screenshot --window` and `exec --instance`, which never touch the machine lock, so
        # without this the hold aged out under a live two-client test.
        try:
            res["machine_refreshed"] = _coord.heartbeat_machine(
                proj, agent=args.agent or _coord.default_agent_id())
        except _coord.CoordinationError:
            res["machine_refreshed"] = False
    else:  # status
        res = _coord.status(proj)
        # A note on disk is the cheap precondition; only then pay for the RC probe, so a healthy
        # editor never makes `lease status` slower.
        _attach_down_note(res, only_if=lambda: _editor_unreachable_quick(proj))
        # Contention is only legible with both scopes side by side: "my project lease is free"
        # explains nothing when what is actually blocking you is the other project's PIE.
        res["machine"] = _coord.machine_status()
    _emit(res)
    return 0 if res.get("ok", True) else 1


def _editor_unreachable_quick(project) -> bool:
    """True when the editor's RC does not answer (reuses the quick `status` probe)."""
    try:
        _status_probe(project)
        return False
    except AgentError:
        return True
    except Exception:
        return False


def _rebuild(args) -> int:
    """Rebuild broker verbs. See rebuild_broker.py."""
    from unreal_agent_player import rebuild_broker as _rb

    proj = getattr(args, "project", "") or _env_project()
    agent = getattr(args, "agent", None) or os.environ.get("UAP_AGENT_ID") or ""
    cmd = args.rebuild_cmd
    try:
        if cmd == "request":
            res = _rb.request(proj, agent=agent, task=_task_label(args, args.reason),
                              reason=args.reason)
        elif cmd == "wait":
            mb = _max_block(args)
            secs = args.seconds if args.seconds is not None else (mb if mb is not None else 110.0)
            res = _rb.wait(proj, agent=agent, seconds=secs)
        elif cmd == "cancel":
            res = _rb.cancel(proj, agent=agent, request_id=getattr(args, "request", "") or "")
        elif cmd == "status":
            res = _rb.status(proj)
        else:
            res = _rb.serve(proj, window=args.window)
    except _coord.CoordinationError as exc:
        res = {"ok": False, "coordination_unsafe": True, "cmd": f"rebuild {cmd}",
               "error": str(exc)}
    _emit(res)
    return 0 if res.get("ok") else 1


def _lease_takes_machine(mode: str, reason: str) -> bool:
    """Does this `lease acquire` also take the machine-wide lock?

    Every EXCLUSIVE lease does, whatever its reason, except `rebuild*` / `relaunch*`. It used to be
    a fixed list (pie / level / input / screenshot / click / nav), so School's Out's `--reason 2p`
    -- a two-client game test, the most foreground-hungry thing either project does -- took only
    its project lease, and Project Broken Wings was granted the machine and started PIE under it
    (2026-10-22). An allow-list fails open on every reason nobody thought of; this fails closed.

    A rebuild stays exempt: it is CPU-heavy but takes neither the keyboard nor a game window, and
    blocking the other project for a 20-minute rebuild TTL is the worse trade. Shared leases are
    concurrent reads and never take it.
    """
    return mode == "exclusive" and not _coord._is_rebuild_reason(reason)


def _env_project() -> str:
    """Default editor target. Comes from $UAP_PROJECT -- which the per-project uap.ps1 launcher
    pins -- so a command run from a project's launcher targets THAT editor. Empty (no launcher,
    no env) means 'first editor that answers', NOT a hardcoded project: a hardcoded default made
    commands cross-target the wrong editor (e.g. starting PIE in the wrong project)."""
    return os.environ.get("UAP_PROJECT", "")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="uap")
    sub = p.add_subparsers(dest="cmd", required=True)

    # ONE flag set, accepted by EVERY verb -- including the ones that never touch the editor.
    # The documented workflow tells agents to pass the SAME --agent token on every related call,
    # so appending it everywhere is the natural behaviour; a verb that hard-errored on it
    # (`report assert ... --agent <tok>`: "unrecognized arguments") broke whole runs. --project
    # is the same class of trap, so it lives here too. Verbs that do not touch the editor accept
    # and ignore both rather than failing.
    #
    # --project also carries the per-editor targeting: the RC HTTP port is resolved per editor
    # (by project), so two open editors are each addressed on their own port instead of both
    # hitting 30010. Empty means "first editor that answers", never a hardcoded project.
    proj = argparse.ArgumentParser(add_help=False)
    proj.add_argument("--agent", default=None,
                      help="your lease token (default $UAP_AGENT_ID). If ANOTHER agent holds "
                           "the exclusive lease an editor op waits for it; passing your own "
                           "token is what stops your own lease from blocking you. Accepted "
                           "(and ignored) on verbs that do not touch the editor.")
    # dest is task_label, not task: `report start` already has a positional called `task`.
    proj.add_argument("--task", dest="task_label", default=None, metavar="TEXT",
                      help="short human label for what you are doing (default $UAP_TASK; the "
                           "flag wins). Shown next to your --agent token by `uap lease status` "
                           "and in the editor's uap overlay, for you as lease holder AND while "
                           "you wait. Display only; truncated to 80 chars.")
    proj.add_argument("--project", default=_env_project(),
                      help="editor to target (default $UAP_PROJECT); RC port resolved per "
                           "project. Ignored by verbs that do not touch the editor.")
    # --project picks the PROJECT. It does not pick the INSTANCE: a `-game` standalone client
    # (what launch_2p_standalone.ps1 starts) reports the same project file path as the editor
    # and answers the same discovery, so pinning the project alone let `exec` land on a client
    # and answer None for every editor subsystem. The default is now the editor, always;
    # this flag is how you ask for something else on purpose.
    proj.add_argument("--instance", default=os.environ.get("UAP_INSTANCE") or None,
                      help="which instance of that project: 'editor' (default), 'pid:<n>', or "
                           "the client's exact -DevAuthToolName= (e.g. Context_2; never a "
                           "substring). A named client another agent launched is refused unless "
                           "--any-agent. `uap instances` lists what is answering.")
    proj.add_argument("--any-agent", dest="any_agent", action="store_true", default=False,
                      help="let --instance <name> reach a client launched by a DIFFERENT agent.")
    # Which PIE client of a multi-client session (PlayNumberOfClients > 1). Without it every
    # verb acts on the FIRST game world, so a net client could never be driven. In-engine
    # injection: it needs no focus and never raises a window. [17tm466z4a6]
    proj.add_argument("--client", default=os.environ.get("UAP_CLIENT") or None, metavar="N|all",
                      help="which PIE client the input / click / read-ui verbs act on: its PIE "
                           "instance index (0, 1, ...; `uap input clients` lists them) or 'all'. "
                           "Default $UAP_CLIENT, else the first game world (unchanged). "
                           "`screenshot --client N` captures that client's own viewport; "
                           "`exec`/`exec-file --client N` run with that client's PIE world as "
                           "UAP_WORLD (and as get_game_world()), refusing a client that is not there.")
    # Output mode + harness-safe waiting, accepted by every verb like the flags above.
    proj.add_argument("--brief", action="store_true", default=False,
                      help="compact output (also $UAP_OUTPUT=brief). Opt-in; default unchanged.")
    proj.add_argument("--full", action="store_true", default=False,
                      help="force the default (full) output even when $UAP_OUTPUT=brief")
    proj.add_argument("--max-block", dest="max_block", type=float, default=None, metavar="S",
                      help="return within S seconds from any wait (default $UAP_MAX_BLOCK, "
                           "unset = old behaviour). A lease acquire keeps its queue place; "
                           "resume with `uap lease wait`.")
    common = proj

    for name, text in (("help", "short index; `help <verb>` for detail, `help --all` for all"),
                       ("tools", "alias of help")):
        hlp = sub.add_parser(name, parents=[common], help=text)
        hlp.add_argument("topic", nargs="?", default=None, help="verb or topic")
        hlp.add_argument("--all", action="store_true", help="the whole catalog (old `uap help`)")
        hlp.set_defaults(func=_help)

    rep = sub.add_parser("report").add_subparsers(dest="rcmd", required=True)
    rs = rep.add_parser("start", parents=[common])
    rs.add_argument("task")
    # (--project comes from the shared parent; report start records it on the session.)
    # Screenshot proof is REQUIRED by default: `finish pass` auto-downgrades to fail unless a
    # screenshot is attached. --require-screenshot is the (now redundant) explicit-on;
    # --no-require-screenshot opts out for a genuinely headless/no-visual check.
    rs.add_argument("--require-screenshot", dest="require_screenshot", action="store_true",
                    default=True, help="(default) require a screenshot for a passing report")
    rs.add_argument("--no-require-screenshot", dest="require_screenshot", action="store_false",
                    help="rare: allow a pass with no screenshot (justify in the summary)")
    # Reports are one per --agent token. A TOKENLESS start while another agent's report is open
    # is refused; --takeover closes that one instead, for a report left by a session that is gone.
    rs.add_argument("--takeover", action="store_true",
                    help="tokenless start only: close the one other open report as `incomplete` "
                         "and render it. Only for a report left behind by a session that is "
                         "gone; with --agent <token> you never need it")
    rs.set_defaults(func=_report_start)
    ra = rep.add_parser("assert", parents=[common])
    ra.add_argument("label")
    ra.add_argument("verdict", choices=["pass", "fail"])
    ra.add_argument("evidence", nargs="?", default="")
    ra.set_defaults(func=_report_assert)
    rn = rep.add_parser("note", parents=[common])
    rn.add_argument("text")
    rn.set_defaults(func=_report_note)
    rd = rep.add_parser("diag", parents=[common])
    # --project (shared parent) selects the editor these diagnostics are read from, via exec.
    rd.set_defaults(func=_report_diag)
    rsh = rep.add_parser("screenshot", parents=[common])
    rsh.add_argument("file", nargs="?", default=None)
    rsh.add_argument("--caption", default="")
    rsh.add_argument("--png", action="store_true",
                     help="keep a PNG as PNG in the report (default: re-encoded to JPEG q85)")
    rsh.add_argument("--source", default=None, metavar="device:quest:SERIAL|device:frame:HOST",
                     help="uap captures from that device itself (adb screencap / ssh) and stamps "
                          "it as the source, which counts as pass proof. Only a device spec uap "
                          "then verifies by capturing is accepted; a hand-typed source cannot "
                          "be recorded. <file> = where to save (default: the report folder)")
    rsh.set_defaults(func=_report_screenshot)
    rf = rep.add_parser("finish", parents=[common])
    rf.add_argument("verdict", choices=["pass", "fail"])
    rf.add_argument("summary", nargs="?", default=None)
    rf.add_argument("--summary", dest="summary_flag", default=None, metavar="TEXT",
                    help="alias for the positional summary")
    rf.add_argument("--summary-file", default=None, metavar="PATH",
                    help="read the summary from a file, - for stdin (UTF-8, or a BOM-marked "
                         "UTF-16). Use it for long or quoted text: a command line stops at "
                         "32767 characters and shells split quotes. A project's uap.ps1 takes "
                         "no PowerShell pipe: give it a path")
    rf.add_argument("--keep-pie", action="store_true",
                    help="do not auto-stop PIE on finish (default: stop it so a finished test "
                         "never leaves the editor stuck in Play-In-Editor)")
    rf.add_argument("--no-open", dest="no_open", action="store_true",
                    help="do not open the report in a browser (it wins over --open). Same as "
                         "UAP_REPORT_NO_OPEN=1")
    rf.add_argument("--open", dest="open_report", action="store_true",
                    help="open the finished report in a browser window (the default; kept for old "
                         "callers). The path is always printed. The report REPLACES the "
                         "window the previous one opened rather than piling up a tab per run")
    rf.set_defaults(func=_report_finish)

    st = sub.add_parser("status", parents=[proj])
    st.add_argument("--contract", action="store_true",
                    help="fetch the CLI/plugin contract in brief mode too (the default shape "
                         "always includes it)")
    st.set_defaults(func=_status)
    rcp = sub.add_parser("rc", parents=[proj])
    rcp.add_argument("rc_func")
    rcp.add_argument("params", nargs="*",
                     help="key=value pairs (e.g. Command=stat fps KeyName=E bPressed=true) "
                          "or a single JSON object")
    rcp.set_defaults(func=_rc)
    con = sub.add_parser("console", parents=[proj],
                         help="run one console command in the game world (no Python; "
                              "= rc ExecuteConsoleCommand); --client N picks a PIE client")
    con.add_argument("console_cmd", nargs="+", help="the console command, e.g. stat fps")
    con.set_defaults(func=_console)
    netp = sub.add_parser("net", parents=[proj],
                          help="net emulation on the game world: lag <ms> | loss <pct> | timeout | off "
                               "(a standalone -game client via --instance pid:N)")
    netp.add_argument("net_verb", choices=sorted(_NET_VERBS))
    netp.add_argument("net_value", nargs="?", type=int, default=None)
    netp.set_defaults(func=_net)
    rcb = sub.add_parser("rc-batch", parents=[proj],
                         help="run several console commands in ONE engine frame "
                              "(one Remote Control /remote/batch PUT)")
    rcb.add_argument("commands", nargs="+", help="console commands, one per argument")
    rcb.set_defaults(func=_rc_batch)
    inst = sub.add_parser("instances", parents=[proj],
                          help="list every Unreal process answering remote-exec discovery "
                               "(editor vs -game client), and which one verbs will target")
    inst.set_defaults(func=_instances)
    ex = sub.add_parser("exec", parents=[proj])
    ex.add_argument("code")
    ex.add_argument("--unsafe-level-load", action="store_true", default=False,
                    help="run Python that swaps the editor level (load_level / load_map ...). "
                         "Refused by default: it has killed the shared editor. Use `uap level open`.")
    ex.add_argument("--allow-pie-writes", action="store_true", default=False,
                    help="run Python that writes properties/transforms/attachments on a live PIE "
                         "world (set_editor_property, set_actor_*, k2_set_*, attach_to_*). Refused by "
                         "default: it crashed the shared editor (0BD72FF1). Prints a loud warning.")
    ex.add_argument("--allow-pie-transition", action="store_true", default=False,
                    help="run even while PIE is starting/stopping. Refused by default (waits up to "
                         "$UAP_PIE_TRANSITION_WAIT, 30s): editor Python during a PIE transition "
                         "crashes the shared editor (TaskGraph RecursionGuard).")
    ex.add_argument("--defer", action="store_true", default=False,
                    help="treat CODE as a CONSOLE command (e.g. `ke <actor> <func>`) and queue it for the "
                         "next game tick in the --client world (default client 0) of the --instance "
                         "process (default the editor), OUTSIDE the Python "
                         "script guard, so Server RPCs it triggers go over the network. Python cannot be "
                         "deferred this way. exec warns (EXEC_NET_LOCAL) when plain Python runs in a "
                         "non-Standalone world, because its RPCs run locally.")
    ex.add_argument("--shared-globals", action="store_true", default=False,
                    help="run in the editor's ONE shared console globals dict (the old behaviour) "
                         "instead of a private namespace per run. Use it for a script that defines "
                         "helpers / sets config globals (AO_TEXTURE_MODE, HS_SAVE ...) in one call "
                         "and reads them in a later call; pass it on BOTH calls. Default is isolated: "
                         "an isolated run that reads a name only the shared dict has gets a NameError "
                         "hint (or a WARNING for globals().get('X')) pointing here.")
    ex.set_defaults(func=_exec)
    exf = sub.add_parser("exec-file", parents=[proj])
    exf.add_argument("path")
    exf.add_argument("--unsafe-level-load", action="store_true", default=False,
                     help="accepted for symmetry with `exec`; exec-file only WARNS about load_level "
                          "(builder scripts open their own map) but REFUSES new_level. Prefer `uap level open`.")
    exf.add_argument("--allow-pie-writes", action="store_true", default=False,
                    help="run Python that writes properties/transforms/attachments on a live PIE "
                         "world (set_editor_property, set_actor_*, k2_set_*, attach_to_*). Refused by "
                         "default: it crashed the shared editor (0BD72FF1). Prints a loud warning.")
    exf.add_argument("--allow-pie-transition", action="store_true", default=False,
                    help="run even while PIE is starting/stopping. Refused by default (waits up to "
                         "$UAP_PIE_TRANSITION_WAIT, 30s): editor Python during a PIE transition "
                         "crashes the shared editor (TaskGraph RecursionGuard).")
    exf.add_argument("--shared-globals", action="store_true", default=False,
                    help="run in the editor's ONE shared console globals dict (the old behaviour) "
                         "instead of a private namespace per run. Use it for a script that defines "
                         "helpers / sets config globals (AO_TEXTURE_MODE, HS_SAVE ...) in one call "
                         "and reads them in a later call; pass it on BOTH calls. Default is isolated: "
                         "an isolated run that reads a name only the shared dict has gets a NameError "
                         "hint (or a WARNING for globals().get('X')) pointing here.")
    exf.set_defaults(func=_exec_file)
    asp = sub.add_parser("asset", help="asset operations that verify their result")
    assub = asp.add_subparsers(dest="asset_cmd", required=True)
    asr = assub.add_parser("rename", parents=[proj],
                           help="rename an asset and read the state back: ok:false (never a silent "
                                "ok:true) when the engine's CDO-reference modal auto-cancelled it")
    asr.add_argument("old", help="/Game/... asset path to rename")
    asr.add_argument("new", help="/Game/... asset path to rename to")
    asr.set_defaults(func=_asset)
    lv = sub.add_parser("level", help="open / read the editor level SAFELY (never load_level from Python)")
    lvs = lv.add_subparsers(dest="level_cmd", required=True)
    lvo = lvs.add_parser("open", parents=[proj],
                         help="open a map outside Python; refuses during PIE and on a dirty map")
    lvo.add_argument("map", help="/Game/Maps/L_X, /Game/Maps/L_X.L_X, a unique bare map name, or a "
                                 "Dream map (/MarbleRace/Maps/Map_MarbleRace: its content-only "
                                 "plugin is mounted if needed)")
    lvo.add_argument("--discard", action="store_true", default=False,
                     help="open even if the current map has unsaved changes (they are LOST; "
                          "nothing is ever saved)")
    lvo.add_argument("--timeout", type=float, default=_LEVEL_OPEN_TIMEOUT, metavar="S",
                     help=f"seconds to wait for the load (default {_LEVEL_OPEN_TIMEOUT:.0f})")
    lvo.set_defaults(func=_level)
    lvc = lvs.add_parser("current", parents=[proj],
                         help="the open map, dirty state and PIE state, read from the live editor")
    lvc.set_defaults(func=_level)
    pie = sub.add_parser("pie").add_subparsers(dest="pie_cmd", required=True)
    ps = pie.add_parser("start", parents=[proj])
    ps.add_argument("--mode", choices=["flat", "vr"], default="flat",
                    help="'vr' uses the editor's VR Preview -- the HMD code path (OpenXR input, "
                         "IsHeadMountedDisplayEnabled branches) that flat PIE never takes. "
                         "Needs a connected headset; fails with a reason if there is none.")
    ps.add_argument("--clients", type=int, default=None, metavar="N",
                    help="PlayNumberOfClients (1..16). Alone: listen server + N-1 clients. The "
                         "previous editor layout is restored by `uap pie stop`.")
    ps.add_argument("--net-mode", choices=["standalone", "listen", "client"], default=None,
                    help="PlayNetMode. 'standalone' = every client is its own standalone game, so "
                         "each signs in to Photon/EOS separately (a listen-server client never "
                         "runs the login flow). Create one DevAuthTool credential per client, "
                         "named Context_1..Context_N. Default clients with this flag: 2.")
    ps.add_argument("--separate-processes", action="store_true",
                    help="clear 'Run Under One Process' (each client a separate OS process). "
                         "Default is one process, which uap input/--client can drive.")
    ps.add_argument("--no-wait", action="store_true",
                    help="return as soon as the session is QUEUED instead of waiting for the "
                         "play world. Fire-and-forget: the world does not exist when it returns, "
                         "so follow it with `uap pie wait <seconds>` before reading anything and "
                         "NEVER end a turn on it. Only for a caller that genuinely has other work "
                         "to do while PIE comes up.")
    ps.add_argument("--timeout", type=float, default=None,
                    help="max seconds to wait for the play world to be LIVE (default 60, "
                         "$UAP_PIE_START_TIMEOUT). A normal start is 1-5s. On timeout the verb "
                         "FAILS and says the session may still be queued, rather than acking a "
                         "start that has not happened.")
    ps.add_argument("--no-head", dest="no_head", action="store_true",
                    help="do not place the default standing head. A VR pawn in flat PIE has no "
                         "HMD, so its camera would sit on the floor; by default `pie start` puts "
                         "the head at eye height (every client, kept across respawn).")
    ps.add_argument("--head-height", dest="head_height", type=float, default=None,
                    help="eye height of the default head, tracking-space cm "
                         "(default 170, $UAP_HEAD_HEIGHT)")
    ps.set_defaults(func=_pie)
    pst = pie.add_parser("stop", parents=[proj])
    pst.add_argument("--timeout", type=float, default=None,
                     help="max seconds to wait for teardown to be CONFIRMED (default 30, "
                          "$UAP_PIE_STOP_TIMEOUT). On timeout the verb fails rather than "
                          "acking a stop that did not happen.")
    pst.set_defaults(func=_pie)
    pw = pie.add_parser("wait", parents=[proj])
    pw.add_argument("seconds", type=float, help="max seconds to wait for PIE to be live")
    pw.set_defaults(func=_pie)

    ru = sub.add_parser("read-ui", parents=[proj],
                        help="list on-screen text: UMG widgets plus code-built Slate (source:slate)")
    ru.set_defaults(func=_read_ui)
    stt = sub.add_parser("stat", parents=[proj],
                         help="read a perf stat group: unit|fps|gpu|draw|rhi (rhi = draw calls + "
                              "primitives of the last frame; 'unavailable', never 0, if not compiled in)")
    stt.add_argument("group", help="unit | fps | gpu | draw | rhi")
    stt.set_defaults(func=_stat)
    cl = sub.add_parser("click", parents=[proj], help="click an on-screen UMG element by its text")
    cl.add_argument("label", nargs="?", default=None, help="visible text of the element to click")
    cl.add_argument("--world", action="store_true",
                    help="press a WORLD-SPACE (VR menu / kiosk) widget instead of the 2D viewport "
                         "layer: the plugin aims its own widget-interaction laser at LABEL and "
                         "presses it, no headset needed. In-engine only")
    cl.add_argument("--index", type=int, default=None,
                    help="which one when several controls read LABEL: the `index` that `read-ui` "
                         "(or, with --world, `--world --list`) prints. Without it the first in "
                         "screen order is clicked and the reply lists them all in `matches`")
    cl.add_argument("--hover", action="store_true", help="with --world: aim only, do not press")
    cl.add_argument("--list", dest="list_world", action="store_true",
                    help="with --world: list every addressable world-space text and exit")
    cl.add_argument("--seeded-ids", dest="seeded_ids", default=None, metavar="ID,ID",
                    help="REQUIRED to click Accept / Accept all / Decline all / Remove / Block on "
                         "a social screen (friends, requests, party, crew): every fake id your "
                         "test seeded. The click goes out only when the frame shows all of them "
                         "and no extra row; otherwise it is refused and nothing is sent")
    cl.set_defaults(func=_click)
    tb = sub.add_parser("tab", parents=[proj], help="select a CommonUI tab by its id")
    tb.add_argument("tab_id")
    tb.set_defaults(func=_tab)
    nv = sub.add_parser("nav", parents=[proj], help="UI focus nav (up|down|left|right|accept|back)")
    nv.add_argument("direction", choices=["up", "down", "left", "right", "accept", "back"])
    nv.set_defaults(func=_nav)
    sc = sub.add_parser("screenshot", parents=[proj])
    sc.add_argument("file")
    sc.add_argument("--caption", default="")
    # --window: capture a STANDALONE game client's window (launch_2p_standalone.ps1) from the OS
    # side instead of the editor viewport. No editor is touched, so no lease is consulted.
    sc.add_argument("--window", default=None,
                    help="capture a standalone client's window instead of the editor viewport: "
                         "a Dev Auth context (Context_2), pid:<n>, or a window-title substring. "
                         "Ambiguous matches are refused with the candidates listed.")
    sc.add_argument("--frames", type=int, default=1,
                    help=f"with --window: capture N frames (1..{_MAX_FRAMES}) as motion proof")
    sc.add_argument("--png", action="store_true",
                    help="write a lossless PNG instead of the default JPEG (quality 85, full "
                         "resolution). Only for pixel-exact needs: a PNG is ~10x larger and "
                         "reports full of them filled the disk")
    sc.add_argument("--editor", action="store_true",
                    help="capture the LEVEL EDITOR viewport even while PIE runs (default with no PIE)")
    sc.add_argument("--allow-blank", dest="allow_blank", action="store_true",
                    help="keep a PIE frame that rendered all black / one flat colour. Default: such "
                         "a frame is NOT returned as a screenshot (ok:false, blank:true) because a "
                         "picture of nothing is not proof [17tm466zztw]")
    sc.add_argument("--head-at", dest="head_at", default=None, metavar="ACTOR",
                    help="VR pawn: first place the injected HEAD at --eye-height looking at ACTOR "
                         "(name or label), then capture. Without a head pose a VR pawn's camera "
                         "sits at the tracking origin and the shot is the floor.")
    sc.add_argument("--head", action="store_true",
                    help="VR pawn: place the injected HEAD at --eye-height looking straight ahead")
    sc.add_argument("--eye-height", dest="eye_height", type=float, default=170.0,
                    help="eye height for --head-at/--head, tracking-space cm (default 170)")
    _add_level_pose_args(sc)
    sc.add_argument("--interval-ms", dest="interval_ms", type=int, default=500,
                    help="with --window --frames: milliseconds between frame CAPTURES (default 500). "
                         "Real spacing is frames[].offset_ms / achieved_interval_ms (warning_interval "
                         "is set when capture is slower than asked). File mtimes are NOT the spacing: "
                         "all frames are grabbed first, then encoded and written afterwards.")
    sc.set_defaults(func=_screenshot)
    vp = sub.add_parser("viewport", help="level editor viewport pose (same pane `screenshot` captures)")
    vps = vp.add_subparsers(dest="viewport_cmd", required=True)
    vpp = vps.add_parser("pose", parents=[proj],
                         help="set (when a pose flag is given) and ALWAYS read back the pose + pane")
    _add_level_pose_args(vpp)
    vpp.set_defaults(func=_viewport)

    def _add_slate_key_args(p):
        p.add_argument("--slate", action="store_true",
                       help="send the key through SLATE (FSlateApplication::ProcessKeyDownEvent), "
                            "like a real keypress: Slate input pre-processors (IInputProcessor) and "
                            "the focused widget's NativeOnPreviewKeyDown / NativeOnKeyDown see it. "
                            "Without it the key takes the game-viewport route, BELOW Slate, which "
                            "only gameplay / Enhanced Input sees. Refused unless the Slate user's "
                            "focus is inside the target client's game viewport")
        p.add_argument("--user", type=int, default=None, metavar="N",
                       help="with --slate: stamp Slate user N (default: the user whose focus holds "
                            "the game viewport). Refused loudly if Slate has no user N")

    # Sustained input. The plugin re-asserts the input every frame in-engine for the duration,
    # which is the only way to hold anything across a ~1s CLI round-trip -- and the only way to
    # drive an analog stick at all, since a real stick re-sends its value every frame.
    inp = sub.add_parser("input", help="hold a key / drive an analog axis for N seconds")
    inps = inp.add_subparsers(dest="input_cmd", required=True)
    ih = inps.add_parser("hold", parents=[proj], help="hold a digital key for N seconds")
    ih.add_argument("key", help="FKey name, e.g. W / SpaceBar / OculusTouch_Right_Trigger_Click")
    ih.add_argument("--seconds", type=float, default=1.0)
    ih.add_argument("--wait", action="store_true",
                    help="block until the hold expires (default: return immediately so you can "
                         "read game state WHILE it is held; the result then carries "
                         "ends_in_seconds / ends_at_epoch)")
    ih.add_argument("--overlap", action="store_true",
                    help="allow this hold to run ALONGSIDE one already active (e.g. two stick "
                         "axes at once). Without it a hold on a DIFFERENT key while another is "
                         "still running is refused, because back-to-back holds used to overlap "
                         "silently and the pawn kept moving after the caller thought it stopped")
    _add_slate_key_args(ih)
    ih.set_defaults(func=_input)
    # One key press, on either route [17tm467crcd]. Without --slate it is InjectKey down + up (the
    # game-viewport route, below Slate); with --slate it enters FSlateApplication like a real key.
    ik = inps.add_parser("key", parents=[proj],
                         help="press a key once (down + up); --slate sends it through Slate so "
                              "input pre-processors and focused widgets see it; --seconds N holds")
    ik.add_argument("key", help="FKey name, e.g. M / Escape / Enter / SpaceBar / Gamepad_FaceButton_Bottom")
    ik.add_argument("--seconds", type=float, default=None, metavar="N",
                    help="HOLD instead of a single press (same as `input hold`, incl. --wait and "
                         "--overlap); on the Slate route the hold auto-repeats at the OS cadence")
    ik.add_argument("--wait", action="store_true", help="with --seconds: block until the hold expires")
    ik.add_argument("--overlap", action="store_true",
                    help="with --seconds: allow it to run alongside another hold")
    _add_slate_key_args(ik)
    ik.set_defaults(func=_input)
    ia = inps.add_parser("axis", parents=[proj],
                         help="drive an analog axis FKey for N seconds (VR/gamepad sticks)")
    ia.add_argument("key", help="axis FKey, e.g. OculusTouch_Left_Thumbstick_Y or Gamepad_LeftY")
    ia.add_argument("value", type=float, help="-1.0 .. 1.0")
    ia.add_argument("--seconds", type=float, default=1.0)
    ia.add_argument("--wait", action="store_true", help="block until the hold expires")
    ia.add_argument("--overlap", action="store_true",
                    help="allow this hold to run ALONGSIDE one already active -- which is the "
                         "normal thing for two stick axes (X and Y together). Without it a hold "
                         "on a DIFFERENT key while another is still running is refused")
    # Slate DISCARDS an input event whose user index does not match the handler's owning user
    # (FAnalogCursor::IsRelevantInput -- engine AnalogCursor.cpp:192). Without --user the sample
    # takes the game-viewport route, which never enters the Slate pre-processor chain at all, so
    # an analog/virtual cursor sees nothing either way. --user picks the Slate route AND the user.
    ia.add_argument("--user", type=int, default=None, metavar="N",
                    help="drive the SLATE route as Slate user N (what an analog/virtual cursor "
                         "or any input pre-processor sees). Omit for the game-viewport route "
                         "(gameplay/Enhanced Input). Refuses loudly if Slate has no user N")
    ia.set_defaults(func=_input)
    iact = inps.add_parser("action", parents=[proj],
                           help="inject an Enhanced Input ACTION value (InjectInputForAction), the "
                                "way an OpenXR controller does -- reaches action-driven logic a key "
                                "injection cannot (e.g. the VR pawn jump stick)")
    iact.add_argument("path", help="UInputAction path, e.g. /Game/VRE/Input/Actions/MotionControllerThumbRight_Y")
    iact.add_argument("value", type=float, nargs="?", default=1.0,
                      help="action value (bool actions: >0.5 = pressed). One injection lasts one "
                           "input tick; feed 0 after to release / re-arm an edge gate")
    iact.add_argument("--seconds", type=float, default=None, metavar="S",
                      help="HOLD the value: re-inject every engine tick in-engine for S seconds, then "
                           "inject 0. Needed for locomotion (ControllerMovementLeft/Right): a single "
                           "injection lasts one tick and walks 0 cm")
    iact.set_defaults(func=_input)
    ir = inps.add_parser("release", parents=[proj],
                         help="end ONE named hold early (--all: every hold + flush, recovery)")
    ir.add_argument("key", nargs="?", default="", help="FKey name to release (only that key)")
    ir.add_argument("--all", action="store_true",
                    help="release EVERY hold and flush every pressed key (stuck-key recovery)")
    ir.set_defaults(func=_input)
    isq = inps.add_parser("sequence", parents=[proj],
                          help="play a whole TIMED input script in-engine (exact timing)")
    isq.add_argument("script", nargs="?", default="",
                     help='e.g. "hold W 0-2.0s; press SpaceBar at 0.85s". Statements split on ; or '
                          'newline: hold <Key> A-B | hold <Key> at A for D | press <Key> at T '
                          '[for D] | axis <Key> <v> A-B. Times are seconds after the start '
                          '(0.85, 0.85s, 850ms). JSON ({"steps":[...]}) also accepted')
    isq.add_argument("--file", default=None, help="read the script from a file instead")
    isq.add_argument("--at", default=None, metavar="WHEN",
                     help="when the script's 0 is: omitted = the moment the call lands in the "
                          "engine; +1.5 = 1.5 s after it lands (pinned in-engine); 412.7 = an "
                          "absolute WORLD time of that client")
    isq.add_argument("--wait", action="store_true",
                     help="block until the script has played out, then report how far from the "
                          "script each step actually fired (playback.max_error_ms)")
    isq.add_argument("--dry-run", dest="dry_run", action="store_true",
                     help="parse and print the steps; send nothing")
    isq.set_defaults(func=_input)
    inps.add_parser("sequence-status", parents=[proj],
                    help="recent scripts: when each step ACTUALLY fired (error in ms, frame)"
                    ).set_defaults(func=_input)
    inps.add_parser("status", parents=[proj],
                    help="what is currently held and for how much longer").set_defaults(func=_input)
    inps.add_parser("clients", parents=[proj],
                    help="the PIE clients you can target with --client (index, net mode, window)"
                    ).set_defaults(func=_input)

    # XR controllers: pose / grip / trigger for the injected Quest hands. See _xr.
    xr = sub.add_parser("xr", help="place the injected VR hands, press grip/trigger, emulate the aim pose")
    xrs = xr.add_subparsers(dest="xr_cmd", required=True)
    xp = xrs.add_parser("pose", parents=[proj],
                        help="place one injected controller at a TRACKING-SPACE pose (cm, degrees)")
    xp.add_argument("hand", choices=["left", "right", "head"],
                    help="left|right = a controller; head = the HMD (the server's copy of this "
                         "client's head, which a PIE client never sends on its own)")
    xp.add_argument("x", type=float)
    xp.add_argument("y", type=float)
    xp.add_argument("z", type=float)
    xp.add_argument("--pitch", type=float, default=0.0)
    xp.add_argument("--yaw", type=float, default=0.0)
    xp.add_argument("--roll", type=float, default=0.0)
    xp.add_argument("--rotation", default=None, metavar="PITCH,YAW,ROLL",
                    help="all three angles at once (degrees); overrides --pitch/--yaw/--roll")
    xp.add_argument("--untracked", action="store_true",
                    help="report the pose as NOT tracked (a real device then wins, if one exists)")
    xp.add_argument("--keep-lean", action="store_true", dest="keep_lean",
                    help="head only, opt-in: keep the X/Y of the pose on the camera even when the pawn "
                         "does not retain roomscale (VRExpansion otherwise zeroes them, so a swing/lean "
                         "read off the camera sees only Z). `xr clear head` switches it off")
    xp.set_defaults(func=_xr)
    xc = xrs.add_parser("clear", parents=[proj], help="drop the injected pose (default: both hands; "
                                                       "head = the HMD, all = hands + head)")
    xc.add_argument("hand", nargs="?", default="both", choices=["left", "right", "both", "head", "all"])
    xc.set_defaults(func=_xr)
    xa = xrs.add_parser("aim", parents=[proj],
                        help="--hand H --at TARGET: point that hand's laser at a target in one call. "
                             "on|off|status: opt-in aim-pose emulation, '<Hand>Aim' = grip_to_aim * grip "
                             "(default delta = Quest: pitch -60, loc 7.35 0 -6.73). OFF by default")
    xa.add_argument("mode", nargs="?", default=None, choices=["on", "off", "status"])
    xa.add_argument("--hand", default=None, choices=["left", "right"])
    xa.add_argument("--at", default=None, metavar="TARGET",
                    help="X,Y,Z (world cm) | Actor | Actor.Component. An actor is its name or its class "
                         "(one instance); a widget panel is its component")
    xa.add_argument("--uv", default=None, metavar="U,V",
                    help="spot on a widget panel, fractions 0..1 from the top left (default 0.5,0.5)")
    xa.add_argument("--offset", default=None, metavar="X,Y,Z",
                    help="cm in the component's LOCAL space: aim there instead of at its centre")
    xa.add_argument("--from", dest="from_", default=None, metavar="X,Y,Z|rest",
                    help="where the hand is held, tracking cm (default: where it was posed, else 'rest' = "
                         "ahead of the head on its own side)")
    xa.add_argument("--tolerance", type=float, default=1.0, help="cm, for a point or a panel spot (default 1)")
    xa.add_argument("--loc", type=float, nargs=3, default=None, metavar=("X", "Y", "Z"),
                    help="grip->aim offset in the grip frame, cm (RIGHT hand; left is mirrored)")
    xa.add_argument("--rot", type=float, nargs=3, default=None, metavar=("PITCH", "YAW", "ROLL"),
                    help="grip->aim rotation, degrees (RIGHT hand; left is mirrored)")
    xa.set_defaults(func=_xr)
    xrs.add_parser("state", parents=[proj],
                   help="what the injected controllers answer now: grip pose, aim pose, emulation"
                   ).set_defaults(func=_xr)
    xrl = xrs.add_parser("release", parents=[proj],
                         help="release ONE hand's grip or trigger (axis + click), nothing else")
    xrl.add_argument("hand", choices=["left", "right"])
    xrl.add_argument("control", choices=["grip", "trigger"])
    xrl.set_defaults(func=_xr)
    xth = xrs.add_parser("throw", parents=[proj],
                         help="move a hand at --vel over a few frames IN-ENGINE and release the grip on the "
                              "last one (a real-path throw; needs `xr reach` + `xr grip --seconds 6` first)")
    xth.add_argument("--hand", required=True, choices=["left", "right"])
    xth.add_argument("--vel", required=True, metavar="X,Y,Z",
                     help="hand velocity in cm/s (WORLD space by default; --tracking = the pawn's tracking space). "
                          "A hard throw is 400-800 cm/s")
    xth.add_argument("--frames", type=int, default=8, help="motion frames before the release (default 8, min 2)")
    xth.add_argument("--tracking", action="store_true", help="--vel is in tracking space, not world space")
    xth.set_defaults(func=_xr)
    xre = xrs.add_parser("reach", parents=[proj],
                         help="pose a hand so its GRAB SPHERE sits on an item (then `xr grip`); "
                              "returns the distance hand->target")
    xre.add_argument("hand", choices=["left", "right"])
    xre.add_argument("target", help="actor name/label, or Actor.Component")
    xre.add_argument("--tolerance", type=float, default=2.0, help="cm, default 2 (sphere radius ~4)")
    xre.add_argument("--iterations", type=int, default=4, help="max pose corrections (default 4)")
    xre.add_argument("--rotation", default=None, metavar="PITCH,YAW,ROLL",
                     help="controller orientation (default: keep what it has)")
    xre.add_argument("--offset", default=None, metavar="X,Y,Z",
                     help="cm, in the target component's LOCAL space: reach this point instead of the "
                          "socket / bounds centre (a handle that is not at the origin)")
    xre.set_defaults(func=_xr)
    for verb in ("grip", "trigger"):
        xg = xrs.add_parser(verb, parents=[proj],
                            help=f"hold OculusTouch_<Hand>_{_XR_AXES[verb]} (+ _{_XR_CLICKS[verb]} at >= 0.5) for N seconds "
                                 f"(an `input axis` hold under the hood)")
        xg.add_argument("hand", choices=["left", "right"])
        xg.add_argument("value", type=float, nargs="?", default=1.0, help="0.0 .. 1.0 (default 1)")
        xg.add_argument("--seconds", type=float, default=1.0)
        xg.add_argument("--wait", action="store_true", help="block until the hold expires")
        xg.add_argument("--overlap", action="store_true",
                        help="allow it alongside a hold already running (e.g. grip held, then trigger)")
        xg.add_argument("--no-click", dest="no_click", action="store_true",
                        help=f"do not also hold OculusTouch_<Hand>_{_XR_CLICKS[verb]} (a real controller "
                             f"sends the _Click with the axis once it passes {_XR_CLICK_THRESHOLD})")
        xg.set_defaults(func=_xr)

    # PIE pawn placement: the PIE-safe way to put the pawn next to a test object.
    dv = sub.add_parser("device", help="screenshot a headset build (Quest over adb, Frame over ssh) "
                                       "with verified provenance")
    dvs = dv.add_subparsers(dest="device_cmd", required=True)
    dvsh = dvs.add_parser("screenshot", parents=[proj],
                          help="capture the device screen itself, stamp source=device:..., attach "
                               "to the report; counts as pass proof")
    dvsh.add_argument("file", help="absolute image path to write (.png is saved as .jpg unless --png)")
    dvsh.add_argument("--quest", default=None, metavar="SERIAL", help="adb serial (adb exec-out screencap)")
    dvsh.add_argument("--frame", default=None, metavar="HOST",
                      help="ssh host of the Steam Frame (grim; override with $UAP_FRAME_SHOT_CMD)")
    dvsh.add_argument("--caption", default="")
    dvsh.add_argument("--png", action="store_true", help="write a lossless PNG instead of JPEG q85")
    dvsh.set_defaults(func=_device)
    gm = sub.add_parser("game", help="control a standalone -game client (needs --instance)")
    gms = gm.add_subparsers(dest="game_cmd", required=True)
    gc = gms.add_parser("close", parents=[proj],
                        help="close the client's window in-engine (RequestDestroyWindow, the path a "
                             "player's X takes); no OS input, no activation")
    gc.add_argument("--window", action="store_true", help="accepted for clarity; the window is what closes")
    gc.set_defaults(func=_game)
    pw = sub.add_parser("pawn", help="move the PIE pawn in-engine (teleport / place next to an actor)")
    pws = pw.add_subparsers(dest="pawn_cmd", required=True)
    pt = pws.add_parser("teleport", parents=[proj],
                        help="teleport the PIE pawn to world x y z (cm); optional --yaw faces it. "
                             "PIE world only; no property write (safe vs the exec PIE-write guard)")
    pt.add_argument("x", type=float)
    pt.add_argument("y", type=float)
    pt.add_argument("z", type=float)
    pt.add_argument("--yaw", type=float, default=None, help="world yaw in degrees (pawn + control rotation)")
    pt.add_argument("--player", type=int, default=0, help="player controller index (default 0)")
    pt.set_defaults(func=_pawn)
    pp = pws.add_parser("place", parents=[proj],
                        help="put the PIE pawn --dist cm from an actor (name/label), facing it; "
                             "keeps the pawn's current height")
    pp.add_argument("actor", help="actor name or label (unique match)")
    pp.add_argument("--dist", type=float, required=True, help="horizontal distance to the actor, cm")
    pp.add_argument("--bearing", type=float, default=180.0,
                    help="world direction FROM the actor TO the pawn, degrees (0 = +X, 90 = +Y; default 180)")
    pp.add_argument("--player", type=int, default=0, help="player controller index (default 0)")
    pp.set_defaults(func=_pawn)

    # Any-actor teleport: the PIE-safe way to move a janitor / prop / AI between floors.
    ac = sub.add_parser("actor", help="move ANY PIE actor in-engine (teleport)")
    acs = ac.add_subparsers(dest="actor_cmd", required=True)
    at = acs.add_parser("teleport", parents=[proj],
                        help="teleport an actor (name, label or class) of the PIE world to --x/--y/--z "
                             "(omitted axes keep their value); stops its movement + AI path. "
                             "No property write (safe vs the exec PIE-write guard)")
    at.add_argument("actor", help="actor name, label or class (e.g. BP_Janitor_C); must match one actor unless --all")
    at.add_argument("--x", type=float, default=None, help="world X, cm")
    at.add_argument("--y", type=float, default=None, help="world Y, cm")
    at.add_argument("--z", type=float, default=None, help="world Z, cm")
    at.add_argument("--yaw", type=float, default=None, help="world yaw in degrees")
    at.add_argument("--world", choices=("server", "client"), default="server",
                    help="server = the listen-server world (PIE client 0, default); client = --client N's "
                         "world (default 1)")
    at.add_argument("--all", action="store_true", default=False, help="move every actor that matches")
    at.set_defaults(func=_actor)

    # Mouse position inside a CAPTURED viewport. Not a hold -- a position, which is a different
    # problem: while PIE holds the mouse the pointer cannot be moved at all (Win32 SetCursorPos
    # and FSlateApplication::SetCursorPos are both inert), so the plugin stamps the position
    # onto the injected pointer events instead. See _input_mouse.
    im = inps.add_parser("mouse", help="position/click the mouse inside a captured PIE viewport")
    ims = im.add_subparsers(dest="mouse_cmd", required=True)
    imm = ims.add_parser("move", parents=[proj], help="move the agent cursor to x,y")
    imm.add_argument("x", type=float, help="ABSOLUTE screen pixels -- what `read-ui` reports")
    imm.add_argument("y", type=float)
    imm.set_defaults(func=_input_mouse)
    imc = ims.add_parser("click", parents=[proj],
                         help="press+release at the agent cursor, or at x y if given")
    imc.add_argument("x", type=float, nargs="?", default=None,
                     help="optional; omit to click where `mouse move` left the cursor")
    imc.add_argument("y", type=float, nargs="?", default=None)
    imc.add_argument("--button", default="left",
                     choices=["left", "right", "middle", "xbutton1", "xbutton2"])
    imc.set_defaults(func=_input_mouse)

    # Frame-rate property sampling: sub-second behaviour a ~1s exec round-trip cannot see.
    smp = sub.add_parser("sample", help="record a property per-frame in-engine, return the series")
    smps = smp.add_subparsers(dest="sample_cmd", required=True)
    sst = smps.add_parser("start", parents=[proj], help="sample a property for N seconds")
    sst.add_argument("object", help="object path (/Game/...), an actor name in the live world, "
                                    "or PlayerPawn / PlayerController / PlayerCameraManager")
    sst.add_argument("property", help="dot path, e.g. CharacterMovement.Velocity, or a computed "
                                      "leaf: WorldLocation|WorldRotation|WorldScale|"
                                      "WorldTransform|ForwardVector|Velocity (physics body when simulating)")
    sst.add_argument("--seconds", type=float, default=2.0)
    sst.add_argument("--max-samples", dest="max_samples", type=int, default=5000)
    sst.add_argument("--no-wait", dest="no_wait", action="store_true",
                     help="return as soon as sampling starts (read it later with `sample read`)")
    sst.add_argument("--summary", action="store_true",
                     help="omit the raw series; keep only the stats")
    sst.add_argument("--name", default=None,
                     help="name this series so several run at once (e.g. --name pawn, --name fps); "
                          "starting a name that is already held REPLACES only that one. No --name "
                          "= the single unnamed series, as before")
    sst.set_defaults(func=_sample)
    sr = smps.add_parser("read", parents=[proj], help="read the series collected so far")
    sr.add_argument("--summary", action="store_true")
    sr.add_argument("--name", default=None, help="read this named series (default: the unnamed one)")
    sr.set_defaults(func=_sample_read)
    ssp = smps.add_parser("stop", parents=[proj],
                          help="stop a series early, keeping what it collected")
    ssp.add_argument("--name", default=None, help="stop this named series (default: the unnamed one)")
    ssp.add_argument("--all", action="store_true", help="stop every series")
    ssp.set_defaults(func=_sample_stop)

    # Editor log, through the plugin's in-process capture -- same project targeting as every
    # other verb, and the lines land in the report instead of a side-channel shell tail.
    lg = sub.add_parser("log", help="read the editor log (cursor-based, grep-able)")
    lgs = lg.add_subparsers(dest="log_cmd", required=True)
    for name, helptext in (("tail", "the last N captured lines"),
                           ("since", "lines after a cursor from an earlier call")):
        lp = lgs.add_parser(name, parents=[proj], help=helptext)
        # For `tail` this is the WINDOW WIDTH ("the last N records") and always has been.
        # For `since` the window is fixed by the cursor, so it is only how many of the matches
        # to LIST -- it no longer bounds what is searched, and `count` is complete either way.
        # 2000 rather than 200 because a whole-session sweep is the documented use and the old
        # default silently hid the newest end of the window; agents had taken to passing
        # `--lines 30000` to defend against that, which should not have been necessary.
        lp.add_argument("--lines", type=int, default=200 if name == "tail" else 2000,
                        help=("how many of the last N records to read (window width)"
                              if name == "tail" else
                              "how many matching records to LIST (display cap, default 2000). "
                              "The whole window is scanned and filtered first, so `count` is "
                              "complete regardless of this."))
        if name == "since":
            lp.add_argument("--keep", choices=["newest", "oldest"], default="newest",
                            help="which end to list when more records match than --lines "
                                 "(default newest -- the records your action just caused)")
            lp.add_argument("--max-scan", dest="max_scan", type=int, default=_LOG_SCAN_MAX,
                            help="hard bound on how many records one scan will page through; "
                                 "hitting it sets scan_incomplete and makes `count` a floor")
        lp.add_argument("--grep", default="",
                        help="case-insensitive regex over verbosity + category + message, "
                             "so `--grep 'Error|Warning'` finds records CLASSIFIED that way")
        lp.add_argument("--category", default="", help="exact log category, e.g. LogUAP")
        lp.add_argument("--verbosity", default="Log",
                        choices=["Fatal", "Error", "Warning", "Display", "Log",
                                 "Verbose", "VeryVerbose"],
                        help="minimum verbosity to include (default Log)")
        lp.add_argument("--since", type=_parse_log_cursor, default=0,
                        help="cursor from a previous call (required for `log since`); also "
                             "accepts the JSON `log cursor` prints, or '-' for stdin")
        if name == "since":
            # Positional form too -- `uap log since 42` is what the docs show and what reads
            # naturally; only accepting --since made the documented incantation an error.
            lp.add_argument("cursor", type=_parse_log_cursor, nargs="?", default=None,
                            help="cursor from `uap log cursor`: a bare integer, that command's "
                                 "JSON output, or '-' to read either from stdin "
                                 "(same as --since)")
        if name == "tail":
            # Same trap, other verb: `uap log tail 400` died with "unrecognized arguments: 400"
            # and required `--lines 400`. `since` already accepted its positional; this did not,
            # which makes the inconsistency itself the trap (ClickUp 17tm466ft7z).
            lp.add_argument("count", type=int, nargs="?", default=None,
                            help="how many lines (same as --lines)")
        lp.set_defaults(func=_log)
    lc = lgs.add_parser("cursor", parents=[proj],
                        help="current log cursor -- grab one BEFORE driving the condition")
    lc.add_argument("--raw", action="store_true",
                    help="print only the bare integer (for `$(uap log cursor --raw)`)")
    lc.set_defaults(func=_log)

    # Sound starts, from the plugin's in-engine ring (ClickUp 17tm46749xn).
    au = sub.add_parser("audio", help="did a one-shot sound start? (cursor-based, name-filtered)")
    aus = au.add_subparsers(dest="audio_cmd", required=True)
    ac = aus.add_parser("cursor", parents=[proj],
                        help="current sound-start cursor -- grab one BEFORE the action under test")
    ac.add_argument("--raw", action="store_true", help="print only the bare integer")
    ac.set_defaults(func=_audio)
    ap = aus.add_parser("played", parents=[proj],
                        help="every sound that started after a cursor (asset, owner, location, volume)")
    ap.add_argument("--since", type=int, default=0,
                    help="cursor from `uap audio cursor` (0 = everything the ring still holds)")
    ap.add_argument("--name", default="",
                    help="case-insensitive substring of the sound asset path or its owner")
    ap.add_argument("--lines", type=int, default=200, help="max sounds to list")
    ap.add_argument("--expect", type=int, default=None,
                    help="fail (exit 1) unless at least N matching starts were seen")
    ap.set_defaults(func=_audio)

    hp = sub.add_parser("helpers", parents=[proj],
                        help="list the project's test helpers (names + arg schemas)")
    hp.add_argument("--grep", default="", help="case-insensitive regex over name/category")
    hp.add_argument("--names", action="store_true", help="just the names")
    hp.set_defaults(func=_helpers)

    # Multi-agent coordination: a per-editor lease so agents take turns instead of stepping on
    # each other. See docs/agent-coordination.md. Editor-touching verbs auto-wait through a
    # rebuild (main()); these verbs are for explicit exclusive holds (PIE/level) + inspection.
    lz = sub.add_parser("lease", help="editor coordination lease (multi-agent turn-taking)")
    lzs = lz.add_subparsers(dest="lease_cmd", required=True)
    la = lzs.add_parser("acquire", parents=[proj],
                        help="block until an exclusive|shared lease is free, then take it")
    la.add_argument("mode", choices=["exclusive", "shared"])
    la.add_argument("--reason", default="",
                    help="rebuild|pie|level|2p|... (rebuild* makes other agents' ops auto-wait; "
                         "every exclusive reason except rebuild*/relaunch* also takes the "
                         "machine-wide lock)")
    # --agent comes from the shared `proj` parent (also honours $UAP_AGENT_ID). It is REQUIRED for
    # a hold spanning multiple calls -- this harness has no reliable auto-id -- and it is the same
    # token your later editor ops must carry, or your own lease will block you.
    # Default 0 (TTL-only): a standalone `lease acquire` process exits immediately, so anchoring
    # liveness to it would evict the lease the instant the command returns. Pass --pid <PID> of a
    # long-lived process (e.g. a rebuild script's $PID) to have PID-death reclaim it sooner.
    la.add_argument("--pid", type=int, default=0,
                    help="liveness-anchor PID (default 0 = TTL-only, correct for a cross-call hold; "
                         "pass a long-lived process's PID to also reclaim on its death)")
    la.add_argument("--wait", type=float, default=_coord.DEFAULT_WAIT_CAP,
                    help="max seconds to block before returning busy (default 900)")
    la.add_argument("--ttl", type=int, default=None)
    la.add_argument("--progress", action="store_true",
                    help="print a 'waiting ... position n/m' line to stderr every 20s while "
                         "blocked (default silent; also $UAP_LEASE_PROGRESS=1 or a TTY)")
    la.add_argument("--requested-by", dest="requested_by", default=None, metavar="AGENT",
                    help="the agent this token acts for, when --agent is a mechanical token such "
                         "as rebuild-<pid> (default: $UAP_AGENT_ID when it differs from --agent). "
                         "Shown next to the token in `uap lease status` and the overlay.")
    la.set_defaults(func=_lease)
    lzw = lzs.add_parser("wait", parents=[proj],
                         help="resume a `lease acquire --max-block` wait WITHOUT losing your "
                              "queue place")
    lzw.add_argument("--seconds", "--wait", dest="seconds", type=float, default=None,
                     help="max seconds to block this call (default --max-block, "
                          "$UAP_MAX_BLOCK, else 110)")
    lzw.add_argument("--progress", action="store_true",
                     help="print wait progress to stderr (default silent; see `lease acquire`)")
    lzw.add_argument("--mode", choices=["exclusive", "shared"], default=None,
                     help="only needed if you were never queued (default: the parked request)")
    lzw.add_argument("--reason", default=None)
    lzw.set_defaults(func=_lease)
    lzr = lzs.add_parser("release", parents=[proj])
    lzr.add_argument("--force", action="store_true",
                     help="release even though PIE is still in progress. Without it, release "
                          "REFUSES while the editor is mid-session -- handing a live PIE to the "
                          "next agent is the failure the lease exists to prevent.")
    lzr.set_defaults(func=_lease)
    lzs.add_parser("heartbeat", parents=[proj]).set_defaults(func=_lease)
    lzs.add_parser("status", parents=[proj],
                   help="this project's lease + who holds the machine-wide foreground lock"
                   ).set_defaults(func=_lease)
    # The machine-wide lock: one per WORKSTATION, above every project lease. Inspect and break
    # only -- it is taken and given back automatically by the verbs that need the foreground.
    lzs.add_parser("machine-status", parents=[proj],
                   help="which PROJECT currently owns this machine's foreground (PIE / input / "
                        "screenshots), and whether the lock is enabled"
                   ).set_defaults(func=_lease)
    lzm = lzs.add_parser("machine-release", parents=[proj],
                         help="hand the machine-wide foreground lock back (default: only if it "
                              "is yours)")
    lzm.add_argument("--force", action="store_true",
                     help="break the lock whoever holds it. For a session that died without "
                          "releasing and has not aged out yet -- check `lease machine-status` "
                          "first, because the other project may simply still be playing.")
    lzm.set_defaults(func=_lease)

    # Rebuild broker: agents ask for a restart instead of running the project's restart script;
    # ONE coalesced restart serves every pending request. See rebuild_broker.py.
    rbp = sub.add_parser("rebuild", help="request / wait for a coalesced editor rebuild (one "
                                         "restart serves every pending request)")
    rbs = rbp.add_subparsers(dest="rebuild_cmd", required=True)
    rbq = rbs.add_parser("request", parents=[proj],
                         help="file a rebuild request and return at once (starts the runner)")
    rbq.add_argument("--reason", default="", help="why (e.g. 'header change in SOMelee.h')")
    rbq.set_defaults(func=_rebuild)
    rbw = rbs.add_parser("wait", parents=[proj],
                         help="block until a rebuild that started AFTER your latest request "
                              "finished; returns ok / failed + the failure note")
    rbw.add_argument("--seconds", "--wait", dest="seconds", type=float, default=None,
                     help="max seconds to block this call (default --max-block, $UAP_MAX_BLOCK, "
                          "else 110). still_waiting = call again; nothing is lost.")
    rbw.set_defaults(func=_rebuild)
    rbc = rbs.add_parser("cancel", parents=[proj],
                         help="withdraw your pending rebuild request(s) from the next batch; no "
                              "request left = no restart")
    rbc.add_argument("--request", default="", help="only this request id (default: all of "
                                                    "--agent's pending requests)")
    rbc.set_defaults(func=_rebuild)
    rbs.add_parser("status", parents=[proj],
                   help="pending requests, the runner, the last runs").set_defaults(func=_rebuild)
    rbv = rbs.add_parser("serve", parents=[proj],
                         help="(internal) the coalescing runner; `rebuild request` starts it")
    rbv.add_argument("--window", type=float, default=None,
                     help="batching window seconds (default $UAP_REBUILD_WINDOW or 240)")
    rbv.set_defaults(func=_rebuild)

    tm = sub.add_parser("timing", help="per-call timing log: summaries per agent")
    tms = tm.add_subparsers(dest="timing_cmd", required=True)
    tr = tms.add_parser("report", parents=[proj],
                        help="calls, uap time, wait time and think-time gaps per agent")
    tr.add_argument("--since", default="1h", help="window: 90s, 15m, 1h, 2d (default 1h)")
    tr.add_argument("--all-projects", action="store_true",
                    help="every project's log, not just --project / $UAP_PROJECT")
    tr.set_defaults(func=_timing_report)

    # --- batch --------------------------------------------------------------------------
    b = sub.add_parser(
        "batch", parents=[proj],
        help="run several uap commands in ONE process, paying the startup cost once",
        description="Run several uap commands in one process. Each step is exactly the verb you "
                    "would have typed, runs under the same lease/machine-lock guards, and emits "
                    "its own JSON line as it finishes; a final line summarises the run. The "
                    "batch's --project/--agent are inherited by every step that does not set "
                    "its own. Steps come from arguments, --file, or stdin, as either one shell "
                    "line per command or a JSON array of argument arrays.")
    b.add_argument("steps", nargs="*",
                   help='one command per argument, e.g. "exec print(1)" "rc GetPIEPhase"')
    b.add_argument("--file", default=None,
                   help="read the steps from this file ('-' for stdin)")
    b.add_argument("--keep-going", action="store_true",
                   help="run every step even after one fails (default: stop, because a sequence "
                        "normally assumes the step before it worked)")
    b.set_defaults(func=_batch)
    return p


# --- batch: many commands, one process ---------------------------------------------------
# The per-call price of `uap` is mostly fixed and mostly not the editor. Measured on this
# workstation (ClickUp 17tm466ft35): ~195ms to start a PowerShell host, ~170ms for the launcher's
# engine resolve, ~235ms for the Python interpreter plus this package's imports -- roughly 0.6s
# before a single packet leaves the machine -- and then, for `exec`, a full discovery handshake.
# An agent running a 20-step sequence paid every one of those 20 times.
#
# `uap batch` pays them once. It is deliberately NOT a daemon: no background process to leak, no
# lifetime to manage, no new way for a session to be left running. Each step runs through exactly
# the same guard path as a standalone invocation (`_run_parsed`), so the lease, the machine lock
# and every verb's semantics are unchanged -- what is saved is the setup, not the safety.


def _batch_steps(args) -> list[list[str]]:
    """The steps to run, from --file / stdin / inline arguments.

    Two accepted shapes, because quoting is where a batch format goes wrong. A JSON array of
    argument arrays is unambiguous and is what a script should emit; plain lines are for a human
    and are split with shell rules.
    """
    if args.steps:
        raw = "\n".join(args.steps)
    elif args.file and args.file != "-":
        raw = pathlib.Path(args.file).read_text(encoding="utf-8")
    else:
        raw = sys.stdin.read()
    raw = raw.strip()
    if raw.startswith("["):
        parsed = json.loads(raw)
        return [list(s) if isinstance(s, list) else shlex.split(str(s)) for s in parsed]
    return [shlex.split(line) for line in raw.splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def _batch_run_step(args) -> int:
    """Run one batch step exactly as a standalone `uap` invocation would.

    A named seam, not indirection for its own sake: it is what makes "a step is the same verb you
    would have typed" testable, and it is the single place a step's guard path could ever diverge
    from a standalone one -- so if it does, it does so visibly.
    """
    return _run_parsed(args)


BATCH_STEP_TIMEOUT_DEFAULT = 60.0


def _batch_step_timeout() -> float:
    """Per-step wall limit in seconds: $UAP_BATCH_STEP_TIMEOUT, default 60."""
    try:
        val = float(os.environ.get("UAP_BATCH_STEP_TIMEOUT", ""))
        return val if val > 0 else BATCH_STEP_TIMEOUT_DEFAULT
    except ValueError:
        return BATCH_STEP_TIMEOUT_DEFAULT


def _batch(args) -> int:
    parser = build_parser()
    try:
        steps = _batch_steps(args)
    except (OSError, ValueError) as exc:
        _emit({"ok": False, "error": f"could not read the batch steps: {exc}"})
        return 2
    if not steps:
        _emit({"ok": False, "error": "no steps to run"})
        return 2

    results: list[dict] = []
    failed = 0
    t0 = time.monotonic()
    for i, argv in enumerate(steps):
        # Inherit the batch's own --project/--agent unless the step names its own, so a caller
        # does not have to repeat the lease token on all twenty lines (and cannot forget it on
        # one, which is how an agent locks itself out of its own lease).
        if "--project" not in argv and args.project:
            argv = [*argv, "--project", args.project]
        if "--agent" not in argv and args.agent:
            argv = [*argv, "--agent", args.agent]
        if "--task" not in argv and getattr(args, "task_label", None):
            argv = [*argv, "--task", args.task_label]
        for flag in ("--instance", "--client"):
            val = getattr(args, flag[2:], None)
            if val and flag not in argv:
                argv = [*argv, flag, str(val)]
        for flag in ("--brief", "--full"):
            if getattr(args, flag[2:], False) and flag not in argv:
                argv = [*argv, flag]
        step: dict = {"step": i + 1, "argv": argv}
        buf = io.StringIO()
        box: dict = {}

        def _work(argv=argv, box=box):
            try:
                box["code"] = _batch_run_step(_parse_argv(parser, _glue_negative_vectors(list(argv))))
            except SystemExit as exc:        # argparse refused the step's own arguments
                box["code"] = int(exc.code or 2)
            except Exception as exc:         # a bad step must not kill the whole batch
                box["code"] = 1
                box["error"] = str(exc)

        # stdout is redirected here in the main thread (process-global), the step runs in a
        # daemon thread so a step stuck on a lease wait cannot hang the whole batch.
        with contextlib.redirect_stdout(buf):
            worker = threading.Thread(target=_work, daemon=True)
            worker.start()
            worker.join(_batch_step_timeout())
        if worker.is_alive():
            code = 124
            step["error"] = (f"step {i + 1} ({' '.join(argv)}) timed out after "
                             f"{_batch_step_timeout():g}s (UAP_BATCH_STEP_TIMEOUT); "
                             "it likely waited on an editor lease or an unreachable target")
        else:
            code = box.get("code", 1)
            if "error" in box:
                step["error"] = box["error"]
        out = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
        step["exit_code"] = code
        step["seconds"] = round(time.monotonic() - t0, 2)
        try:
            step["body"] = json.loads(out[-1]) if out else None
        except (ValueError, IndexError):
            step["body"] = None
            step["output"] = out
        results.append(step)
        _set_output_mode(args)               # the step set its own; the batch lines are ours
        _emit(step)                          # stream, so a long batch is never silent
        if code != 0:
            failed += 1
            if not args.keep_going:
                break
    summary = {"ok": failed == 0, "batch": True, "steps": len(steps), "ran": len(results),
               "failed": failed, "seconds": round(time.monotonic() - t0, 2),
               "results": results}
    if failed and not args.keep_going and len(results) < len(steps):
        summary["stopped_early"] = True
        summary["not_run"] = len(steps) - len(results)
        summary["hint"] = ("a step failed and the rest were NOT run, because a sequence normally "
                           "assumes the step before it worked. Pass --keep-going to run them all "
                           "regardless.")
    _emit(summary)
    return 0 if failed == 0 else 1


def _max_block(args=None) -> float | None:
    """--max-block, else $UAP_MAX_BLOCK, else None (= the old, unbounded-by-harness waits)."""
    v = getattr(args, "max_block", None) if args is not None else None
    if v is None:
        raw = os.environ.get("UAP_MAX_BLOCK", "").strip()
        if raw:
            try:
                v = float(raw)
            except ValueError:
                v = None
    return None if v is None else max(0.0, float(v))


def _lease_wait_cap(args=None) -> float:
    """Seconds an editor op will wait out another agent's exclusive lease.

    $UAP_LEASE_WAIT overrides (0 = do not wait, fail fast with `busy`). Bounded, because a
    forgotten lease must degrade into a clear error rather than a hang. --max-block /
    $UAP_MAX_BLOCK caps it further, so a wait never outlives the agent harness's tool timeout.
    """
    raw = os.environ.get("UAP_LEASE_WAIT")
    cap = _coord.DEFAULT_WAIT_CAP
    if raw is not None and raw.strip() != "":
        try:
            cap = max(0.0, float(raw))
        except ValueError:
            cap = _coord.DEFAULT_WAIT_CAP
    mb = _max_block(args)
    return cap if mb is None else min(cap, mb)


# Time this invocation spent in guard waits / lock passes (for the timing log).
_TIMING: dict = {"guard_ms": 0.0}
_TIMING_OFF = {"0", "false", "no", "off"}
_TIMING_MAX_BYTES = 10 * 1024 * 1024
_TIMING_TAIL_BYTES = 65536


class _CountingOut:
    """stdout wrapper that counts what this invocation printed (timing log `out_bytes`)."""

    def __init__(self, inner):
        self.inner = inner
        self.n = 0

    def write(self, text):
        self.n += len(text)
        return self.inner.write(text)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _timing_path(project: str) -> pathlib.Path:
    root = os.environ.get("UAP_REPORTS_DIR")
    base = pathlib.Path(root) if root else (pathlib.Path.home() / ".uap-reports")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", project or "").strip("-").lower() or "_default"
    return base / ".timing" / f"{slug}.jsonl"


def _timing_marker(path: pathlib.Path, agent: str) -> pathlib.Path:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", agent).strip("-.")[:80] or "_"
    return path.parent / "last" / f"{path.stem}.{slug}"


def _timing_gap(path: pathlib.Path, agent: str, t_start: float) -> float | None:
    """ms since `agent`'s previous call in this project ENDED. None for its first call.

    Read from the MTIME of an empty per-agent marker file, set to the previous call's end. Not
    from the log: reading a file another process has just written costs ~17 ms here (the
    on-access virus scan), against ~0.1 ms for a stat.
    """
    try:
        return round(max(0.0, t_start - os.stat(_timing_marker(path, agent)).st_mtime) * 1000, 1)
    except OSError:
        return None


def _timing_record(args, t_start: float, m0: float, rc, nbytes: int) -> None:
    """Append ONE short line for this invocation. Never raises, never takes a lock.

    One os.write on an O_APPEND descriptor. The verb only -- never the arguments, which carry
    paths and script text. Rotation (size check) runs on ~1 call in 50, not every call.
    """
    try:
        if os.environ.get("UAP_TIMING_LOG", "").strip().lower() in _TIMING_OFF:
            return
        t_end = time.time()
        if args is not None:
            cmd = getattr(args, "cmd", "") or ""
            sub = next((getattr(args, a) for a in ("lease_cmd", "log_cmd", "pie_cmd", "rcmd",
                                                   "timing_cmd")
                        if getattr(args, a, None)), "")
            verb = f"{cmd} {sub}".strip()
            agent = getattr(args, "agent", None) or os.environ.get("UAP_AGENT_ID") or ""
            project = getattr(args, "project", "") or _env_project()
        else:
            verb, agent, project = "(parse error)", os.environ.get("UAP_AGENT_ID") or "", \
                _env_project()
        agent = _coord.sanitize_label(agent)
        path = _timing_path(project)
        rec = {"ts_start": round(t_start, 3), "ts_end": round(t_end, 3), "agent": agent,
               "verb": verb, "project": project,
               "duration_ms": round((time.monotonic() - m0) * 1000, 1),
               "guard_ms": round(_TIMING["guard_ms"], 1),
               "exit": rc if isinstance(rc, int) else (0 if rc is None else 1),
               "out_bytes": nbytes,
               "gap_ms": _timing_gap(path, agent, t_start) if agent else None}
        line = (json.dumps(rec, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(path, flags, 0o644)
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, flags, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        if agent:
            mark = _timing_marker(path, agent)
            try:
                os.utime(mark, (t_end, t_end))
            except FileNotFoundError:
                mark.parent.mkdir(parents=True, exist_ok=True)
                mark.touch()
                os.utime(mark, (t_end, t_end))
        if (time.monotonic_ns() // 1000) % 50 == 0 and path.stat().st_size > _TIMING_MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except Exception:
        pass


def _parse_window(text: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", str(text or ""))
    if not m:
        raise ValueError(f"bad --since {text!r}; use e.g. 90s, 15m, 1h, 2d")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def _pct(vals: list, q: float) -> float:
    v = sorted(vals)
    return v[min(len(v) - 1, round(q * (len(v) - 1)))] if v else 0.0


def _timing_report(args) -> int:
    try:
        window = _parse_window(args.since)
    except ValueError as exc:
        _emit({"ok": False, "error": str(exc)})
        return 2
    cutoff = time.time() - window
    proj = getattr(args, "project", "") or _env_project()
    base = _timing_path(proj).parent
    if getattr(args, "all_projects", False) or not proj:
        files = sorted(base.glob("*.jsonl*")) if base.is_dir() else []
    else:
        p0 = _timing_path(proj)
        files = [p0.with_name(p0.name + ".1"), p0]
    rows: list = []
    for f in files:
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue            # a torn or interleaved line: skip, never fail
                    if isinstance(r, dict) and float(r.get("ts_start", 0)) >= cutoff:
                        rows.append(r)
        except OSError:
            continue
    want = getattr(args, "agent", None)
    by: dict = {}
    for r in sorted(rows, key=lambda r: float(r.get("ts_start", 0))):
        a = r.get("agent") or "(none)"
        if want and a != want:
            continue
        by.setdefault(a, []).append(r)
    agents = []
    for a, rs in by.items():
        gaps = []
        for i, r in enumerate(rs):
            g = r.get("gap_ms")
            if g is not None and i > 0:
                gaps.append((float(g), rs[i - 1].get("verb"), r.get("verb")))
        gv = [g[0] for g in gaps]
        top = sorted(gaps, key=lambda g: -g[0])[:5]
        agents.append({
            "agent": a, "calls": len(rs),
            "uap_s": round(sum(float(r.get("duration_ms") or 0) for r in rs) / 1000, 1),
            "wait_s": round(sum(float(r.get("guard_ms") or 0) for r in rs) / 1000, 1),
            "gap_med_s": round(_pct(gv, 0.5) / 1000, 1),
            "gap_p90_s": round(_pct(gv, 0.9) / 1000, 1),
            "gap_max_s": round(max(gv) / 1000, 1) if gv else 0.0,
            "top_gaps": [f"{g / 1000:.1f}s {b} -> {n}" for g, b, n in top]})
    agents.sort(key=lambda x: -x["uap_s"])
    out = {"ok": True, "since": args.since, "calls": sum(x["calls"] for x in agents),
           "agents": agents}
    if getattr(args, "full", False):
        print(json.dumps(out, indent=1))
    else:
        print(json.dumps(out, separators=(",", ":")))
    return 0


# Vector flags whose value routinely starts with a minus (a pitch of -12, a world X of -6000).
# argparse reads "-12,90,0" as an unknown OPTION, so `--rotation -12,90,0` dies with "expected one
# argument" -- on the very first downward-looking camera. And PowerShell turns an unquoted
# `--location=-900,-1300,900` into SEPARATE arguments ("--location=-900" "-1300" "900"), which
# argparse rejects as stray. Both are normalised to one `--flag=x,y,z` token here.
_VECTOR_FLAGS = frozenset({"--location", "--rotation", "--look-at"})
_NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_NUMBER_RUN = re.compile(rf"^{_NUMBER}(?:[,;]{_NUMBER})*$")


# Only for `xr aim`: other verbs use --at / --from / --offset for things that are not vectors.
_AIM_VECTOR_FLAGS = frozenset({"--at", "--from", "--offset"})


def _glue_negative_vectors(argv: list[str]) -> list[str]:
    """Join `--rotation -12,90,0`, `--location=-900 -1300 900` and `--rotation -12 90 0` into
    `--rotation=-12,90,0` so argparse takes the whole vector as the flag's value."""
    out: list[str] = []
    flags = _VECTOR_FLAGS
    if any(a == "xr" and b == "aim" for a, b in itertools.pairwise(argv)):
        flags = flags | _AIM_VECTOR_FLAGS
    i = 0
    while i < len(argv):
        tok = argv[i]
        flag, eq, val = tok.partition("=")
        if flag not in flags:
            out.append(tok)
            i += 1
            continue
        parts = [val] if eq and val else []
        count = len(re.split(r"[,;]", val)) if parts else 0
        i += 1
        while count < 3 and i < len(argv) and _NUMBER_RUN.match(argv[i]):
            parts.append(argv[i])
            count += len(re.split(r"[,;]", argv[i]))
            i += 1
        out.append(f"{flag}={','.join(parts)}" if parts else tok)
    return out


def main(argv: list[str] | None = None) -> int:
    t_start = time.time()
    m0 = time.monotonic()
    _TIMING["guard_ms"] = 0.0
    # Windows consoles/pipes default to cp1252; Unreal logs carry non-ASCII text and printing
    # it raised UnicodeEncodeError/OSError. Never crash on output encoding.
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    out = _CountingOut(sys.stdout)
    sys.stdout = out
    args = None
    rc = 1
    try:
        args = _parse_argv(build_parser(), _glue_negative_vectors(
            list(sys.argv[1:] if argv is None else argv)))
        rc = _run_parsed(args)
        return rc
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
        raise
    finally:
        if sys.stdout is out:
            sys.stdout = out.inner
        _timing_record(args, t_start, m0, rc, out.n)


def _run_parsed(args) -> int:
    cmd = getattr(args, "cmd", None)
    _set_output_mode(args)
    _CLIENT[0] = (getattr(args, "client", None) or None)
    _INSTANCE_TARGET[0] = None
    # `exec --defer` posts over RemoteControl like the verbs above; plain exec uses remote-exec.
    uses_rc = cmd in _INSTANCE_RC_CMDS or (cmd == "exec" and getattr(args, "defer", False))
    if uses_rc and (getattr(args, "instance", None) or "").strip().lower() \
            not in ("", "editor"):
        try:
            _INSTANCE_TARGET[0] = _resolve_instance_target(
                args.instance, getattr(args, "project", None),
                _agent_token(getattr(args, "agent", None)), getattr(args, "any_agent", False))
        except AgentError as exc:
            _emit(_err(exc))
            return 1
        refusal = (_editor_only_refusal(cmd, args.instance, _INSTANCE_TARGET[0])
                   or _level_screenshot_refusal(args, _INSTANCE_TARGET[0]))
        if refusal is not None:
            _emit(_err(refusal))
            return 1
    try:
        refusal = _asset_rename_refusal(args)
    except AgentError as exc:
        refusal = exc
    if refusal is not None:
        _emit(_err(refusal))
        return 1
    project = getattr(args, "project", "") or _env_project()
    # `screenshot --window` captures a standalone game client from the OS side. It touches no
    # editor, takes no input and needs no foreground, so it must not queue behind a rebuild, an
    # exclusive lease or the machine lock -- a two-client test holding its own lease would
    # otherwise wait on itself, and a rebuild of the editor has nothing to do with the client.
    if cmd == "screenshot" and getattr(args, "window", None):
        _keepalive_lease(args, project)
        return args.func(args)
    # `--instance` at a standalone -game client: same reasoning, see _standalone_instance_selected.
    if cmd in (_INSTANCE_RC_CMDS | {"exec", "exec-file"}) and _standalone_instance_selected(
            args, _INSTANCE_TARGET[0]):
        _keepalive_lease(args, project)
        _RC_TARGET[0] = _INSTANCE_TARGET[0]
        try:
            return args.func(args)
        finally:
            _RC_TARGET[0] = None
    # Say who is using the editor before anything can block, so a call stuck behind a lease or a
    # rebuild still appears (with its task) in `uap lease status` and the overlay. Display only.
    task = _task_label(args)
    if cmd not in _LEASE_GUARDED:
        # The guard chain heartbeats the caller's lease only for lease-guarded verbs; every other
        # verb made under --agent (status, report, ...) is still the holder working. [17tm466zzn0]
        _keepalive_lease(args, project)
    g0 = time.monotonic()
    tracked = False
    try:
        fast = _guard_fast(args, cmd, project, task)
        if fast is None:
            rc = _guard_slow(args, cmd, project, task)
            if rc is not None:
                return rc
        elif fast.get("eviction"):
            _emit(_eviction_body(fast["eviction"], cmd,
                                 getattr(args, "agent", None) or _coord.default_agent_id()))
            return 1
        else:
            tracked = bool(fast.get("tracked"))
    finally:
        _TIMING["guard_ms"] += (time.monotonic() - g0) * 1000

    # ...and finally the MACHINE turn, for the verbs that contend for the one keyboard / one
    # foreground window / one GPU this workstation has. Without it, a project lease said nothing
    # about the OTHER project's editor: a Project Broken Wings agent could start PIE while a
    # School's Out VR agent was mid-session, and neither lease noticed.
    return _run_under_machine_lock(args, cmd, project, tracked=tracked)


def _keepalive_lease(args, project: str) -> None:
    """Any uap call made under an explicit --agent / $UAP_AGENT_ID refreshes that agent's lease,
    whatever the call targets (a standalone `--instance pid:<n>`, `screenshot --window`, a report
    verb). Without it an agent driving only standalone clients under its own
    `lease acquire exclusive --reason pie` lost the lease to TTL mid-run and a second agent
    started PIE in the same hub. [17tm466zzn0] `lease` verbs manage the lease themselves, an
    anonymous call refreshes nothing, and it never waits, raises, or touches another agent's
    hold (coordination.keepalive)."""
    if getattr(args, "cmd", None) == "lease":
        return
    who = getattr(args, "agent", None) or os.environ.get("UAP_AGENT_ID")
    if not who:
        return
    try:
        _coord.keepalive(project, agent=who)
    except Exception:
        pass


def _guard_fast(args, cmd, project: str, task: str) -> dict | None:
    """The guard chain's uncontended case in ONE locked pass (coordination.guard_pass).

    Returns the pass result when it settled everything (activity note, rebuild check, lease
    check, eviction notice, own-lease heartbeat and -- when no machine-lock step comes between --
    the in-flight record), or None when the full chain must run: a rebuild, another agent's
    exclusive lease, a reap that is due, or any coordination error. Verbs outside the guard sets
    get {"clear": True} and touch no state at all, exactly as before.
    """
    if cmd not in _REBUILD_GUARDED:
        return {"clear": True, "tracked": False}
    who = getattr(args, "agent", None) or os.environ.get("UAP_AGENT_ID")
    agent = getattr(args, "agent", None) or _coord.default_agent_id()
    # The in-flight record may only be folded in when nothing can wait between it and the verb:
    # a call queued on the OTHER project's machine turn must not count as activity here.
    machine_step = _machine_guard(args, cmd) is not None and _coord.machine_lock_enabled()
    try:
        res = _coord.guard_pass(project, agent=who or agent, verb=_machine_reason(args, cmd),
                                task=task, note=bool(who or task),
                                lease_guarded=cmd in _LEASE_GUARDED, track=not machine_step)
    except Exception:
        return None
    return res if res.get("clear") else None


def _eviction_body(note: dict, cmd, agent: str) -> dict:
    return {"ok": False, "lease_evicted": True, "why": note.get("why"),
            "error": note.get("message"), "held_reason": note.get("held_reason"),
            "evicted_at": note.get("evicted_at"), "cmd": cmd, "agent": agent,
            "hint": "your lease is gone and so is the session it protected. Wait for the "
                    "editor (Restart-Editor.ps1 if it needs relaunching), then re-acquire "
                    "with `uap lease acquire exclusive --reason pie --agent <token>` and "
                    "re-run this command. `uap lease status` shows last_eviction."}


def _guard_slow(args, cmd, project: str, task: str) -> int | None:
    """The original per-call guard chain, step by step, with its waits. None = proceed."""
    mb = _max_block(args)
    # Coordination: if another agent is rebuilding this editor (it's down), wait it out instead of
    # hard-failing, then proceed against the relaunched editor. Fail-open; only editor-touching
    # verbs are guarded (lease/report verbs manage or don't need the editor).
    if cmd in _REBUILD_GUARDED:
        # First, before this call counts as activity itself: a PIE session uap started that nobody
        # has driven for the idle window, or whose lease aged out, is stopped here
        # (coordination.reap_stale_pie). Never a human's PIE; never raises.
        _coord.reap_stale_pie(project)
        who = getattr(args, "agent", None) or os.environ.get("UAP_AGENT_ID")
        if who or task:
            try:
                _coord.note_activity(project, agent=who or _coord.default_agent_id(),
                                     verb=_machine_reason(args, cmd), task=task)
            except Exception:
                pass
        try:
            rb = _coord.wait_while_rebuild(
                project, wait=_coord.DEFAULT_WAIT_CAP if mb is None else mb)
        except Exception:
            rb = {"ok": True}
        if mb is not None and rb.get("timed_out"):
            holder = rb.get("holder") or {}
            _emit({"ok": False, "busy": True, "rebuilding": True, "still_waiting": True,
                   "blocked_by": holder.get("agent"), "cmd": cmd,
                   "waited_seconds": mb, "resume": "re-run the same command",
                   "hint": "the editor is being rebuilt; --max-block returned before the "
                           "harness could kill the call. Re-run to keep waiting."})
            return 1
    # ...and wait out any OTHER agent's exclusive lease. Without this the lease was advisory
    # only: `lease acquire exclusive --reason pie` recorded a holder that nothing consulted, so
    # other agents drove the editor straight through it (swapping levels and starting PIE under
    # the holder's feet). `wait_if_blocked` existed for exactly this and had no callers.
    if cmd in _LEASE_GUARDED:
        agent = getattr(args, "agent", None) or _coord.default_agent_id()
        try:
            res = _coord.wait_if_blocked(project, agent=agent, wait=_lease_wait_cap(args))
        except Exception:
            res = {"ok": True, "blocked": False}
        if not res.get("ok", True) and res.get("blocked"):
            holder = res.get("holder") or {}
            body = {"ok": False, "busy": True, "blocked_by": holder.get("agent"),
                    "blocked_task": holder.get("task", ""),
                    "reason": holder.get("reason"), "cmd": cmd, "agent": agent,
                    "hint": "another agent holds the exclusive editor lease; wait, or pass "
                            "--agent/$UAP_AGENT_ID if that lease is yours "
                            "(`uap lease status` to inspect, `uap lease release --agent <token>` "
                            "if it is abandoned)"}
            if mb is not None:
                body["still_waiting"] = True
                body["resume"] = "re-run the same command"
            _emit(body)
            return 1
        # If the editor died under our pie/level lease, the lease was voided (coordination.py,
        # `_evict_dead_editor`) and the PIE session / loaded level this agent thinks it has died
        # with the editor. Say so once, clearly, instead of letting the call run against a
        # session that is gone; the NEXT call proceeds normally.
        try:
            note = _coord.take_eviction_notice(project, agent=agent)
        except Exception:
            note = None
        if note:
            _emit(_eviction_body(note, cmd, agent))
            return 1
        # Using the editor IS liveness: refresh our own lease so an actively-working holder never
        # has it reclaimed mid-hold, and an abandoned one still ages out on TTL.
        try:
            _coord.heartbeat(project, agent=agent, task=task)
        except Exception:
            pass
    return None


def _machine_reason(args, cmd: str) -> str:
    """What the machine-lock holder record says it is doing, e.g. `pie:start`, `screenshot`."""
    sub = getattr(args, f"{cmd.replace('-', '_')}_cmd", "") or ""
    return f"{cmd}:{sub}" if sub else cmd


def _release_machine_quiet(**kw) -> None:
    """Fail-open release: the machine lock must never be the reason a command reports failure."""
    try:
        _coord.release_machine(**kw)
    except Exception:
        pass


def _machine_denied(args, cmd: str, project: str, agent: str, machine: dict,
                    holds_lease: bool) -> dict:
    """The refusal body for a guarded verb that did not get the machine, and the project-lease
    hand-back for a caller that held one (see `_run_under_machine_lock`)."""
    if machine.get("coordination_unsafe") and not machine.get("blocked_by"):
        return {"ok": False, "busy": True, "coordination_unsafe": True, "scope": "machine",
                "cmd": cmd, "agent": agent, "error": machine.get("error", ""),
                "hint": "the machine-wide lock could not be read or written, so this foreground "
                        "verb did NOT run (running it unlocked is how two projects ended up in "
                        "PIE at once). Retry; if it persists, `uap lease machine-status`. "
                        "$UAP_MACHINE_LOCK=0 disables the lock deliberately."}
    body = {"ok": False, "busy": True, "blocked_by": machine.get("blocked_by"),
            "blocked_task": machine.get("task", ""),
            "project": machine.get("project"), "reason": machine.get("reason"),
            "scope": "machine", "cmd": cmd, "agent": agent,
            "hint": "another PROJECT on this machine holds the foreground (PIE / input / "
                    "screenshots); this is the machine-wide lock, not your project lease. "
                    "Wait for it, or if that session is gone: "
                    "`uap lease machine-status`, then "
                    "`uap lease machine-release --force`. $UAP_MACHINE_LOCK=0 disables it."}
    holder = machine.get("holder") or {}
    if holder.get("adopted") or holder.get("agent") == _coord.GAME_CLIENTS_AGENT:
        pids = ", ".join(str(p) for p in holder.get("pids") or [])
        body["pids"] = holder.get("pids") or []
        body["hint"] = (f"standalone game client(s) of project {holder.get('project')!r} are "
                        f"running (pids {pids}). A game window takes the machine just as PIE "
                        "does, so they hold the machine-wide lock until the last one exits; it "
                        "frees itself then. Ask that project's agents to close them. "
                        "`uap lease machine-status` shows them.")
    if machine.get("coordination_unsafe"):
        body["coordination_unsafe"] = True
        body["error"] = machine.get("error", "")
    if not holds_lease:
        return body
    # Same rule as `lease acquire --reason pie`: a project lease held while the machine is denied
    # blocks this project's other agents for a turn this agent did not get. Give it back -- unless
    # its own editor is mid-PIE, because handing a live session to a teammate is the failure
    # `lease release` refuses. Either way, do not wait.
    live, how = _pie_state_for_lease(project)
    body["pie_live"] = live
    body["checked_with"] = how
    if live:
        body["project_lease_released"] = False
        body["hint"] = ("another PROJECT holds the machine and your project's editor is in PIE "
                        "WITHOUT the machine turn. Your project lease was kept (it protects that "
                        "live session) but this call did not wait. Run `uap pie stop` (never "
                        "blocked by the machine lock), then `uap lease acquire exclusive --reason "
                        "pie`, which waits for both turns.")
        return body
    try:
        _coord.release(project, agent=agent)
        body["project_lease_released"] = True
    except Exception as exc:
        body["project_lease_released"] = False
        body["release_error"] = f"{type(exc).__name__}: {exc}"
    body["hint"] = ("another PROJECT holds the machine. Your project lease was given back so your "
                    "own team is not queued behind a turn you could not use. Re-take both with "
                    "`uap lease acquire exclusive --reason pie --agent <token>`, which waits for "
                    "the machine as well.")
    return body


def _machine_pie_probe(project: str) -> bool | None:
    """Is `project`'s editor in PIE? The live-session check behind the machine lock's TTL: a stale
    hold whose editor is still playing is refreshed instead of evicted (coordination.py)."""
    live, _how = _pie_state_for_lease(project or None)
    return live


_coord._machine_pie_probe = _machine_pie_probe


def _reaper_pie_probe(project: str) -> dict:
    """The stale-PIE reaper's view of an editor: is PIE in progress, and since when?

    `started_at` is derived from the plugin's GetPIEElapsedSeconds (stamped at PostPIEStarted), so
    the reaper can tell the session uap started from one somebody started later. Unknown (None)
    whenever it cannot be read -- an older plugin, a session still coming up -- and the reaper
    never stops a session it cannot identify.
    """
    live, how = _pie_state_for_lease(project or None)
    out: dict = {"in_progress": live, "checked_with": how, "started_at": None}
    if live is not True:
        return out
    try:
        elapsed = float(_rc_call("GetPIEElapsedSeconds", {}, project or None))
    except Exception:
        elapsed = 0.0
    if elapsed > 0.0:
        out["elapsed"] = elapsed
        out["started_at"] = _coord._now() - elapsed
    return out


def _reaper_pie_stop(project: str) -> dict:
    """The reaper stops PIE exactly the way `uap pie stop` does: cancel a queued start, then wait
    for the confirmed teardown."""
    return _pie_stop(project or None, _pie_stop_timeout())


_coord._pie_session_probe = _reaper_pie_probe
_coord._pie_stopper = _reaper_pie_stop
_coord._net_normaliser = lambda project: _enforce_standalone_net(project or None,
                                                                 "lease expired")


def _note_pie_started(project: str | None, agent: str | None, requested_at: float,
                      confirmed_at: float | None, via: str) -> None:
    """Best effort: the record is what lets the reaper stop this session if it is abandoned."""
    try:
        _coord.note_pie_started(project, agent=agent or _coord.default_agent_id(),
                                requested_at=requested_at, confirmed_at=confirmed_at, via=via)
    except Exception:
        pass


def _note_pie_stopped(project: str | None) -> None:
    try:
        _coord.note_pie_stopped(project)
    except Exception:
        pass


def _exec_code_of(args, cmd: str) -> str:
    """The Python an `exec` / `exec-file` call will run ("" if it cannot be read here)."""
    if cmd == "exec":
        return str(getattr(args, "code", "") or "")
    try:
        with open(args.path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError, AttributeError):
        return ""


def _machine_guard(args, cmd: str | None) -> str | None:
    """How this call relates to the machine lock: None (not at all), "transient" (needs the
    foreground for this call), "sticky" (starts a game session that outlives the call) or "stop"
    (ends one: never waits, frees the hold once the stop is confirmed)."""
    if cmd == "pie":
        sub = getattr(args, "pie_cmd", "")
        return {"start": "sticky", "stop": "stop"}.get(sub, "transient")
    if cmd in _MACHINE_GUARDED:
        return "transient"
    if cmd == "rc":
        func = getattr(args, "rc_func", "")
        if func in _RC_PIE_START:
            return "sticky"
        if func in _RC_PIE_STOP:
            return "stop"
        return "transient" if func in _RC_FOREGROUND else None
    if cmd in ("exec", "exec-file"):
        code = _exec_code_of(args, cmd)
        if _EXEC_PIE_START_RE.search(code):
            return "sticky"
        if _EXEC_PIE_STOP_RE.search(code):
            return "stop"
    return None


def _run_under_machine_lock(args, cmd: str | None, project: str, *,
                            tracked: bool = False) -> int:
    """Take the machine-wide foreground turn (if this verb needs it), run the verb, hand it back.

    Two hold shapes, because two lifetimes:
      * a session start (`pie start`, `rc StartPIE*`, `exec` that requests a play session) takes a
        STICKY hold (pid 0, so it outlives this short-lived process) -- what it is holding is the
        PIE SESSION, which lives on after the command returns. A confirmed stop frees it;
        otherwise the TTL does, the same way an abandoned project lease is reclaimed.
      * every other guarded call takes a TRANSIENT hold, released in `finally` -- it only needs
        the foreground for the duration of the call.
    A call whose project already holds the lock passes straight through and releases nothing.
    """
    shape = _machine_guard(args, cmd)
    sticky = shape == "sticky"
    # A stop hands the foreground BACK. Queueing it behind the other project's hold only keeps
    # both sessions alive longer (and, with a hold lost to a bug, left an agent unable to stop the
    # PIE it should never have been running).
    stopping = shape == "stop"
    machine = None
    if shape in ("transient", "sticky") and _coord.machine_lock_enabled():
        agent = getattr(args, "agent", None) or _coord.default_agent_id()
        # An agent that holds its project's exclusive lease must not sit in the machine queue:
        # every teammate is queued behind that lease for as long as it waits (2026-10-22, four
        # School's Out agents behind `sprayhub`, itself queued on a `click`). It asks once.
        try:
            holds_lease = _coord.holds_exclusive(project, agent=agent)
        except Exception:
            holds_lease = False
        m0 = time.monotonic()
        try:
            machine = _coord.acquire_machine(
                project, reason=_machine_reason(args, cmd), agent=agent,
                pid=0 if sticky else None, wait=0 if holds_lease else _lease_wait_cap(args),
                ttl=_coord.MACHINE_TTL if sticky else _coord.MACHINE_TRANSIENT_TTL,
                task=_task_label(args))
        except Exception as exc:
            # FAIL CLOSED. This used to be fail-open ("a coordination bug must not brick uap"),
            # and one transient sharing violation while School's Out waited for Project Broken
            # Wings' PIE ran School's Out's `pie start` with no lock at all: two projects in PIE.
            # The deliberate escape hatch is $UAP_MACHINE_LOCK=0.
            machine = {"busy": True, "coordination_unsafe": True,
                       "error": f"{type(exc).__name__}: {exc}"}
        _TIMING["guard_ms"] += (time.monotonic() - m0) * 1000
        if machine.get("busy"):
            if tracked:
                with contextlib.suppress(Exception):
                    _coord.end_call(project)
            body = _machine_denied(args, cmd, project, agent, machine, holds_lease)
            if _max_block(args) is not None and isinstance(body, dict):
                body.setdefault("still_waiting", True)
                body.setdefault("resume", "re-run the same command")
            _emit(body)
            return 1
    # A verb running against the editor is activity for as long as it runs, so the stale-PIE
    # reaper never stops a session under a long `sample` / `input hold` / `exec`. The fast guard
    # pass already wrote this record when no machine step could wait in between (`tracked`).
    if not tracked:
        tracked = cmd in _REBUILD_GUARDED
        if tracked:
            try:
                _coord.begin_call(project, _machine_reason(args, cmd),
                                  agent=getattr(args, "agent", None)
                                  or os.environ.get("UAP_AGENT_ID") or _coord.default_agent_id())
            except Exception:
                tracked = False
    requested_at = _coord._now()
    _RC_TARGET[0] = _INSTANCE_TARGET[0]     # a --instance standalone client: its own RC port/preset
    try:
        rc = args.func(args)
    finally:
        _RC_TARGET[0] = None
        if tracked:
            try:
                _coord.end_call(project)
            except Exception:
                pass
        if machine is not None and machine.get("acquired") and not sticky:
            _release_machine_quiet(agent=machine.get("agent"), project=project,
                                   project_wide=False)
    # A CONFIRMED stop is what ends the sticky hold: the session the other project was waiting on
    # is genuinely over. Only on success -- a stop that failed left PIE running. `pie stop`
    # confirms the teardown itself; a raw `rc StopPIE*` / `exec` stop only asks for one, so ask
    # the editor before handing the machine over.
    if rc == 0 and stopping:
        if cmd == "pie" or _pie_down_confirmed(project, _RAW_STOP_CONFIRM_SECONDS):
            if cmd != "pie":
                _note_pie_stopped(project)   # `pie stop` records its own confirmed stop
            _release_machine_quiet(
                agent=getattr(args, "agent", None) or _coord.default_agent_id(), project=project)
    elif sticky and cmd != "pie":
        acquired = machine is not None and bool(machine.get("acquired"))
        live = _pie_state_for_lease(project or None)[0] if (rc == 0 or acquired) else None
        # A raw start (`rc StartPIE*`, `exec`) that left a session behind is recorded as uap's,
        # like `pie start` records its own, so the reaper can stop it if it is abandoned.
        if rc == 0 and live is not False:
            _note_pie_started(project, getattr(args, "agent", None), requested_at, None,
                              f"{cmd}:{getattr(args, 'rc_func', '') or 'play'}")
        # One that this call took a sticky hold for, but which left no session -- it failed, or
        # the exec only MENTIONED a start API -- gives the hold straight back instead of blocking
        # the other project until the TTL. IsPIEInProgress counts a queued start, so a start that
        # is merely still coming up keeps it.
        if acquired and live is False:
            _release_machine_quiet(agent=machine.get("agent"), project=project,
                                   project_wide=False)
    return rc


# How long a raw stop (`rc StopPIE*`, `exec`) is given to finish tearing down before the machine
# hold is kept (it then ages out on the TTL, refreshed only while that editor is still in PIE).
_RAW_STOP_CONFIRM_SECONDS = 5.0


def _pie_down_confirmed(project: str | None, seconds: float) -> bool:
    """True once the editor positively answers "not in PIE" (live or queued) within `seconds`."""
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        live, _how = _pie_state_for_lease(project or None)
        if live is False:
            return True
        if live is None or time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


if __name__ == "__main__":
    sys.exit(main())
