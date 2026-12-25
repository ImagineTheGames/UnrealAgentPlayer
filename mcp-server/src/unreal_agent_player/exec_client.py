"""`uap exec --client N`: run the Python with client N's PIE world as the target world [17tm466zztw].

With several PIE clients in ONE editor process there are several game worlds. `uap exec` used to
ignore `--client`, so every script ran with the editor's idea of "the" game world (the FIRST PIE
world, the host's): a 2-client "client reads" test read the host twice and passed. This module
wraps the user's Python in a preamble that, in the editor, picks client N's world by PIE instance
index (the same index `uap input clients` lists), and:

  * defines `UAP_CLIENT` (int) and `UAP_WORLD` (that client's `unreal.World`) for the script;
  * REFUSES a script that calls `get_game_world()` when that getter would answer a different
    world than client N's. unreal's wrapped classes are IMMUTABLE (measured: `cannot set
    'get_game_world' attribute of immutable type 'EditorLevelLibrary'`), so the getter cannot be
    pointed at client N; running the script anyway would read the wrong client and say ok;
  * REFUSES (the script is not run, `ok:false`) when that client does not exist, with the list of
    clients that do. It never falls back to the host.

The preamble reports through marker lines on stdout, which the CLI strips back out
(`parse_client_output`): the caller sees `client: {index, world, ...}` or the refusal, not noise.
No ".py" may appear anywhere in the generated text (UE's ExecuteFile mode reads the first ".py"
as a script path) -- `build_client_code` runs `guard_py_path_trigger` on the result.
"""

from __future__ import annotations

import inspect
import re

from unreal_agent_player.client_world import pick_client_worlds
from unreal_agent_player.exec_callbacks import guard_source
from unreal_agent_player.null_guard import NULL_CRASH_CALLS, check_null_call, guard_null_calls
from unreal_agent_player.safe_picture import uap_picture
from unreal_agent_player.transport import guard_py_path_trigger

MARK_WORLD = "@@UAP_CLIENT_WORLD@@"
MARK_REFUSED = "@@UAP_CLIENT_REFUSED@@"
MARK_NET = "@@UAP_NET_MODE@@"

# Net modes the preamble reports. Anything but STANDALONE means Server RPCs called from this
# Python run LOCALLY (FEditorScriptExecutionGuard -> GAllowActorScriptExecutionInEditor makes
# GetFunctionCallspace answer Local for every RPC), so a multiplayer result from it is false.
NET_STANDALONE = "Standalone"
NET_UNKNOWN = "Unknown"

