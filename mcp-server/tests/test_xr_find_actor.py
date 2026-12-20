"""17tm467hj4r: `_find_actor` in the xr probe must not enumerate every actor per call."""

from __future__ import annotations

import sys
import types

from unreal_agent_player import xr_reach


class _Actor:
    def __init__(self, name, label=None):
        self._n, self._l = name, label or name

    def get_name(self):
        return self._n

    def get_fname(self):
        return self._n

    def get_actor_label(self):
        return self._l


class _Static(_Actor):
    pass


def _env(actors, direct=None):
    calls = {"all": [], "labels": 0, "find": 0}
    u = types.ModuleType("unreal")
    u.Actor = _Actor
    u.StaticMeshActor = _Static

    def get_all(world, cls):
        calls["all"].append(cls)
        return [a for a in actors if isinstance(a, cls)]

    def find_object(lvl, name):
        calls["find"] += 1
        return (direct or {}).get(name.lower())

    u.find_object = find_object
    u.GameplayStatics = types.SimpleNamespace(get_all_actors_of_class=get_all, get_player_controller=lambda w, i: None)
    world = types.SimpleNamespace(persistent_level=object())
    for a in actors:
        orig = a.get_actor_label

        def lab(orig=orig):
            calls["labels"] += 1
            return orig()
        a.get_actor_label = lab
    saved = sys.modules.get("unreal")
    sys.modules["unreal"] = u
    ns = {"UAP_WORLD": world}
    try:
        exec(xr_reach._COMMON, ns)
    finally:
        if saved is None:
            del sys.modules["unreal"]
        else:
            sys.modules["unreal"] = saved
    return ns, calls


def test_exact_name_resolves_without_enumerating():
    a = _Actor("BP_Lighter_C_0")
    ns, calls = _env([a, _Actor("Other")], direct={"bp_lighter_c_0": a})
    assert ns["_find_actor"]("BP_Lighter_C_0") == (a, [])
    assert calls["all"] == [] and calls["labels"] == 0


def test_result_cached_within_call():
    a = _Actor("BP_Lighter_C_0")
    ns, calls = _env([a], direct={"bp_lighter_c_0": a})
    ns["_find_actor"]("BP_Lighter_C_0")
    ns["_find_actor"]("bp_lighter_c_0")
    assert calls["find"] == 1


def test_fallback_scan_uses_names_not_labels_when_name_matches():
    a = _Actor("BP_Lighter_C_0")
    ns, calls = _env([a, _Actor("Other_1")])
    assert ns["_find_actor"]("BP_Lighter_C_0") == (a, [])
    assert calls["labels"] == 0


def test_native_class_derived_from_name_filters_enumeration():
    s = _Static("StaticMeshActor_5")
    ns, calls = _env([s, _Actor("Other_1")])
    assert ns["_find_actor"]("StaticMeshActor_5")[0] is s
    assert calls["all"] == [_Static]


def test_label_match_still_works():
    a = _Actor("BP_X_C_3", label="Lighter")
    ns, calls = _env([a, _Actor("Other_1")])
    assert ns["_find_actor"]("Lighter") == (a, [])


def test_partial_and_ambiguous_behaviour_unchanged():
    a, b = _Actor("Cap_1"), _Actor("Cap_2")
    ns, _ = _env([a, b])
    act, amb = ns["_find_actor"]("Cap")
    assert act is None and amb == ["Cap_1", "Cap_2"]
    ns, _ = _env([a, b])
    assert ns["_find_actor"]("cap_2")[0] is b
    ns, _ = _env([a, b])
    assert ns["_find_actor"]("nothing") == (None, [])
