"""Rebuild broker -- ONE editor restart serves every agent's pending code change.

Why (School's Out VR throughput analysis 2026-11-13, item 5.1): every agent with a header change
ran the project's restart script (Restart-Editor.ps1) for itself. Six editor kills in 41 minutes,
71 restart attempts in a day, six editor sessions that never ran a single PIE -- and every kill
ends the PIE session of whoever holds the editor and sends every verifier to the back of a 9-13
deep lease queue. The relink inside a restart costs the same whether it picks up one agent's code
or six, so one restart can serve all of them.

So agents no longer restart the editor. They file a request and (optionally) wait for its result:

    uap rebuild request --agent <tok> --task "<ticket> <title>" [--reason "..."]
        records a pending request and returns at once. If no runner is alive for the project,
        this call starts one (detached; at most one per project per machine, lock-protected).
    uap rebuild wait --agent <tok> [--seconds N]
        blocks until a rebuild that STARTED AFTER your latest request has FINISHED, then returns
        its result: ok, or failed + the failure note path. `still_waiting` (exit 1) when the
        seconds run out first -- call it again; nothing is lost.
    uap rebuild cancel --agent <tok> [--request <id>]
        withdraws your pending requests from the next batch. If none remain pending the runner
        exits without a restart. A request inside a restart that is already running cannot be
        withdrawn.
    uap rebuild status
        pending requests, the runner, the last runs.

The runner (`uap rebuild serve`, started by `request`) is the only thing that runs the restart:
  * a batching window: it fires `window` seconds (default 240, $UAP_REBUILD_WINDOW) after the
    first pending request -- or after the previous rebuild finished, whichever is later, so two
    restarts never land back to back -- and at once when the editor is not running at all;
  * it serves EVERY pending request with ONE run of the restart command, then marks them served.
    Requests that arrive while a rebuild runs wait for the next batch (their window starts at once
    and is measured from the end of the run, see above);
  * an answer that leaves the editor untouched and retryable (2 lease held, 3 PIE live, 4 DLL
    holders / build lock busy) is not a result: the batch stays pending and is retried after
    $UAP_REBUILD_RETRY seconds (default 60), up to `MAX_DEFERRALS` times, then failed;
  * it exits when nothing is pending. A runner that died is replaced by the next `request` or
    `wait`. Identity is pid + process start time, so a reused pid is never mistaken for it;
  * a silent runner whose process still lives (a frozen PC) is not dead at once: while its restart
    is running it keeps the job, mid-run without a known restart it gets RUNNER_HUNG, otherwise it
    is superseded. A runner checks it is still the registered one before it takes requests, starts
    a restart or writes state; if not, it kills its own restart that has not touched the editor
    yet and exits.

The restart command is the project's own script. Default: `<project root>/Restart-Editor.ps1`
(project root = the directory of $UAP_UPROJECT, which the project's uap.ps1 launcher pins), run
with `-LeaseWaitSeconds 3600` and $UAP_AGENT_ID = `rebuild-broker`. That token comes back to the
lease as `requested_by`, and `coordination._rebuild_first` puts that waiter at the HEAD of the
queue: it waits for the CURRENT holder (a running PIE is never preempted) but not behind every
queued verifier. $UAP_REBUILD_COMMAND overrides the command for other projects.

State: `<reports>/.leases/<project>.rebuild.json`, read-modify-written under its own O_EXCL lock
(`<project>.rebuild.lock`), same discipline as the lease files. Run logs:
`<reports>/.leases/rebuild-logs/`. Pure stdlib.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import uuid

from unreal_agent_player import coordination as _coord

# requested_by on the runner's restart lease; coordination._rebuild_first puts it at the head.
BROKER_AGENT = _coord.BROKER_AGENT

DEFAULT_WINDOW = 240.0          # 4 min batching window (analysis: 3-5 min)
DEFAULT_RETRY = 60.0            # after a "not now" answer (lease held / PIE live / DLL holders)
MAX_DEFERRALS = 6
RUNNER_STALE = 120.0            # an idle runner silent this long is superseded
RUNNER_HUNG = 900.0             # same, for a live process that is in the middle of a run
CLAIM_TTL = 30.0                # a "starting" claim older than this belonged to a spawn that failed
POLL = 2.0                      # `wait` re-check interval
SERVE_POLL = 5.0                # runner re-check interval (editor-down probe, new requests)
HEARTBEAT_EVERY = 5.0
LEASE_WAIT_SECONDS = 3600       # Restart-Editor -LeaseWaitSeconds: only the current holder is ahead
_KEEP_RUNS = 30
_KEEP_SERVED_SECONDS = 24 * 3600.0
LOCK_PAUSE_FIRST = 1.0          # pause after a busy answer from the state lock, doubling
LOCK_PAUSE_MAX = 30.0
LOCK_PATIENCE = 60.0            # request / cancel retry this long (a tool call is killed at ~120s)

# Restart-Editor.ps1 exit codes (header of that script).
EXIT_OK = 0
EXIT_BUILD_FAILED = 1          # failed after the kill: editor DOWN
EXIT_LEASE_HELD = 2            # editor untouched
EXIT_PIE_LIVE = 3              # editor untouched
EXIT_BLOCKED = 4               # editor untouched (DLL holders, build lock)
EXIT_LAUNCH_FAILED = 5         # editor DOWN
EXIT_SLOW = 6                  # relaunched, still loading, left running
EXIT_PREFLIGHT_FAILED = 7      # compile preflight failed: editor NOT touched, still running
DEFER_EXITS = (EXIT_LEASE_HELD, EXIT_PIE_LIVE, EXIT_BLOCKED)
EXIT_CANCELLED = -2            # not a script code: a superseded runner killed its waiting restart

# Restart-Editor.ps1 lines after which the restart has begun on the editor and must not be killed
# (that would leave it DOWN).
_COMMITTED_MARKS = (b"[Restart-Editor] Killing editor now.",
                    b"[Restart-Editor] Stopping SchoolsOut editor",
                    b"[Restart-Editor] No SchoolsOut editor running.")


def _now() -> float:
    return time.time()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _env_seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return max(0.0, float(raw)) if raw else default
    except ValueError:
        return default


def window_seconds() -> float:
    return _env_seconds("UAP_REBUILD_WINDOW", DEFAULT_WINDOW)


def retry_seconds() -> float:
    return _env_seconds("UAP_REBUILD_RETRY", DEFAULT_RETRY)


# --- state file -----------------------------------------------------------------------------

def _key(project: str | None) -> str:
    return _coord._safe_project(project)


def _state_path(project: str | None) -> pathlib.Path:
    return _coord._leases_dir() / f"{_key(project)}.rebuild.json"


def _lock_path(project: str | None) -> pathlib.Path:
    return _coord._leases_dir() / f"{_key(project)}.rebuild.lock"


def logs_dir() -> pathlib.Path:
    d = _coord._leases_dir() / "rebuild-logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


class BrokerLockBusy(_coord.LeaseUnavailable):
    """The state lock stayed held. Never a build result: whoever sees it tries again later."""

    def __init__(self, message: str, waiting: str):
        super().__init__(message)
        self.waiting = waiting          # "waiting for the lock, held by <pid>"


def _holder_pid(lp: pathlib.Path) -> int:
    try:
        head = lp.read_text(encoding="utf-8").strip().split(":")[0]
    except (OSError, ValueError):
        return 0
    return int(head) if head.isdigit() else 0


def _abandoned(lp: pathlib.Path) -> bool:
    """The holder's process is gone, or the lock is older than the stale limit."""
    pid = _holder_pid(lp)
    if pid and not _coord._pid_alive(pid):
        return True
    try:
        return _now() - lp.stat().st_mtime > _coord._FILELOCK_STALE
    except OSError:
        return False