# The editor-side half. Names are underscore-prefixed so they cannot collide with the user's.
# `__UAP_SEL__` is replaced by the integer client index; `__UAP_USER__` by the user's code literal.
_PREAMBLE = r'''
import re as _uap_re
import unreal as _uap_u

__UAP_GUARD__

__UAP_PICK__

__UAP_SCAN__


__UAP_NULLS__


__UAP_PICTURE__


def _uap_holds_unreal(v, d=0):
    # True for an unreal wrapper (actor, component, world, struct) or a small list/tuple/set/dict
    # holding one, up to 3 levels deep [17tm467hjjq]. Types and callables do not count.
    if type(v).__module__ == "unreal" and not isinstance(v, type) and not callable(v):
        return True
    if d >= 3:
        return False
    if isinstance(v, dict):
        v = list(v.values())
    if isinstance(v, (list, tuple, set, frozenset)):
        return any(_uap_holds_unreal(x, d + 1) for x in list(v)[:500])
    return False


def _uap_collect_now():
    # The run's namespace is usually a reference cycle (a def, or a traceback). Reap it HERE, on
    # the game thread, while the world it touched still exists, instead of leaving it for the full
    # cyclic collect UE runs before the next engine GC [17tm467hjjq].
    try:
        import gc as _uap_gc
        _uap_gc.collect()
    except Exception:
        pass


def _uap_cleanup():
    # Remote exec keeps module globals between calls, and a Python wrapper of a UWorld in them
    # roots that world: a PIE world still referenced after PIE ends is a 'World Memory Leaks'
    # editor crash. Drop every world reference this wrapper made, whatever the script did.
    for _n in [k for k in list(globals()) if k.startswith("_uap_") or k in ("UAP_WORLD", "UAP_CLIENT")]:
        del globals()[_n]


_uap_sel = __UAP_SEL__
_uap_auto = (_uap_sel < 0)
if _uap_auto:
    _uap_sel = 0
_uap_err = None
_uap_world = None
_uap_found = {}
_uap_dups = []
_uap_cands = []
# The live play world's map name. PIE worlds leaked from EARLIER sessions (a World Memory Leak the
# editor has not collected) keep their UEDPIE_<N>_ package prefix; ObjectIterator order is
# arbitrary, so "first wins" answered a dead L_DevTest while the real PIE ran another map
# (2c349d36: client 0 -> L_DevTest, live world Map_PhantomJanitor). Every live client of one
# session runs the same map, so prefer the candidate that shares the editor play world's name.
try:
    _uap_live = _uap_u.get_editor_subsystem(_uap_u.UnrealEditorSubsystem).get_game_world()
    _uap_live_name = _uap_live.get_name() if _uap_live is not None else None
except Exception:
    _uap_live_name = None
_uap_live = None


def _uap_has_ctx(_w):
    """True when _w has a game instance, i.e. it is a WorldContext's play world; False for a
    streamed sublevel's package world (UEDPIE_1_L_AI under L_DevTest: no game instance, no game
    state, no pawns, time 0); None when the probe is unavailable (old unreal build)."""
    try:
        return _uap_u.GameplayStatics.get_game_instance(_w) is not None
    except Exception:
        return None


for _uap_w in _uap_u.ObjectIterator(_uap_u.World):
    try:
        _uap_names = _uap_w.get_name() + "|" + _uap_w.get_outer().get_name()
    except Exception:
        continue
    _uap_m = _uap_re.search(r"UEDPIE_(\d+)_", _uap_names)
    if _uap_m:
        _uap_cands.append({"index": int(_uap_m.group(1)), "name": _uap_w.get_name(),
                           "ctx": _uap_has_ctx(_uap_w), "world": _uap_w})
_uap_found, _uap_dups, _uap_ignored = _uap_pick(_uap_cands, _uap_live_name)
_uap_cands = None
if _uap_auto and not _uap_found:
    # No PIE running: an editor-only script. Nothing to select, run it as written.
    _uap_world = None
elif _uap_sel in _uap_found:
    _uap_world = _uap_found[_uap_sel]
elif not _uap_found:
    _uap_err = ("no PIE world is running, so there is no client %d to target. Start PIE "
                "(uap pie start), or drop --client / unset UAP_CLIENT for an editor-only script."
                % _uap_sel)
else:
    _uap_err = ("there is no client %d. Running the script against a different client than the "
                "one named is the silent wrong answer this refusal exists to stop. Clients right "
                "now: %s.%s" % (_uap_sel, ", ".join(
                    "%d (%s)" % (_k, _uap_found[_k].get_outer().get_name()) for _k in sorted(_uap_found)),
                    (" Streamed sublevel worlds with no game instance were ignored for client(s) %s."
                     % sorted(_uap_ignored)) if _uap_ignored else ""))

def _uap_net_mode(_w):
    """Standalone / ListenServer / DedicatedServer / Client, or Unknown. Runs in the SAME exec as the
    script (no extra game-thread round trip). Tries the world's own getter, then the
    KismetSystemLibrary predicates; every probe is optional because the Python surface varies."""
    try:
        _v = _w.get_net_mode()
        _t = _uap_re.sub(r"[^a-z]", "", str(getattr(_v, "name", _v)).lower())
        for _k, _n in (("standalone", "Standalone"), ("listen", "ListenServer"),
                       ("dedicated", "DedicatedServer"), ("client", "Client")):
            if _k in _t:
                return _n
    except Exception:
        pass
    try:
        _lib = _uap_u.SystemLibrary
        if _lib.is_dedicated_server(_w):
            return "DedicatedServer"
        _srv = _lib.is_server(_w)
        try:
            if _lib.is_standalone(_w):
                return "Standalone"
        except Exception:
            pass
        return "ListenServer" if _srv else "Client"
    except Exception:
        return "Unknown"


_uap_code = __UAP_USER__
if _uap_err is None and _uap_world is not None and "get_game_world" in _uap_code:
    # unreal's wrapped classes are immutable, so get_game_world() CANNOT be pointed at client N:
    # it answers the editor's own play world. If that is not client N's world, running the
    # script would read the wrong client while reporting success.
    try:
        _uap_dflt = _uap_u.get_editor_subsystem(_uap_u.UnrealEditorSubsystem).get_game_world()
    except Exception:
        _uap_dflt = None
    if _uap_dflt is not None and _uap_dflt != _uap_world:
        _uap_err = ("the script calls get_game_world(), which answers the editor's default play "
                    "world (%s), not client %d's (%s). Use the UAP_WORLD global instead: it is "
                    "client %d's world." % (_uap_dflt.get_outer().get_name(), _uap_sel,
                                            _uap_world.get_outer().get_name(), _uap_sel))

if _uap_err is not None:
    print("@@UAP_CLIENT_REFUSED@@ " + _uap_err)
    _uap_cleanup()
else:
    UAP_CLIENT = _uap_sel if _uap_world is not None else None
    UAP_WORLD = _uap_world
    if _uap_world is None:
        print("@@UAP_CLIENT_WORLD@@ -1|none (no PIE world running)")
    else:
        _uap_note = ""
        if _uap_auto:
            _uap_note = " (default: server world; %d PIE world(s) running)" % len(_uap_found)
        if _uap_dups:
            _uap_note += " (duplicate index %s ignored)" % sorted(set(_uap_dups))
        print("@@UAP_CLIENT_WORLD@@ %d|%s%s" % (_uap_sel, _uap_world.get_outer().get_name(), _uap_note))
        _uap_nm = _uap_net_mode(_uap_world)
        if _uap_nm == "Unknown" and len(_uap_found) > 1:
            _uap_nm = "Unknown (multi-client PIE: networked)"
        print("@@UAP_NET_MODE@@ " + _uap_nm)
    try:
        # A PRIVATE namespace per run [17tm466r7xu]: remote exec otherwise runs every script in
        # the one shared console dict, so two scripts saw and overwrote each other's names.
        _uap_ns = __UAP_NS__
        _uap_ns["UAP_CLIENT"] = UAP_CLIENT
        _uap_ns["UAP_WORLD"] = UAP_WORLD
        _uap_ns["__uap_null_check__"] = _uap_check_null
        __UAP_PICTURE_BIND__
        if _uap_ns is not globals():
            for _uap_w in _uap_scan(_uap_code, globals()):
                print("WARNING uap exec: this script reads the global %r through globals(); it is "
                      "defined in the shared console dict (set by an earlier run) but this run is "
                      "isolated, so it will NOT see it and takes its default. Re-run with "
                      "--shared-globals, or set it in this same call." % _uap_w)
        try:
            exec(_uap_null_calls(_uap_code, "<uap exec --client>", _uap_null_table), _uap_ns)
        except NameError as _uap_e:
            _uap_nm = getattr(_uap_e, "name", None)
            if (_uap_ns is not globals() and _uap_nm and not _uap_nm.startswith("_uap_")
                    and _uap_nm in globals() and _uap_nm not in _uap_ns):
                raise NameError("%s (name %r exists in the shared console dict from an earlier run, "
                                "but uap exec / exec-file runs isolated by default: re-run with "
                                "--shared-globals to use it)" % (_uap_e, _uap_nm)) from None
            raise
    finally:
        # Drop the script's UObject/struct wrappers NOW [17tm467hjjq]: a script that defines a
        # function or hits an exception leaves its namespace in a reference cycle, so its actor
        # and component wrappers outlive the run and are only reaped by the full cyclic collect
        # UE triggers before every garbage collection, possibly after PIE moved on.
        if _uap_ns is not globals():
            for _uap_k in [k for k, v in list(_uap_ns.items())
                           if not k.startswith("__") and _uap_holds_unreal(v)]:
                del _uap_ns[_uap_k]
            _uap_ns = None
            _uap_collect_now()
        _uap_cleanup()
'''


