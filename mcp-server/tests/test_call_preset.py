import pytest

from unreal_agent_player.transport import RemoteControlClient


@pytest.mark.asyncio
async def test_call_preset_unwraps_returnvalue(httpx_mock):
    httpx_mock.add_response(
        method="PUT",
        url="http://127.0.0.1:30010/remote/preset/UAP_Preset/function/GetPluginVersion",
        json={"ReturnedValues": [{"ReturnValue": "0.0.1"}]},
    )
    rc = RemoteControlClient()
    try:
        out = await rc.call_preset("GetPluginVersion", {})
        assert out == "0.0.1"
    finally:
        await rc.aclose()


@pytest.mark.asyncio
async def test_call_preset_connect_error_maps_to_agenterror(httpx_mock):
    import httpx

    from unreal_agent_player.errors import AgentError, ErrorCode
    httpx_mock.add_exception(httpx.ConnectError("boom"))
    rc = RemoteControlClient()
    try:
        with pytest.raises(AgentError) as ei:
            await rc.call_preset("GetPluginVersion", {})
        assert ei.value.code == ErrorCode.UE_UNREACHABLE
    finally:
        await rc.aclose()


@pytest.mark.asyncio
async def test_call_batch_always_sends_a_nonempty_passphrase_header(httpx_mock):
    # A missing/empty Passphrase crashes a -game client (WebRemoteControl.cpp:930, 17tm467bk4x).
    httpx_mock.add_response(
        method="PUT",
        url="http://127.0.0.1:30010/remote/batch",
        json={"Responses": [{"RequestId": 0, "ResponseCode": 200}, {"RequestId": 1, "ResponseCode": 200}]},
    )
    rc = RemoteControlClient()
    try:
        url = "/remote/preset/UAP_RuntimePreset/function/ExecuteConsoleCommand"
        out = await rc.call_batch([{"URL": url, "Body": {"Parameters": {"Command": c}}} for c in ("a", "b")])
    finally:
        await rc.aclose()
    assert len(out) == 2
    req = httpx_mock.get_requests()[0]
    assert req.headers.get("Passphrase", "") != ""
    import json as _json
    body = _json.loads(req.content)
    assert [r["URL"] for r in body["Requests"]] == [url, url]
    assert body["Requests"][1]["Body"]["Parameters"]["Command"] == "b"


def test_rc_batch_is_an_instance_verb_and_sends_all_commands(monkeypatch, capsys):
    from unreal_agent_player import cli

    assert "rc-batch" in cli._INSTANCE_RC_CMDS
    seen = {}

    class FakeRC:
        def __init__(self, port=0, **kw):
            seen["port"] = port

        async def call_batch(self, reqs):
            seen["reqs"] = reqs
            return [{"ResponseCode": 200} for _ in reqs]

        async def aclose(self):
            pass

    monkeypatch.setattr(cli, "RemoteControlClient", FakeRC)
    monkeypatch.setattr(cli, "_rc_port_for", lambda p: 30010)
    monkeypatch.setattr(cli, "_with_client", lambda f, p, proj=None: p)
    monkeypatch.setattr(cli, "_net_emulation_refusal", lambda *a, **k: None)
    cli._RC_TARGET[0] = {"port": 30100, "preset": "UAP_RuntimePreset"}
    try:
        args = cli.build_parser().parse_args(["rc-batch", "c1", "c2", "c3", "c4"])
        assert cli._rc_batch(args) == 0
    finally:
        cli._RC_TARGET[0] = None
    assert seen["port"] == 30100
    assert len(seen["reqs"]) == 4
    assert all("UAP_RuntimePreset/function/ExecuteConsoleCommand" in r["URL"] for r in seen["reqs"])
