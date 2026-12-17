import time

import unreal_agent_player.coordination as co


def _setup(tmp_path, monkeypatch):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path))
    monkeypatch.delenv("UAP_AGENT_ID", raising=False)


def test_exclusive_blocks_second_agent(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    assert co.acquire("proj", "exclusive", reason="rebuild", agent="A", wait=0)["granted"]
    b = co.acquire("proj", "exclusive", reason="pie", agent="B", wait=0)
    assert b.get("busy") and b["holder"]["agent"] == "A"
    co.release("proj", agent="A")
    assert co.acquire("proj", "exclusive", agent="B", wait=0)["granted"]


def test_shared_reads_coexist_but_exclusive_waits(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    assert co.acquire("proj", "shared", agent="R1", wait=0)["granted"]
    assert co.acquire("proj", "shared", agent="R2", wait=0)["granted"]
    assert co.acquire("proj", "exclusive", agent="W", wait=0).get("busy")  # blocked by readers
    co.release("proj", agent="R1")
    co.release("proj", agent="R2")
    assert co.acquire("proj", "exclusive", agent="W", wait=0)["granted"]
    assert co.acquire("proj", "shared", agent="R1", wait=0).get("busy")  # blocked by writer


def test_stale_holder_evicted_by_ttl(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="DEAD", ttl=1, wait=0)
    state = co._load("proj")
    state["exclusive"]["heartbeat_at"] = time.time() - 999  # ancient
    co._save("proj", state)
    assert co.acquire("proj", "exclusive", agent="FRESH", wait=0)["granted"]


def test_dead_pid_evicted(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(co, "_pid_alive", lambda pid: False)
    co.acquire("proj", "exclusive", agent="GHOST", wait=0)
    assert co.acquire("proj", "exclusive", agent="LIVE", wait=0)["granted"]


def test_wait_if_blocked_passes_when_free(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    assert co.wait_if_blocked("proj", agent="R", wait=0)["blocked"] is False


def test_wait_if_blocked_times_out_under_exclusive(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="W", wait=0)
    r = co.wait_if_blocked("proj", agent="R", wait=0)
    assert r["blocked"] is True and r["holder"]["agent"] == "W"


def test_generation_bump(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    assert co.bump_generation("proj") == 1
    assert co.bump_generation("proj") == 2
    assert co.status("proj")["generation"] == 2


def test_release_is_idempotent(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "shared", agent="R", wait=0)
    assert co.release("proj", agent="R")["released"] is True
    assert co.release("proj", agent="R")["released"] is False


def test_exclusive_is_reentrant_for_same_agent(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    assert co.acquire("proj", "exclusive", agent="A", wait=0)["granted"]
    # same agent re-acquiring its own exclusive must not deadlock/busy
    assert co.acquire("proj", "exclusive", agent="A", wait=0)["granted"]


def test_wait_while_rebuild_passes_when_no_rebuild(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", reason="pie", agent="P", wait=0)  # not a rebuild
    assert co.wait_while_rebuild("proj", wait=0)["ok"] is True


def test_wait_while_rebuild_blocks_during_rebuild(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", reason="rebuild", agent="R", wait=0)
    r = co.wait_while_rebuild("proj", wait=0)
    assert r.get("timed_out") and r["holder"]["reason"] == "rebuild"


def test_pid0_hold_survives_liveness_but_expires_on_ttl(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(co, "_pid_alive", lambda pid: False)  # all pids "dead"
    co.acquire("proj", "exclusive", agent="X", pid=0, ttl=999, wait=0)
    # pid==0 -> not evicted by pid-death; another agent is blocked
    assert co.acquire("proj", "exclusive", agent="Y", wait=0).get("busy")
    # ...but a stale heartbeat still reclaims it
    state = co._load("proj")
    state["exclusive"]["heartbeat_at"] = time.time() - 9999
    co._save("proj", state)
    assert co.acquire("proj", "exclusive", agent="Y", wait=0)["granted"]


def test_projects_are_isolated(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("schoolsout", "exclusive", agent="A", wait=0)
    # a different project's editor is unaffected
    assert co.acquire("projectbrokenwings", "exclusive", agent="B", wait=0)["granted"]


# --- FIFO wait queue (ClickUp 17tm466ft2n) ----------------------------------------------------
# An agent waited through two full 900s caps and lost the lease both times to agents that asked
# later. Each call was correct; the emergent behaviour was starvation. These pin the ordering.


def _queue(project):
    return [w["agent"] for w in co._load(project).get("waiters", [])]


def _register_waiter(project, agent, mode="exclusive", since=None):
    """Put `agent` in the queue the way a blocked `acquire --wait` would."""
    state = co._load(project)
    co._enqueue(state, agent, mode, "test")
    if since is not None:
        for w in state["waiters"]:
            if w["agent"] == agent:
                w["since"] = since
    co._save(project, state)


def test_longest_waiter_is_granted_first(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    for name in ("w1", "w2", "w3"):
        _register_waiter("proj", name)
    assert _queue("proj") == ["w1", "w2", "w3"]
    co.release("proj", agent="HOLDER")
    # A latecomer must NOT jump the whole queue, even though the lease is free right now.
    assert co.acquire("proj", "exclusive", agent="latecomer", wait=0).get("busy")
    # ...and neither may the second waiter.
    assert co.acquire("proj", "exclusive", agent="w2", wait=0).get("busy")
    assert co.acquire("proj", "exclusive", agent="w1", wait=0)["granted"]


def test_busy_reports_queue_position_and_who_is_ahead(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    for name in ("w1", "w2"):
        _register_waiter("proj", name)
    res = co.acquire("proj", "exclusive", agent="w3", wait=0)
    assert res["busy"]
    assert res["queue_position"] == 3
    assert res["queue_ahead"] == ["w1", "w2"]
    assert res["queue_length"] == 3


def test_timed_out_waiter_leaves_the_queue(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    assert co.acquire("proj", "exclusive", agent="GIVER_UP", wait=0).get("busy")
    # It stood in the queue for the duration of its wait, and gave the slot back on the way out.
    assert _queue("proj") == []


def test_dead_waiter_does_not_block_the_queue(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    _register_waiter("proj", "ZOMBIE")
    _register_waiter("proj", "ALIVE")
    state = co._load("proj")
    state["waiters"][0]["heartbeat_at"] = time.time() - 9999   # stopped polling
    co._save("proj", state)
    co.release("proj", agent="HOLDER")
    assert co.acquire("proj", "exclusive", agent="ALIVE", wait=0)["granted"]


def test_waiter_whose_process_is_gone_is_evicted(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    _register_waiter("proj", "ZOMBIE")
    state = co._load("proj")
    state["waiters"][0]["pid"] = 2_000_000_000        # no such process
    co._save("proj", state)
    co.release("proj", agent="HOLDER")
    assert co.acquire("proj", "exclusive", agent="NEWCOMER", wait=0)["granted"]


def test_holder_reacquiring_never_queues_behind_its_own_waiters(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    _register_waiter("proj", "w1")
    assert co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)["granted"]


def test_shared_run_at_the_head_goes_together(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    _register_waiter("proj", "r1", mode="shared")
    _register_waiter("proj", "r2", mode="shared")
    co.release("proj", agent="HOLDER")
    assert co.acquire("proj", "shared", agent="r2", wait=0)["granted"]
    assert co.acquire("proj", "shared", agent="r1", wait=0)["granted"]


def test_exclusive_waiter_ahead_still_blocks_shared_traffic(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    _register_waiter("proj", "REBUILDER", mode="exclusive")
    co.release("proj", agent="HOLDER")
    # Without this, a stream of shared readers starves a queued rebuild forever.
    assert co.acquire("proj", "shared", agent="reader", wait=0).get("busy")
    assert co.acquire("proj", "exclusive", agent="REBUILDER", wait=0)["granted"]


def test_ttl_ageout_still_reclaims_an_abandoned_hold_with_waiters_queued(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="ABANDONED", pid=0, ttl=1, wait=0)
    state = co._load("proj")
    state["exclusive"]["heartbeat_at"] = time.time() - 9999
    co._save("proj", state)
    assert co.acquire("proj", "exclusive", agent="NEXT", wait=0)["granted"]


def test_explicit_release_still_breaks_an_abandoned_lease(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="GHOST", pid=0, wait=0)
    assert co.release("proj", agent="GHOST")["released"]
    assert co.acquire("proj", "exclusive", agent="NEXT", wait=0)["granted"]


def test_status_names_the_queue_in_order(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    for name in ("first", "second"):
        _register_waiter("proj", name)
    assert co.status("proj")["queue"] == ["first", "second"]


# --- dead waiters never receive the lease (ClickUp 17tm467gm2j) ---------------------------------

def _kill_launcher(project, agent):
    """Make `agent`'s waiter look like an orphan: its own pid lives, the launcher's is gone."""
    state = co._load(project)
    for w in state["waiters"]:
        if w["agent"] == agent:
            w["ppid"] = 2_000_000_000          # no such process
    co._save(project, state)


def test_waiter_with_dead_launcher_is_skipped_and_live_waiter_granted(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    _register_waiter("proj", "DEAD", since=1.0)         # arrived first
    _register_waiter("proj", "LIVE", since=2.0)
    _kill_launcher("proj", "DEAD")
    co.release("proj", agent="HOLDER")
    res = co.acquire("proj", "exclusive", agent="LIVE", wait=0)
    assert res["granted"], res
    st = co.status("proj")
    assert st["exclusive"]["agent"] == "LIVE"
    assert "DEAD" not in st["queue"]
    assert all(w["agent"] != "DEAD" for w in st["waiters"])
    assert "DEAD" in (st.get("lost_waiters") or {})


def test_dead_waiter_not_listed_in_status_while_lease_held(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    _register_waiter("proj", "DEAD")
    _register_waiter("proj", "LIVE")
    _kill_launcher("proj", "DEAD")
    st = co.status("proj")
    assert st["queue"] == ["LIVE"]


def test_orphaned_acquire_leaves_queue_instead_of_taking_lease(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    monkeypatch.setattr(co, "_orphaned", lambda ppid0, start=None: True)
    monkeypatch.setattr(co.time, "sleep", lambda _s: None)
    res = co.acquire("proj", "exclusive", agent="ORPHAN", wait=30)
    assert res.get("orphaned") and not res["granted"]
    assert _queue("proj") == []
    co.release("proj", agent="HOLDER")
    assert co.status("proj")["exclusive"] is None       # nothing handed to the orphan


def test_interrupted_blocking_acquire_removes_its_queue_slot(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)

    def boom(_s):
        raise KeyboardInterrupt()
    monkeypatch.setattr(co.time, "sleep", boom)
    try:
        co.acquire("proj", "exclusive", agent="CTRLC", wait=30)
        raise AssertionError("expected KeyboardInterrupt")
    except KeyboardInterrupt:
        pass
    assert _queue("proj") == []


# --- liveness safe against pid reuse; order, races, give-ups (ClickUp 17tm467gm2j) --------------

def _make_dead(project, agent, how):
    """Break `agent`'s waiter record: 'pid' = process gone, 'reused' = pid now a stranger."""
    import os
    state = co._load(project)
    for w in state["waiters"]:
        if w["agent"] == agent:
            if how == "pid":
                w["pid"] = 2_000_000_000
            elif how == "reused":
                # The pid answers (this test process) but it started long after the process
                # that queued: the pid was reused by somebody else.
                w["pid"] = os.getpid()
                w["pid_start"] = (co._proc_start(w["pid"]) or 1000.0) + 86400.0
            elif how == "reused_launcher":
                w["ppid"] = os.getpid()
                w["ppid_start"] = (co._proc_start(w["ppid"]) or 1000.0) + 86400.0
    co._save(project, state)


def test_proc_start_matches_own_process():
    import os
    t = co._proc_start(os.getpid())
    assert t is not None and t > 0
    assert co._same_process(os.getpid(), t)
    assert not co._same_process(os.getpid(), t + 3600.0)       # same pid, different start
    assert co._same_process(os.getpid(), None)                 # unknown start: bare pid check
    assert not co._same_process(2_000_000_000, t)


def test_dead_waiter_at_the_head_never_gets_the_lease(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    for name in ("DEAD", "LIVE1", "LIVE2"):
        _register_waiter("proj", name)
    _make_dead("proj", "DEAD", "pid")
    co.release("proj", agent="HOLDER")
    assert co.acquire("proj", "exclusive", agent="LIVE1", wait=0)["granted"]
    assert co.status("proj")["queue"] == ["LIVE2"]


def test_dead_waiter_in_the_middle_keeps_fair_order_for_the_rest(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    for name in ("A", "DEAD", "B"):
        _register_waiter("proj", name)
    _make_dead("proj", "DEAD", "pid")
    assert co.status("proj")["queue"] == ["A", "B"]
    co.release("proj", agent="HOLDER")
    assert co.acquire("proj", "exclusive", agent="B", wait=0).get("busy")
    assert co.acquire("proj", "exclusive", agent="A", wait=0)["granted"]
    co.release("proj", agent="A")
    assert co.acquire("proj", "exclusive", agent="B", wait=0)["granted"]


def test_reused_pid_waiter_is_dead_even_though_the_pid_answers(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    _register_waiter("proj", "STRANGER")
    _register_waiter("proj", "LIVE")
    _make_dead("proj", "STRANGER", "reused")
    assert co.status("proj")["queue"] == ["LIVE"]
    co.release("proj", agent="HOLDER")
    assert co.acquire("proj", "exclusive", agent="LIVE", wait=0)["granted"]


def test_reused_launcher_pid_makes_the_waiter_an_orphan(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    _register_waiter("proj", "ORPHAN")
    _register_waiter("proj", "LIVE")
    _make_dead("proj", "ORPHAN", "reused_launcher")
    assert co.status("proj")["queue"] == ["LIVE"]


def test_live_waiter_is_kept_and_the_live_holder_is_not_touched(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    _register_waiter("proj", "LIVE")
    assert co.status("proj")["queue"] == ["LIVE"]
    assert co.status("proj")["exclusive"]["agent"] == "HOLDER"


def test_waiter_that_gives_up_leaves_and_does_not_get_the_lease(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(co, "POLL_SECONDS", 0.05)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    res = co.acquire("proj", "exclusive", agent="QUITTER", wait=0.3)
    assert res.get("busy") and not res["granted"]
    assert _queue("proj") == []
    _register_waiter("proj", "NEXT")
    co.release("proj", agent="HOLDER")
    assert co.status("proj")["exclusive"] is None            # nothing was handed to QUITTER
    assert co.acquire("proj", "exclusive", agent="NEXT", wait=0)["granted"]


def test_two_waiters_racing_get_the_lease_one_at_a_time_in_arrival_order(tmp_path, monkeypatch):
    import threading
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(co, "POLL_SECONDS", 0.05)
    co.acquire("proj", "exclusive", agent="HOLDER", pid=0, wait=0)
    out = {}

    def run(name):
        out[name] = co.acquire("proj", "exclusive", agent=name, wait=20)

    def wait_queue(expect):
        for _ in range(300):
            if _queue("proj") == expect:
                return
            time.sleep(0.02)
        raise AssertionError(f"queue never became {expect}: {_queue('proj')}")

    ta = threading.Thread(target=run, args=("A",))
    ta.start()
    wait_queue(["A"])
    tb = threading.Thread(target=run, args=("B",))
    tb.start()
    wait_queue(["A", "B"])
    co.release("proj", agent="HOLDER")
    ta.join(10)
    assert out["A"]["granted"]
    assert "B" not in out                                    # B still waiting behind A
    assert co.status("proj")["exclusive"]["agent"] == "A"
    co.release("proj", agent="A")
    tb.join(10)
    assert out["B"]["granted"]
    assert co.status("proj")["exclusive"]["agent"] == "B"


def _grant_from_queue(project, agent, monkeypatch):
    """Grant `agent` the lease the way a queued acquire does (it waited behind a holder)."""
    monkeypatch.setattr(co, "POLL_SECONDS", 0.05)
    co.acquire(project, "exclusive", agent="PREV", pid=0, wait=0)
    _register_waiter(project, agent)
    co.release(project, agent="PREV")
    res = co.acquire(project, "exclusive", agent=agent, pid=0, wait=5)
    assert res["granted"]
    assert co.status(project)["exclusive"].get("claim_by")


def _age_grant(project, seconds):
    state = co._load(project)
    state["exclusive"]["claim_by"] = time.time() - seconds
    co._save(project, state)


def test_holder_that_dies_before_using_its_grant_does_not_block_live_waiters(tmp_path,
                                                                              monkeypatch):
    _setup(tmp_path, monkeypatch)
    _grant_from_queue("proj", "DIED", monkeypatch)
    _register_waiter("proj", "LIVE")
    assert co.acquire("proj", "exclusive", agent="LIVE", wait=0).get("busy")   # grace not over
    _register_waiter("proj", "LIVE")        # the wait=0 call above gave its slot back
    _age_grant("proj", 1)
    res = co.acquire("proj", "exclusive", agent="LIVE", wait=0)
    assert res["granted"], res
    assert co.take_eviction_notice("proj", agent="DIED")["why"] == "grant_unclaimed"


def test_holder_that_used_its_grant_is_never_taken_from(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _grant_from_queue("proj", "ALIVE", monkeypatch)
    time.sleep(0.6)
    co.heartbeat("proj", agent="ALIVE")                       # any uap call with its token
    _register_waiter("proj", "OTHER")
    _age_grant("proj", 1)
    assert co.acquire("proj", "exclusive", agent="OTHER", wait=0).get("busy")
    assert co.status("proj")["exclusive"]["agent"] == "ALIVE"


def test_unused_grant_is_kept_while_nobody_waits(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _grant_from_queue("proj", "QUIET", monkeypatch)
    _age_grant("proj", 1)
    assert co.status("proj")["exclusive"]["agent"] == "QUIET"    # nothing is blocked
