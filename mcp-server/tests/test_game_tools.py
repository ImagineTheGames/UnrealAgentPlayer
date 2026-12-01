import pytest

from unreal_agent_player.errors import ErrorCode
from unreal_agent_player.instances import InstanceRegistry
from unreal_agent_player.tools import game as game_mod


@pytest.fixture(autouse=True)
def _no_real_preflight(monkeypatch, tmp_path_factory):
    monkeypatch.setenv("UAP_UPROJECT", str(tmp_path_factory.mktemp("proj") / "P.uproject"))


class FakeProc:
    def __init__(self): self.pid = 4321; self._alive = True
    def poll(self): return None if self._alive else 0
    def terminate(self): self._alive = False
    def kill(self): self._alive = False


@pytest.mark.asyncio
async def test_game_launch_registers(monkeypatch):
    reg = InstanceRegistry(editor_port=30010)
    monkeypatch.setattr(game_mod, "_spawn", lambda port, mapname, extra, no_vr=True: FakeProc())
    async def _ready(port): return True
    monkeypatch.setattr(game_mod, "_wait_rc_ready", _ready)
    r = await game_mod.game_launch(registry=reg, target="standalone", map="/Game/M", extra_args=None)
    assert r["ok"] and r["port"] >= 30100 and r["instance_id"].startswith("inst")
    assert reg.resolve_port(r["instance_id"]) == r["port"]


@pytest.mark.asyncio
async def test_game_launch_timeout_kills(monkeypatch):
    reg = InstanceRegistry(editor_port=30010)
    proc = FakeProc()
    monkeypatch.setattr(game_mod, "_spawn", lambda port, mapname, extra, no_vr=True: proc)
    async def _never(port): return False
    monkeypatch.setattr(game_mod, "_wait_rc_ready", _never)
    r = await game_mod.game_launch(registry=reg, target="standalone", map=None, extra_args=None)
    assert not r["ok"] and r["error"]["code"] == ErrorCode.GAME_LAUNCH_FAILED.value
    assert proc.poll() is not None and reg.list() == []


@pytest.mark.asyncio
async def test_game_attach():
    reg = InstanceRegistry(editor_port=30010)
    r = await game_mod.game_attach(registry=reg, port=30055)
    assert r["ok"] and reg.resolve_port(r["instance_id"]) == 30055


@pytest.mark.asyncio
async def test_game_list_and_stop():
    reg = InstanceRegistry(editor_port=30010)
    proc = FakeProc()
    iid = reg.register(port=30060, pid=proc.pid)
    game_mod._track_proc(iid, proc)
    listed = await game_mod.game_list(registry=reg)
    assert listed["ok"]
    r = await game_mod.game_stop(registry=reg, instance_id=iid)
    assert r["ok"] and reg.get(iid) is None


@pytest.mark.asyncio
async def test_game_tools_registered(tmp_path):
    from unreal_agent_player.baselines import BaselineStore
    from unreal_agent_player.registry import register_all
    from unreal_agent_player.uia import UIADriver

    class FS:
        def __init__(self): self.h = {}
        def list_tools(self):
            def d(fn): self.h["list"] = fn; return fn
            return d
        def call_tool(self):
            def d(fn): self.h["call"] = fn; return fn
            return d

    fs = FS()
    register_all(fs, rc=None, py_exec=None, store=BaselineStore(tmp_path / "b.json"), ui_driver=UIADriver())
    tools = await fs.h["list"]()
    names = {t.name for t in tools}
    assert {"game_launch", "game_attach", "game_list", "game_stop"} <= names
    assert any(t.name == "input_key" and "target" in t.inputSchema.get("properties", {}) for t in tools)


def _capture(monkeypatch):
    seen = {}
    def _fake(port, mapname, extra, no_vr=True):
        seen["extra"] = extra
        return FakeProc()
    monkeypatch.setattr(game_mod, "_spawn", _fake)
    async def _ready(port): return True
    monkeypatch.setattr(game_mod, "_wait_rc_ready", _ready)
    return seen


