"""Per-client input targeting [17tm466z4a6] and the owner's no-focus rule (2026-11-11).

Two things the owner asked for, pinned together because they come from one rule: agent testing
must never take his mouse, keyboard or foreground window.

1. `uap input ... --client N|all`: with several PIE clients in one process every verb used to act
   on the FIRST game world, so a net client could never be driven. The CLI adds a trailing
   `Client` argument to the client-capable verbs. An older plugin copy would DROP that argument
   silently (RemoteControl ignores unknown parameters) and drive client 0 while the caller
   believes it drove client 1 -- the silent wrong answer this exists to end -- so it is REFUSED.
2. uap never raises, focuses or sends OS input to a window. `FocusEditorWindow` is gone, no source
   file calls the Win32 window-activation / OS-input APIs, and `report finish` no longer opens a
   browser window (a new window takes the foreground) unless asked.
"""

import json
import os
import re
from pathlib import Path
from typing import ClassVar

import pytest

from unreal_agent_player import cli
from unreal_agent_player.reporting import viewer
from unreal_agent_player.tools import game as game_mod

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.setattr(cli, "_CLIENT", [None])


# --- the Client argument ----------------------------------------------------------------

def test_no_client_flag_sends_no_client_argument(monkeypatch):
    """Omitted must mean omitted: an older plugin and every existing caller are unchanged."""
    assert cli._with_client("HoldKey", {"KeyName": "W", "Seconds": 1.0}, None) == \
        {"KeyName": "W", "Seconds": 1.0}


def test_client_flag_adds_client_to_every_client_capable_verb(monkeypatch):
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)   # unreadable -> send
    cli._CLIENT[0] = "1"
    for verb in cli._CLIENT_VERBS:
        assert cli._with_client(verb, {"X": 1}, None)["Client"] == "1", verb


def test_client_flag_never_touches_a_verb_that_is_not_per_client(monkeypatch):
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)
    cli._CLIENT[0] = "1"
    assert cli._with_client("GetPIEPhase", {}, None) == {}
    assert cli._with_client("StartPIEMode", {"Mode": "flat"}, None) == {"Mode": "flat"}


def test_client_all_is_passed_through(monkeypatch):
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)
    cli._CLIENT[0] = "all"
    assert cli._with_client("InjectKey", {"KeyName": "W"}, None)["Client"] == "all"


def test_a_plugin_without_the_parameter_is_refused_not_silently_driven_on_client_0(monkeypatch):
    """RemoteControl takes the call and drops the unknown argument. Without this check the input
    would go to the FIRST client while the caller believes it went to client 1."""
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: {
        "HoldKey": {"KeyName": "FString", "Seconds": "float"}})      # no Client
    cli._CLIENT[0] = "1"
    with pytest.raises(cli.AgentError) as exc:
        cli._with_client("HoldKey", {"KeyName": "W", "Seconds": 1.0}, "SchoolsOut")
    msg = str(exc.value)
    assert "HoldKey" in msg and "FIRST client" in msg and "rebuild" in msg


def test_a_plugin_with_the_parameter_is_sent_it(monkeypatch):
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: {
        "HoldKey": {"KeyName": "FString", "Seconds": "float", "Client": "FString"}})
    cli._CLIENT[0] = "1"
    assert cli._with_client("HoldKey", {"KeyName": "W"}, "SchoolsOut")["Client"] == "1"


def test_the_client_rides_every_rc_call_made_by_the_verbs(monkeypatch, capsys):
    """End to end through _rc_call, which is where it is added (the verbs never thread it)."""
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)
    sent = []

    class FakeRC:
        def __init__(self, *a, **k):
            pass

        async def call_preset(self, func, params, *a, **k):
            sent.append((func, dict(params)))
            if func == "GetHeldInput":
                return json.dumps({"ok": True, "held": []})
            return json.dumps({"ok": True, "key": params.get("KeyName"), "seconds": 1.0,
                               "pressed": True, "route": "viewport", "client": 1})

        async def aclose(self):
            pass

    monkeypatch.setattr(cli, "RemoteControlClient", FakeRC)
    assert cli.main(["input", "hold", "W", "--seconds", "1", "--client", "1"]) == 0
    holds = [p for f, p in sent if f == "HoldKey"]
    assert holds and holds[0]["Client"] == "1"
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["ok"] is True and out["client"] == 1


def test_client_env_var_is_the_default(monkeypatch):
    monkeypatch.setenv("UAP_CLIENT", "1")
    args = cli.build_parser().parse_args(["input", "status"])
    assert args.client == "1"


def test_click_refuses_client_all(monkeypatch, capsys):
    cli._CLIENT[0] = "all"
    assert cli._click(type("A", (), {"label": "OK", "project": None})()) == 1
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["clicked"] is False and "one client" in out["error"]