def client_index(selector: str) -> int:
    """The PIE instance index a `--client` value names. Raises ValueError for anything else
    (`all` makes no sense for one script: it would run N times against N worlds)."""
    sel = str(selector or "").strip().lower()
    if sel == "all":
        raise ValueError("--client all makes no sense for exec: one script, one world. Name one "
                         "client (--client 0 / 1; `uap input clients` lists them), or run the "
                         "script once per client.")
    if not sel.isdigit():
        raise ValueError(f"--client must be a PIE instance index (0, 1, ...); got {selector!r}. "
                         "`uap input clients` lists the clients.")
    return int(sel)


AUTO = "auto"


_NS_SEED = (
    "{'__name__': '__main__', '__file__': %s, 'unreal': _uap_u, '__builtins__': __builtins__}")


def scan_shared_reads(code, shared):
    """Names `code` reads through globals() (globals().get('X') / .pop('X') / globals()['X'] /
    'X' in globals()) that are defined in `shared`. Best effort; a syntax error answers []."""
    import ast
    try:
        tree = ast.parse(code)
    except Exception:
        return []

    def _is_g(n):
        return (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "globals" and not n.args)

    def _lit(n):
        return n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else None

    found = []
    for n in ast.walk(tree):
        name = None
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr in ("get", "pop", "setdefault") and _is_g(n.func.value) and n.args):
            name = _lit(n.args[0])
        elif isinstance(n, ast.Subscript) and _is_g(n.value):
            name = _lit(n.slice)
        elif (isinstance(n, ast.Compare) and len(n.ops) == 1
                and isinstance(n.ops[0], (ast.In, ast.NotIn)) and _is_g(n.comparators[0])):
            name = _lit(n.left)
        if name and name in shared and not name.startswith("_uap_") and name not in found:
            found.append(name)
    return found


