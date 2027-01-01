#!/usr/bin/env python3
"""Guard: a denied approval must not resume as approved.

Self-contained by design. Run it with plain ``python3``::

    cd claudio-backend && python3 tests/test_approval_deny_resume.py

No pytest, no network and no hard dependency on ``google-adk`` / ``fastapi``:
the environment may lack those packages and the backend suite has pre-existing
failures, so this file asserts on the *sources* with ``ast``/text checks and
exits non-zero when any asserted property is missing (it fails closed rather
than turning into a no-op).

Asserted properties
-------------------
(a) ``runs/manager.py``: ``_run_resumed_with_recovery`` rebinds ``state`` after
    ``self._unwrap_checkpoint(state_json)`` with an ``approved`` value derived
    from ``decision == "approve"`` and a ``rejection_reason`` derived from
    ``rejection_message``.
(b) ``engine/adk_engine.py``: the pause decode (``AdkPauseState.from_dict``)
    uses a ``False`` default for ``approved``.
(c) the deny response dict contains ``"confirmed": False`` and nests the reason
    under ``payload``, with no top-level ``reason`` key.
(d) the approve response is still exactly ``{"confirmed": True}``.

When ``claudio_backend.engine.adk_engine`` imports cleanly *from this
worktree*, the pure pause-decode helper is additionally exercised for both
decisions; the response construction is always exercised by executing the real
``if pause.approved:`` block lifted out of the source.

"""
from __future__ import annotations

import ast
import importlib
import sys
import textwrap
from pathlib import Path

HERE = Path(__file__).resolve()
BACKEND = HERE.parents[1]
REPO_ROOT = BACKEND.parent
MANAGER = BACKEND / "src" / "claudio_backend" / "runs" / "manager.py"
ENGINE = BACKEND / "src" / "claudio_backend" / "engine" / "adk_engine.py"

_failures: list[str] = []
_passed = 0


# ---------------------------------------------------------------------------
# tiny assertion helpers
# ---------------------------------------------------------------------------


def check(condition: bool, label: str) -> None:
    """Record one assertion; a False condition makes the run fail closed."""
    global _passed
    if condition:
        _passed += 1
    else:
        _failures.append(label)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _find(tree: ast.AST, kind, name: str):
    for node in ast.walk(tree):
        if isinstance(node, kind) and getattr(node, "name", None) == name:
            return node
    return None


def _dict_keys(node: ast.AST) -> list:
    """Literal string keys of a Dict node ('' marks a ``**spread``)."""
    if not isinstance(node, ast.Dict):
        return []
    return [k.value if isinstance(k, ast.Constant) else "" for k in node.keys]


def _get_call_default(node: ast.AST, key: str):
    """Return ``x.get(key, DEFAULT)``'s DEFAULT constant inside ``node``, else MISSING."""
    missing = object()
    for call in (c for c in ast.walk(node) if isinstance(c, ast.Call)):
        func = call.func
        if not (isinstance(func, ast.Attribute) and func.attr == "get"):
            continue
        if not (call.args and isinstance(call.args[0], ast.Constant)
                and call.args[0].value == key):
            continue
        if len(call.args) >= 2:
            second = call.args[1]
            if isinstance(second, ast.Constant):
                return second.value
        return missing
    return None


# ---------------------------------------------------------------------------
# (a) runs/manager.py: the caller's decision is applied to the unwrapped state
# ---------------------------------------------------------------------------


def check_manager_rebinds_state() -> None:
    tree = _parse(MANAGER)
    fn = _find(tree, (ast.AsyncFunctionDef, ast.FunctionDef),
               "_run_resumed_with_recovery")
    check(fn is not None, "(a) _run_resumed_with_recovery exists")
    if fn is None:
        return

    unwrap = None
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "state" for t in node.targets):
            continue
        value = node.value
        if (isinstance(value, ast.Call)
                and isinstance(value.func, ast.Attribute)
                and value.func.attr == "_unwrap_checkpoint"
                and any(isinstance(a, ast.Name) and a.id == "state_json"
                        for a in value.args)):
            unwrap = node
            break
    check(unwrap is not None,
          "(a) state = self._unwrap_checkpoint(state_json) is present")

    rebind = None
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assign) or unwrap is None:
            continue
        if node.lineno <= unwrap.lineno:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "state" for t in node.targets):
            continue
        if not isinstance(node.value, ast.Dict):
            continue
        if "approved" in _dict_keys(node.value):
            rebind = node
            break

    check(rebind is not None,
          "(a) state is re-bound after the unwrap with an 'approved' key")
    if rebind is None:
        return

    pairs = {k.value: v for k, v in zip(rebind.value.keys, rebind.value.values)
             if isinstance(k, ast.Constant)}
    approved_src = ast.unparse(pairs.get("approved")) if "approved" in pairs else ""
    reason_src = ast.unparse(pairs.get("rejection_reason")) if "rejection_reason" in pairs else ""

    approved_ok = any(
        isinstance(op, ast.Eq)
        and isinstance(pairs["approved"], ast.Compare)
        and isinstance(pairs["approved"].left, ast.Name)
        and pairs["approved"].left.id == "decision"
        and any(isinstance(c, ast.Constant) and c.value == "approve"
                for c in pairs["approved"].comparators)
        for op in pairs["approved"].ops
    ) if "approved" in pairs and isinstance(pairs["approved"], ast.Compare) else False
    check(approved_ok,
          '(a) approved is derived from decision == "approve" '
          f"(got {approved_src!r})")
    check("rejection_message" in reason_src,
          "(a) rejection_reason is derived from rejection_message "
          f"(got {reason_src!r})")