def test_input_clients_lists_the_targets(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)
    seen = []

    def fake(func, params, project=None):
        seen.append(func)
        return json.dumps({"ok": True, "count": 2, "clients": [
            {"client": 0, "net_mode": "ListenServer", "default": True},
            {"client": 1, "net_mode": "Client", "default": False}]})

    monkeypatch.setattr(cli, "_rc_call", fake)
    assert cli.main(["input", "clients"]) == 0
    assert seen == ["ListClients"]
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["count"] == 2


# --- holds are per client ---------------------------------------------------------------

def test_the_same_key_on_two_clients_is_not_an_overlap(monkeypatch, capsys):
    """W on client 0 and W on client 1 are two different holds, and a different key on a
    DIFFERENT client is not an overlap either. Only a different key on the SAME client is."""
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)
    cli._CLIENT[0] = "0"
    cli._hold_ledger_note("p", "W", 30, "a")
    cli._CLIENT[0] = "1"
    assert cli._hold_conflict("A", "p", allow=False) is None      # client 1 has nothing held


def test_a_different_key_on_the_same_client_still_overlaps(monkeypatch):
    held = [{"key": "W", "remaining_seconds": 20.0, "route": "viewport", "client": 1}]
    monkeypatch.setattr(cli, "_rc_json",
                        lambda func, params, project=None, needs=None:
                        {"ok": True, "held": held} if func == "GetHeldInput" else {})
    cli._CLIENT[0] = "1"
    cli._hold_ledger_note("p", "W", 30, "a")
    clash = cli._hold_conflict("A", "p", allow=False)
    assert clash is not None and clash["overlap_refused"] is True


# --- the plugin source carries the feature ---------------------------------------------

def _plugin(rel):
    return (REPO / "Plugin/Source" / rel).read_text(encoding="utf-8")


def test_every_client_verb_has_a_trailing_client_param_in_both_subsystems():
    for header in ("UnrealAgentPlayer/Public/UAPAgentSubsystem.h",
                   "UnrealAgentPlayerRuntime/Public/UAPAgentRuntimeSubsystem.h"):
        text = _plugin(header)
        for verb in cli._CLIENT_VERBS:
            m = re.search(r"\b(?:bool|FString) " + verb + r"\(([^)]*)\);", text)
            assert m, f"{verb} not found in {header}"
            assert m.group(1).rstrip().endswith("FString Client"), \
                f"{verb} in {header} must end with `FString Client`: ({m.group(1)})"
        assert "FString ListClients();" in text


def test_a_hold_remembers_its_world_and_reenters_it_every_tick():
    cpp = _plugin("UnrealAgentPlayerRuntime/Private/AgentInput.cpp")
    assert "TWeakObjectPtr<UWorld> World;" in cpp
    # the ticker makes the hold's own world current before injecting, and so does the release
    assert cpp.count("FAgentWorld::FScope Scope(") >= 3


# --- uap click with the game viewport already holding the pointer capture [17tm466y7g0] ---

def test_a_click_takes_the_pointer_capture_back_from_the_game_viewport():
    """A foreground client whose SViewport holds the pointer capture routed every press to the
    viewport (ProcessMouseButtonDownEvent's HasCapture branch), so `uap click` reported
    clicked/down_handled/up_handled and no button fired, while vrmenu.dev.press worked. The
    down is now routed to the widget under the cursor after the Slate-side capture is released.
    C++ cannot run under pytest, so this pins the source."""
    cpp = _plugin("UnrealAgentPlayerRuntime/Private/AgentInput.cpp")
    assert "UAPViewportHoldsPointerCapture" in cpp
    assert 'FName(TEXT("SViewport"))' in cpp
    # flat PIE window viewport is an SPIEViewport subclass; exact SViewport compare missed it [17tm467gg29]
    assert 'FName(TEXT("SPIEViewport"))' in cpp
    assert "UAPIsGameViewportWidgetType(P.Widgets.Last().Widget->GetType())" in cpp
    body = cpp[cpp.index("bool FAgentInput::InjectMouseButtonAt"):]
    body = body[:body.index("FString FAgentInput::DescribeWidgetsAt")]
    assert "bViewportCaptured" in body
    # release BEFORE routing the down; the route goes to the located path, not the captor
    assert body.index("ReleaseCapture(") < body.index("RoutePointerDownEvent(Path, Evt)")
    # only the viewport is stolen back: a drag held by another widget keeps the engine route
    assert "bBackground && !SlateUser->HasCapture" in body


# --- no window activation, no OS input --------------------------------------------------

