"""Regression test for the phase-c late-binding closure bug.

Background: in `services/decoration.py`, the SWR revalidation closures
look like:

    def _refresh(_cache=ct_cache, _key=ct_key, _table=cell_type_table, _mv=mat_version):
        fresh = _fetch_cell_type_table(client_factory(), _table, _mv)
        _cache.set(_key, fresh)

The default-arg captures pin the values at function-definition time. Without
them, Python's late binding causes every closure in the same scope to read
the *current* values of `ct_cache` / `ct_key` / etc. — so when the outer
scope reassigns those (e.g. processing a different decoration table next
loop iteration), all already-submitted closures suddenly see the new state
and write to the wrong cache.

This test does NOT exercise the production code directly. It freezes the
binding pattern as a property test: a future refactor that drops the
default-arg capture must fail this test.
"""

from __future__ import annotations


def _make_late_bound_closures():
    """Builder that exhibits the BUG: closures bind by name, not by value.

    Every closure in `closures` will read the latest `value` in the loop's
    scope at call time, not the value at the iteration when it was created.
    """
    closures = []
    value = None
    for v in [1, 2, 3]:
        value = v

        def _f():
            return value
        closures.append(_f)
    return closures


def _make_default_arg_closures():
    """Builder that follows the rule: each closure default-arg-captures
    its own copy of `value`. This is the correct pattern."""
    closures = []
    for v in [1, 2, 3]:
        def _f(_value=v):
            return _value
        closures.append(_f)
    return closures


def test_late_binding_fails_as_expected():
    # Sanity: the bug exists. If this test ever fails, Python has
    # changed semantics and the rest of the file needs revisiting.
    closures = _make_late_bound_closures()
    assert [c() for c in closures] == [3, 3, 3]


def test_default_arg_capture_isolates_each_closure():
    # The actual property under test: each closure remembers its own
    # iteration's value. This is what the production revalidation
    # closures rely on.
    closures = _make_default_arg_closures()
    assert [c() for c in closures] == [1, 2, 3]


# `_refresh_soma` / `_refresh_table` live in `lookup_decorations`;
# `_refresh_snapshot` in `snapshot_decorations` (the table-browser reader).
# All three sit inside loops over tables, so all three must value-capture.
_REVALIDATION_CLOSURES = ("_refresh_soma", "_refresh_table", "_refresh_snapshot")

# The names each closure captures *today*. This is a floor, not the
# assertion: `test_decoration_revalidation_closures_capture_everything`
# derives the real requirement from the closure body, so adding a capture
# needs no edit here. What this floor catches is the opposite mistake —
# a refactor that hoists one of these values out of the closure and back
# into the enclosing scope, which the structural check alone cannot see
# because the body would no longer reference the name at all.
_EXPECTED_CAPTURES: dict[str, frozenset[str]] = {
    "_refresh_soma": frozenset({"_service", "_cf", "_table", "_mv", "_col", "_ds"}),
    "_refresh_table": frozenset({"_service", "_cf", "_table", "_mv", "_ds"}),
    "_refresh_snapshot": frozenset({"_service", "_cf", "_table", "_mv", "_ds"}),
}


def _closure_defs():
    """`{name: ast.FunctionDef}` for the revalidation closures in
    `services/decoration.py`, parsed from source."""
    import ast
    import inspect

    from cave_data_viewer.api.services import decoration

    tree = ast.parse(inspect.getsource(decoration))
    found = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name in _REVALIDATION_CLOSURES
    }
    missing = set(_REVALIDATION_CLOSURES) - set(found)
    assert not missing, (
        f"revalidation closures {sorted(missing)} not found in decoration.py. "
        "If they were renamed, rename them here too — the guard is meant to "
        "be re-affirmed on every rename, not silently skipped."
    )
    return found


def _default_arg_names(node) -> set[str]:
    """Parameter names that carry a default — i.e. the value-captured set.
    A parameter without a default is not a capture; it's an argument the
    executor would have to supply, which it never does."""
    args = node.args.posonlyargs + node.args.args
    defaults = node.args.defaults
    with_defaults = args[len(args) - len(defaults):] if defaults else []
    kwonly = [
        a
        for a, d in zip(node.args.kwonlyargs, node.args.kw_defaults)
        if d is not None
    ]
    return {a.arg for a in with_defaults + kwonly}


def _free_names(node) -> set[str]:
    """Names the closure body *reads* without binding them itself.

    Anything left after subtracting the body's own bindings (assignments,
    `with ... as`, comprehension targets, ...) and Python's builtins must
    come from the enclosing scope — which is exactly the set that has to
    be default-arg-captured.
    """
    import ast
    import builtins

    bound: set[str] = set()
    read: set[str] = set()
    for child in node.body:
        for sub in ast.walk(child):
            if isinstance(sub, ast.Name):
                if isinstance(sub.ctx, ast.Load):
                    read.add(sub.id)
                else:
                    bound.add(sub.id)
            elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(sub.name)
            elif isinstance(sub, ast.ExceptHandler) and sub.name:
                bound.add(sub.name)
            elif isinstance(sub, (ast.Import, ast.ImportFrom)):
                for alias in sub.names:
                    bound.add((alias.asname or alias.name).split(".")[0])
    return read - bound - set(dir(builtins))


def test_decoration_revalidation_closures_capture_everything():
    """Lint-style guard: the production refresh closures in
    `services/decoration.py` must default-arg-capture EVERY variable they
    reference. Drop one and this test fails — re-read CLAUDE.md before
    "cleaning up" the signature.

    `_refresh_soma` / `_refresh_table` live inside loops in
    `lookup_decorations`; `_table=tbl` in particular pins the loop
    variable — referencing it free would let a later iteration's `tbl`
    poison every already-submitted closure. The check is structural (AST,
    not string matching) so it keeps holding as the closures grow new
    captures.
    """
    for name, node in _closure_defs().items():
        captured = _default_arg_names(node)
        uncaptured = _free_names(node) - captured
        assert not uncaptured, (
            f"Closure {name!r} in decoration.py reads {sorted(uncaptured)} "
            "from the enclosing scope without default-arg-capturing them. "
            "Add `_<name>=<value>` parameters — without them the "
            "late-binding bug from phase-c regresses (CLAUDE.md, "
            "'late-binding closure bug')."
        )


def test_decoration_revalidation_closures_keep_known_captures():
    """The captures each closure is known to need are still captures, not
    values hoisted back into the enclosing scope. See
    `_EXPECTED_CAPTURES` for why this floor exists alongside the
    structural check."""
    for name, node in _closure_defs().items():
        captured = _default_arg_names(node)
        expected = _EXPECTED_CAPTURES[name]
        assert expected <= captured, (
            f"Closure {name!r} in decoration.py no longer default-arg-captures "
            f"{sorted(expected - captured)}. If that value genuinely moved out "
            "of the closure, update _EXPECTED_CAPTURES deliberately — "
            "see CLAUDE.md 'late-binding closure bug'."
        )
