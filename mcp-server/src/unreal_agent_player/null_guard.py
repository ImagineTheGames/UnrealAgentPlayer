"""Turn known null-argument editor crashes into a Python error [17tm467hj66].

Some editor library calls dereference their argument without a null check, so passing None kills
the SHARED editor instead of raising:

  * `MaterialEditingLibrary.get_material_expression_input_names(None)` (and `..._input_types`):
    crashes 9C1BC79C and 4F36022B, 2026-12-16. Both scripts got None from an asset duplicate or
    load that the editor had refused because PIE was running.
  * `Exporter.run_asset_export_task(task)` with `task.object` unset: crash DA31C8FE, 2026-12-17.

A text check cannot see that a variable is None, and unreal's classes are immutable so the method
cannot be wrapped. The script's calls to these methods are therefore rewritten, by name, to go
through `check_null_call` below, which raises ValueError (script stops, editor lives) or makes the
call unchanged. Line numbers in tracebacks do not move.
"""

from __future__ import annotations

# Method name -> what is checked: "arg0" = first argument, "task"/"tasks" = the task's `object`.
NULL_CRASH_CALLS = {
    "get_material_expression_input_names": "arg0",
    "get_material_expression_input_types": "arg0",
    "run_asset_export_task": "task",
    "run_asset_export_tasks": "tasks",
}


def check_null_call(kind, name, fn, *args, **kwargs):
    """Make the call, or raise ValueError when its argument is the None the engine dies on."""
    first = args[0] if args else next(iter(kwargs.values()), None)
    bad = first is None
    if not bad and kind in ("task", "tasks"):
        for task in ([first] if kind == "task" else first):
            if task is None or task.get_editor_property("object") is None:
                bad = True
    if bad:
        raise ValueError(
            "uap refused " + name + "(): its " + ("argument" if kind == "arg0" else "task's object")
            + " is None, and the engine does not check for that: it would crash the shared editor. "
            "An earlier load, duplicate or create returned None (asset calls are refused while PIE "
            "runs, and a wrong path loads nothing). Check that result first.")
    return fn(*args, **kwargs)


def guard_null_calls(code, filename, table):
    """`code` compiled with every `<x>.<method in table>(...)` sent through `__uap_null_check__`."""
    import ast
    if not any(name in code for name in table):
        return compile(code, filename, "exec")

    class _Rewrite(ast.NodeTransformer):
        def visit_Call(self, node):
            self.generic_visit(node)
            name = getattr(node.func, "attr", None)
            if name not in table:
                return node
            lead = [ast.Constant(table[name]), ast.Constant(name), node.func]
            new = ast.Call(ast.Name("__uap_null_check__", ast.Load()), lead + node.args, node.keywords)
            return ast.copy_location(new, node)

    return compile(ast.fix_missing_locations(_Rewrite().visit(ast.parse(code, filename))), filename, "exec")