# A CALL (not a mention in a comment or a help string) of any window-activation or OS-input API.
_FORBIDDEN_CPP = re.compile(
    r"::(SetForegroundWindow|BringWindowToTop|AttachThreadInput|AllowSetForegroundWindow|"
    r"SwitchToThisWindow|SetActiveWindow|SetFocus|ShowWindow|SendInput|keybd_event|mouse_event|"
    r"SetCursorPos|LockSetForegroundWindow)\s*\(|"
    r"\bSetWindowPos\s*\(\s*\w+\s*,\s*HWND_(TOPMOST|NOTOPMOST)|"
    # Slate / engine wrappers that end in the OS cursor: they drag the human's real mouse pointer.
    r"\bApp\.SetCursorPos\s*\(|\bSlateApp\w*(\.|->)SetCursorPos\s*\(|\bSetMouseLocation\s*\(|"
    r"\bSPI_SETFOREGROUNDLOCKTIMEOUT\s*,\s*0\s*,\s*\(PVOID\)\s*0\b")
_FORBIDDEN_PY = re.compile(
    r"\.(SetForegroundWindow|BringWindowToTop|AttachThreadInput|AllowSetForegroundWindow|"
    r"SwitchToThisWindow|SetActiveWindow|SetFocus|ShowWindow|SendInput|keybd_event|mouse_event|"
    r"SetCursorPos|LockSetForegroundWindow)\s*\(|\bpyautogui\b|\bSendKeys\b|\bAppActivate\b")


def _strip_cpp_comments(text):
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"//[^\n]*", "", text)


def test_the_plugin_never_activates_a_window_or_sends_os_input():
    offenders = []
    for path in (REPO / "Plugin/Source").rglob("*"):
        if path.suffix not in (".cpp", ".h"):
            continue
        for m in _FORBIDDEN_CPP.finditer(_strip_cpp_comments(path.read_text(encoding="utf-8"))):
            offenders.append(f"{path.relative_to(REPO)}: {m.group(0)}")
    assert not offenders, "window activation / OS input is banned in uap:\n" + "\n".join(offenders)


def test_the_cli_never_activates_a_window_or_sends_os_input():
    offenders = []
    for path in (REPO / "mcp-server/src").rglob("*.py"):
        code = "\n".join(l for l in path.read_text(encoding="utf-8").splitlines()
                         if not l.lstrip().startswith("#"))
        for m in _FORBIDDEN_PY.finditer(code):
            offenders.append(f"{path.relative_to(REPO)}: {m.group(0)}")
    assert not offenders, "window activation / OS input is banned in uap:\n" + "\n".join(offenders)


def test_focus_editor_window_is_gone_from_the_plugin_and_the_cli():
    assert "FocusEditorWindow" not in _plugin("UnrealAgentPlayer/Public/UAPAgentSubsystem.h")
    assert "FocusEditorWindow" not in _plugin("UnrealAgentPlayer/Private/UAPAgentSubsystem.cpp")
    assert "FocusEditorWindow" not in set(re.findall(r"\w+", Path(cli.__file__).read_text(
        encoding="utf-8").split("_RC_FOREGROUND = {")[1].split("}")[0]))


def test_the_plugin_turns_the_background_throttle_off_for_the_editor_session_and_restores_it():
    cpp = _plugin("UnrealAgentPlayer/Private/UAPAgentSubsystem.cpp")
    assert "bThrottleCPUWhenNotForeground = false" in cpp
    assert "Settings->bThrottleCPUWhenNotForeground = bPriorThrottleSetting" in cpp
    flat = cpp.replace("\r\n", "\n")
    # editor-wide: switched off in Initialize, so non-PIE timings are never throttled either
    assert "SuppressBackgroundThrottle(true);\n\n    UE_LOG(LogUAP, Log, TEXT(\"UAPAgentSubsystem initialized" in flat
    # PIE end must NOT put the throttle back; only Deinitialize does
    for hook in ("OnEndPIE", "OnCancelPIE"):
        line = [l for l in cpp.splitlines() if f"::{hook}(" in l]
        assert line and "SuppressBackgroundThrottle" not in line[0]
    assert "SuppressBackgroundThrottle(false);\n    FAgentRemoteControlBootstrap::Unexpose" in flat
    # never persisted: an ini write would outlive the session
    assert "SaveConfig" not in cpp.split("SuppressBackgroundThrottle(bool bSuppress)")[1][:1200]


def test_the_module_never_zeroes_the_foreground_lock_timeout_and_undoes_an_old_zero():
    """The old module wrote ForegroundLockTimeout=0 persistently so FocusEditorWindow could steal
    focus. That also lets ANY background process (this editor opening a PIE window) jump in front
    of the human, so a leftover zero is put back to the Windows default (200000 ms), never set."""
    cpp = _strip_cpp_comments(_plugin("UnrealAgentPlayer/Private/UnrealAgentPlayerModule.cpp"))
    assert not _FORBIDDEN_CPP.search(cpp)
    assert "SPI_GETFOREGROUNDLOCKTIMEOUT" in cpp and "200000" in cpp
    assert "Timeout == 0" in cpp


