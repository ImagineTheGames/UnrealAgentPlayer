"""Refuse the material-expression delete that kills the SHARED editor [17tm466fyvr].

`MaterialEditingLibrary.delete_material_expression()` from editor Python died on
`Assertion failed: !IsRooted()` in `MarkAsGarbage` (called from execDeleteMaterialExpression). It is a
C++ check, so Python cannot catch it. Refused with no override. `..._in_function` is refused too: the
engine code ends in the same unconditional MarkAsGarbage.

`delete_all_material_expressions` is NOT refused: the project's material builders rely on it.
"""

from __future__ import annotations

import ast
import re

_NAMES = frozenset({
    "delete_material_expression", "delete_material_expression_in_function",
    "DeleteMaterialExpression", "DeleteMaterialExpressionInFunction",
})
# Only for text that does not parse (several included files joined together).
_CALL_RE = re.compile(r"\b(" + "|".join(sorted(_NAMES, key=len, reverse=True)) + r")\s*\(")


def _used_name(code: str) -> str | None:
    """The banned name `code` uses, or None. Parsed, so comments and docstrings that merely warn
    against the call do not count; an alias (`f = mel.delete_material_expression`) and a getattr /
    call_method string do."""
    if not any(name in code for name in _NAMES):
        return None
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        m = _CALL_RE.search(code)
        return m.group(1) if m else None
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            name = node.attr
        elif isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, ast.Constant):
            name = node.value
        else:
            continue
        if isinstance(name, str) and name in _NAMES:
            return name
    return None


def delete_expression_refusal(*sources: str) -> str | None:
    """The refusal for the first of `sources` that deletes a material expression, or None."""
    for src in sources:
        name = _used_name(src or "")
        if name:
            return (f"refusing: this Python calls `{name}`. It can kill the SHARED editor "
                    "(Assertion failed: !IsRooted(), ClickUp 17tm466fyvr) and Python cannot catch "
                    "it. Do not delete the node: reconnect the material outputs "
                    "(connect_material_property / connect_material_expressions) and leave the old "
                    "nodes unconnected. Unconnected nodes are not compiled and cost nothing. "
                    "The script was NOT run.")
    return None