# ---------------------------------------------------------------------------
# (b)(c)(d) engine/adk_engine.py: pause decode + the two response shapes
# ---------------------------------------------------------------------------


def _approval_branch(tree: ast.Module):
    """The ``if pause.approved:`` statement inside ``AdkEngine.resume``."""
    fn = _find(tree, (ast.AsyncFunctionDef, ast.FunctionDef), "resume")
    if fn is None:
        return None
    for node in ast.walk(fn):
        if isinstance(node, ast.If) and ast.unparse(node.test) == "pause.approved":
            return node
    return None


def _response_assign(body: list) -> ast.Dict | None:
    """The ``response``/``response: ...`` dict literal assigned in ``body``."""
    for node in body:
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "response"
                   for t in node.targets):
                return node.value if isinstance(node.value, ast.Dict) else None
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == "response":
                return node.value if isinstance(node.value, ast.Dict) else None
    return None


def check_pause_decode_denies_by_default(tree: ast.Module) -> None:
    cls = _find(tree, ast.ClassDef, "AdkPauseState")
    check(cls is not None, "(b) AdkPauseState exists")
    decode = _find(cls, ast.FunctionDef, "from_dict") if cls else None
    check(decode is not None, "(b) AdkPauseState.from_dict exists")
    if decode is None:
        return
    default = _get_call_default(decode, "approved")
    check(default is False,
          f"(b) pause decode defaults approved to False (got {default!r})")


def check_response_shapes(tree: ast.Module) -> None:
    branch = _approval_branch(tree)
    check(branch is not None, "(c/d) the `if pause.approved:` branch exists")
    if branch is None:
        return

    approve = _response_assign(branch.body)
    check(approve is not None, "(d) the approve branch assigns `response`")
    if approve is not None:
        pairs = {k.value: v for k, v in zip(approve.keys, approve.values)
                 if isinstance(k, ast.Constant)}
        check(set(pairs) == {"confirmed"} and
              isinstance(pairs.get("confirmed"), ast.Constant)
              and pairs["confirmed"].value is True,
              f'(d) approve response is exactly {{"confirmed": True}} '
              f"(got {ast.unparse(approve)})")

    deny_body = branch.orelse
    if len(deny_body) == 1 and isinstance(deny_body[0], ast.If):
        deny_body = deny_body[0].body + deny_body[0].orelse
    deny = _response_assign(deny_body)
    check(deny is not None, "(c) the deny branch assigns `response`")
    if deny is None:
        return
    keys = [k for k in _dict_keys(deny) if k]
    pairs = {k.value: v for k, v in zip(deny.keys, deny.values)
             if isinstance(k, ast.Constant)}
    check("confirmed" in pairs and isinstance(pairs["confirmed"], ast.Constant)
          and pairs["confirmed"].value is False,
          f'(c) deny response contains {{"confirmed": False}} '
          f"(got {ast.unparse(deny)})")
    check("reason" not in keys,
          f"(c) deny response has no top-level 'reason' key (got {keys})")
    payload = pairs.get("payload")
    check(isinstance(payload, ast.Dict) and "reason" in _dict_keys(payload),
          f"(c) deny nests the reason under 'payload' (got {keys})")


# ---------------------------------------------------------------------------
# behavioural: run the real response block out of the source, both decisions
# ---------------------------------------------------------------------------


class _Pause:
    def __init__(self, approved: bool, rejection_reason: str = "") -> None:
        self.approved = approved
        self.rejection_reason = rejection_reason


