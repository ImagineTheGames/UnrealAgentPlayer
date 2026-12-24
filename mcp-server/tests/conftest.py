import os
import sys
import webbrowser

import pytest

from tests._rebuild_fakes import Clock
from unreal_agent_player import cli
from unreal_agent_player import coordination as _coordination
from unreal_agent_player import rebuild_broker as rb
from unreal_agent_player.reporting import viewer

# A socket open to the network makes Windows Firewall ask the developer to approve python.exe, so
# the suite stays on loopback. Set at import (not in a fixture): skipif probes run at collection,
# and child processes inherit it.
os.environ["UAP_MULTICAST_BIND"] = "127.0.0.1"


def _refuse_network_bind(event, args):
    if event != "socket.bind":
        return
    address = args[1]
    if isinstance(address, tuple) and not (str(address[0]).startswith("127.")
                                           or address[0] in ("::1", "localhost")):
        # RuntimeError, not OSError: the "is multicast available" probes swallow OSError.
        raise RuntimeError(f"test tried to bind {address!r}; bind 127.0.0.1 only")


sys.addaudithook(_refuse_network_bind)    # refuses before the OS sees the bind


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _no_browser(monkeypatch):
    """Tests must never pop a real browser window, nor touch one that is already open.

    `uap report finish` shows the HTML report and several tests exercise that path, which
    would otherwise spawn a browser on the developer's machine during every test run. Both
    routes are stubbed: the fallback (webbrowser.open) and the app-window route -- including
    the window list, so a test can never post WM_CLOSE to a real window."""
    monkeypatch.setattr(webbrowser, "open", lambda *a, **k: False)
    monkeypatch.setattr(viewer, "_spawn", lambda exe, url: True)
    monkeypatch.setattr(viewer, "list_windows", list)
    monkeypatch.setattr(viewer, "close_window", lambda hwnd: False)
    monkeypatch.setenv("UAP_REPORT_OPEN_TIMEOUT", "0")


@pytest.fixture(autouse=True)
def _isolated_coordination_state(tmp_path_factory, monkeypatch):
    """No test may read or write the developer's REAL lease state.

    `$UAP_REPORTS_DIR` roots the lease files (`coordination._reports_base`), so a test that drove
    a lease verb without setting it wrote into `~/.uap-reports/.leases/` on the real machine.
    That was already untidy; it became load-bearing once the machine-wide foreground lock landed,
    because a test running `pie start` left a REAL machine hold behind and blocked every live
    agent on the box for the full TTL.

    Also pins the wait cap to 0: a test must never sit in a coordination poll loop. Tests that
    exercise waiting set their own values, and this fixture runs before they do.
    """
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path_factory.mktemp("uap-reports")))
    monkeypatch.setenv("UAP_LEASE_WAIT", "0")
    monkeypatch.setenv("UAP_STEAM_SESSION_DIR", str(tmp_path_factory.mktemp("steam-session")))
    # A developer shell with brief output or a max-block set must not change what the suite
    # asserts about the default shapes and waits.
    monkeypatch.delenv("UAP_OUTPUT", raising=False)
    monkeypatch.delenv("UAP_MAX_BLOCK", raising=False)
    monkeypatch.delenv("UAP_WAITER_PARK_TTL", raising=False)


@pytest.fixture(autouse=True)
def _no_live_contract(monkeypatch):
    """Default every test to "the editor's contract could not be read".

    There is no editor in a test run, and a real one on the developer's machine must not change
    what the suite asserts. None is also the documented degradation (contract.py): the CLI
    behaves exactly as it did before the contract check existed. Tests that exercise the check
    monkeypatch `cli._live_contract` themselves.
    """
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)