def _break_abandoned(lp: pathlib.Path) -> bool:
    """Remove an abandoned lock. Only the owner of the `.takeover` guard may do it, and it looks
    again under the guard: without that, two contenders that both saw the dead holder would let the
    second one delete the lock the first had just taken."""
    if not _abandoned(lp):
        return False
    guard = lp.with_name(lp.name + ".takeover")
    try:
        os.close(os.open(str(guard), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except (FileExistsError, PermissionError):
        with contextlib.suppress(OSError):          # its owner died in these few microseconds
            if _now() - guard.stat().st_mtime > _coord._FILELOCK_STALE:
                guard.unlink()
        return False
    try:
        if _abandoned(lp):
            lp.unlink()
            return True
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            guard.unlink()
    return False


def _acquire(lp: pathlib.Path) -> str:
    """One attempt of up to _FILELOCK_TIMEOUT. Returns the token written into the lock."""
    token = f"{os.getpid()}:{uuid.uuid4().hex}"
    deadline = _now() + _coord._FILELOCK_TIMEOUT
    while True:
        try:
            fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, token.encode())
            finally:
                os.close(fd)
            return token
        except (FileExistsError, PermissionError):
            if _break_abandoned(lp):
                continue
            if _now() > deadline:
                waiting = f"waiting for the lock, held by {_holder_pid(lp) or 'unknown'}"
                raise BrokerLockBusy(
                    f"{waiting}: could not take the rebuild-broker lock {lp} within "
                    f"{_coord._FILELOCK_TIMEOUT:.0f}s. Nothing was changed; try again.",
                    waiting) from None
            _sleep(0.02)


@contextlib.contextmanager
def _locked(project: str | None, *, give_up_at: float | None = 0.0, on_wait=None):
    """The broker state's mutex: an O_EXCL lockfile holding `<pid>:<uuid>`.

    A busy lock is retried with a growing pause until `give_up_at` (default: one attempt;
    None: for ever, which is what the runner does). Never proceeds unlocked.
    """
    lp = _lock_path(project)
    pause = LOCK_PAUSE_FIRST
    while True:
        try:
            token = _acquire(lp)
            break
        except BrokerLockBusy as exc:
            if give_up_at is not None and _now() >= give_up_at:
                raise
            if on_wait:
                on_wait(exc.waiting)
            _sleep(pause)
            pause = min(pause * 2, LOCK_PAUSE_MAX)
    try:
        yield
    finally:
        for _ in range(_coord._SHARING_RETRIES):
            try:
                if lp.read_text(encoding="utf-8").strip() == token:
                    lp.unlink()
                break
            except FileNotFoundError:
                break
            except PermissionError:
                time.sleep(_coord._SHARING_RETRY_SLEEP)
            except OSError:
                break


def _blank() -> dict:
    return {"requests": [], "runs": [], "runner": None}


def _load(project: str | None) -> dict:
    p = _state_path(project)
    for attempt in range(5):
        try:
            raw = p.read_text(encoding="utf-8")
        except FileNotFoundError:
            return _blank()
        try:
            st = json.loads(raw)
        except ValueError:
            time.sleep(0.02)
            continue
        if isinstance(st, dict):
            st.setdefault("requests", [])
            st.setdefault("runs", [])
            st.setdefault("runner", None)
            return st
    raise _coord.LeaseStateUnreadable(
        f"rebuild-broker state {p} exists but could not be parsed. Refusing to treat it as empty "
        f"-- that would drop every pending request. Delete it only if no rebuild is pending.")


def _save(project: str | None, st: dict) -> None:
    p = _state_path(project)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(st, indent=2), encoding="utf-8")
        for attempt in range(_coord._SHARING_RETRIES):
            try:
                os.replace(tmp, p)
                break
            except PermissionError:
                if attempt == _coord._SHARING_RETRIES - 1:
                    raise
                time.sleep(_coord._SHARING_RETRY_SLEEP)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


# --- runner liveness ------------------------------------------------------------------------

def _beat_path(project: str | None) -> pathlib.Path:
    return _coord._leases_dir() / f"{_key(project)}.rebuild.beat"