_NULLS_SRC = "\n\n".join((
    "_uap_null_table = " + repr(NULL_CRASH_CALLS),
    inspect.getsource(check_null_call).replace("def check_null_call(", "def _uap_check_null(", 1),
    inspect.getsource(guard_null_calls).replace("def guard_null_calls(", "def _uap_null_calls(", 1)))
# `uap_picture()` is shipped only to a script that names it [17tm467jywx].
_PICTURE_SRC = inspect.getsource(uap_picture).replace("def uap_picture(", "def _uap_picture(", 1)


def _picture(code: str, wanted: bool | None) -> tuple[str, str]:
    """(function source, namespace binding) for the wrapper templates."""
    if not (wanted or "uap_picture" in code):
        return "", "pass"
    return _PICTURE_SRC, '_uap_ns["uap_picture"] = _uap_picture'


_SCAN_SRC = inspect.getsource(scan_shared_reads).replace("def scan_shared_reads(", "def _uap_scan(", 1)

# Wrapper for runs with no client preamble (a -game standalone client, or --client 0 against one).
# Everything lives in a function so the console globals gain no names at all.
_ISOLATE = r'''
def _uap_run_isolated():
    try:
        import unreal as _uap_u
    except Exception:
        _uap_u = None
__UAP_SCAN_INDENTED__
__UAP_NULLS_INDENTED__
__UAP_PICTURE_INDENTED__
    def _uap_holds_unreal(v, d=0):
        # True for an unreal wrapper (actor, component, world, struct) or a small list/tuple/set/dict
        # holding one, up to 3 levels deep [17tm467hjjq]. Types and callables do not count.
        if type(v).__module__ == "unreal" and not isinstance(v, type) and not callable(v):
            return True
        if d >= 3:
            return False
        if isinstance(v, dict):
            v = list(v.values())
        if isinstance(v, (list, tuple, set, frozenset)):
            return any(_uap_holds_unreal(x, d + 1) for x in list(v)[:500])
        return False


    def _uap_collect_now():
        # The run's namespace is usually a reference cycle (a def, or a traceback). Reap it HERE, on
        # the game thread, while the world it touched still exists, instead of leaving it for the full
        # cyclic collect UE runs before the next engine GC [17tm467hjjq].
        try:
            import gc as _uap_gc
            _uap_gc.collect()
        except Exception:
            pass


    _uap_ns = {"__name__": "__main__", "__file__": __UAP_FILE__, "__builtins__": __builtins__,
               "__uap_null_check__": _uap_check_null}
    if _uap_u is not None:
        _uap_ns["unreal"] = _uap_u
    __UAP_PICTURE_BIND__
    for _uap_w in _uap_scan(__UAP_USER__, globals()):
        print("WARNING uap exec: this script reads the global %r through globals(); it is "
              "defined in the shared console dict (set by an earlier run) but this run is "
              "isolated, so it will NOT see it and takes its default. Re-run with "
              "--shared-globals, or set it in this same call." % _uap_w)
    try:
        exec(_uap_null_calls(__UAP_USER__, "<uap exec>", _uap_null_table), _uap_ns)
    except NameError as _uap_e:
        _uap_nm = getattr(_uap_e, "name", None)
        if (_uap_nm and not _uap_nm.startswith("_uap_") and _uap_nm in globals()
                and _uap_nm not in _uap_ns):
            raise NameError("%s (name %r exists in the shared console dict from an earlier run, "
                            "but uap exec / exec-file runs isolated by default: re-run with "
                            "--shared-globals to use it)" % (_uap_e, _uap_nm)) from None
        raise
    finally:
        # Same as the client preamble [17tm467hjjq]: free the script's unreal wrappers by refcount.
        for _uap_k in [k for k, v in list(_uap_ns.items())
                       if not k.startswith("__") and _uap_holds_unreal(v)]:
            del _uap_ns[_uap_k]
        _uap_ns = None
        _uap_collect_now()


try:
    _uap_run_isolated()
finally:
    del _uap_run_isolated
'''


