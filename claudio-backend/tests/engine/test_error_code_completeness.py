"""Every error code the engine actually emits is classified in the taxonomy.

``claudio_backend.engine.error_taxonomy`` is the single definition of
code -> retryability, and it deliberately has no implicit default: an unknown
code raises :class:`~claudio_backend.engine.error_taxonomy.UnknownEngineErrorCode`
rather than inheriting a retryability. That only protects a *runtime* caller,
though. Nothing in the table proves the table is **complete**: a new emitter
(``raise EngineError("new_code", ...)`` in an adapter, a new branch in the ADK
classifier, a fresh ``"code": "..."`` in a ``run_failed`` payload) would compile,
ship, and then be answered at runtime by the "unknown code is never retried"
fallback in :func:`retryability_for_emitted_code` -- an implicit retryability
decided by absence, which is exactly what the taxonomy exists to forbid.

This test closes that gap by scanning the engine source tree itself:

1. an AST scan of ``claudio-backend/src/claudio_backend/engine/`` enumerates the
   codes the engine really emits (``EngineError(...)`` / ``error_detail(...)`` /
   ``*_failed(...)`` payloads, ``"code"``/``"error_code"`` dict entries,
   ``code = "..."`` classifier branches, and literal taxonomy lookups);
2. the enumerated set is asserted non-empty (with a floor), so a scanner that
   silently stops matching -- a renamed emitter, a moved directory -- fails
   loudly instead of passing vacuously;
3. every emitted code must be present in ``ERROR_RETRYABILITY`` with an
   *explicit* ``Retryability`` (exactly TRANSIENT or PERMANENT: never ``None``,
   never a bare string, never a third "unknown"-style member, and never a value
   the resolvers disagree with).

On failure the offending codes are printed and named in the assertion message.
"""
from __future__ import annotations

import ast
import inspect
import sys
from pathlib import Path

# Same bootstrap ``tests/engine/test_error_taxonomy.py`` performs: this directory
# is collected before the ``tests/`` modules, so mirror the source-tree sys.path
# setup to keep import order harmless for the rest of the session.
_REPO_ROOT = Path(__file__).resolve().parents[3]
for _extra in (_REPO_ROOT / "src", _REPO_ROOT / "claudio-core" / "src"):
    if _extra.is_dir() and str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from claudio_backend.engine import error_taxonomy as tax  # noqa: E402

#: The module that *defines* the table is not an emitter; scanning it would let
#: the taxonomy vouch for itself.
_TAXONOMY_MODULE = "error_taxonomy.py"

#: The two classifications the taxonomy recognises, as declared values.
_EXPLICIT_RETRYABILITIES = ("transient", "permanent")

#: Floor for the scan. The engine emits far more codes than this today; the
#: assertion exists so a scanner regression (or an emptied source tree) cannot
#: satisfy the test by enumerating nothing.
_MIN_EXPECTED_CODES = 8


def _engine_source_dir() -> Path:
    """``claudio-backend/src/claudio_backend/engine/`` as resolved from the package.

    Derived from the imported module rather than a hardcoded relative path, so
    the scan follows the tree the tests actually exercise. The name and a known
    member are asserted so a wrong directory cannot pass the scan vacuously.
    """
    src = inspect.getsourcefile(tax)
    assert src, f"no source file for {tax!r}"
    engine_dir = Path(src).resolve().parent
    assert engine_dir.is_dir(), f"engine source directory not found: {engine_dir}"
    assert engine_dir.name == "engine", f"unexpected engine directory: {engine_dir}"
    for required in ("adk_engine.py", "factory.py", _TAXONOMY_MODULE):
        assert (engine_dir / required).is_file(), (
            f"engine source directory {engine_dir} is missing {required}; "
            "the emitted-code scan would be scanning the wrong tree"
        )
    return engine_dir