def _touch_beat(project: str | None) -> None:
    """The runner's heartbeat that needs no lock, so a long lock hold cannot make it look dead."""
    with contextlib.suppress(OSError):
        _beat_path(project).write_text(f"{os.getpid()} {_now()}", encoding="utf-8")


def _side_beat(project: str | None, pid: int) -> float:
    try:
        owner, at = _beat_path(project).read_text(encoding="utf-8").split()
        return float(at) if int(owner) == pid else 0.0
    except (OSError, ValueError):
        return 0.0


class RunnerReplaced(Exception):
    """This runner is no longer the registered one."""


def _my_pid() -> int:
    return os.getpid()


def _child_alive(holder: dict | None) -> bool:
    """Is the restart process recorded on a runner or run record still going?"""
    child = (holder or {}).get("restart") or {}
    return bool(child) and _coord._same_process(int(child.get("pid") or 0),
                                                child.get("proc_start"))


def _runner_alive(r: dict | None, project: str | None) -> bool:
    """Does the registered runner keep the job? Its process must still be the same one; a silent
    one keeps it while its restart runs (or up to RUNNER_HUNG mid-run). A spawn claim counts while
    younger than CLAIM_TTL (the spawned process has not registered yet)."""
    if not r:
        return False
    now = _now()
    if r.get("state") == "starting" and not r.get("pid"):
        return now - float(r.get("claimed_at") or 0) < CLAIM_TTL
    pid = int(r.get("pid") or 0)
    if not _coord._same_process(pid, r.get("proc_start")):
        return False
    silent = now - max(float(r.get("heartbeat_at") or 0), _side_beat(project, pid))
    if silent <= RUNNER_STALE:
        return True
    if r.get("state") != "running":
        return False                  # idle: superseding it loses nothing, it checks on waking
    return _child_alive(r) or silent <= RUNNER_HUNG


_REAP_LOG_TAIL = 65536


def _stale_rebuild_agents(log: str | None) -> list[str]:
    """`rebuild-<pid>` lease tokens named in a run's log whose pid is dead (Restart-Editor takes
    its lease as rebuild-$PID; a killed restart leaves that hold until its TTL)."""
    if not log:
        return []
    try:
        with open(log, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - _REAP_LOG_TAIL))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    agents = []
    for pid in dict.fromkeys(re.findall(r"\brebuild-(\d+)\b", text)):
        if not _coord._pid_alive(int(pid)):
            agents.append(f"rebuild-{pid}")
    return agents


def _reap_dead_runner(st: dict, project: str | None) -> dict | None:
    """Under the lock: when the runner is dead (pid gone or heartbeat stale), mark every run still
    `running` as failed with a note, clear the runner and return {runs, agents}. A run that is
    `running` but is not the live runner's own run_id is an orphan of an earlier dead runner.
    The run's requests stay pending, so the next runner serves them. None = nothing to reap."""
    r = st.get("runner")
    alive = _runner_alive(r, project)
    live_run = (r or {}).get("run_id") if alive else None
    orphans = [x for x in st.get("runs", [])
               if x.get("result") == "running" and x.get("id") != live_run
               and not _child_alive(x)]          # its restart still runs: not over yet
    if not orphans and (alive or not r):
        return None
    now = _now()
    agents: list[str] = []
    for x in orphans:
        x.update({"result": "failed", "finished_at": now, "editor_up": None,
                  "error": "the runner process died mid-run (pid gone or heartbeat stale); "
                           "reaped by the broker. Its requests stay pending and are re-served."})
        agents += _stale_rebuild_agents(x.get("log"))
    if not alive:
        st["runner"] = None
    return {"runs": [x.get("id") for x in orphans], "agents": list(dict.fromkeys(agents))}


def _release_stale_leases(project: str | None, reaped: dict | None) -> list[dict]:
    """Outside the broker lock: release the rebuild leases a dead restart left behind."""
    out = []
    for agent in (reaped or {}).get("agents", []):
        try:
            out.append(_coord.release(project, agent=agent))
        except Exception as exc:                       # best effort: the lease TTL still reclaims it
            out.append({"agent": agent, "error": str(exc)})
    return out


def _pending(st: dict) -> list[dict]:
    return [r for r in st.get("requests", [])
            if not r.get("served_by") and not r.get("cancelled_at")]


def _last_finished(st: dict) -> float:
    done = [float(r.get("finished_at") or 0) for r in st.get("runs", [])
            if r.get("result") in ("ok", "failed")]
    return max(done) if done else 0.0


def fires_at(st: dict, window: float | None = None) -> float | None:
    """When the current batch fires (absent a down editor or a retry). None = nothing pending."""
    pend = _pending(st)
    if not pend:
        return None
    w = window_seconds() if window is None else window
    first = min(float(r.get("requested_at") or 0) for r in pend)
    return max(first, _last_finished(st)) + w


def _prune(st: dict) -> None:
    now = _now()
    st["requests"] = [r for r in st.get("requests", [])
                      if not (r.get("served_by") or r.get("cancelled_at"))
                      or now - float(r.get("requested_at") or 0) < _KEEP_SERVED_SECONDS]
    st["runs"] = st.get("runs", [])[-_KEEP_RUNS:]


# --- the restart command --------------------------------------------------------------------

class NoRebuildCommand(RuntimeError):
    pass


def project_root() -> pathlib.Path | None:
    up = os.environ.get("UAP_UPROJECT", "").strip()
    if up:
        return pathlib.Path(up).parent
    return None


