"""Shared "Steam session busy" flag (owner 2026-11-29).

The PC and the Steam Frame share ONE Steam account. While the SOVR device-test script
(Tools/Ops/Update-TestDevices.ps1) runs its Frame leg it writes
``%USERPROFILE%/.sovr-ops/device-busy/steam-session``; a PC game client started meanwhile logs the
other session out ("Logged In Elsewhere"). ``wait_free`` holds a game launch (bounded) while that flag
is fresh. A flag older than 10 minutes is stale, so a crashed holder never blocks forever.
Test clients NEVER touch the owner's Steam session by default (owner 2026-11-29: a -game client that
initialised Steam as the owner coincided with two "Logged In Elsewhere" kicks): ``game_launch`` adds
``-NOSTEAM`` unless ``use_steam=true`` AND the ``steam-ok`` flag file exists next to the flag above.
Override the directory with UAP_STEAM_SESSION_DIR (tests).
"""
from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable

STALE_SECONDS = 600.0
MAX_WAIT_SECONDS = 600.0
POLL_SECONDS = 5.0


def flag_path() -> str:
    base = os.environ.get("UAP_STEAM_SESSION_DIR") or os.path.join(
        os.environ.get("USERPROFILE") or os.path.expanduser("~"), ".sovr-ops", "device-busy")
    return os.path.join(base, "steam-session")


def steam_ok_path() -> str:
    """Opt-in flag a director creates ONLY when the owner says a test client may use the real Steam session."""
    return os.path.join(os.path.dirname(flag_path()), "steam-ok")


def steam_ok() -> bool:
    return os.path.isfile(steam_ok_path())


def fresh_flag(now: float | None = None) -> str | None:
    """Holder text while the flag is fresh, else None (absent, unreadable or stale)."""
    path = flag_path()
    try:
        age = (now if now is not None else time.time()) - os.path.getmtime(path)
        if age >= STALE_SECONDS:
            return None
        with open(path, encoding="utf-8", errors="replace") as fh:
            body = " ".join(fh.read().split())
    except OSError:
        return None
    return f"steam-session flag held (age {age / 60:.1f} min): {body}"


async def wait_free(
    who: str = "game launch", max_wait: float = MAX_WAIT_SECONDS, poll: float = POLL_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    log: Callable[[str], None] = lambda m: print(m, flush=True),
) -> dict:
    """Wait (bounded) while the flag is fresh. Timing out proceeds (logged); never blocks forever."""
    waited = 0.0
    why = fresh_flag()
    while why and waited < max_wait:
        if waited == 0:
            log(f"STEAM-SESSION: {who} waiting (max {max_wait:.0f} s): the Frame test leg owns the shared "
                f"Steam account; a PC game client now would log it out. {why}")
        await sleep(poll)
        waited += poll
        why = fresh_flag()
    if why:
        log(f"STEAM-SESSION: {who} waited {waited:.0f} s, flag still fresh; proceeding anyway: {why}")
        return {"waited": waited, "timed_out": True}
    if waited:
        log(f"STEAM-SESSION: {who} flag cleared after {waited:.0f} s; proceeding")
    return {"waited": waited, "timed_out": False}
