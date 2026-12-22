"""Safety rules of the in-editor modal closer [17tm466fy7p].

The closer is C++ (it runs inside Slate's modal loop, where no Python or RemoteControl call can
reach), and CI cannot build the engine, so the rules that must never loosen are pinned against the
source: it only presses a Cancel or Skip button, only for an exactly named title, and never while
a person used the keyboard or mouse in the last 60 seconds. The no-OS-input rule is pinned
separately in test_client_targeting_and_no_focus.py.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
MODULE = REPO / "Plugin/Source/UnrealAgentPlayer/Private/UnrealAgentPlayerModule.cpp"


def _source() -> str:
    return MODULE.read_text(encoding="utf-8")


def _tick() -> str:
    text = _source()
    start = text.index("void FUnrealAgentPlayerModule::OnModalLoopTick")
    return text[start:text.index("void FUnrealAgentPlayerModule::StartupModule")]


def test_only_cancel_or_skip_labels_may_be_pressed():
    body = re.search(r"bool UAPIsSafeModalLabel\(.*?\n    }\n", _source(), re.DOTALL).group(0)
    assert re.findall(r'TEXT\("([^"]*)"\)', body) == ["Cancel", "Skip", "Skip Restore"]
    assert body.count("ESearchCase::CaseSensitive") == 3


def test_it_presses_one_button_and_never_destroys_the_window():
    text = _source()
    for banned in ("RequestDestroyWindow", "DestroyWindowImmediately"):
        assert banned not in text, banned
    assert text.count("SimulateClick()") == 1
    assert "Buttons.Num() != 1" in _tick()


def test_title_must_match_exactly_before_anything_is_pressed():
    tick = _tick()
    match = tick.index("Wanted.Equals(Title, ESearchCase::CaseSensitive)")
    assert match < tick.index("SimulateClick()")


def test_a_person_at_the_machine_blocks_the_press_and_is_reported():
    assert "UAPPersonIdleSeconds = 60.0;" in _source()
    assert "GetLastInputInfo" in _source()
    tick = _tick()
    assert tick.index("IdleSeconds < UAPPersonIdleSeconds") < tick.index("SimulateClick()")
    assert "somebody is at the editor" in tick


def test_a_request_written_before_the_dialog_appeared_is_dropped():
    tick = _tick()
    first_sight = tick[tick.index("LoggedModal.Pin() != Modal"):tick.index("LoadFileToString")]
    assert "IFileManager::Get().Delete(*UAPModalRequestPath()" in first_sight
    assert "return;" in first_sight