def rebuild_command(agent: str = "", reason: str = "") -> list[str] | str:
    """The command a batch runs. $UAP_REBUILD_COMMAND (one command line) wins; otherwise the
    project's Restart-Editor.ps1 next to $UAP_UPROJECT. Raises NoRebuildCommand when neither.
    agent / reason (who asked, for which task) are passed to Restart-Editor.ps1 as -Agent / -Reason
    so its owner alert and audit log name the requester; the env-var command is left untouched."""
    env = os.environ.get("UAP_REBUILD_COMMAND", "").strip()
    if env:
        return env
    root = project_root()
    if root is not None:
        script = root / "Restart-Editor.ps1"
        if script.is_file():
            cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                   str(script), "-LeaseWaitSeconds", str(LEASE_WAIT_SECONDS)]
            if agent:
                cmd += ["-Agent", agent]
            if reason:
                cmd += ["-Reason", reason]
            return cmd
    raise NoRebuildCommand(
        "no rebuild command: run uap through the project's uap.ps1 (it pins $UAP_UPROJECT, and "
        "the broker runs Restart-Editor.ps1 next to it) or set $UAP_REBUILD_COMMAND.")


def failure_note_paths() -> dict:
    """Where Restart-Editor.ps1 explains a failure (Saved/Logs under the project root)."""
    root = project_root()
    if root is None:
        return {}
    logs = root / "Saved" / "Logs"
    return {"down": logs / "RestartEditor-LastFailure.txt",
            "preflight": logs / "RestartEditor-PreflightFailure.txt"}


_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _creationflags(breakaway: bool) -> int:
    if os.name != "nt":
        return 0
    # CREATE_NO_WINDOW, not DETACHED_PROCESS: the runner gets a hidden console that its children
    # (powershell, UBT, the countdown jobs) inherit, so none of them ever opens -- or activates --
    # a console window on the owner's desktop.
    f = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
    return f | _CREATE_BREAKAWAY_FROM_JOB if breakaway else f


# The runner is spawned from whichever agent's `rebuild request` found no runner, so it inherits
# THAT agent's shell. Two settings the agent docs recommend for an agent's own calls break the
# restart's (2026-11-15, ClickUp 17tm46749ve):
#   * $UAP_MAX_BLOCK made the restart's `lease acquire --wait 3600` return after 110 s, parked,
#     so Restart-Editor gave up (exit 2) instead of waiting at the head of the queue;
#   * $UAP_OUTPUT=brief drops `granted` and turns `holder` into a bare name, so Restart-Editor
#     read its own successful preflight -> rebuild promotion as a failure.
_RESTART_ENV_DROP = ("UAP_MAX_BLOCK", "UAP_OUTPUT")


def restart_env() -> dict:
    """The environment the restart command runs with: the runner's own, minus the requesting
    agent's per-call preferences, plus the broker token (-> `requested_by` on its lease)."""
    env = {k: v for k, v in os.environ.items() if k.upper() not in _RESTART_ENV_DROP}
    env["UAP_AGENT_ID"] = BROKER_AGENT
    return env


def _committed(log_path: pathlib.Path, offset: int) -> bool:
    """Has this attempt (its output starts at `offset`) begun on the editor? Unreadable = yes."""
    try:
        with open(log_path, "rb") as f:
            f.seek(offset)
            text = f.read()
    except OSError:
        return True
    return any(mark in text for mark in _COMMITTED_MARKS)


def _kill_tree(proc) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], stdin=subprocess.DEVNULL,
                       capture_output=True, creationflags=_CREATE_NO_WINDOW, check=False)
    else:
        proc.kill()
    proc.wait()


def run_command(cmd, env: dict, log_path: pathlib.Path, heartbeat) -> int:
    """Run one restart, output to `log_path`, calling `heartbeat(child_pid)` every few seconds.
    When the heartbeat raises RunnerReplaced the restart is killed, unless it has already begun on
    the editor (or is a custom command line, whose progress cannot be told): then it finishes.
    Replaced by tests (the mocked runner)."""
    with open(log_path, "ab") as log:
        offset = log.seek(0, os.SEEK_END)
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, env=env,
                                creationflags=_creationflags(False),
                                shell=isinstance(cmd, str) and os.name != "nt")
        nxt = 0.0
        replaced = False
        while proc.poll() is None:
            if not replaced and _now() >= nxt:
                # Best effort: an exception here would report the restart as failed while the
                # child keeps running.
                try:
                    heartbeat(proc.pid)
                except RunnerReplaced:
                    replaced = True
                except Exception as exc:
                    print(f"[uap rebuild broker] heartbeat skipped: {exc}", file=sys.stderr)
                nxt = _now() + HEARTBEAT_EVERY
                if replaced and isinstance(cmd, list) and not _committed(log_path, offset):
                    _kill_tree(proc)
                    _log_note(log_path, "another runner took over: cancelled this waiting restart")
                    return EXIT_CANCELLED
            time.sleep(0.5)
        return int(proc.returncode)


def spawn_runner(project: str | None) -> int | None:
    """Start `uap rebuild serve` for `project`, detached from the caller (an agent's tool call
    ends long before a rebuild does). Returns the pid. Replaced by tests."""
    cmd = [sys.executable, "-m", "unreal_agent_player.cli", "rebuild", "serve"]
    if project:
        cmd += ["--project", project]
    extra = {} if os.name == "nt" else {"start_new_session": True}
    with open(logs_dir() / f"{_key(project)}-runner.log", "ab") as log:
        for breakaway in (True, False):
            try:
                p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log,
                                     stderr=subprocess.STDOUT, close_fds=True,
                                     creationflags=_creationflags(breakaway), **extra)
                return p.pid
            except OSError:
                # A job object that forbids breakaway refuses the flag (access denied). Without it
                # the runner may die with the caller's job; the next `rebuild wait` replaces it.
                if not breakaway:
                    raise
    return None


def _claim_runner(st: dict, project: str | None) -> bool:
    """Under the lock: mark a runner as starting if none is alive. True = the caller must spawn."""
    if _runner_alive(st.get("runner"), project):
        return False
    st["runner"] = {"pid": 0, "state": "starting", "claimed_at": _now(), "heartbeat_at": _now()}
    return True


