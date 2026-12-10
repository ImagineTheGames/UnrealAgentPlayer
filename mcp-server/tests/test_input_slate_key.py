"""The SLATE route for any key: `uap input key <Key> --slate` [ClickUp 17tm467crcd].

The gap: every injected key entered at `UGameViewportClient::InputKey`, BELOW FSlateApplication.
Gameplay / Enhanced Input saw it; a Slate input pre-processor (`IInputProcessor::HandleKeyDownEvent`)
and a focused widget's `NativeOnPreviewKeyDown` / `NativeOnKeyDown` never did. Found live on
Project Broken Wings in Aug 2026: the in-mission menu's close-key pre-processor was provably
registered and provably never saw `rc InjectKey KeyName=M` -- it read as "the fix does not work",
and the only workaround was OS keystrokes into a raised window, which the owner has since banned.

What is pinned here:
  1. without --slate nothing changes: InjectKey / HoldKey, and the result SAYS it is the
     viewport route and what that route cannot reach;
  2. --slate calls the new verbs (PressKeySlate / HoldKeySlate) with SlateUser as a STRING;
  3. flag combinations the Slate route cannot honour are refused before any RC call;
  4. a plugin copy without the verbs is named as skew, and never silently downgraded to the
     viewport route (which answers a different question);
  5. the plugin source carries the guarantees pytest cannot execute: Slate entry point, the
     focus-path refusal, and the KeyUp on every exit of a Slate hold (known-issues #22).
"""

import json
from pathlib import Path

import pytest

from unreal_agent_player import cli, contract
from unreal_agent_player.errors import AgentError, ErrorCode

REPO = Path(__file__).resolve().parents[2]
AGENT_INPUT_CPP = REPO / "Plugin/Source/UnrealAgentPlayerRuntime/Private/AgentInput.cpp"
EDITOR_H = REPO / "Plugin/Source/UnrealAgentPlayer/Public/UAPAgentSubsystem.h"
RUNTIME_H = REPO / "Plugin/Source/UnrealAgentPlayerRuntime/Public/UAPAgentRuntimeSubsystem.h"

_RC_404 = 'Remote Control preset call returned 404: "Unable to resolve the preset field."'


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """Own reports root (the hold ledger lives beside the leases), no machine lock, no --client."""
    monkeypatch.setenv("UAP_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("UAP_RC_PORT", "30010")
    monkeypatch.setenv("UAP_MACHINE_LOCK", "0")
    monkeypatch.setattr(cli, "_CLIENT", [None])


def _stub_rc(monkeypatch, table):
    seen = []

    def fake(func, params, project=None):
        params = cli._with_client(func, params, project)
        seen.append((func, params))
        if func not in table:
            raise AssertionError(f"unexpected RC call {func}")
        val = table[func]
        return val(params) if callable(val) else val

    monkeypatch.setattr(cli, "_rc_call", fake)
    return seen


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _slate_ok(action="press", **extra):
    body = {"ok": True, "key": "M", "action": action, "route": "slate", "user_index": 0,
            "handled": True, "up_handled": False, "focus": "SObjectWidget WBP_Menu [Root]",
            "pressed": True}
    body.update(extra)
    return json.dumps(body)


# --- 1. the viewport route is unchanged --------------------------------------------------

def test_key_without_slate_is_injectkey_down_then_up_and_says_what_it_cannot_reach(monkeypatch, capsys):
    """No --slate = the pre-existing InjectKey route, one down and one up. The answer names the
    route and what it misses: an unqualified ok from this route is exactly what made the Slate
    gap read as a broken menu."""
    seen = _stub_rc(monkeypatch, {"InjectKey": True})
    assert cli.main(["input", "key", "M"]) == 0
    assert [(f, p["bPressed"]) for f, p in seen] == [("InjectKey", True), ("InjectKey", False)]
    body = _out(capsys)
    assert body["route"] == "viewport" and body["delivered"] is True
    assert "BELOW Slate" in body["note"] and "--slate" in body["note"]


def test_key_without_slate_not_delivered_sends_no_up_and_fails(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"InjectKey": False})
    assert cli.main(["input", "key", "NotAKey"]) == 1
    assert len(seen) == 1, "no key went down, so there is nothing to release"
    body = _out(capsys)
    assert body["ok"] is False and body["pressed"] is False


