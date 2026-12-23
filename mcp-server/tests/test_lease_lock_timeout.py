"""A coordination-lock timeout mid-wait must not drop the waiter (ClickUp 17tm466yxmh).

Seen live: ~10 agents queued on `lease acquire exclusive --wait 3600`; one poll could not take
the coordination lock within `_FILELOCK_TIMEOUT`, `LeaseUnavailable` escaped the wait loop and
that agent left the queue. The loop now treats the miss like a missed poll: queue entry kept,
retry on the next poll, never a decision without the lock.
"""

import threading
import time

from unreal_agent_player import coordination as c


def _setup(monkeypatch, tmp_path, timeout=0.5):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.setattr(c, "_FILELOCK_TIMEOUT", timeout)
    monkeypatch.setattr(c, "_FILELOCK_STALE", 9999.0)   # a held lock is never broken
    monkeypatch.setattr(c, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(c, "_WAITER_TTL", 60.0)


def test_ten_waiters_survive_a_lock_timeout_and_are_granted_in_order(tmp_path, monkeypatch):
    _setup(monkeypatch, tmp_path)
    proj = "lockto10"
    assert c.acquire(proj, "exclusive", reason="pie", agent="holder", pid=0,
                     wait=0, ttl=300)["granted"]
    n = 10
    results: dict[str, dict] = {}
    errors: list = []
    order: list[str] = []

    def waiter(name):
        try:
            res = c.acquire(proj, "exclusive", reason="pie", agent=name, pid=0,
                            wait=60, ttl=300)
            results[name] = res
            if res.get("granted"):
                order.append(name)
                c.release(proj, agent=name)
        except Exception as exc:     # LeaseUnavailable used to land here
            errors.append((name, repr(exc)))

    threads = []
    for i in range(n):
        t = threading.Thread(target=waiter, args=(f"w{i:02d}",), daemon=True)
        t.start()
        threads.append(t)
        # wait until this waiter is really queued, so arrival order is deterministic
        end = time.time() + 10
        while time.time() < end and c._queue_position(c._load(proj), f"w{i:02d}") == 0:
            time.sleep(0.02)

    names = [f"w{i:02d}" for i in range(n)]
    queued_before = [w["agent"] for w in c._load(proj)["waiters"]]
    assert queued_before == names

    # Wedge the coordination lock past _FILELOCK_TIMEOUT several times over.
    lp = c._lock_path(proj)
    lp.write_text("someone-else", encoding="utf-8")
    time.sleep(2.0)
    assert not errors, errors
    assert all(t.is_alive() for t in threads), "a waiter left during the lock outage"
    # The outage is over: 0.5s is too short for ten contenders on a loaded machine, and a
    # waiter's own release() does not retry.
    monkeypatch.setattr(c, "_FILELOCK_TIMEOUT", 10.0)
    lp.unlink()

    # Queue entries were never touched by the misses.
    assert [w["agent"] for w in c._load(proj)["waiters"]] == names

    for _ in range(50):           # the test's own release contends with 10 pollers too
        try:
            c.release(proj, agent="holder")
            break
        except c.LeaseUnavailable:
            time.sleep(0.1)
    for t in threads:
        t.join(30)
    assert not errors, errors
    assert all(not t.is_alive() for t in threads)
    assert order == names, f"FIFO broken: {order}"


def test_wait_deadline_then_surfaces_the_lock_failure(tmp_path, monkeypatch):
    """Only after the original deadline does a lock outage become a failure."""
    _setup(monkeypatch, tmp_path, timeout=0.1)
    proj = "lockto_deadline"
    assert c.acquire(proj, "exclusive", reason="pie", agent="holder", pid=0,
                     wait=0, ttl=300)["granted"]
    got: dict = {}

    def waiter():
        try:
            got["res"] = c.acquire(proj, "exclusive", reason="pie", agent="late", pid=0,
                                   wait=1.0, ttl=300)
        except c.CoordinationError as exc:
            got["exc"] = exc

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.3)                                    # queued behind the holder
    c._lock_path(proj).write_text("someone-else", encoding="utf-8")
    t.join(15)
    c._lock_path(proj).unlink()
    assert isinstance(got["exc"], c.LeaseUnavailable)   # the CLI maps this to coordination_unsafe


def test_parked_waiter_returns_still_waiting_on_lock_outage(tmp_path, monkeypatch):
    """--max-block: a lock outage at the park boundary is still_waiting, not an error."""
    _setup(monkeypatch, tmp_path, timeout=0.1)
    proj = "lockto_parked"
    assert c.acquire(proj, "exclusive", reason="pie", agent="holder", pid=0,
                     wait=0, ttl=300)["granted"]
    got: dict = {}

    def waiter():
        got["res"] = c.acquire(proj, "exclusive", reason="pie", agent="parker", pid=0,
                               wait=60, ttl=300, max_block=0.6)

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.3)
    c._lock_path(proj).write_text("someone-else", encoding="utf-8")
    t.join(15)
    c._lock_path(proj).unlink()
    res = got["res"]
    assert res["still_waiting"] is True and res["ok"] is False
    assert [w["agent"] for w in c._load(proj)["waiters"]] == ["parker"]