def _project(tmp_path, monkeypatch, args):
    import json
    (tmp_path / "uap-launch.json").write_text(json.dumps({"default_args": args}))
    monkeypatch.setenv("UAP_UPROJECT", str(tmp_path / "P.uproject"))
    monkeypatch.delenv("UAP_NO_PROJECT_LAUNCH_ARGS", raising=False)


@pytest.mark.asyncio
async def test_game_launch_applies_project_default_args(monkeypatch, tmp_path):
    _project(tmp_path, monkeypatch, ["-ini:Engine:[X]:Y=Anonymous"])
    seen = _capture(monkeypatch)
    r = await game_mod.game_launch(registry=InstanceRegistry(editor_port=30010), extra_args=["-foo"])
    assert r["ok"] and seen["extra"] == ["-ini:Engine:[X]:Y=Anonymous", "-foo", "-NOSTEAM"]


@pytest.mark.asyncio
async def test_game_launch_default_args_opt_out(monkeypatch, tmp_path):
    _project(tmp_path, monkeypatch, ["-bar"])
    seen = _capture(monkeypatch)
    await game_mod.game_launch(registry=InstanceRegistry(editor_port=30010), default_args=False)
    assert seen["extra"] == ["-NOSTEAM"]   # only the Steam guard, no project defaults
    monkeypatch.setenv("UAP_NO_PROJECT_LAUNCH_ARGS", "1")
    await game_mod.game_launch(registry=InstanceRegistry(editor_port=30010))
    assert seen["extra"] == ["-NOSTEAM"]


def test_merge_explicit_arg_overrides_default():
    assert game_mod.merge_launch_args(["-a=1", "-b"], ["-a=2"]) == ["-b", "-a=2"]


def test_missing_or_bad_launch_file_is_empty(monkeypatch, tmp_path):
    monkeypatch.setenv("UAP_UPROJECT", str(tmp_path / "P.uproject"))
    monkeypatch.delenv("UAP_NO_PROJECT_LAUNCH_ARGS", raising=False)
    assert game_mod.project_launch_args() == []
    (tmp_path / "uap-launch.json").write_text("{nope")
    assert game_mod.project_launch_args() == []


def test_spawn_binds_rc_port_from_startup(monkeypatch):
    """The client's RC server must bind its own port at startup, not the editor's configured one."""
    seen = {}
    monkeypatch.setattr(game_mod.subprocess, "Popen", lambda args, **kw: seen.setdefault("args", args) or FakeProc())
    game_mod._spawn(30137, None, None)
    args = seen["args"]
    assert "-UAPRCPort=30137" in args
    assert ("-ini:RemoteControl:[/Script/RemoteControlCommon.RemoteControlSettings]"
            ":RemoteControlHttpServerPort=30137") in args


def test_spawn_disables_screensaver_inhibitor(monkeypatch):
    """-game clients must not run the engine FScreenSaverInhibitor (SendInput every 50 s = real OS input)."""
    seen = {}
    monkeypatch.setattr(game_mod.subprocess, "Popen", lambda args, **kw: seen.setdefault("env", kw.get("env")) or FakeProc())
    game_mod._spawn(30138, None, None)
    assert seen["env"]["UE-DisallowScreenSaverInhibitor"] == "1"


@pytest.mark.asyncio
async def test_preflight_failure_aborts_launch(monkeypatch, tmp_path):
    import json
    (tmp_path / "fail.ps1").write_text("exit 3")
    (tmp_path / "ok.ps1").write_text("exit 0")
    (tmp_path / "uap-launch.json").write_text(json.dumps({"preflight": ["fail.ps1"]}))
    monkeypatch.setenv("UAP_UPROJECT", str(tmp_path / "P.uproject"))
    seen = _capture(monkeypatch)
    r = await game_mod.game_launch(registry=InstanceRegistry(editor_port=30010))
    assert not r["ok"] and "exited 3" in str(r) and "extra" not in seen
    (tmp_path / "uap-launch.json").write_text(json.dumps({"preflight": ["ok.ps1"]}))
    r = await game_mod.game_launch(registry=InstanceRegistry(editor_port=30010))
    assert r["ok"]
