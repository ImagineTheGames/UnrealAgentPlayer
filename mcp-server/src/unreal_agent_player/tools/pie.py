from __future__ import annotations

import asyncio
import time
from typing import Any

from unreal_agent_player import coordination as _coord
from unreal_agent_player.errors import AgentError, ErrorCode
from unreal_agent_player.tools import machine as _machine
from unreal_agent_player.transport import SUBSYSTEM_OBJECT_PATH, RemoteControlClient


async def _get_phase(rc: RemoteControlClient) -> str:
    resp = await rc.call_function(SUBSYSTEM_OBJECT_PATH, "GetPIEPhase", parameters={})
    return str(resp.get("ReturnValue", "NotPlaying"))


async def _get_elapsed(rc: RemoteControlClient) -> float:
    resp = await rc.call_function(SUBSYSTEM_OBJECT_PATH, "GetPIEElapsedSeconds", parameters={})
    return float(resp.get("ReturnValue", 0.0))


async def pie_status(*, rc: RemoteControlClient, py_exec: Any) -> dict[str, Any]:
    return {"ok": True, "phase": await _get_phase(rc), "elapsed": await _get_elapsed(rc)}


def _note_started(requested_at: float, confirmed_at: float | None = None) -> None:
    """Best effort. Records the identity `report_finish` checks, so it can stop this session."""
    try:
        _coord.note_pie_started(_machine.machine_project(), agent=_coord.default_agent_id(),
                                requested_at=requested_at, confirmed_at=confirmed_at,
                                via=_coord.MCP_PIE_VIA)
    except Exception:
        pass


def _note_stopped() -> None:
    try:
        _coord.note_pie_stopped(_machine.machine_project())
    except Exception:
        pass


PIE_START_TIMEOUT_SECONDS = 60.0
_PIE_START_POLL_SECONDS = 0.5
# A LIVE play world. Paused counts: the world exists, which is what "did the start take?" asks.
_LIVE_PHASES = {"Playing", "Paused"}


