from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from typing import Any

import httpx

from unreal_agent_player import client_shutdown as _shutdown
from unreal_agent_player import coordination as _coord
from unreal_agent_player import launch_registry as _reg
from unreal_agent_player import steam_session as _steam_session
from unreal_agent_player.errors import ErrorCode, error_response, ok_response
from unreal_agent_player.instances import InstanceRegistry
from unreal_agent_player.tools import machine as _machine

_log = logging.getLogger(__name__)

_PROCS: dict[str, subprocess.Popen] = {}
_REG_FILES: dict[str, Any] = {}
# Per-project default launch args. A project drops this file next to its .uproject; every uap
# game launch for that project then carries those args, so a project-wide trap (e.g. a login flow
# that opens a browser on the human's screen) is fixed once, in the project, not per caller.
# Shape: {"default_args": ["-flag", ...]}. Opt out per call (default_args=False) or with
# UAP_NO_PROJECT_LAUNCH_ARGS=1, for tests of the real flow the defaults suppress.
LAUNCH_ARGS_FILE = "uap-launch.json"


def project_launch_args() -> list[str]:
    """Default args from <uproject dir>/uap-launch.json. Missing/unreadable file -> []."""
    if os.environ.get("UAP_NO_PROJECT_LAUNCH_ARGS", "").strip() not in ("", "0"):
        return []
    uproject = os.environ.get("UAP_UPROJECT", r"E:\ImagineGames\SchoolsOutVR\SchoolsOut.uproject")
    path = os.path.join(os.path.dirname(uproject), LAUNCH_ARGS_FILE)
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        args = data.get("default_args", []) if isinstance(data, dict) else []
        return [str(a) for a in args if str(a).strip()]
    except (OSError, ValueError):
        return []


def _project_dir() -> str:
    uproject = os.environ.get("UAP_UPROJECT", r"E:\ImagineGames\SchoolsOutVR\SchoolsOut.uproject")
    return os.path.dirname(uproject)


def client_logs_dir() -> str:
    """Saved/Logs of the project: where a uap-launched client writes its SchoolsOut_<n>.log."""
    return os.path.join(_project_dir(), "Saved", "Logs")


def project_preflight() -> list[str]:
    """Scripts from uap-launch.json {"preflight": ["rel/path.ps1"]}, run from the project root."""
    try:
        with open(os.path.join(_project_dir(), LAUNCH_ARGS_FILE), encoding="utf-8-sig") as fh:
            data = json.load(fh)
        items = data.get("preflight", []) if isinstance(data, dict) else []
        return [str(a) for a in items if str(a).strip()]
    except (OSError, ValueError):
        return []


