"""Refuse a render target readback that can assert the SHARED editor [17tm467jywx].

`RenderingLibrary.export_render_target` / `read_render_target*` on a target whose texture format does
not match its pixel format asserts in FD3D12DynamicRHI::RHIReadSurfaceData
(D3D12RenderTarget.cpp:657, CRASH-BE9003BB: a script exported the LIV camera's own target). Python
cannot catch it, and the format cannot be checked from the CLI, so the rule is about provenance:
a script may only read a target that the SAME file created with `create_render_target2d` in
RTF_RGBA8 or RTF_RGBA16F (the engine default). Anything the script merely found is refused.

Static (ast) on the source about to run: no editor round trip.
"""

from __future__ import annotations

import ast
import re

_SNAKE = ("export_render_target", "read_render_target", "read_render_target_pixel",
          "read_render_target_uv", "read_render_target_raw", "read_render_target_raw_pixel",
          "read_render_target_raw_pixel_area", "read_render_target_raw_uv",
          "read_render_target_raw_uv_area")
_CAMEL = tuple("".join(w.upper() if w == "uv" else w.title() for w in n.split("_")) for n in _SNAKE)
_READS = frozenset(_SNAKE)
_NAMES = frozenset(_SNAKE + _CAMEL)
_ANY_RE = re.compile(r"\b(?:" + "|".join(sorted(_NAMES, key=len, reverse=True)) + r")\b")
_FORMATS = frozenset(("RTF_RGBA8", "RTF_RGBA16F"))
_FORMAT_PROPS = frozenset(("render_target_format", "override_format", "RenderTargetFormat",
                           "OverrideFormat"))


def _key(node: ast.AST) -> str | None:
    """`rt` -> "rt", `self.rt` -> "self.rt", anything else (call, subscript) -> None."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _bindings(tree: ast.AST) -> dict[str, list[ast.AST | None]]:
    """Every value each name / dotted name is bound to. None = bound to something unreadable
    (parameter, loop target, unpacking, import ...)."""
    out: dict[str, list[ast.AST | None]] = {}

    def add(target: ast.AST, value: ast.AST | None) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            for el in target.elts:
                add(el, None)
        elif isinstance(target, ast.Starred):
            add(target.value, None)
        else:
            key = _key(target)
            if key:
                out.setdefault(key, []).append(value)

    for n in ast.walk(tree):
        if isinstance(n, ast.Assign):
            for t in n.targets:
                add(t, n.value)
        elif isinstance(n, (ast.AnnAssign, ast.NamedExpr)):
            if n.value is not None:
                add(n.target, n.value)
        elif isinstance(n, (ast.AugAssign, ast.For, ast.AsyncFor, ast.comprehension)):
            add(n.target, None)
        elif isinstance(n, ast.withitem) and n.optional_vars is not None:
            add(n.optional_vars, None)
        elif isinstance(n, ast.arg):
            out.setdefault(n.arg, []).append(None)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                out.setdefault(a.asname or a.name.split(".")[0], []).append(None)
    return out


def _format_ok(node: ast.AST | None, binds: dict, seen: frozenset = frozenset()) -> bool:
    if isinstance(node, ast.IfExp):
        return _format_ok(node.body, binds, seen) and _format_ok(node.orelse, binds, seen)
    if isinstance(node, ast.Attribute) and node.attr in _FORMATS:
        return True
    key = _key(node) if node is not None else None
    if not key or key in seen or not binds.get(key):
        return False
    return all(_format_ok(v, binds, seen | {key}) for v in binds[key])


def _creates_plain_target(call: ast.Call, binds: dict) -> bool:
    if not (isinstance(call.func, ast.Attribute) and call.func.attr == "create_render_target2d"):
        return False
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return False
    fmt = call.args[3] if len(call.args) > 3 else None
    fmt = next((k.value for k in call.keywords if k.arg == "format"), fmt)
    return fmt is None or _format_ok(fmt, binds)     # omitted = engine default RTF_RGBA16f


def _reformatted(tree: ast.AST) -> set[str]:
    """Targets whose format the script changes after creating them."""
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            attr = n.func.attr
            strings = {c.value for a in n.args for c in ast.walk(a)
                       if isinstance(c, ast.Constant) and isinstance(c.value, str)}
            if attr.startswith("init_") or (attr.startswith("set_editor_propert")
                                            and strings & _FORMAT_PROPS):
                out.add(_key(n.func.value) or "")
        elif (isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store)
                and n.attr in _FORMAT_PROPS):
            out.add(_key(n.value) or "")
    return out


def _own_target(key: str | None, binds: dict, reformatted: set[str]) -> bool:
    if not key or key in reformatted or not binds.get(key):
        return False
    created = False
    for value in binds[key]:
        if isinstance(value, ast.Constant) and value.value is None:
            continue
        if not (isinstance(value, ast.Call) and _creates_plain_target(value, binds)):
            return False
        created = True
    return created


def _bad_read(source: str) -> tuple[str, str] | None:
    """(function, what it reads) for the first readback in `source` that is not provably on the
    file's own plain target."""
    hit = _ANY_RE.search(source)
    if not hit:
        return None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return hit.group(0), "a script that does not parse"
    binds = _bindings(tree)
    reformatted = _reformatted(tree)
    called: set[int] = set()
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr in _READS):
            continue
        called.add(id(n.func))
        rt = n.args[1] if len(n.args) > 1 else None
        rt = next((k.value for k in n.keywords if k.arg == "texture_render_target"), rt)
        if rt is None or not _own_target(_key(rt), binds, reformatted):
            return n.func.attr, ast.unparse(rt) if rt is not None else "an unnamed argument"
    for n in ast.walk(tree):
        # An alias (`f = lib.export_render_target`), getattr / call_method by name.
        if isinstance(n, ast.Attribute) and n.attr in _READS and id(n) not in called:
            return n.attr, "an alias of the function"
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in _NAMES:
            return n.value, "a call by name"
    return None


def render_target_read_refusal(*sources: str) -> str | None:
    """The refusal for Python that reads back a render target it did not create, or None. Each
    source is one file (the script, and every local file it pulls in)."""
    for source in sources:
        bad = _bad_read(source or "")
        if not bad:
            continue
        fn, what = bad
        return (f"refusing: `{fn}` on {what}. A script may only read back a render target that the "
                "same file created with `create_render_target2d` in RTF_RGBA8 or RTF_RGBA16F. "
                "Reading any other target can assert the SHARED editor in RHIReadSurfaceData "
                "(D3D12RenderTarget.cpp:657, 17tm467jywx). Safe way: `uap_picture(<camera, render "
                "target or (location, rotation)>, r'<absolute>.png')`, built into uap exec / "
                "exec-file. It captures or draw-copies into its own target. Or create your own "
                "target, point your own scene capture at it (or draw onto it), and read that. "
                "The script was NOT run.")
    return None