def test_report_finish_opens_by_default(tmp_path, monkeypatch):
    spawned = []
    monkeypatch.setattr(viewer, "_spawn", lambda exe, url: spawned.append(url) or True)
    monkeypatch.setattr(viewer, "find_app_browser", lambda: "chrome.exe")
    monkeypatch.delenv("UAP_REPORT_OPEN", raising=False)
    monkeypatch.delenv("UAP_REPORT_NO_OPEN", raising=False)
    monkeypatch.delenv("UAP_NO_BROWSER", raising=False)
    monkeypatch.setattr(viewer, "_await_window", lambda before, deadline: 0)
    monkeypatch.setattr(viewer, "list_windows", list)
    monkeypatch.setattr(viewer, "_read_state", dict)
    monkeypatch.setattr(viewer, "_write_state", lambda s: None)
    res = viewer.open_report(tmp_path / "index.html")
    assert res["opened"] is True and len(spawned) == 1
    for name in ("UAP_REPORT_NO_OPEN", "UAP_NO_BROWSER"):
        spawned.clear()
        monkeypatch.setenv(name, "1")
        res = viewer.open_report(tmp_path / "index.html")
        assert res["opened"] is False and spawned == []
        monkeypatch.delenv(name)


def test_report_finish_opens_only_when_asked(tmp_path, monkeypatch):
    spawned = []
    monkeypatch.setattr(viewer, "_spawn", lambda exe, url: spawned.append(url) or True)
    monkeypatch.setattr(viewer, "find_app_browser", lambda: "chrome.exe")
    monkeypatch.setattr(viewer, "_await_window", lambda before, deadline: 0)
    monkeypatch.setattr(viewer, "list_windows", list)
    monkeypatch.setattr(viewer, "_read_state", dict)
    monkeypatch.setattr(viewer, "_write_state", lambda s: None)
    monkeypatch.delenv("UAP_REPORT_NO_OPEN", raising=False)
    monkeypatch.delenv("UAP_NO_BROWSER", raising=False)
    assert viewer.open_report(tmp_path / "index.html", open_=True)["opened"] is True
    assert len(spawned) == 1
    spawned.clear()
    monkeypatch.setenv("UAP_REPORT_OPEN", "1")
    assert viewer.open_report(tmp_path / "index.html")["opened"] is True
    # ...and --no-open still wins over everything
    spawned.clear()
    assert viewer.open_report(tmp_path / "index.html", no_open=True, open_=True)["opened"] is False
    assert spawned == []


@pytest.mark.skipif(os.name != "nt", reason="STARTUPINFO is Windows only")
def test_a_launched_game_window_is_not_activated():
    kw = game_mod._no_activate_kwargs()
    assert kw["startupinfo"].wShowWindow == 4          # SW_SHOWNOACTIVATE
    assert kw["startupinfo"].dwFlags & 0x1             # STARTF_USESHOWWINDOW


# --- a standalone -game client (a second process) is reached in-engine, never through the OS ---

_EDITOR = {"pid": 10, "role": "editor", "project": "E:/p/SchoolsOut.uproject",
           "cmdline": "UnrealEditor.exe SchoolsOut.uproject"}
_CLIENT2 = {"pid": 22, "role": "game", "project": "E:/p/SchoolsOut.uproject",
            "cmdline": "UnrealEditor.exe SchoolsOut.uproject -game -RCWebControlEnable "
                       "-UAPRCPort=30102 -DevAuthToolName=Context_2"}
_CLIENT_NO_PORT = {"pid": 33, "role": "game", "project": "E:/p/SchoolsOut.uproject",
                   "cmdline": "UnrealEditor.exe SchoolsOut.uproject -game -DevAuthToolName=Context_3"}


def _nodes(monkeypatch, *nodes):
    from unreal_agent_player.transport import PythonRemoteExecClient as Real

    class FakeProbe(Real):          # real selector logic, canned discovery
        def list_nodes(self):
            return list(nodes)

    monkeypatch.setattr(cli, "PythonRemoteExecClient", FakeProbe)


def test_instance_selector_resolves_to_the_clients_runtime_preset_and_port(monkeypatch):
    _nodes(monkeypatch, _EDITOR, _CLIENT2)
    t = cli._resolve_instance_target("Context_2", "SchoolsOut")
    assert t == {"port": 30102, "preset": "UAP_RuntimePreset", "pid": 22, "role": "game"}


def test_no_instance_or_editor_means_the_editor(monkeypatch):
    assert cli._resolve_instance_target(None, "SchoolsOut") is None
    assert cli._resolve_instance_target("editor", "SchoolsOut") is None


