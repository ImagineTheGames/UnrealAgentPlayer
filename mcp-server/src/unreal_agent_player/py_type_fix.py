"""In-memory fix for the engine bug behind the editor's python311 access violations [17tm467hjjq].

Engine bug (PythonScriptPlugin, PyMethodWithClosure.cpp): the type of every BOUND unreal method
(`actor.get_name`, `unreal.SystemLibrary.print_string`) names `PyCFunction_Type` as its base, so
`PyType_Ready` inherits that base's `tp_weaklistoffset` (0x28). The UE object is only 0x28 bytes
long: it has no weak-reference slot. When Python's cyclic collector finds such an object in
unreachable garbage, it reads the 8 bytes AFTER the object as a weakref pointer. Those bytes are
whatever the allocator block held before (seen: the tail of the string "unreal"), so the editor
died in `PyGC_Collect` -- from `gc.collect()`, from an allocation inside a script, or from the
collect UE runs before every engine garbage collection. Seven shared-editor crashes on 2026-12-20
and 12-21 are this one read; all seven dumps hold the same object type.

The cure is to tell Python the truth: this type has no weakref slot, `tp_weaklistoffset = 0`.
`unreal`'s types are immutable from Python, so the field is written through ctypes, once per
editor process, by the identity probe every uap command goes through before its own code runs.
It is written only after the field's address was checked against types whose offset is known, and
it does nothing on an engine that carries the real fix (the slot then lies inside the object).
"""

from __future__ import annotations

# Editor-side source, pasted into the identity probe. Defines `_uap_gc_slot_fix`, which answers a
# short status: "fixed", "not needed", or "skipped: <why>" / "failed: <why>". Never raises.
# 0xD0 = offsetof(PyTypeObject, tp_weaklistoffset) in every 64-bit CPython 3 build so far.
GC_SLOT_FIX_SRC = r'''
def _uap_gc_slot_fix(_t=None):
    try:
        import ctypes, struct
        if _t is None:
            import unreal
            _t = type(unreal.SystemLibrary.get_engine_version)
        if _t.__name__ != "builtin_function_or_method_with_closure":
            return "skipped: unexpected type " + _t.__name__
        off = _t.__weakrefoffset__
        if off <= 0 or off + 8 <= _t.__basicsize__:
            return "not needed"
        if struct.calcsize("P") != 8:
            return "skipped: not a 64-bit Python"
        slot = lambda t: ctypes.c_ssize_t.from_address(id(t) + 0xD0)
        for known in (set, type, type(slot), _t):
            if slot(known).value != known.__weakrefoffset__:
                return "skipped: unknown type layout"
        slot(_t).value = 0
        return "fixed" if _t.__weakrefoffset__ == 0 else "failed: the write did not take"
    except Exception as exc:
        return "failed: " + type(exc).__name__
'''