async def run_preflight() -> str | None:
    """Run each preflight script (powershell, cwd = project root). Return a failure message or None."""
    root = _project_dir()
    for script in project_preflight():
        try:
            proc = await asyncio.create_subprocess_exec(
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script,
                cwd=root, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
            code = proc.returncode
        except Exception as exc:  # missing powershell/script, timeout: refuse, never launch blind
            return f"preflight {script!r} could not run: {exc}"
        if code != 0:
            tail = (out or b"").decode("utf-8", "replace").strip()[-500:]
            return f"preflight {script!r} exited {code}: {tail}"
    return None


def merge_launch_args(defaults: list[str], extra: list[str] | None) -> list[str]:
    """Defaults first; an explicit extra arg with the same key (text before '=') wins."""
    given = {a.split("=", 1)[0].lower() for a in (extra or [])}
    kept = [a for a in defaults if a.split("=", 1)[0].lower() not in given]
    return kept + list(extra or [])


_RUNTIME_OBJ = "/Script/UnrealAgentPlayerRuntime.Default__UAPAgentRuntimeSubsystem"


def _track_proc(instance_id: str, proc: Any) -> None:
    _PROCS[instance_id] = proc


def _no_activate_kwargs() -> dict:
    """Popen kwargs that start the child window minimised WITHOUT activating it.

    A new game window normally takes the foreground, over whatever the human at this machine is
    doing. STARTF_USESHOWWINDOW + SW_SHOWNOACTIVATE (4) is the process-wide default for the
    first ShowWindow the child makes, so its window opens unminimised behind the others (window
    capture refuses a minimised window) without taking focus. Owner rule
    2026-11-11: uap never brings a window to the front. Windows only; elsewhere no kwargs.
    """
    if os.name != "nt":
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 4   # SW_SHOWNOACTIVATE
    return {"startupinfo": info}


def _spawn(port: int, mapname: str | None, extra: list[str] | None,
           no_vr: bool = True) -> subprocess.Popen:
    exe = os.environ.get("UAP_EDITOR_EXE", r"E:\ImagineGames\IG_MetaEngine\Engine\Binaries\Win64\UnrealEditor.exe")
    uproject = os.environ.get("UAP_UPROJECT", r"E:\ImagineGames\SchoolsOutVR\SchoolsOut.uproject")
    args = [exe, uproject]
    if mapname:
        args.append(mapname)
    args += ["-game", "-windowed", "-ResX=1280", "-ResY=720", "-RCWebControlEnable", f"-UAPRCPort={port}"]
    # Bind the client's RC HTTP server on ITS port from the first moment. Without this
    # WebRemoteControl starts on the project's configured port (the editor already holds it) and logs
    # `LogHttpListener: Error: HttpListener unable to bind to 127.0.0.1:<editor port>`; the runtime
    # then rebinds to -UAPRCPort, and the engine's restart retries the stale failed listener: a
    # second identical Error. The ini override makes the startup bind and the rebind agree.
    args.append(f"-ini:RemoteControl:[/Script/RemoteControlCommon.RemoteControlSettings]:RemoteControlHttpServerPort={port}")
    if no_vr:
        # Run flat (no HMD) so the boot flow takes the desktop/FPS path and doesn't wait
        # for a headset to be worn -- required for headless agent auto-testing. The game's
        # BootGameMode already has a no-HMD path; -nohmd makes IsHeadMountedDisplayEnabled
        # false so it triggers. (Run with the editor closed to avoid GPU contention.)
        args.append("-nohmd")
    if extra:
        args += extra
    # Engine FScreenSaverInhibitor thread calls SendInput (zero-delta mouse move) every 50 s in every -game client:
    # real OS input. The engine skips it when this env var is true. Owner rule 2026-11-11: no real OS input.
    env = dict(os.environ)
    env["UE-DisallowScreenSaverInhibitor"] = "1"
    return subprocess.Popen(args, env=env, **_no_activate_kwargs())


async def _wait_rc_ready(port: int, timeout: float = 90.0) -> bool:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    url = f"http://127.0.0.1:{port}/remote/object/call"
    body = {"objectPath": _RUNTIME_OBJ, "functionName": "GetPluginVersion", "parameters": {}}
    async with httpx.AsyncClient(timeout=4.0) as client:
        while loop.time() < deadline:
            try:
                resp = await client.put(url, json=body)
                if resp.status_code < 400:
                    return True
            except httpx.HTTPError:
                pass
            await asyncio.sleep(2.0)
    return False


async def game_launch(
    *, registry: InstanceRegistry, rc: Any = None, py_exec: Any = None,
    target: str = "standalone", map: str | None = None,
    extra_args: list[str] | None = None, no_vr: bool = True,
    default_args: bool = True, use_steam: bool = False,
) -> dict[str, Any]:
    # A game client is a game window: it needs the machine-wide lock exactly as PIE does, and holds
    # it for as long as the process lives (the hold tracks its pid and frees itself on exit).
    # PC and Frame share one Steam account: wait (bounded) while the Frame test leg holds the steam-session flag.
    # Before the machine lock, so a long wait never blocks other agents' PIE.
    # Test clients never touch the owner's Steam session: -NOSTEAM unless use_steam AND the steam-ok flag exists.
    if use_steam and not _steam_session.steam_ok():
        return error_response(
            ErrorCode.GAME_LAUNCH_FAILED,
            f"use_steam refused: {_steam_session.steam_ok_path()} does not exist. Test clients run -NOSTEAM so they "
            "cannot log the owner's Steam account out; only the director creates that file, when the owner allows Steam.")
    if use_steam:
        await _steam_session.wait_free("uap game launch")
    else:
        extra_args = [a for a in (extra_args or []) if a.lower() != "-nosteam"] + ["-NOSTEAM"]
    failure = await run_preflight()
    if failure:
        return error_response(ErrorCode.GAME_LAUNCH_FAILED, f"launch aborted by project {failure}")
    grant, refusal = _machine.take_sticky("game:launch")
    if refusal is not None:
        return refusal
    port = registry.next_free_port()
    if default_args:
        extra_args = merge_launch_args(project_launch_args(), extra_args)
    if use_steam and any(a.lower() == "-nosteam" for a in (extra_args or [])):
        # steam-ok allowed real Steam: a project default (uap-launch.json) must not silently veto it.
        extra_args = [a for a in extra_args if a.lower() != "-nosteam"]
        _log.info("use_steam=true: stripped -NOSTEAM from merged launch args")
    try:
        proc = _spawn(port, map, extra_args, no_vr)
    except Exception:
        _machine.give_back(grant)
        raise
    pid = getattr(proc, "pid", None)
    reg_file = _reg.register_launch(pid, (grant or {}).get("agent")) if pid else None
    _reg.unregister_on_exit(proc, reg_file)
    if grant is not None and grant.get("acquired") and pid:
        try:
            _coord.track_machine_pids(_machine.machine_project(), agent=grant.get("agent"),
                                      pids=[int(pid)])
        except Exception:
            pass                         # the process scan still sees the client
    if not await _wait_rc_ready(port):
        try:
            proc.kill()
        except Exception:
            pass
        _reg.unregister_launch(reg_file)
        _machine.give_back(grant)
        return error_response(ErrorCode.GAME_LAUNCH_FAILED, f"Instance on port {port} did not answer RemoteControl in time.")
    iid = registry.register(port=port, pid=pid)
    _track_proc(iid, proc)
    if reg_file:
        _REG_FILES[iid] = reg_file
    return ok_response({"instance_id": iid, "port": port, "pid": pid})


async def game_attach(
    *, registry: InstanceRegistry, rc: Any = None, py_exec: Any = None, port: int,
) -> dict[str, Any]:
    iid = registry.register(port=port, pid=None)
    return ok_response({"instance_id": iid, "port": port})


async def game_list(
    *, registry: InstanceRegistry, rc: Any = None, py_exec: Any = None,
) -> dict[str, Any]:
    out = []
    for info in registry.list():
        proc = _PROCS.get(info["instance_id"])
        alive = (proc.poll() is None) if proc else None
        out.append({**info, "alive": alive})
    return ok_response({"instances": out})


async def game_stop(
    *, registry: InstanceRegistry, rc: Any = None, py_exec: Any = None, instance_id: str,
) -> dict[str, Any]:
    if registry.get(instance_id) is None:
        return error_response(ErrorCode.INSTANCE_NOT_FOUND, f"Unknown instance {instance_id!r}.")
    info = registry.get(instance_id) or {}
    proc = _PROCS.pop(instance_id, None)
    notes: list[str] = []
    if proc:
        # 17tm467bnqy: terminating a client mid seamless travel or mid its own shutdown crashes it
        # (WorldPartitionSubsystem destroyed while initialised). Wait on its log markers first.
        notes = await _shutdown.settle_before_stop(
            _shutdown.find_client_log(info.get("port"), client_logs_dir()),
            lambda: proc.poll() is None)
        try:
            proc.terminate()
        except Exception:
            pass
    _reg.unregister_launch(_REG_FILES.pop(instance_id, None))
    registry.remove(instance_id)
    out: dict[str, Any] = {"stopped": instance_id}
    if notes:
        out["notes"] = notes
    return ok_response(out)
