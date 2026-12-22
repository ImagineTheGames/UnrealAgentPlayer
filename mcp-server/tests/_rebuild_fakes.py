"""Shared fakes for the rebuild broker tests (fixtures live in conftest.py)."""
from __future__ import annotations

import json

from unreal_agent_player import rebuild_broker as rb

P = "BrokerProj"


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += max(float(s), 0.01)


class FakeRestart:
    """The mocked restart: returns the scripted exit codes in order (last one repeats) and can run
    a hook mid-run (to file a request while a rebuild is running)."""

    def __init__(self, clock: Clock, codes=(0,), duration: float = 90.0, during=None):
        self.clock, self.codes, self.duration, self.during = clock, list(codes), duration, during
        self.calls = []

    def __call__(self, cmd, env, log, heartbeat):
        self.calls.append({"cmd": cmd, "env": env, "at": self.clock.t, "log": str(log)})
        heartbeat()
        if self.during:
            hook, self.during = self.during, None
            self.clock.t += 1          # the late request arrives a moment after the run started
            hook()
        self.clock.t += self.duration
        code = self.codes[min(len(self.calls) - 1, len(self.codes) - 1)]
        return code


def _state():
    return json.loads(rb._state_path(P).read_text(encoding="utf-8"))