def _ensure_runner(project: str | None, claimed: bool) -> dict:
    if not claimed:
        return {"runner_started": False}
    try:
        pid = spawn_runner(project)
        return {"runner_started": True, "runner_pid": pid}
    except Exception as exc:          # never leave a claim that blocks the next spawn for 30s
        with contextlib.suppress(BrokerLockBusy), \
                _locked(project, give_up_at=_now() + LOCK_PATIENCE):
            st = _load(project)
            r = st.get("runner") or {}
            if r.get("state") == "starting" and not r.get("pid"):
                st["runner"] = None
                _save(project, st)
        return {"runner_started": False, "runner_error": f"could not start the runner: {exc}"}


# --- verbs -----------------------------------------------------------------------------------

def request(project: str | None, *, agent: str, task: str = "", reason: str = "") -> dict:
    """File a rebuild request. Returns at once; starts the runner when none is alive."""
    if not agent:
        return {"ok": False, "error": "--agent <token> is required (or $UAP_AGENT_ID): "
                                      "`uap rebuild wait` finds your request by it."}
    try:
        rebuild_command()
    except NoRebuildCommand as exc:
        return {"ok": False, "error": str(exc)}
    rec = {"id": uuid.uuid4().hex[:12], "agent": agent, "task": _coord.sanitize_label(task),
           "reason": _coord.sanitize_label(reason), "requested_at": _now(), "served_by": None}
    with _locked(project, give_up_at=_now() + LOCK_PATIENCE):
        st = _load(project)
        _prune(st)
        st["requests"].append(rec)
        reaped = _reap_dead_runner(st, project)
        claimed = _claim_runner(st, project)
        _save(project, st)
        pend = len(_pending(st))
        fa = fires_at(st)
        runner = dict(st.get("runner") or {})
    _release_stale_leases(project, reaped)
    res = {"ok": True, "requested": True, "request_id": rec["id"], "agent": agent,
           "pending": pend, "runner_state": runner.get("state"),
           "fires_in_s": max(0, round(fa - _now())) if fa else None,
           "window_s": round(window_seconds()),
           "next": f"uap rebuild wait --agent {agent} --seconds 110 (or run it in the "
                   f"background with --seconds 3600)",
           "hint": ("one restart serves every pending request: it fires after the batching "
                    "window (sooner if the editor is down) and waits for the current editor "
                    "holder, never preempting a running PIE. Do NOT run Restart-Editor.ps1 "
                    "yourself.")}
    res.update(_ensure_runner(project, claimed))
    return res


def cancel(project: str | None, *, agent: str, request_id: str = "") -> dict:
    """Withdraw `agent`'s pending requests (or just `request_id`) from the next batch.

    A request already inside a RUNNING restart cannot be withdrawn (the editor is being killed
    and rebuilt for the whole batch). If no request remains pending the runner finds nothing to
    serve and exits without a restart -- that is the point: a crashed-editor request that is no
    longer needed must not cost the shared editor a needless restart.
    """
    if not agent:
        return {"ok": False, "error": "--agent <token> is required (or $UAP_AGENT_ID)."}
    with _locked(project, give_up_at=_now() + LOCK_PATIENCE):
        st = _load(project)
        running = {i for r in st.get("runs", []) if r.get("result") == "running"
                   for i in (r.get("batch") or [])}
        mine = [r for r in _pending(st) if r.get("agent") == agent
                and (not request_id or r.get("id") == request_id)]
        cancelled, in_run = [], []
        for r in mine:
            if r["id"] in running:
                in_run.append(r["id"])
            else:
                r["cancelled_at"] = _now()
                cancelled.append(r["id"])
        if cancelled:
            _save(project, st)
        pend = len(_pending(st))
    if not mine:
        return {"ok": False, "cancelled": [], "pending": pend, "agent": agent,
                "error": "no pending rebuild request from this agent"
                         + (f" with id {request_id}" if request_id else "")
                         + " (already served, cancelled, or never filed)."}
    res = {"ok": not in_run, "cancelled": cancelled, "pending": pend, "agent": agent,
           "restart_skipped": pend == 0 and bool(cancelled)}
    if in_run:
        res["in_running_batch"] = in_run
        res["error"] = ("request is already inside the running restart and cannot be withdrawn; "
                        "wait for its result with `uap rebuild wait`.")
    return res


def _run_for(st: dict, run_id: str) -> dict | None:
    return next((r for r in st.get("runs", []) if r.get("id") == run_id), None)


def _result_body(req: dict, run: dict) -> dict:
    ok = run.get("result") == "ok"
    body = {"ok": ok, "done": True, "result": run.get("result"), "request_id": req.get("id"),
            "run_id": run.get("id"), "exit_code": run.get("exit_code"),
            "requested_at": req.get("requested_at"), "started_at": run.get("started_at"),
            "finished_at": run.get("finished_at"), "served": len(run.get("batch") or []),
            "editor_up": run.get("editor_up"), "log": run.get("log")}
    for k in ("note", "note_excerpt", "warning", "error"):
        if run.get(k):
            body[k] = run[k]
    if not ok:
        body["hint"] = ("the rebuild that covered your request FAILED. Read `note` (file, line and "
                        "the owning CL). editor_up:true = the compile preflight stopped it and "
                        "nobody lost the editor; fix the build (or get that CL's owner to), then "
                        "`uap rebuild request` again.")
    return body


