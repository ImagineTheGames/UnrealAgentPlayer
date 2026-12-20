"""Asset rename that cannot lie [ClickUp 17tm466g81p].

Renaming an asset that a class default object references makes the engine raise an OkCancel
modal (AssetRenameManager.cpp, FMessageDialog::Open with a hardcoded Cancel default, not gated
by bWithDialog). Under `uap exec` the Python unattended scope auto-answers Cancel, so
`rename_assets` returns False and nothing moves, yet the exec itself succeeds: `ok:true` on a
no-op. No uap verb can answer that Slate modal (OS clicks are banned), so the contract here is
to never trust the call and to read the state back instead.

`build_rename_code` makes a script that checks the before state, renames, then reads the after
state and prints one marker line. `rename_body` turns that line into a result whose `ok` is true
only when the old path is gone and the new one exists."""

from __future__ import annotations

import json
import os
import re

MARKER = "UAP_ASSET_RENAME:"

# Raw `rename_assets(` / `rename_asset(` in `uap exec`: result is unverifiable, refuse.
EXEC_RENAME_RE = re.compile(r"\.\s*rename_assets?(?:_with_dialog)?\s*\(|\bAssetRenameData\s*\(")
EXEC_RENAME_OVERRIDE_ENV = "UAP_EXEC_RENAME"


def exec_rename_refusal(code: str) -> str | None:
    if os.environ.get(EXEC_RENAME_OVERRIDE_ENV) == "1":
        return None
    if not EXEC_RENAME_RE.search(code or ""):
        return None
    return ("refusing: asset rename from `uap exec`. If a class default object references the asset "
            "the engine raises an OkCancel modal that the Python unattended scope auto-cancels: "
            "`rename_assets` returns False, nothing moves, and exec still reports ok:true. Use "
            "`uap asset rename <old> <new>`, which reads the state back and fails loudly. "
            f"Override at your own risk: {EXEC_RENAME_OVERRIDE_ENV}=1. The script was NOT run.")


def build_rename_code(old: str, new: str) -> str:
    """Python run inside the editor. Prints exactly one `MARKER{json}` line."""
    return f"""
import json, unreal
_old, _new = {old!r}, {new!r}
_r = {{"old": _old, "new": _new}}
_lib = unreal.EditorAssetLibrary
try:
    _r["old_existed"] = bool(_lib.does_asset_exist(_old))
    _r["new_existed"] = bool(_lib.does_asset_exist(_new))
    if _r["old_existed"] and not _r["new_existed"]:
        _r["call_result"] = _lib.rename_asset(_old, _new)
    _r["old_exists"] = bool(_lib.does_asset_exist(_old))
    _r["new_exists"] = bool(_lib.does_asset_exist(_new))
except Exception as _e:
    _r["exception"] = str(_e)
print({MARKER!r} + json.dumps(_r))
"""


def parse_marker(lines) -> dict | None:
    for line in reversed(list(lines or [])):
        text = str(line)
        i = text.find(MARKER)
        if i >= 0:
            try:
                return json.loads(text[i + len(MARKER):].strip())
            except json.JSONDecodeError:
                return None
    return None


def rename_body(info: dict | None) -> dict:
    """Verdict from the read-back. ok only when old is gone AND new exists."""
    if info is None:
        return {"ok": False, "renamed": False,
                "error": "rename script reported nothing (no read-back); state unknown, do not "
                         "assume the asset moved."}
    body = {k: info.get(k) for k in ("old", "new", "old_existed", "new_existed", "call_result",
                                     "old_exists", "new_exists")}
    if info.get("exception"):
        body.update(ok=False, renamed=False, error=f"rename raised: {info['exception']}")
    elif not info.get("old_existed"):
        body.update(ok=False, renamed=False, error=f"source asset does not exist: {info.get('old')}")
    elif info.get("new_existed"):
        body.update(ok=False, renamed=False, error=f"target already exists: {info.get('new')}")
    elif info.get("old_exists") or not info.get("new_exists"):
        body.update(ok=False, renamed=False, error=(
            "rename did NOT happen (old path still there or new path missing). Likely cause: the "
            "asset is referenced by a class default object and the engine OkCancel modal was "
            "auto-cancelled in the unattended scope. Nothing moved."))
    else:
        body.update(ok=True, renamed=True)
    return body