def test_a_client_started_without_the_rc_port_is_refused_and_never_driven_through_the_os(monkeypatch):
    _nodes(monkeypatch, _EDITOR, _CLIENT_NO_PORT)
    with pytest.raises(cli.AgentError) as exc:
        cli._resolve_instance_target("Context_3", "SchoolsOut")
    msg = str(exc.value)
    assert "-UAPRCPort" in msg and "banned" in msg and "launch_2p_standalone" in msg


def test_an_unknown_or_ambiguous_instance_is_refused(monkeypatch):
    _nodes(monkeypatch, _EDITOR, _CLIENT2)
    with pytest.raises(cli.AgentError):
        cli._resolve_instance_target("Context_9", "SchoolsOut")
    _nodes(monkeypatch, _EDITOR, _CLIENT2, dict(_CLIENT2, pid=23))
    with pytest.raises(cli.AgentError):
        cli._resolve_instance_target("Context_2", "SchoolsOut")


def test_rc_calls_go_to_the_standalone_port_and_runtime_preset(monkeypatch):
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)
    seen = []

    class FakeRC:
        def __init__(self, port=None, **k):
            seen.append(("port", port))

        async def call_preset(self, func, params, *a, preset=None, **k):
            seen.append((func, preset, dict(params)))
            return json.dumps({"ok": True})

        async def aclose(self):
            pass

    monkeypatch.setattr(cli, "RemoteControlClient", FakeRC)
    cli._CLIENT[0] = None
    cli._RC_TARGET[0] = {"port": 30102, "preset": "UAP_RuntimePreset", "pid": 22}
    try:
        cli._rc_call("HoldKey", {"KeyName": "W", "Seconds": 1.0}, "SchoolsOut")
    finally:
        cli._RC_TARGET[0] = None
    assert ("port", 30102) in seen
    assert ("HoldKey", "UAP_RuntimePreset", {"KeyName": "W", "Seconds": 1.0}) in seen


def test_the_launcher_starts_each_client_with_its_uap_rc_port():
    ps1 = (REPO.parent / "SchoolsOutVR" / "launch_2p_standalone.ps1")
    if not ps1.exists():
        pytest.skip("the SchoolsOut launcher is not beside this checkout")
    text = ps1.read_text(encoding="utf-8")
    assert "-UAPRCPort=$RcPortA" in text and "-UAPRCPort=$RcPortB" in text


# --- a standalone client must not queue behind the EDITOR's lease / rebuild / machine turn [17tm466fxv7] ---

def _run_with_guards_that_must_not_run(monkeypatch, args):
    def boom(*a, **k):
        raise AssertionError("the editor guard chain ran for a standalone client")
    for name in ("_guard_fast", "_guard_slow", "_run_under_machine_lock"):
        monkeypatch.setattr(cli, name, boom)
    return cli._run_parsed(args)


def _args(cmd, instance, calls):
    import types
    def func(a):
        calls.append(cli._RC_TARGET[0])
        return 0
    return types.SimpleNamespace(cmd=cmd, instance=instance, project="SchoolsOut", func=func,
                                 client=None, agent="t", task=None)


@pytest.mark.parametrize("cmd", ["input", "read-ui", "rc", "sample", "log", "exec", "exec-file"])
def test_verbs_at_a_standalone_instance_skip_the_editor_lease_and_machine_lock(monkeypatch, cmd):
    _nodes(monkeypatch, _EDITOR, _CLIENT2)
    calls = []
    rc = _run_with_guards_that_must_not_run(monkeypatch, _args(cmd, "pid:22", calls))
    assert rc == 0 and len(calls) == 1
    if cmd not in ("exec", "exec-file"):          # these go over Python remote-exec, no RC target
        assert calls[0]["port"] == 30102
    assert cli._RC_TARGET[0] is None             # never leaks into the next call


def test_an_instance_that_is_the_editor_still_goes_through_the_guards(monkeypatch):
    _nodes(monkeypatch, _EDITOR, _CLIENT2)
    args = _args("exec", "pid:10", [])
    assert cli._standalone_instance_selected(args, None) is False
    assert cli._standalone_instance_selected(_args("exec", "editor", []), None) is False
    assert cli._standalone_instance_selected(_args("exec", None, []), None) is False


# --- [17tm466zy8h] --instance pid:<editor pid> works for every verb, pinned to THAT process ---

def test_pid_of_an_editor_resolves_to_the_editor_preset_on_its_own_port(monkeypatch):
    _nodes(monkeypatch, _EDITOR, _CLIENT2)
    asked = []
    monkeypatch.setattr(cli, "_exec_rc_port_of", lambda pid, project: asked.append(pid) or 30011)
    t = cli._resolve_instance_target("pid:10", "SchoolsOut")
    assert asked == [10]
    assert t == {"port": 30011, "preset": "UAP_Preset", "pid": 10, "role": "editor"}