def wait(project: str | None, *, agent: str, seconds: float = 110.0,
         poll: float = POLL) -> dict:
    """Block until a rebuild that started after `agent`'s latest request has finished."""
    if not agent:
        return {"ok": False, "error": "--agent <token> is required (or $UAP_AGENT_ID)."}
    deadline = _now() + max(0.0, seconds)
    started = _now()
    pause = LOCK_PAUSE_FIRST
    while True:
        try:
            with _locked(project):
                st = _load(project)
                reaped = _reap_dead_runner(st, project)
                if reaped:
                    _save(project, st)
                mine = [r for r in st.get("requests", []) if r.get("agent") == agent]
                req = max(mine, key=lambda r: float(r.get("requested_at") or 0)) if mine else None
                claimed = False
                if req is not None and req.get("served_by"):
                    run = _run_for(st, req["served_by"])
                else:
                    run = None
                    if req is not None and not req.get("cancelled_at"):
                        claimed = _claim_runner(st, project)     # the runner died: replace it
                        if claimed:
                            _save(project, st)
                runner = dict(st.get("runner") or {})
                fa = fires_at(st)
                pend = len(_pending(st))
        except BrokerLockBusy as exc:
            # Not an answer about the build: the request stays queued. Only --seconds ends this.
            if _now() >= deadline:
                return {"ok": False, "done": False, "still_waiting": True, "agent": agent,
                        "lock": exc.waiting, "waited_seconds": round(_now() - started, 1),
                        "resume": f"uap rebuild wait --agent {agent} --seconds 110",
                        "hint": "your request stays queued; call wait again."}
            _sleep(max(0.05, min(pause, deadline - _now())))
            pause = min(pause * 2, LOCK_PAUSE_MAX)
            continue
        pause = LOCK_PAUSE_FIRST
        _release_stale_leases(project, reaped)
        if req is None:
            return {"ok": False, "done": False, "not_requested": True, "agent": agent,
                    "error": "no rebuild request from this agent. `uap rebuild request --agent "
                             "<tok> --task \"...\"` first."}
        if req.get("cancelled_at") and not req.get("served_by"):
            return {"ok": False, "done": True, "cancelled": True, "agent": agent,
                    "request_id": req.get("id"),
                    "error": "your latest rebuild request was cancelled; file a new one with "
                             "`uap rebuild request`."}
        if req.get("served_by"):
            if run is None:
                return {"ok": False, "done": True, "result": "unknown",
                        "request_id": req.get("id"), "run_id": req.get("served_by"),
                        "error": "served by a run that is no longer on record"}
            return _result_body(req, run)
        extra = _ensure_runner(project, claimed) if claimed else {}
        if _now() >= deadline:
            body = {"ok": False, "done": False, "still_waiting": True, "agent": agent,
                    "request_id": req.get("id"), "pending": pend,
                    "runner_state": runner.get("state"),
                    "waited_seconds": round(_now() - started, 1),
                    "resume": f"uap rebuild wait --agent {agent} --seconds 110",
                    "hint": "your request stays queued; call wait again (or run it in the "
                            "background with a long --seconds). Nothing is lost by returning."}
            if runner.get("state") == "running":
                body["running_since"] = runner.get("run_started_at")
            elif fa:
                body["fires_in_s"] = max(0, round(fa - _now()))
            if runner.get("retry_at"):
                body["retry_in_s"] = max(0, round(float(runner["retry_at"]) - _now()))
                body["last_deferral"] = runner.get("last_deferral")
            body.update(extra)
            return body
        _sleep(max(0.05, min(poll, deadline - _now())))


def status(project: str | None) -> dict:
    """Also heals: a dead runner's runs are failed, its stale leases released, and a fresh runner
    is started when requests are pending (nothing else would, until someone filed another)."""
    lock, reaped, claimed, leases, extra = None, None, False, [], {}
    try:
        with _locked(project):
            st = _load(project)
            reaped = _reap_dead_runner(st, project)
            claimed = bool(_pending(st)) and _claim_runner(st, project)
            if reaped or claimed:
                _save(project, st)
        leases = _release_stale_leases(project, reaped)
        extra = _ensure_runner(project, claimed)
        with _locked(project):
            st = _load(project)
    except BrokerLockBusy as exc:
        lock = exc.waiting
        st = _load(project)          # read only: the file is replaced whole, never half written
    runner = st.get("runner")
    fa = fires_at(st)
    heal = {"lock": lock} if lock else {}
    if reaped:
        heal["reaped"] = {**reaped, "released_leases": leases}
    if claimed:
        heal.update(extra)
    return {"ok": True, "project": _key(project), **heal,
            "pending": [{k: r.get(k) for k in ("id", "agent", "task", "reason", "requested_at")}
                        for r in _pending(st)],
            "runner": runner, "runner_alive": _runner_alive(runner, project),
            "fires_in_s": max(0, round(fa - _now())) if fa else None,
            "window_s": round(window_seconds()),
            "last_runs": [{k: r.get(k) for k in ("id", "result", "exit_code", "started_at",
                                                 "finished_at", "editor_up", "note", "log")}
                          | {"served": len(r.get("batch") or [])}
                          for r in st.get("runs", [])[-5:]]}


# --- the runner ------------------------------------------------------------------------------

def _classify(code: int) -> tuple[str, dict]:
    """Restart exit code -> (result, extra). result: ok | failed | deferred."""
    notes = failure_note_paths()
    if code == EXIT_OK:
        return "ok", {"editor_up": True}
    if code == EXIT_SLOW:
        return "ok", {"editor_up": True,
                      "warning": "the build succeeded and the editor was relaunched, but it had "
                                 "not finished loading when the restart gave up waiting (exit 6)."}
    if code in DEFER_EXITS:
        return "deferred", {}
    if code == EXIT_PREFLIGHT_FAILED:
        return "failed", {"editor_up": True, "note": notes.get("preflight")}
    if code in (EXIT_BUILD_FAILED, EXIT_LAUNCH_FAILED):
        return "failed", {"editor_up": False, "note": notes.get("down")}
    return "failed", {"editor_up": None, "error": f"restart exited {code}"}


# --- the layout guard (ClickUp 17tm467hhqf) ------------------------------------------------------
# A restart builds for minutes while other agents keep editing headers. UBT compiles each object at
# its own moment, so a header saved mid-build can leave the DLL with some objects compiled against
# the old class layout and some against the new: the editor then crashes at the first tick over the
# mismatched object (FWeakObjectPtr in a tickable, 2026-12-20). The restart script always does a
# full kill -> build -> relaunch, so there is no hot relink to divert; the guard instead refuses to
# trust a build that raced an edit: if any compiled source is newer than the moment the restart
# started, the build is stale, the run is repeated (a full restart again) and only a run that saw a
# quiet tree is reported ok.
# Only headers and build rules can change a class layout or module defines; a .cpp-only edit cannot
# mix layouts between modules, and agents edit .cpp all night (it would rerun 3 times, then fail).
LAYOUT_EXTS = (".h", ".hpp", ".inl", ".build.cs", ".target.cs")
LAYOUT_SLACK = 2.0                  # seconds: coarse filesystem mtimes
MAX_STALE_RERUNS = 3
_SKIP_DIRS = {"intermediate", "binaries", "saved", ".git"}