def _value_branch_literals(node: ast.AST) -> list[str]:
    """String literals that are *values* of an expression, never its condition.

    ``code = "engine_error" if "timeout" in msg else "engine_config_error"``
    emits two codes; the ``"timeout"`` substring belongs to the test, not to the
    engine, so :class:`ast.IfExp` is walked through ``body``/``orelse`` only.
    Anything that is not a literal branch (a ``.get("code")`` read, a call)
    contributes nothing.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):
        return _value_branch_literals(node.body) + _value_branch_literals(node.orelse)
    return []


def _callee_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def emitted_error_codes(engine_dir: Path | None = None) -> dict[str, list[str]]:
    """Every engine error code the source tree emits, with its ``file:line`` sites.

    Recognised emission shapes (all read off the AST, so wrapped multi-line calls
    count):

    * ``raise EngineError("code", ...)`` and ``EngineError(code="code")``;
    * ``error_detail("code", ...)`` -- the shared ``run_failed`` payload builder;
    * ``self._failed(request, "code", msg)`` / ``_failed(run_id, "code", msg)``
      and any ``*_failed`` emitter, whose code is the second positional;
    * ``{"code": "code"}`` / ``{"error_code": "code"}`` payload entries;
    * ``code = "code"`` / ``code = "a" if cond else "b"`` classifier branches;
    * literal taxonomy lookups (``is_retryable("code")`` and friends), which are
      a code constant just as much as an emission is.
    """
    engine_dir = engine_dir or _engine_source_dir()
    found: dict[str, list[str]] = {}

    def add(code: str, where: str) -> None:
        found.setdefault(code, []).append(where)

    def literal(node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return None

    sources = sorted(p for p in engine_dir.rglob("*.py") if p.name != _TAXONOMY_MODULE)
    assert sources, f"no Python sources found under {engine_dir}"

    for path in sources:
        rel = path.relative_to(engine_dir).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _callee_name(node.func)
                if name in ("EngineError", "error_detail"):
                    code_idx = 0
                elif name is not None and name.endswith("_failed"):
                    code_idx = 1
                else:
                    code_idx = None
                if code_idx is not None:
                    if len(node.args) > code_idx:
                        code = literal(node.args[code_idx])
                        if code:
                            add(code, f"{rel}:{node.lineno}:{name}")
                    for kw in node.keywords:
                        if kw.arg in ("code", "error_code"):
                            code = literal(kw.value)
                            if code:
                                add(code, f"{rel}:{node.lineno}:{name}={kw.arg}")
                elif name in ("taxonomy_for", "is_retryable", "is_transient",
                              "is_permanent", "retry_hint"):
                    if node.args:
                        code = literal(node.args[0])
                        if code:
                            add(code, f"{rel}:{node.lineno}:{name}()")
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value in ("code", "error_code"):
                        code = literal(value)
                        if code:
                            add(code, f"{rel}:{node.lineno}:dict[{key.value}]")
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
                if node.value is None:
                    continue
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in ("code", "error_code"):
                        for code in _value_branch_literals(node.value):
                            add(code, f"{rel}:{node.lineno}:assign")
    return found


def _retryability_of(row: tax.ErrorTaxonomy) -> object:
    return getattr(row, "retryability", None)


def test_every_emitted_error_code_has_explicit_retryability() -> None:
    """Each code the engine emits is in the shared taxonomy with an explicit value."""
    engine_dir = _engine_source_dir()
    emitted = emitted_error_codes(engine_dir)
    codes = set(emitted)

    # 2. the scan itself is meaningful -- a broken scanner must not pass vacuously.
    assert codes, (
        f"the emitted-code scan found no error codes under {engine_dir}; the "
        "scanner or the engine layout is broken, so completeness is unproven"
    )
    assert len(codes) >= _MIN_EXPECTED_CODES, (
        f"the emitted-code scan found only {sorted(codes)} under {engine_dir}; "
        f"expected at least {_MIN_EXPECTED_CODES} codes, so the scanner is "
        "silently missing emission sites"
    )
    assert all(site for code in codes for site in emitted[code]), (
        "every enumerated code must carry at least one file:line emission site"
    )

    table = tax.ERROR_RETRYABILITY
    assert table, "the retryability table must not be empty"

    # 3a. every emitted code is in the shared taxonomy at all.
    unmapped = sorted(codes - set(table))
    if unmapped:
        print("Emitted engine error codes missing from the shared taxonomy:")
        for code in unmapped:
            print(f"  {code}  <- {', '.join(sorted(set(emitted[code])))}")
    assert not unmapped, (
        f"engine error codes emitted but absent from ERROR_RETRYABILITY "
        f"(add a row to error_taxonomy.py): {unmapped}"
    )

    # 3b. ...and each carries an explicit transient/permanent value, not an
    # implicit/unknown fallback.
    offenders: list[str] = []
    for code in sorted(codes):
        row = table[code]
        if row.code != code:
            offenders.append(f"{code}: row declares code {row.code!r}")
            continue
        retryability = _retryability_of(row)
        if not isinstance(retryability, tax.Retryability):
            offenders.append(
                f"{code}: retryability {retryability!r} is not a Retryability "
                "(implicit/unknown fallback)"
            )
            continue
        if retryability not in (tax.Retryability.TRANSIENT, tax.Retryability.PERMANENT):
            offenders.append(
                f"{code}: retryability {retryability!r} is neither transient nor "
                "permanent (implicit/unknown fallback)"
            )
            continue
        if str(getattr(retryability, "value", retryability)) not in _EXPLICIT_RETRYABILITIES:
            offenders.append(
                f"{code}: retryability value {retryability!r} is not an explicit "
                "transient/permanent classification"
            )
            continue
        if not str(row.retry_hint or "").strip():
            offenders.append(f"{code}: no retry hint")
            continue
        # The row's own answer and the resolvers must agree, so no consumer can
        # reach an implicit default through a different accessor.
        expected = retryability is tax.Retryability.TRANSIENT
        if bool(row.retryable) is not expected:
            offenders.append(
                f"{code}: row.retryable={row.retryable!r} contradicts "
                f"{retryability.value!r}"
            )
            continue
        if tax.is_retryable(code) is not expected:
            offenders.append(
                f"{code}: taxonomy.is_retryable()={tax.is_retryable(code)!r} "
                f"contradicts {retryability.value!r}"
            )
            continue
        if tax.retryability_for_emitted_code(code) is not expected:
            offenders.append(
                f"{code}: taxonomy.retryability_for_emitted_code()="
                f"{tax.retryability_for_emitted_code(code)!r} contradicts "
                f"{retryability.value!r}"
            )
    if offenders:
        print("Emitted engine error codes without an explicit retryability:")
        for line in offenders:
            print(f"  {line}")
    assert not offenders, (
        "engine error codes emitted without an explicit transient/permanent "
        f"retryability: {offenders}"
    )
