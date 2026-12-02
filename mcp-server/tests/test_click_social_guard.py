"""`uap click` must not act on REAL social data.

On 2026-12-02 a verifier pressed "Accept all" in a friend-request list that held a real request
and accepted it. The click is now refused for Accept / Accept all / Decline all / Remove / Block
on a social screen unless --seeded-ids names every row the frame shows. Each refusal has a
matching legit case that must still click.
"""

import json

import pytest

from unreal_agent_player import cli, social_guard


@pytest.fixture(autouse=True)
def _pin_port(monkeypatch):
    monkeypatch.setenv("UAP_RC_PORT", "30010")


def _t(text, x=100.0, y=100.0):
    return {"text": text, "x": x, "y": y, "focused": False}


def _stub(monkeypatch, texts):
    """DumpViewportUI answers `texts`; ClickMouse hits a button. Returns the recorded calls."""
    seen = []
    table = {
        "DumpViewportUI": json.dumps({"available": True, "texts": texts}),
        "ClickMouse": json.dumps({"ok": True, "clicked": True, "hit": "SButton"}),
    }

    def fake(func, params, project=None):
        seen.append(func)
        if func not in table:
            raise AssertionError(f"unexpected RC call {func}")
        return table[func]

    monkeypatch.setattr(cli, "_rc_call", fake)
    return seen


def _out(capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


_REQUESTS = [_t("FRIEND REQUESTS"), _t("Accept all"), _t("Decline all"),
             _t("SeedBot_A"), _t("Accept"), _t("Decline"),
             _t("SeedBot_B"), _t("Accept"), _t("Decline")]


# --- fire: nothing is sent ---------------------------------------------------------------

@pytest.mark.parametrize("label", ["Accept all", "Decline all", "Accept"])
def test_guarded_button_on_a_request_list_is_refused_without_seeded_ids(monkeypatch, capsys, label):
    seen = _stub(monkeypatch, _REQUESTS)
    assert cli.main(["click", label]) == 1
    body = _out(capsys)
    assert body["ok"] is False and body["clicked"] is False
    assert body["refused"] == "social-guard"
    assert "--seeded-ids" in body["error"]
    assert "ClickMouse" not in seen


@pytest.mark.parametrize("label", ["Remove", "Block"])
def test_remove_and_block_on_a_friends_list_are_refused(monkeypatch, capsys, label):
    seen = _stub(monkeypatch, [_t("Friends"), _t("RealPal"), _t("Remove"), _t("Block")])
    assert cli.main(["click", label]) == 1
    assert _out(capsys)["refused"] == "social-guard"
    assert "ClickMouse" not in seen


def test_label_with_a_count_and_other_case_is_still_guarded(monkeypatch, capsys):
    seen = _stub(monkeypatch, [_t("Crew invites"), _t("ACCEPT ALL (2)"), _t("SeedBot_A")])
    assert cli.main(["click", "accept all"]) == 1
    assert "ClickMouse" not in seen


def test_a_seeded_id_missing_from_the_frame_is_refused(monkeypatch, capsys):
    """The live refresh case: the seeded row is gone, a real one took its place."""
    texts = [_t("FRIEND REQUESTS"), _t("Accept all"),
             _t("SeedBot_A"), _t("Accept"), _t("RealPal"), _t("Accept")]
    seen = _stub(monkeypatch, texts)
    assert cli.main(["click", "Accept all", "--seeded-ids", "SeedBot_A,SeedBot_B"]) == 1
    body = _out(capsys)
    assert "SeedBot_B" in body["error"] and "not on screen" in body["error"]
    assert "ClickMouse" not in seen


def test_more_rows_than_seeded_ids_is_refused(monkeypatch, capsys):
    """Both seeded rows are there, and so is a third row nobody seeded."""
    texts = _REQUESTS + [_t("RealPal"), _t("Accept"), _t("Decline")]
    seen = _stub(monkeypatch, texts)
    assert cli.main(["click", "Accept all", "--seeded-ids", "SeedBot_A,SeedBot_B"]) == 1
    assert "3 'accept' row(s)" in _out(capsys)["error"]
    assert "ClickMouse" not in seen


def test_an_empty_seeded_ids_value_does_not_open_the_gate(monkeypatch, capsys):
    seen = _stub(monkeypatch, _REQUESTS)
    assert cli.main(["click", "Accept all", "--seeded-ids", " , "]) == 1
    assert "ClickMouse" not in seen


# --- legit: the click goes out -------------------------------------------------------------

def test_accept_all_clicks_when_every_row_is_seeded(monkeypatch, capsys):
    seen = _stub(monkeypatch, _REQUESTS)
    assert cli.main(["click", "Accept all", "--seeded-ids", "SeedBot_A, seedbot_b"]) == 0
    body = _out(capsys)
    assert body["ok"] is True and body["seeded_ids"] == ["SeedBot_A", "seedbot_b"]
    assert "ClickMouse" in seen


def test_per_row_accept_clicks_when_every_row_is_seeded(monkeypatch, capsys):
    seen = _stub(monkeypatch, _REQUESTS)
    assert cli.main(["click", "Accept", "--seeded-ids", "SeedBot_A,SeedBot_B"]) == 0
    assert "ClickMouse" in seen


def test_accept_outside_a_social_screen_is_not_guarded(monkeypatch, capsys):
    """A settings / confirm dialog with an Accept button needs no flag."""
    seen = _stub(monkeypatch, [_t("Apply these video settings?"), _t("Accept"), _t("Cancel")])
    assert cli.main(["click", "Accept"]) == 0
    assert "ClickMouse" in seen


def test_remove_on_a_loadout_screen_is_not_guarded(monkeypatch, capsys):
    seen = _stub(monkeypatch, [_t("Loadout"), _t("Backpack"), _t("Remove")])
    assert cli.main(["click", "Remove"]) == 0
    assert "ClickMouse" in seen


def test_other_buttons_on_a_social_screen_are_not_guarded(monkeypatch, capsys):
    seen = _stub(monkeypatch, _REQUESTS + [_t("Back"), _t("Add friend")])
    assert cli.main(["click", "Back"]) == 0
    assert cli.main(["click", "Add friend"]) == 0
    assert seen.count("ClickMouse") == 2


def test_a_label_that_only_contains_a_guarded_word_is_not_guarded(monkeypatch, capsys):
    """'Blocked players' is a tab, 'Accept invites from friends' is a setting: neither acts on a row."""
    seen = _stub(monkeypatch, [_t("Friends"), _t("Blocked players"), _t("Accept invites from friends")])
    assert cli.main(["click", "Blocked players"]) == 0
    assert "ClickMouse" in seen


# --- the pure rule -------------------------------------------------------------------------

def test_normalize_label():
    assert social_guard.normalize_label("  Accept   All (12) ") == "accept all"
    assert social_guard.normalize_label("BLOCK!") == "block"
    assert social_guard.guarded_label("Unblock") is None
    assert social_guard.guarded_label("Decline") is None      # per-row decline changes nothing lasting


def test_the_guarded_buttons_alone_do_not_make_a_screen_social():
    assert social_guard.is_social_screen([_t("Accept"), _t("Block")]) is False
    assert social_guard.is_social_screen([_t("Party (2/4)")]) is True
    assert social_guard.refusal([_t("Accept"), _t("Cancel")], "Accept", None) is None