def test_hold_without_slate_is_still_holdkey(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"HoldKey": json.dumps(
        {"ok": True, "key": "W", "seconds": 1.0, "pressed": True, "route": "viewport"})})
    assert cli.main(["input", "hold", "W"]) == 0
    assert [f for f, _ in seen] == ["HoldKey"]
    assert "SlateUser" not in seen[0][1]


# --- 2. --slate picks the Slate verbs ----------------------------------------------------

def test_key_slate_calls_presskeyslate_with_auto_user(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"PressKeySlate": _slate_ok()})
    assert cli.main(["input", "key", "M", "--slate"]) == 0
    assert seen == [("PressKeySlate", {"KeyName": "M", "SlateUser": ""})]
    body = _out(capsys)
    assert body["route"] == "slate" and body["handled"] is True and body["user_index"] == 0


def test_key_slate_user_zero_goes_on_the_wire_as_a_string(monkeypatch, capsys):
    """0 is a real user, not "unset" (#26), and RC zero-initialises an omitted int32 -- so the
    index travels as a string and an omitted one is "" (resolve), never 0."""
    seen = _stub_rc(monkeypatch, {"PressKeySlate": _slate_ok()})
    assert cli.main(["input", "key", "M", "--slate", "--user", "0"]) == 0
    assert seen[0][1]["SlateUser"] == "0"


def test_key_slate_seconds_is_a_slate_hold(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"HoldKeySlate": _slate_ok("hold", seconds=2.0)})
    assert cli.main(["input", "key", "Down", "--slate", "--seconds", "2"]) == 0
    assert seen == [("HoldKeySlate", {"KeyName": "Down", "Seconds": 2.0, "SlateUser": ""})]
    body = _out(capsys)
    # A hold like any other: it outlives the call and says when it ends.
    assert body["ends_in_seconds"] == 2.0 and "STILL HELD" in body["note"]
    led = json.loads(cli._hold_ledger_path(None).read_text(encoding="utf-8"))
    assert "down" in led, "the overlap guard must know about a Slate hold too"


def test_hold_slate_calls_holdkeyslate(monkeypatch, capsys):
    seen = _stub_rc(monkeypatch, {"HoldKeySlate": _slate_ok("hold", seconds=1.0)})
    assert cli.main(["input", "hold", "Enter", "--slate", "--user", "1"]) == 0
    assert seen == [("HoldKeySlate", {"KeyName": "Enter", "Seconds": 1.0, "SlateUser": "1"})]


def test_key_slate_client_n_is_sent(monkeypatch, capsys):
    """The plugin refuses unless THIS client's viewport holds the Slate focus; that check only
    happens if the selector reaches it."""
    monkeypatch.setattr(cli, "_live_contract", lambda project=None: None)
    seen = _stub_rc(monkeypatch, {"PressKeySlate": _slate_ok(client=1)})
    # main() resets _CLIENT from --client, so the selector must come in through the flag.
    assert cli.main(["input", "key", "M", "--slate", "--client", "1"]) == 0
    assert seen[0][1]["Client"] == "1"


def test_slate_verbs_are_per_client_and_machine_guarded():
    for verb in ("PressKeySlate", "HoldKeySlate"):
        assert verb in cli._CLIENT_VERBS
        assert verb in cli._RC_FOREGROUND


# --- 3. refused before any RC call -------------------------------------------------------

def test_user_without_slate_is_refused(monkeypatch, capsys):
    """The viewport route has no user; a --user there would be silently ignored."""
    seen = _stub_rc(monkeypatch, {})
    assert cli.main(["input", "key", "M", "--user", "0"]) == 1
    assert seen == []
    body = _out(capsys)
    assert body["pressed"] is False and "--slate" in body["error"]


def test_slate_with_client_all_is_refused(monkeypatch, capsys):
    """Slate has ONE focus per user: N clients = the same key N times into one widget."""
    seen = _stub_rc(monkeypatch, {})
    assert cli.main(["input", "key", "M", "--slate", "--client", "all"]) == 1
    assert seen == []
    assert "ONE focus per user" in _out(capsys)["error"]


# --- 4. skew: named, never downgraded ----------------------------------------------------