def build_isolated_code(code: str, file_path: str | None = None, shared_globals: bool = False,
                        picture: bool | None = None) -> str:
    """Wrap `code` so it runs in its OWN globals dict [17tm466r7xu].

    UE's remote exec runs every script in one shared console dict (PyConsoleGlobalDict), so
    top-level names, helper defs and imports of one `uap exec` / `exec-file` were visible to, and
    overwritten by, the next (two concurrent scripts crossed each other's `x`). The dict holds
    `__name__` ("__main__", so `if __name__ == "__main__"` blocks still run), `__file__` (the
    script path, or None for inline code) and `unreal`. Nothing persists between calls: a script
    needing state across calls must re-derive it (or keep it in the game, not in Python).
    Callbacks registered by the script keep their namespace alive through their own globals.

    `shared_globals=True` (`--shared-globals`) skips the isolation: the code runs as written in the
    shared console dict, the pre-isolation behaviour. An isolated run that reads a name which only
    the shared dict has says so (NameError hint; a warning for globals().get('X') reads)."""
    if shared_globals:
        return guard_py_path_trigger(code)
    scan, nulls = ("\n".join(("    " + ln) if ln else ln for ln in src.rstrip().splitlines())
                   for src in (_SCAN_SRC, _NULLS_SRC))
    src, bind = _picture(code, picture)
    text = (_ISOLATE.replace("__UAP_SCAN_INDENTED__", scan).replace("__UAP_NULLS_INDENTED__", nulls)
            .replace("__UAP_PICTURE_INDENTED__",
                     "\n".join(("    " + ln) if ln else ln for ln in src.splitlines()))
            .replace("__UAP_PICTURE_BIND__", bind)
            .replace("__UAP_FILE__", repr(file_path)).replace("__UAP_USER__", repr(code)))
    return guard_py_path_trigger(text)