def test_pid_of_an_editor_that_reports_no_port_is_refused(monkeypatch):
    _nodes(monkeypatch, _EDITOR)
    monkeypatch.setattr(cli, "_exec_rc_port_of", lambda pid, project: 0)
    with pytest.raises(cli.AgentError):
        cli._resolve_instance_target("pid:10", "SchoolsOut")


def test_an_editor_pid_target_is_not_treated_as_a_standalone(monkeypatch):
    args = type("A", (), {"instance": "pid:10", "project": "SchoolsOut"})()
    assert cli._standalone_instance_selected(
        args, {"port": 30011, "preset": "UAP_Preset", "pid": 10, "role": "editor"}) is False


def test_sample_start_is_per_client_so_an_actor_name_resolves_in_that_clients_world(monkeypatch):
    """`sample start --client 1 <actor name>` used to read the HOST's actor: StartPropertySample
    carried no Client, so the plugin looked the name up in the first game world."""
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)
    cli._CLIENT[0] = "1"
    assert "StartPropertySample" in cli._CLIENT_VERBS
    sent = cli._with_client("StartPropertySample", {"ObjectPath": "Cube", "PropertyPath": "WorldLocation"}, None)
    assert sent["Client"] == "1"
    # an older plugin that lacks the parameter is refused, not silently sampled on client 0
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: {
        "StartPropertySample": {"ObjectPath": "FString", "PropertyPath": "FString"}})
    with pytest.raises(cli.AgentError):
        cli._with_client("StartPropertySample", {"ObjectPath": "Cube"}, "SchoolsOut")


# --- sample start: per-client name resolution + ambiguity refusal [17tm4677g3n] ---------------

class _FakeSamplerRC:
    """Stands in for the plugin's StartPropertySample: two PIE worlds, an actor named `Chair_1` in
    BOTH, and a PlayerPawn in each. Records every call so a test can see what the CLI sent."""

    calls: ClassVar[list] = []

    def __init__(self, *a, **k):
        pass

    async def call_preset(self, func, params, preset=None):
        _FakeSamplerRC.calls.append((func, dict(params)))
        if func != "StartPropertySample":
            return json.dumps({"ok": True, "samples": []})
        client = params.get("Client")
        obj = params["ObjectPath"]
        if client is None and obj == "Chair_1":
            return json.dumps({"ok": False, "error": (
                "actor name 'Chair_1' is ambiguous: it matches actors in 2 PIE worlds -- client 0 "
                "(UEDPIE_0_L_DevTest): Chair_1; client 1 (UEDPIE_1_L_DevTest): Chair_1. Pass "
                "--client N to choose the world")})
        world = f"UEDPIE_{client or 0}_L_DevTest"
        return json.dumps({"ok": True, "name": "", "replaced": False, "object": obj, "world": world})

    async def aclose(self):
        pass


def _sample_args(obj):
    return type("A", (), {"object": obj, "property": "WorldLocation", "seconds": 1.0,
                          "max_samples": 100, "no_wait": True, "summary": False, "name": None,
                          "project": None})()


@pytest.fixture
def _fake_sampler(monkeypatch):
    _FakeSamplerRC.calls = []
    monkeypatch.setattr(cli, "RemoteControlClient", _FakeSamplerRC)
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)
    monkeypatch.setattr(cli, "_capture", lambda *a, **k: None)
    return _FakeSamplerRC


def test_sample_client_1_player_pawn_is_resolved_in_client_1s_world(_fake_sampler, capsys):
    """`uap sample start --client 1 PlayerPawn` read client 0's pawn: the CLI must send Client=1
    so the plugin resolves PlayerPawn inside that client's world, and the reply names the world."""
    cli._CLIENT[0] = "1"
    assert cli._sample(_sample_args("PlayerPawn")) == 0
    (_func, params), = [c for c in _fake_sampler.calls if c[0] == "StartPropertySample"]
    assert params["Client"] == "1" and params["ObjectPath"] == "PlayerPawn"
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_sample_bare_actor_name_in_two_worlds_without_client_is_refused_not_guessed(_fake_sampler, capsys):
    """No --client and the name exists in more than one PIE world: the plugin refuses and the CLI
    relays it (ok:false, exit 1, both worlds listed) instead of silently sampling one."""
    assert cli._CLIENT[0] is None
    assert cli._sample(_sample_args("Chair_1")) == 1
    body = json.loads(capsys.readouterr().out)
    assert body["ok"] is False
    assert "ambiguous" in body["error"]
    assert "UEDPIE_0_L_DevTest" in body["error"] and "UEDPIE_1_L_DevTest" in body["error"]
    assert "--client" in body["error"]