def test_old_plugin_is_named_as_skew_and_not_downgraded(monkeypatch, capsys):
    """InjectKey would answer ok and reach nothing the caller asked for -- the original gap.
    A behind plugin gets "rebuild", never the viewport route."""
    seen = []

    def fake(func, params, project=None):
        seen.append(func)
        raise AgentError(ErrorCode.UE_UNREACHABLE, _RC_404, recoverable=False)

    monkeypatch.setattr(cli, "_rc_call", fake)
    assert cli.main(["input", "key", "M", "--slate"]) == 1
    assert seen == ["PressKeySlate"], "no fallback to InjectKey"
    out = capsys.readouterr().out
    assert "has no PressKeySlate" in out and "rebuild" in out


def test_plugin_refusal_is_relayed_verbatim(monkeypatch, capsys):
    msg = "Slate user 0's focus is on SDockTab (nothing), which is NOT inside this client's game viewport"
    _stub_rc(monkeypatch, {"PressKeySlate": json.dumps(
        {"ok": False, "key": "M", "error": msg, "pressed": False})})
    assert cli.main(["input", "key", "M", "--slate"]) == 1
    body = _out(capsys)
    assert body["error"] == msg and body["pressed"] is False


# --- 5. what the plugin source must keep saying ------------------------------------------

def _fn_body(src: str, signature: str) -> str:
    """The text of ONE function, by brace matching (namespace-scope helpers are indented, so a
    search for a column-0 `}` would run on into the next function and pass by accident)."""
    start = src.index(signature)
    i = src.index("{", start)
    depth = 0
    for j in range(i, len(src)):
        depth += {"{": 1, "}": -1}.get(src[j], 0)
        if depth == 0:
            return src[start:j + 1]
    raise AssertionError(f"unbalanced braces after {signature}")


def test_plugin_enters_at_slate_and_never_creates_a_user():
    src = AGENT_INPUT_CPP.read_text(encoding="utf-8")
    body = _fn_body(src, "bool FAgentInput::InjectKeySlate(")
    assert "ProcessKeyDownEvent" in body and "ProcessKeyUpEvent" in body
    # GetOrCreateUser inside ProcessKey*Event would invent a user nothing listens on.
    assert "GetUser(UserIndex).IsValid()" in body


def test_plugin_refuses_a_key_whose_focus_is_outside_the_target_viewport():
    src = AGENT_INPUT_CPP.read_text(encoding="utf-8")
    body = _fn_body(src, "bool UAPValidateSlateKey(")
    assert "IsWidgetInFocusPath" in body
    # The message is split across adjacent TEXT() literals, so match inside one literal.
    assert "NOT inside this client's game" in body
    assert "Nothing was sent" in body


def test_plugin_releases_a_slate_hold_on_every_exit():
    """#22 on the new route: a Slate KeyDown that never gets its KeyUp is a stuck key in every
    handler that tracks held keys. Expiry/release go through UAPReleaseOne; PIE ending (world
    gone or viewport gone) and module shutdown must send it too."""
    src = AGENT_INPUT_CPP.read_text(encoding="utf-8")
    release_one = _fn_body(src, "void UAPReleaseOne(")
    assert "UAPSlateKeyUp(H)" in release_one
    tick = _fn_body(src, "bool UAPHoldTick(")
    assert tick.count("if (bSlateKey && H.bStarted) { UAPSlateKeyUp(H); }") == 2
    shutdown = _fn_body(src, "void FAgentInput::ShutdownHolds(")
    assert "UAPSlateKeyUp(H)" in shutdown
    hold = _fn_body(src, "bool FAgentInput::HoldKeySlate(")
    # registered BEFORE the press, unwound if the press fails
    assert hold.index("UAPEnsureHoldTicker()") < hold.index("InjectKeySlate(")
    assert "ReleaseHeld(Key)" in hold


def test_editor_and_runtime_export_the_same_slate_verbs():
    """A `-game` client (--instance) is driven through the runtime subsystem; the verbs must
    exist there with the same signature or --instance would 404 or drop an argument."""
    ed = contract.parse_header(EDITOR_H.read_text(encoding="utf-8"))
    rt = contract.parse_header(RUNTIME_H.read_text(encoding="utf-8"))
    for verb in ("PressKeySlate", "HoldKeySlate"):
        assert verb in ed and verb in rt, verb
        assert ed[verb] == rt[verb], verb
    assert list(ed["PressKeySlate"]) == ["KeyName", "SlateUser", "Client"]
    assert list(ed["HoldKeySlate"]) == ["KeyName", "Seconds", "SlateUser", "Client"]