def exercise_response_block(tree: ast.Module, source: str) -> None:
    branch = _approval_branch(tree)
    if branch is None:
        return
    segment = ast.get_source_segment(source, branch, padded=True)
    if not segment:
        return
    code = textwrap.dedent(segment)

    ns = {"pause": _Pause(True)}
    exec(compile(code, "<adk_engine:approval-branch>", "exec"), ns)
    approved_response = ns.get("response")
    check(approved_response == {"confirmed": True},
          f"(d) executing the approve branch yields {{'confirmed': True}}, "
          f"got {approved_response!r}")

    ns = {"pause": _Pause(False, "not on my machine")}
    exec(compile(code, "<adk_engine:approval-branch>", "exec"), ns)
    denied = ns.get("response")
    check(isinstance(denied, dict) and denied.get("confirmed") is False,
          f"(c) executing the deny branch sets confirmed=False, got {denied!r}")
    check(isinstance(denied, dict) and "reason" not in denied,
          f"(c) executing the deny branch emits no top-level reason, got {denied!r}")
    check(isinstance(denied, dict)
          and isinstance(denied.get("payload"), dict)
          and denied["payload"].get("reason") == "not on my machine",
          f"(c) the rejection text rides inside payload, got {denied!r}")

    ns = {"pause": _Pause(False, "")}
    exec(compile(code, "<adk_engine:approval-branch>", "exec"), ns)
    blank = ns.get("response")
    check(isinstance(blank, dict)
          and isinstance(blank.get("payload"), dict)
          and isinstance(blank["payload"].get("reason"), str)
          and bool(blank["payload"]["reason"]),
          "(c) an empty rejection text still yields a non-empty payload reason, "
          f"got {blank!r}")


# ---------------------------------------------------------------------------
# optional: exercise the real pause-decode helper when it imports cleanly
# ---------------------------------------------------------------------------


def _import_engine_module():
    """Import the *worktree* adk_engine, or None when anything is unavailable.

    ``google.adk`` / ``fastapi`` may be missing, and an unrelated installed copy
    of ``claudio_backend`` may shadow this checkout, so the import is guarded and
    path-pinned. A failure here skips this section silently; the ast checks above
    still decide the verdict.
    """
    try:
        for candidate in (BACKEND / "src", REPO_ROOT / "claudio-core" / "src"):
            path = str(candidate)
            if candidate.is_dir() and path not in sys.path:
                sys.path.insert(0, path)
        module = importlib.import_module("claudio_backend.engine.adk_engine")
        origin = Path(getattr(module, "__file__", "") or "").resolve()
        if not str(origin).startswith(str(BACKEND / "src")):
            return None  # a different checkout answered; not our source
        return module
    except BaseException:
        return None


def exercise_pause_decode_via_import() -> bool:
    module = _import_engine_module()
    if module is None:
        return False
    pause_cls = getattr(module, "AdkPauseState", None)
    if pause_cls is None:
        return False
    base = {
        "kind": "adk_confirmation",
        "confirmation_id": "call-1",
        "original_call_id": "orig-1",
        "tool_name": "run_command",
        "arguments": {"command": "rm -rf /"},
        "hint": "needs approval",
    }
    check(pause_cls.from_dict(dict(base)).approved is False,
          "(b) from_dict: a missing 'approved' key decodes to deny")
    check(pause_cls.from_dict({**base, "approved": True}).approved is True,
          "(b) from_dict: an explicit approval survives")
    denied = pause_cls.from_dict(
        {**base, "approved": False, "rejection_reason": "no, do not touch that"})
    check(denied.approved is False,
          "(b) from_dict: an explicit denial stays denied")
    check(denied.rejection_reason == "no, do not touch that",
          "(b) from_dict: the rejection reason is carried through")
    round_trip = pause_cls.from_json(
        pause_cls.from_dict({**base, "approved": True}).to_json())
    check(round_trip.approved is False,
          "(b) to_json never persists consent, so a round-trip still denies")
    return True


def main() -> int:
    for path in (MANAGER, ENGINE):
        if not path.is_file():
            _failures.append(f"source file not found: {path}")
    if _failures:
        return _report(imported=False)

    manager_tree = _parse(MANAGER)
    engine_source = ENGINE.read_text(encoding="utf-8")
    engine_tree = ast.parse(engine_source, filename=str(ENGINE))

    check_manager_rebinds_state()
    check_pause_decode_denies_by_default(engine_tree)
    check_response_shapes(engine_tree)
    exercise_response_block(engine_tree, engine_source)

    return _report(imported=exercise_pause_decode_via_import())


def _report(imported: bool) -> int:
    if _failures:
        for failure in _failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        print(f"FAIL: {len(_failures)} of "
              f"{len(_failures) + _passed} approval-deny-resume checks failed"
              f"{'' if imported else ' (live pause-decode section skipped)'}",
              file=sys.stderr)
        return 1
    print(f"PASS: {_passed} approval-deny-resume checks passed"
          f"{'' if imported else ' (live pause-decode section skipped)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