def test_sample_bare_actor_name_with_client_resolves_that_world_not_ambiguous(_fake_sampler, capsys):
    cli._CLIENT[0] = "1"
    assert cli._sample(_sample_args("Chair_1")) == 0
    sent = next(p for f, p in _fake_sampler.calls if f == "StartPropertySample")
    assert sent["Client"] == "1"


def test_sampler_cpp_refuses_an_ambiguous_name_only_when_no_client_was_given():
    """The world logic is C++ pytest cannot run, so pin its shape in source: the ambiguity check
    scans every game world, lists them, and runs only on the no-client path before resolving."""
    src = (REPO / "Plugin/Source/UnrealAgentPlayerRuntime/Private/AgentSampler.cpp").read_text()
    assert "UAPCheckNameAmbiguity" in src
    check = src[src.index("bool UAPCheckNameAmbiguity"):src.index("FString UAPNameLabel")]
    assert "GetAllGameWorlds" in check and "is ambiguous" in check and "--client N" in check
    start = src[src.index("FString FAgentSampler::Start"):]
    no_client = start[start.index("else\r\n" if "else\r\n" in start else "else\n"):]
    assert no_client.index("UAPCheckNameAmbiguity") < no_client.index("UAPResolveObject")
    # and the per-client branch (ClientWorlds.Num() == 1) must not call it
    client_branch = start[start.index("ClientWorlds.Num() == 1"):start.index("UAPCheckNameAmbiguity")]
    assert "UAPCheckNameAmbiguity" not in client_branch.split("else")[0]


# --- rc ExecuteConsoleCommand --client N runs in client N's world, DEFER or not [17tm4677wbv] ---

def test_rc_console_command_is_per_client_and_keeps_the_defer_prefix(monkeypatch):
    """`uap rc ExecuteConsoleCommand "Command=DEFER <cmd>" --client 1` ran in the host world:
    the call carried no Client, and DEFER queues on GEngine->DeferredCommands, which the engine
    runs on the FIRST local player. Client now rides along and the command text is untouched."""
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)
    cli._CLIENT[0] = "1"
    assert "ExecuteConsoleCommand" in cli._CLIENT_VERBS
    sent = cli._with_client("ExecuteConsoleCommand", {"Command": "DEFER stat fps"}, None)
    assert sent == {"Command": "DEFER stat fps", "Client": "1"}


def test_rc_console_command_refuses_a_plugin_that_cannot_route_it(monkeypatch):
    """An older plugin would drop Client and run the command on the host: refuse instead."""
    cli._CLIENT[0] = "1"
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: {
        "ExecuteConsoleCommand": {"Command": "FString"}})
    with pytest.raises(cli.AgentError):
        cli._with_client("ExecuteConsoleCommand", {"Command": "DEFER stat fps"}, "SchoolsOut")


def test_rc_console_command_without_client_is_unchanged(monkeypatch):
    cli._CLIENT[0] = None
    assert cli._with_client("ExecuteConsoleCommand", {"Command": "stat fps"}, None) == {"Command": "stat fps"}


def test_plugin_runs_a_client_console_command_on_that_clients_local_player_and_handles_defer_itself():
    """C++ cannot run under pytest: pin the source. Both subsystems route a named Client through
    FAgentWorld::ExecConsoleOnClient, which runs on the client's own LocalPlayer (so its
    PlayerController and world) and queues DEFER on its own ticker, never GEngine->DeferredCommands."""
    for rel in ("UnrealAgentPlayer/Private/UAPAgentSubsystem.cpp",
                "UnrealAgentPlayerRuntime/Private/UAPAgentRuntimeSubsystem.cpp"):
        assert "FAgentWorld::ExecConsoleOnClient(Client, Command)" in _plugin(rel), rel
    cpp = _plugin("UnrealAgentPlayerRuntime/Private/AgentWorld.cpp")
    assert "LP->Exec(World" in cpp and "GetLocalPlayer()" in cpp
    assert 'TEXT("DEFER ")' in cpp and "FTSTicker" in cpp
    assert "DeferredCommands" not in cpp.replace("GEngine->DeferredCommands.Add", "")


# --- `input mouse` (absolute screen coords) is refused against a -game standalone (2026-11-24) ---