def _scan_roots() -> list[pathlib.Path]:
    root = project_root()
    if root is None:
        return []
    roots = [root / "Source"]
    plugins = root / "Plugins"
    try:
        roots += [p / "Source" for p in plugins.iterdir() if p.is_dir()]
    except OSError:
        pass
    return [r for r in roots if r.is_dir()]


def sources_changed_since(since: float, limit: int = 8) -> list[str]:
    """Compiled sources (Source/ and Plugins/*/Source, .h/.hpp/.inl/*.Build.cs/*.Target.cs) modified after `since`
    (epoch seconds). Returns up to `limit` paths, newest first; [] when none or no project root."""
    cutoff = since + LAYOUT_SLACK
    hits: list[tuple[float, str]] = []
    for base in _scan_roots():
        for dirpath, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d.lower() not in _SKIP_DIRS]
            for f in files:
                if not f.lower().endswith(LAYOUT_EXTS):
                    continue
                fp = os.path.join(dirpath, f)
                try:
                    m = os.stat(fp).st_mtime
                except OSError:
                    continue
                if m > cutoff:
                    hits.append((m, fp))
    hits.sort(reverse=True)
    return [p for _, p in hits[:limit]]


def _log_note(log_path, text: str) -> None:
    with contextlib.suppress(OSError), open(log_path, "ab") as f:
        f.write(("\n[uap rebuild broker] " + text + "\n").encode("utf-8", "replace"))


def down_note() -> dict | None:
    """The note Restart-Editor.ps1 left when it exited 1/5 and left the editor DOWN on purpose
    (Saved/Logs/RestartEditor-LastFailure.txt): path, age and the first lines (file:line and the
    owning CL). None when there is no project root pinned or no note. The caller shows it only
    while the editor is unreachable -- a note from an old failure is stale once the editor is up."""
    p = failure_note_paths().get("down")
    if p is None:
        return None
    try:
        age = max(0, round(_now() - p.stat().st_mtime))
    except OSError:
        return None
    return {"path": str(p), "age_s": age, "excerpt": _excerpt(p)}


def _excerpt(path) -> str:
    try:
        lines = pathlib.Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[:16])


def _editor_down(project: str | None) -> bool:
    try:
        return _coord._editor_probe(project) is False
    except Exception:
        return False