async def pie_start(
    *,
    rc: RemoteControlClient,
    py_exec: Any,
    mode: str = "PlayInViewport",
    map_path: str | None = None,
    start_location: list[float] | None = None,
    wait: bool = True,
    timeout: float = PIE_START_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Start PIE and, by DEFAULT, block until the play world is live.

    The CLI twin (`uap pie start`) had the identical shape and the identical incident: it returned
    the instant the session was QUEUED, labelled `queued: true, confirmed: false`. Those fields
    were accurate and still wrong -- they imply an ASYNC JOB, so callers registered watchers and
    ended their turns over an operation that takes 1-5 seconds, leaving PIE live and unattended
    three times in one day (2026-08-28, docs/known-issues.md #29). A hint printed beside those
    fields did not help; the DEFAULT had to change.

    So the blocking path reports `playing: true` + `waited_seconds`, the same shape `pie_stop`
    reports with. The async vocabulary survives only under `wait=False` and on the timeout path,
    where a queued session really is outstanding.
    """
    if mode not in {"PlayInViewport", "PlayInNewWindow", "Simulate"}:
        raise AgentError(
            ErrorCode.SCHEMA_VALIDATION, f"Unknown PIE mode: {mode}", recoverable=False
        )
    if map_path:
        raise AgentError(
            ErrorCode.SCHEMA_VALIDATION,
            "pie_start no longer loads a map: load_map from editor Python runs the map load nested "
            "inside a live Python frame and has crashed the shared editor. Open the map first with "
            "`uap level open <map>`, then call pie_start without map_path.",
            recoverable=False,
        )
    # PIE (and PlayInNewWindow, a game window of its own) needs the machine-wide lock, held for the
    # session, exactly like the CLI's `pie start`. Refused, not queued: see tools/machine.py.
    grant, refusal = _machine.take_sticky("pie:start")
    if refusal is not None:
        return refusal
    lines = ["import unreal"]
    if start_location:
        sx, sy, sz = start_location
        lines.append(
            "ps = unreal.get_default_object(unreal.LevelEditorPlaySettings)\n"
            f"ps.set_editor_property('custom_start_location', unreal.Vector({sx},{sy},{sz}))\n"
            "ps.set_editor_property('play_from_here', True)"
        )
    lines.append("_les = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)")
    if mode == "Simulate":
        lines.append("_les.editor_play_simulate()")
    else:
        # UE 5.7: editor_play() does not exist; editor_request_begin_play() starts PIE.
        lines.append("_les.editor_request_begin_play()")
    # A start over a session that is already running is a no-op in the editor: that session is
    # somebody else's (or already recorded), so it must not be claimed. Unknown counts as running.
    try:
        idle_before = await _get_phase(rc) == "NotPlaying"
    except Exception:
        idle_before = False
    requested_at = time.time()
    t0 = time.monotonic()
    try:
        py_exec.exec_python("\n".join(lines))
    except Exception:
        _machine.give_back(grant)
        raise
    # Recorded BEFORE any wait: a start that times out is still queued, and still this caller's.
    if idle_before:
        _note_started(requested_at)
    if not wait:
        # Opt-in fire-and-forget. RequestPlaySession only QUEUES the session and the editor tick
        # creates the play world later, so the phase below is not "the world exists" -- which is
        # exactly why this is no longer the default.
        return {"ok": True, "queued": True, "confirmed": False,
                "phase": await _get_phase(rc), "elapsed": await _get_elapsed(rc),
                "warning": ("wait=False: an ack of a QUEUED start, not a live world. Poll "
                            "pie_status until the phase is Playing before reading game state or "
                            "capturing a frame, and never leave PIE running unattended.")}
    deadline = t0 + max(0.0, timeout)
    phase = await _get_phase(rc)
    while phase not in _LIVE_PHASES and time.monotonic() < deadline:
        await asyncio.sleep(_PIE_START_POLL_SECONDS)
        phase = await _get_phase(rc)
    playing = phase in _LIVE_PHASES
    if playing and idle_before:
        _note_started(requested_at, time.time())
    out: dict[str, Any] = {"ok": playing, "playing": playing, "phase": phase,
                           "elapsed": await _get_elapsed(rc),
                           "waited_seconds": round(time.monotonic() - t0, 2)}
    if not playing:
        out["queued"] = True
        out["confirmed"] = False
        out["error"] = (
            f"PIE was requested but the play world was not live {timeout}s later -- the phase is "
            f"still {phase!r}. A start is QUEUED work, so it may come up AFTER this returns: the "
            "editor is NOT idle and NOT safe to walk away from. Call pie_stop (it cancels a "
            "queued start and confirms the teardown), then retry, or raise `timeout` if this map "
            "is simply slow to load. A normal start is 1-5s."
        )
    return out


PIE_STOP_TIMEOUT_SECONDS = 30.0
_PIE_STOP_POLL_SECONDS = 0.5


async def pie_stop(*, rc: RemoteControlClient, py_exec: Any,
                   timeout: float = PIE_STOP_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Stop PIE and do not return ok:true until the world is actually gone.

    Two things this must not do, both of which it used to (see known-issues #25):

    * Call `LevelEditorSubsystem.editor_request_end_play()` directly. That is a NO-OP unless the
      play world already exists, so a stop landing between "start queued" and "play world created"
      did nothing and the queued start then brought PIE up afterwards. The plugin's `stop_pie()`
      CANCELS a queued start first, which serialises the stop against the engine's queued work.
    * Report the phase read immediately after the request. Teardown happens on a later editor tick,
      so that read is an ack of the request, not a result -- poll until the phase settles.
    """
    py_exec.exec_python(
        "import unreal\n"
        "unreal.get_editor_subsystem(unreal.UAPAgentSubsystem).stop_pie()"
    )
    deadline = time.monotonic() + max(0.0, timeout)
    phase = await _get_phase(rc)
    while phase != "NotPlaying" and time.monotonic() < deadline:
        await asyncio.sleep(_PIE_STOP_POLL_SECONDS)
        phase = await _get_phase(rc)
    stopped = phase == "NotPlaying"
    if stopped:
        _machine.release_project()      # the session the machine was held for is over
        _note_stopped()
    out: dict[str, Any] = {"ok": stopped, "stopped": stopped, "phase": phase}
    if not stopped:
        out["error"] = (f"PIE still in phase {phase!r} {timeout}s after the stop request -- the "
                        "editor is NOT free. Do not hand it to another agent; retry the stop.")
    return out


def _pause_code(paused: bool) -> str:
    """Pause/resume probe. Runs inside a function so the world wrapper is a local that dies on
    return, never a global in the shared remote-exec namespace (a stale world global crashed the
    editor on level teardown, ClickUp 17tm467hj4r)."""
    return (
        "import unreal\n"
        "def _uap_pause():\n"
        "    w = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_game_world()\n"
        "    if w:\n"
        f"        unreal.GameplayStatics.set_game_paused(w, {paused!r})\n"
        "_uap_pause()\n"
        "del _uap_pause"
    )


async def pie_pause(*, rc: RemoteControlClient, py_exec: Any) -> dict[str, Any]:
    py_exec.exec_python(
        _pause_code(True)
    )
    return {"ok": True, "phase": await _get_phase(rc)}


async def pie_resume(*, rc: RemoteControlClient, py_exec: Any) -> dict[str, Any]:
    py_exec.exec_python(
        _pause_code(False)
    )
    return {"ok": True, "phase": await _get_phase(rc)}