def test_input_mouse_refused_for_standalone_and_sends_nothing(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(cli, "_rc_json", lambda *a, **k: sent.append(a) or {"ok": True, "hit": "x"})
    monkeypatch.setattr(cli, "_INSTANCE_TARGET", [{"role": "game"}])
    args = cli.argparse.Namespace(mouse_cmd="click", x=100.0, y=200.0, button="left",
                                  instance="pid:1234", project=None)
    assert cli._input_mouse(args) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["clicked"] is False
    assert "standalone" in out["error"] and "vrmenu.dev.press" in out["error"]
    assert sent == []


def test_input_mouse_not_refused_for_the_editor():
    args = cli.argparse.Namespace(instance=None, project=None)
    assert cli._mouse_standalone_refusal(args, None) is None


def test_mouse_injection_never_uses_engine_button_route():
    src = (REPO / "Plugin/Source/UnrealAgentPlayerRuntime/Private/AgentInput.cpp").read_text(encoding="utf-8")
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith(("//", "*", "/*")))
    assert "ProcessMouseButtonDownEvent" not in code and "ProcessMouseButtonUpEvent" not in code


# --- [86akjdaq0] every verb resolves --instance the same way: honoured or refused, never ignored ---

@pytest.mark.parametrize("cmd", ["input", "log", "click", "read-ui", "rc", "screenshot", "actor"])
def test_instance_routes_these_verbs_to_the_client_own_rc_port(monkeypatch, cmd):
    _nodes(monkeypatch, _EDITOR, _CLIENT2)
    calls = []
    rc = _run_with_guards_that_must_not_run(monkeypatch, _args(cmd, "Context_2", calls))
    assert rc == 0 and calls[0] == {"port": 30102, "preset": "UAP_RuntimePreset", "pid": 22,
                                    "role": "game"}


@pytest.mark.parametrize("cmd", ["status", "pie", "level"])
def test_editor_only_verbs_refuse_a_standalone_client_instead_of_hitting_the_editor(
        monkeypatch, cmd, capsys):
    _nodes(monkeypatch, _EDITOR, _CLIENT2)
    calls = []
    rc = cli._run_parsed(_args(cmd, "Context_2", calls))
    assert rc == 1 and calls == []              # the verb never ran, so the editor never answered
    assert "INSTANCE_NOT_FOUND" in capsys.readouterr().out


@pytest.mark.parametrize("cmd", ["status", "pie", "level"])
def test_editor_only_verbs_still_accept_the_editor_pid(monkeypatch, cmd):
    _nodes(monkeypatch, _EDITOR, _CLIENT2)
    monkeypatch.setattr(cli, "_exec_rc_port_of", lambda pid, project: 30011)
    assert cli._editor_only_refusal(cmd, "pid:10", cli._resolve_instance_target("pid:10", "SchoolsOut")) is None


def test_no_instance_never_triggers_the_editor_only_refusal():
    assert cli._editor_only_refusal("pie", None, None) is None
    assert cli._editor_only_refusal("input", "Context_2", {"role": "game"}) is None


# --- packaged clients (ticket 17tm467d432): no Python, so no discovery; found by RC port in the OS cmdline ---
_PACKAGED = {"pid": 63072, "role": "packaged", "project": None, "name": "SchoolsOut-Win64-Shipping.exe",
             "cmdline": "SchoolsOut-Win64-Shipping.exe -UAPRCPort=30131 -nohmd -windowed -RCWebControlEnable",
             "port": 30131, "discovery": "os-process-scan"}


def test_packaged_client_is_reached_by_pid_through_the_os_scan(monkeypatch):
    from unreal_agent_player import packaged_scan
    _nodes(monkeypatch, _EDITOR)
    monkeypatch.setattr(packaged_scan, "scan_packaged_clients", lambda: [_PACKAGED])
    t = cli._resolve_instance_target("pid:63072", "SchoolsOut")
    assert t == {"port": 30131, "preset": "UAP_RuntimePreset", "pid": 63072, "role": "game",
                 "discovery": "os-process-scan"}
    assert cli._resolve_instance_target("port:30131", "SchoolsOut")["pid"] == 63072


def test_packaged_scan_miss_still_refuses(monkeypatch):
    from unreal_agent_player import packaged_scan
    _nodes(monkeypatch, _EDITOR)
    monkeypatch.setattr(packaged_scan, "scan_packaged_clients", lambda: [_PACKAGED])
    with pytest.raises(cli.AgentError):
        cli._resolve_instance_target("pid:1", "SchoolsOut")


def test_port_from_cmdline_reads_uaprcport_and_the_ini_override():
    from unreal_agent_player.packaged_scan import port_from_cmdline, select_packaged
    assert port_from_cmdline("x.exe -UAPRCPort=30131 -nohmd") == 30131
    assert port_from_cmdline('x.exe -ini:Game:[/Script/RemoteControlCommon.RemoteControlSettings]:'
                             'RemoteControlHttpServerPort=30140') == 30140
    assert port_from_cmdline("x.exe -windowed") is None
    assert select_packaged([_PACKAGED], "port:30131") and not select_packaged([_PACKAGED], "port:1")