def serve(project: str | None, *, window: float | None = None, retry: float | None = None,
          poll: float | None = None, run=None, max_deferrals: int = MAX_DEFERRALS) -> dict:
    """The coalescing runner. Returns when nothing is pending (or another runner is alive)."""
    run = run or run_command
    poll = SERVE_POLL if poll is None else poll
    me = _my_pid()
    born = _now()
    registered = False

    def _mine(rr: dict) -> bool:
        return int(rr.get("pid") or 0) == me and rr.get("started_at") == born

    def _replaced() -> dict:
        print("[uap rebuild broker] another runner is registered: exiting", file=sys.stderr,
              flush=True)
        return {"ok": True, "served_runs": runs_done, "replaced": True}

    def _still_registered() -> bool:
        with _held():
            return _mine(_load(project).get("runner") or {})

    def _waiting(message: str) -> None:
        with contextlib.suppress(OSError, _coord.CoordinationError):   # unlocked read
            if registered and _mine(_load(project).get("runner") or {}):
                _touch_beat(project)
        print(f"[uap rebuild broker] {message}", file=sys.stderr, flush=True)

    def _held():
        """The lock, however long it takes: a busy lock never fails or drops a request."""
        return _locked(project, give_up_at=None, on_wait=_waiting)

    with _held():
        st = _load(project)
        r = st.get("runner")
        if r and r.get("pid") and int(r["pid"]) != me and _runner_alive(r, project):
            return {"ok": True, "served_runs": 0, "already_running": r.get("pid")}
        reaped = None
        if not (r and int(r.get("pid") or 0) == me):
            reaped = _reap_dead_runner(st, project)
        st["runner"] = {"pid": me, "proc_start": _coord._proc_start(me), "state": "window",
                        "started_at": born, "heartbeat_at": _now(), "deferrals": 0}
        _save(project, st)
    registered = True
    _release_stale_leases(project, reaped)
    runs_done = 0

    def _beat(child_pid: int = 0) -> None:
        if not _mine(_load(project).get("runner") or {}):
            raise RunnerReplaced()
        _touch_beat(project)
        with contextlib.suppress(BrokerLockBusy), _locked(project):
            s = _load(project)
            rr = s.get("runner") or {}
            if not _mine(rr):
                raise RunnerReplaced()      # we were presumed dead: stop writing
            rr["heartbeat_at"] = _now()
            if child_pid:
                rr["restart"] = {"pid": child_pid, "proc_start": _coord._proc_start(child_pid)}
                rec = _run_for(s, rr.get("run_id"))
                if rec is not None:
                    rec["restart"] = rr["restart"]
            s["runner"] = rr
            _save(project, s)

    try:
        while True:
            # The editor probe reads the process list: never inside the lock, and only when there
            # is something to serve.
            with _held():
                has_pending = bool(_pending(_load(project)))
            down = _editor_down(project) if has_pending else False
            reaped = None
            with _held():
                st = _load(project)
                rr = st.get("runner") or {}
                if not _mine(rr):
                    return _replaced()
                # A restart left by an earlier runner: never start a second one beside it.
                reaped = _reap_dead_runner(st, project)
                orphan = any(x.get("result") == "running" and _child_alive(x)
                             for x in st.get("runs", []))
                pend = _pending(st)
                if not pend:
                    st["runner"] = None
                    _prune(st)
                    _save(project, st)
                    return {"ok": True, "served_runs": runs_done}
                fa = fires_at(st, window)
                retry_at = float(rr.get("retry_at") or 0)
                now = _now()
                due = (retry_at and now >= retry_at) or (not retry_at and (down or now >= fa))
                if orphan or not due:
                    nxt = now + poll if orphan else retry_at or fa
                    rr.update({"state": "retry" if retry_at else "window",
                               "fires_at": nxt, "heartbeat_at": now})
                    st["runner"] = rr
                    _save(project, st)
                    batch = None
                    nap = max(0.05, min(poll, nxt - now))
                else:
                    try:
                        cmd = rebuild_command(
                            agent=", ".join(sorted({str(q.get("agent")) for q in pend if q.get("agent")})),
                            reason=_coord.sanitize_label("; ".join(
                                str(q.get("task") or q.get("agent")) for q in pend)))
                    except NoRebuildCommand as exc:
                        cmd, err = None, str(exc)
                    run_id = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-" \
                             f"{uuid.uuid4().hex[:6]}"
                    batch = [q["id"] for q in pend]
                    log = logs_dir() / f"{_key(project)}-{run_id}.log"
                    rec = {"id": run_id, "started_at": now, "finished_at": None,
                           "batch": batch, "result": "running", "exit_code": None,
                           "log": str(log), "trigger": ("retry" if retry_at else
                                                        "editor_down" if down else "window"),
                           "agents": sorted({q.get("agent") for q in pend})}
                    st["runs"].append(rec)
                    rr.update({"state": "running", "run_id": run_id, "run_started_at": now,
                               "heartbeat_at": now, "fires_at": None})
                    st["runner"] = rr
                    _save(project, st)
            _release_stale_leases(project, reaped)
            if batch is None:
                _sleep(nap)
                continue
            if cmd is None:
                code, extra_err = -1, err
            else:
                env = restart_env()
                tasks = [q.get("task") or q.get("agent") for q in pend]
                env["UAP_TASK"] = _coord.sanitize_label(
                    f"rebuild broker: {len(batch)} request(s): " + ", ".join(tasks))
                stale_reruns, stale_files = 0, []
                while True:
                    if not _still_registered():
                        return _replaced()
                    started = _now()
                    try:
                        code, extra_err = run(cmd, env, log, _beat), None
                    except Exception as exc:
                        code, extra_err = -1, f"could not run the restart: {exc}"
                    if code not in (EXIT_OK, EXIT_SLOW):
                        break
                    stale_files = sources_changed_since(started)
                    if not stale_files:
                        break
                    if stale_reruns >= MAX_STALE_RERUNS:
                        break
                    stale_reruns += 1
                    _log_note(log, f"STALE BUILD: {len(stale_files)}+ source file(s) changed after "
                                   f"the restart started (e.g. {stale_files[0]}); the DLL may mix "
                                   f"class layouts. Running a full restart again "
                                   f"({stale_reruns}/{MAX_STALE_RERUNS}).")
            result, extra = _classify(code)
            if extra_err:
                extra["error"] = extra_err
            if cmd is not None:
                if stale_reruns:
                    extra["stale_reruns"] = stale_reruns
                if stale_files and code in (EXIT_OK, EXIT_SLOW):
                    result = "failed"
                    extra["editor_up"] = True
                    extra["error"] = (f"sources kept changing during {stale_reruns + 1} restarts "
                                      f"(e.g. {stale_files[0]}): the DLL may mix class layouts "
                                      f"(ClickUp 17tm467hhqf). Do NOT play on it; request a rebuild "
                                      f"again once edits settle.")
            with _held():
                st = _load(project)
                rr = st.get("runner") or {}
                if not _mine(rr):
                    break
                rr.pop("restart", None)
                rec = _run_for(st, run_id) or {}
                rec.pop("restart", None)
                rec.update({"finished_at": _now(), "exit_code": code})
                if result == "deferred":
                    defers = int(rr.get("deferrals") or 0) + 1
                    if defers >= max_deferrals:
                        result = "failed"
                        extra = {"editor_up": True,
                                 "error": f"gave up after {defers} attempts that each left the "
                                          f"editor untouched (last exit {code}: lease held / PIE "
                                          f"live / DLL holders). Read the log."}
                        rr["deferrals"] = 0
                        rr.pop("retry_at", None)
                    else:
                        rr["deferrals"] = defers
                        rr["retry_at"] = _now() + (retry_seconds() if retry is None else retry)
                        rr["last_deferral"] = {"exit_code": code, "log": str(log)}
                        rec["result"] = "deferred"
                if result != "deferred":
                    rec["result"] = result
                    rec.update(extra)
                    if rec.get("note"):
                        rec["note"] = str(rec["note"])
                        rec["note_excerpt"] = _excerpt(rec["note"])
                    for q in st.get("requests", []):
                        if q.get("id") in batch:
                            q["served_by"] = run_id
                    rr["deferrals"] = 0
                    rr.pop("retry_at", None)
                    rr.pop("last_deferral", None)
                    runs_done += 1
                rr.update({"state": "window", "run_id": None, "heartbeat_at": _now()})
                st["runner"] = rr
                _prune(st)
                _save(project, st)
        # Only the `break` above ends the loop: replaced while the restart ran.
        _release_stale_leases(project, {"agents": _stale_rebuild_agents(str(log))})
        return _replaced()
    except BaseException:
        # A dying runner must not leave a claim that blocks its replacement until it goes stale.
        with contextlib.suppress(Exception), \
                _locked(project, give_up_at=_now() + LOCK_PATIENCE):
            st = _load(project)
            rr = st.get("runner") or {}
            if _mine(rr):
                st["runner"] = None
                _save(project, st)
        raise
