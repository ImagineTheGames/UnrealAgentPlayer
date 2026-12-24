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
        if lvl is world:
            return "level" if name == "PersistentLevel" else None
        calls["find"] += 1
        return (direct or {}).get(name.lower()) if lvl == "level" else None

    u.find_object = find_object
    u.GameplayStatics = types.SimpleNamespace(get_all_actors_of_class=get_all, get_player_controller=lambda w, i: None)
    world = types.SimpleNamespace()   # like the real one: no persistent_level [17tm467jt50]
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
        exec(xr_reach._COMMON, ns)  # noqa: S102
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


def test_no_whole_actor_fallback_when_no_class_filter():
    a = _Actor("BP_Lighter_C_0")
    ns, calls = _env([a, _Actor("Other_1")])
    assert ns["_find_actor"]("BP_Lighter_C_0") == (None, [])
    assert calls["all"] == [] and calls["labels"] == 0
    assert "class tried: none" in ns["_fa_fail"]("BP_Lighter_C_0", [])


def test_native_class_derived_from_name_filters_enumeration():
    s = _Static("StaticMeshActor_5")
    ns, calls = _env([s, _Actor("Other_1")])
    assert ns["_find_actor"]("StaticMeshActor_5")[0] is s
    assert calls["all"] == [_Static]


def test_label_match_no_longer_resolves():
    a = _Actor("BP_X_C_3", label="Lighter")
    ns, calls = _env([a, _Actor("Other_1")])
    assert ns["_find_actor"]("Lighter") == (None, [])
    assert calls["all"] == [] and calls["labels"] == 0


def test_class_filter_partial_ambiguous_and_miss():
    a, b = _Static("StaticMeshActor_11"), _Static("StaticMeshActor_12")
    ns, _ = _env([a, b])
    act, amb = ns["_find_actor"]("StaticMeshActor_1")
    assert act is None and amb == ["StaticMeshActor_11", "StaticMeshActor_12"]
    ns, _ = _env([a, b])
    assert ns["_find_actor"]("StaticMeshActor_12")[0] is b
    ns, calls = _env([a, b])
    assert ns["_find_actor"]("StaticMeshActor_99") == (None, [])
    assert calls["all"] == [_Static] and calls["labels"] == 0
    why = ns["_fa_fail"]("StaticMeshActor_99", [])
    assert "class filter _Static" in why
    assert "2 of that class in the world: ['StaticMeshActor_11', 'StaticMeshActor_12']" in why


def test_unknown_names_say_what_is_there():
    """17tm467jtn1 live check: an unknown actor's error listed no names."""
    ns, calls = _env([_Actor("Other_1")])
    assert ns["_find_actor"]("StaticMeshActor") == (None, [])
    assert "no actor of that class is in the loaded world" in ns["_fa_fail"]("StaticMeshActor", [])

    ns, calls = _env([])
    u = ns["_u"]
    assets = [types.SimpleNamespace(asset_name=n, package_name="/Game/X/" + n)
              for n in ("BP_Lighter", "BP_Window", "BP_Door")]
    reg = types.SimpleNamespace(get_assets_by_class=lambda path, sub: assets)
    u.TopLevelAssetPath = lambda pkg, name: (pkg, name)
    u.AssetRegistryHelpers = types.SimpleNamespace(get_asset_registry=lambda: reg)
    assert ns["_find_actor"]("BP_Lightr") == (None, [])
    why = ns["_fa_fail"]("BP_Lightr", [])
    assert "similar name: ['BP_Lighter'" in why
    assert calls["all"] == []


def test_blueprint_class_name_finds_its_one_instance():
    """17tm467jt50: BP_Lighter / BP_Lighter_C resolve through asset data, never a whole-actor scan."""
    class BP_Lighter_C(_Actor):
        pass

    a = BP_Lighter_C("BP_Lighter_C_7")
    for spec in ("BP_Lighter", "BP_Lighter_C"):
        ns, calls = _env([a, _Actor("Other_1")])
        u = ns["_u"]
        asset = types.SimpleNamespace(asset_name="BP_Lighter", package_name="/Game/X/BP_Lighter")
        reg = types.SimpleNamespace(get_assets_by_class=lambda path, sub, asset=asset: [asset])
        u.TopLevelAssetPath = lambda pkg, name: (pkg, name)
        u.AssetRegistryHelpers = types.SimpleNamespace(get_asset_registry=lambda reg=reg: reg)
        u.find_object = lambda outer, name: BP_Lighter_C if name == "/Game/X/BP_Lighter.BP_Lighter_C" else None
        assert ns["_find_actor"](spec) == (a, [])
        assert calls["all"] == [BP_Lighter_C]


def test_plain_actor_is_never_scanned():
    ns, calls = _env([_Actor("Actor_1"), _Actor("Actor_2")])
    assert ns["_find_actor"]("Actor") == (None, [])
    assert calls["all"] == []