def build_client_code(code: str, selector: str, owner: str = "", file_path: str | None = None,
                      shared_globals: bool = False, picture: bool | None = None) -> str:
    """Wrap `code` so it runs against client `selector`'s PIE world. See the module docstring.

    `selector` AUTO (no --client given) targets the SERVER world (index 0) explicitly when any PIE
    world is running, and runs the script as written when none is; the chosen world is reported
    either way. Before, an unselected exec used whichever world the editor's get_game_world()
    answered, which in a multi-client PIE was the wrong one (CRASH-64FF6CF8)."""
    idx = -1 if str(selector).strip().lower() == AUTO else client_index(selector)
    # Guard first: the user's code is substituted LAST so a marker inside it is never rewritten.
    pick = inspect.getsource(pick_client_worlds).replace("def pick_client_worlds(", "def _uap_pick(", 1)
    src, bind = _picture(code, picture)
    text = (_PREAMBLE.replace("__UAP_GUARD__", guard_source(owner)).replace("__UAP_PICK__", pick)
            .replace("__UAP_SEL__", str(idx)).replace("__UAP_NS__", "globals()" if shared_globals else _NS_SEED % repr(file_path))
            .replace("__UAP_SCAN__", _SCAN_SRC).replace("__UAP_NULLS__", _NULLS_SRC)
            .replace("__UAP_PICTURE__", src).replace("__UAP_PICTURE_BIND__", bind)
            .replace("__UAP_USER__", repr(code)))
    return guard_py_path_trigger(text)


_WORLD_RE = re.compile(re.escape(MARK_WORLD) + r"\s+(-?\d+)\|([^\n]*)")
_REFUSED_RE = re.compile(re.escape(MARK_REFUSED) + r"\s+(.*)")
_NET_RE = re.compile(re.escape(MARK_NET) + r"\s+([^\n]*)")


def net_warning(net_mode: str | None) -> tuple[str, str] | None:
    """(code, text) for a result whose script ran in a networked world, else None.

    None for Standalone and for "no world reported" (an editor-only script). The text says what
    is false about the result and where to go instead."""
    if not net_mode or net_mode == NET_STANDALONE:
        return None
    unknown = net_mode.startswith(NET_UNKNOWN)
    networked = "networked" in net_mode
    if unknown and not networked:
        return ("EXEC_NET_UNKNOWN", (
                "WARNING EXEC_NET_UNKNOWN: could not read the target world's NetMode. If it is a "
                "listen server or client, Python runs on this process only and Server RPCs called "
                "from it execute LOCALLY, so a multiplayer result from it is false. Use `uap input` "
                "/ `uap click`, or `uap exec --defer \"<console cmd>\"`."))
    return ("EXEC_NET_LOCAL", (
            f"WARNING EXEC_NET_LOCAL: target world NetMode is {net_mode}, not Standalone. Python runs "
            "on this process only and Server RPCs called from it execute LOCALLY (never sent over "
            "the wire; NetMulticast runs on the caller only), so any multiplayer result from this "
            "exec is FALSE. Drive networked behaviour with `uap input` / `uap click`, or "
            "`uap exec --defer \"<console cmd>\"` (next tick, outside the Python guard)."))


def parse_client_output(lines: list[str]) -> tuple[list[str], dict | None, str | None]:
    """Split the preamble's marker lines out of the exec output.

    Returns (user_lines, client_info | None, refusal | None). A world marker means the preamble
    ran and picked a world; a refusal means it did not run the script. Neither marker means the
    preamble itself did not run (e.g. a `-game` client without the editor module) -- the caller
    must treat that as NOT having honoured --client."""
    info: dict | None = None
    refusal: str | None = None
    net: str | None = None
    kept: list[str] = []
    for raw in lines:
        # One output entry can hold several lines (print buffers), so scan line by line.
        out_lines = []
        for line in str(raw).splitlines(keepends=True):
            m = _WORLD_RE.search(line)
            if m:
                info = {"index": int(m.group(1)), "world": m.group(2).strip()}
                continue
            nm = _NET_RE.search(line)
            if nm:
                net = nm.group(1).strip()
                continue
            r = _REFUSED_RE.search(line)
            if r:
                refusal = r.group(1).strip()
                continue
            out_lines.append(line)
        text = "".join(out_lines)
        if text.strip() or not str(raw).strip():
            kept.append(text)
    if info is not None and net:
        info["net_mode"] = net
    return kept, info, refusal