@pytest.fixture(autouse=True)
def _no_live_editor_probe(monkeypatch):
    """Default the dead-editor probe to "cannot tell" (None), which never evicts.

    The probe looks at the REAL process list, so without this a developer with no editor open would
    see every test that takes a `pie`/`level` lease have it voided on the next poll, and one with
    an editor open would see different results again. Tests of the eviction itself set their own
    `coordination._editor_probe` (or fake `_enumerate_editors`).
    """
    monkeypatch.setattr(_coordination, "_editor_probe", lambda project: None)
    # Same for the hung-editor (Remote Control) probe: "cannot tell" never gates or evicts.
    monkeypatch.setattr(_coordination, "_rc_probe", lambda project: None)
    # ...and the editor-log probe behind it: a developer's real log must not keep a test's lease.
    monkeypatch.setattr(_coordination, "_log_probe", lambda project: None)
    _coordination._RC_CACHE.clear()
    monkeypatch.setenv("UAP_RC_LIVENESS", "0")      # child processes of a test inherit the stub
    # Same for the machine lock's live-PIE probe, which the CLI wires to a real RC call: with no
    # editor in a test it must not run (tests of it install `cli._machine_pie_probe` themselves).
    monkeypatch.setattr(_coordination, "_machine_pie_probe", None)
    # ...and the stale-PIE reaper's probe and stopper (RC calls too): with either unset the reaper
    # does nothing, so no test stops a real PIE session. Tests of the reaper install fakes.
    monkeypatch.setattr(_coordination, "_pie_session_probe", None)
    monkeypatch.setattr(_coordination, "_pie_stopper", None)
    # ...and for child processes, which inherit the environment but not the monkeypatch above
    # (the lease-contention tests spawn real workers that take `pie` leases).
    monkeypatch.setenv("UAP_EDITOR_LIVENESS", "0")
    _coordination._EDITOR_CACHE.clear()
    # ...and for the machine lock's game-client scan, which would otherwise see the developer's
    # REAL standalone clients (a two-client test in another project) and refuse a test's
    # `pie start`. "Cannot tell" (None) changes nothing; tests of it install their own probe.
    monkeypatch.setattr(_coordination, "_game_client_probe", lambda: None)
    monkeypatch.setenv("UAP_GAME_CLIENT_PROBE", "0")
    _coordination._GAME_CLIENT_CACHE.clear()


@pytest.fixture(autouse=True)
def _no_exec_callback_release(monkeypatch):
    """`lease release` / `pie stop` best-effort release the agent exec callbacks through a real
    Python-remote-exec client (UDP discovery). A test run must never go looking for an editor.
    Tests of the release itself import the real function at module import time."""
    monkeypatch.setattr(cli, "_release_exec_callbacks", lambda project, agent: None)


@pytest.fixture(autouse=True)
def _no_default_head(monkeypatch):
    """`pie start` places a standing head over RC; tests with strict RC stubs must not see it.

    tests/test_cli_pie_default_head.py opts back in by restoring the real function."""
    from unreal_agent_player import cli
    monkeypatch.setattr(cli, "_pie_default_head", lambda args: {"applied": False, "skipped": "test"})


@pytest.fixture(autouse=True)
def _no_busy_gate(monkeypatch):
    """`uap exec` pings the real machine's remote-exec group before it does anything else
    (cli._exec_editor_busy_refusal). A test must neither hear a developer's real editor nor
    talk to its RC port; tests of the gate itself set UAP_BUSY_GATE=1 and fake the pieces."""
    monkeypatch.setenv("UAP_BUSY_GATE", "0")


@pytest.fixture(autouse=True)
def _isolated_launch_registry(tmp_path_factory, monkeypatch):
    """--instance <name> reads the launch registry for ownership; never the developer's real one."""
    monkeypatch.setenv("SOVR_LAUNCH_REGISTRY", str(tmp_path_factory.mktemp("launch-registry")))


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(rb, "_now", c.now)
    monkeypatch.setattr(rb, "_sleep", c.sleep)
    monkeypatch.setattr(rb, "SERVE_POLL", 60.0)      # fewer fake-clock iterations, same logic
    return c


@pytest.fixture
def proj_root(tmp_path, monkeypatch):
    """A project root with a Restart-Editor.ps1, pinned like uap.ps1 pins it."""
    root = tmp_path / "Proj"
    (root / "Saved" / "Logs").mkdir(parents=True)
    (root / "Restart-Editor.ps1").write_text("# never run by these tests\n", encoding="utf-8")
    monkeypatch.setenv("UAP_UPROJECT", str(root / "BrokerProj.uproject"))
    monkeypatch.delenv("UAP_REBUILD_COMMAND", raising=False)
    monkeypatch.delenv("UAP_REBUILD_WINDOW", raising=False)
    monkeypatch.delenv("UAP_REBUILD_RETRY", raising=False)
    return root


@pytest.fixture
def spawns(monkeypatch):
    calls = []
    monkeypatch.setattr(rb, "spawn_runner", lambda project: calls.append(project) or 4242)
    return calls
