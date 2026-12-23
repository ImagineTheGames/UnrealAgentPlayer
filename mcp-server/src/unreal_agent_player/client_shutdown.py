"""Never kill or close a standalone -game client at the wrong moment (ticket 17tm467bnqy).

Engine bug: a client that quits during a seamless travel leaves the rooted transition world
(/Temp/Untitled_N) alive; PurgeAllUObjectsOnExit then destroys an initialised WorldPartitionSubsystem
(ensure, access violation 0x1af8). A client that is already inside its own shutdown can be hurt the
same way when something terminates it half way. So before uap closes or terminates a client it reads
the client's OWN log and waits on what the log says: travel finished, shutdown finished. No fixed
sleep decides anything; the timeouts are only the upper bound after which the caller proceeds anyway.
"""
from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable

TRAVEL_START = re.compile(r"LogWorld: SeamlessTravel to:")
TRAVEL_DONE = re.compile(r"LogWorld: Bringing World (?!/Temp/Untitled)\S+ up for play")
SHUTDOWN_BEGIN = "LogExit: Preparing to exit."
SHUTDOWN_END = "LogExit: Exiting."
_CMDLINE = re.compile(r"LogInit: Command Line: (.*)$", re.MULTILINE)

TRAVEL_TIMEOUT_S = float(os.environ.get("UAP_GAME_TRAVEL_WAIT_S", "60"))
SHUTDOWN_TIMEOUT_S = float(os.environ.get("UAP_GAME_SHUTDOWN_WAIT_S", "45"))
POLL_S = 0.5


def travel_state(text: str) -> str:
    """'in-flight' when the last "SeamlessTravel to:" has no later "Bringing World <real map> up for play"
    (the /Temp/Untitled transition world does not count); else 'idle'."""
    if not text:
        return "idle"
    starts = list(TRAVEL_START.finditer(text))
    if not starts:
        return "idle"
    last = starts[-1].start()
    for m in TRAVEL_DONE.finditer(text):
        if m.start() > last:
            return "idle"
    return "in-flight"


def shutdown_state(text: str) -> str:
    """'none' (no shutdown yet), 'running' (Preparing to exit seen, final Exiting not yet), 'done'."""
    if not text or SHUTDOWN_BEGIN not in text:
        return "none"
    return "done" if SHUTDOWN_END in text.split(SHUTDOWN_BEGIN, 1)[1] else "running"


def read_log(path: str, max_bytes: int = 4 * 1024 * 1024, head: bool = False) -> str:
    """Read from a log the game still holds open (shared read). '' on any failure."""
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if not head and size > max_bytes:
                fh.seek(size - max_bytes)
            return fh.read(max_bytes).decode("utf-8", "replace")
    except OSError:
        return ""


def find_client_log(port: int | None, logs_dir: str, *, abslog_cmdline: str = "") -> str | None:
    """The log a client launched with -UAPRCPort=<port> writes: its "LogInit: Command Line:" line names
    that port (unique per live client). Newest matching log wins. An explicit -abslog= wins first."""
    m = re.search(r'(?i)-abslog=(?:"([^"]+)"|(\S+))', abslog_cmdline or "")
    if m:
        f = m.group(1) or m.group(2)
        if os.path.isfile(f):
            return f
    if not port:
        return None
    pat = re.compile(rf"-UAPRCPort={int(port)}(?!\d)", re.IGNORECASE)
    try:
        names = [n for n in os.listdir(logs_dir) if n.lower().endswith(".log") and "-backup-" not in n]
    except OSError:
        return None
    files = []
    for n in names:
        p = os.path.join(logs_dir, n)
        try:
            files.append((os.path.getmtime(p), p))
        except OSError:
            pass
    for _, p in sorted(files, reverse=True)[:12]:
        cm = _CMDLINE.search(read_log(p, 600_000, head=True))
        if cm and pat.search(cm.group(1)):
            return p
    return None


async def wait_until(done: Callable[[], bool], alive: Callable[[], bool], timeout: float,
                     poll: float = POLL_S) -> str:
    """Poll `done` until true: 'ok'. 'exited' if the process died first. 'timeout' at the bound."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while True:
        if done():
            return "ok"
        if not alive():
            return "exited"
        if loop.time() >= deadline:
            return "timeout"
        await asyncio.sleep(poll)


async def settle_before_stop(log_path: str | None, alive: Callable[[], bool], *,
                             travel_timeout: float | None = None, shutdown_timeout: float | None = None,
                             poll: float = POLL_S, read: Callable[[str], str] = read_log) -> list[str]:
    """Wait on the client's log markers until it is safe to close or terminate it. Returns notes.

    1. Seamless travel in flight: wait for "Bringing World <map> up for play".
    2. Shutdown already begun ("LogExit: Preparing to exit."): wait for the final "LogExit: Exiting." or
       for the process to exit, so a terminate never lands mid-shutdown.
    Never raises. No log or a timeout is reported in the notes and the caller proceeds anyway."""
    notes: list[str] = []
    try:
        if not alive():
            return notes
        if not log_path:
            return ["settle: no client log found, proceeding without waiting"]
        tt = TRAVEL_TIMEOUT_S if travel_timeout is None else travel_timeout
        st = SHUTDOWN_TIMEOUT_S if shutdown_timeout is None else shutdown_timeout
        if travel_state(read(log_path)) == "in-flight":
            r = await wait_until(lambda: travel_state(read(log_path)) == "idle", alive, tt, poll)
            notes.append({"ok": "settle: seamless travel finished",
                          "exited": "settle: client exited by itself during travel",
                          "timeout": f"settle: TIMEOUT {tt:g}s, seamless travel still in flight"}[r])
            if r == "exited":
                return notes
        if shutdown_state(read(log_path)) == "running":
            r = await wait_until(lambda: shutdown_state(read(log_path)) == "done", alive, st, poll)
            notes.append({"ok": "settle: client finished its own shutdown",
                          "exited": "settle: client exited by itself during shutdown",
                          "timeout": f"settle: TIMEOUT {st:g}s, shutdown unfinished"}[r])
    except Exception as exc:  # never block a stop on the waiter itself
        notes.append(f"settle: error {exc}; proceeding without waiting")
    return notes
