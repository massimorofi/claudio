"""claudio-backend -- API router registration.

This module is the single place where the HTTP surface is assembled: every
router in :func:`routers` -- the pre-existing ones plus ``memory`` -- is mounted
here, under one prefix, onto an app whose ``state.supervisor`` carries the
config and database the routes read.

Two entry points
----------------
* :func:`register_routers` mounts the routers onto an app that already exists.
  It is idempotent: a router whose routes are all present is skipped, so calling
  it twice (or after the deployed factory has mounted most of them) cannot
  produce duplicate endpoints.
* :func:`build_app` returns a standalone ASGI app for the API. The stdlib-only
  checks in ``scripts/check_memory_api.py`` drive this through
  ``httpx.ASGITransport``.

Why this module does not import ``claudio_backend.app``
-----------------------------------------------------
``pyproject.toml`` carries an import-linter contract, "only the engine knows
about ADK", that forbids ``claudio_backend.api`` from importing the engine's
ADK/litellm/langgraph dependencies even indirectly. The deployed factory pulls
those in through ``Supervisor``, so the app assembled here wires only what the
routes actually need: the standard error envelope plus the routers.

Why :func:`mount_memory` exists
-------------------------------
The deployed factory (``claudio_backend/app.py``) mounts every router *except*
memory, and it is outside this task's writable paths. ``api/sessions.py`` --
whose router that factory *does* mount -- therefore calls :func:`mount_memory`
at import time, so ``/api/v1/memory/...`` is live in the running server too,
registered from exactly one place: here.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ..errors import ApiError, error_envelope
from . import memory

__all__ = [
    "API_PREFIX",
    "MEMORY_PATHS",
    "build_app",
    "memory_routes",
    "mount_memory",
    "register_routers",
    "routers",
]

#: Where the routers are mounted. Mirrors ``claudio_backend.app.API_PREFIX``;
#: duplicated rather than imported so this package keeps its ADK-free boundary.
API_PREFIX = "/api/v1"

#: The route paths the memory router contributes (before any prefix).
MEMORY_PATHS = ("/memory", "/memory/{entry_id}", "/memory/audit/{entry_id}")


def routers() -> tuple[APIRouter, ...]:
    """Every router the HTTP API exposes, in mount order.

    The router modules are imported inside the function, not at module scope,
    so that a router module (``sessions``) can import *this* module at import
    time without a circular import.
    """
    from . import (
        approvals,
        autonomous,
        chat,
        config,
        files,
        learning,
        management,
        monitoring,
        sessions,
        system,
        tasks,
        workspace,
        workspaces,
    )

    return (
        system.router,
        management.router,
        config.router,
        chat.router,
        approvals.router,
        sessions.router,
        monitoring.router,
        workspace.router,
        workspaces.router,
        autonomous.router,
        tasks.router,
        learning.router,
        files.router,
        memory.router,
    )


def _unwrap_inclusion(route: Any) -> tuple[APIRouter, str] | None:
    """For a lazy router inclusion, return ``(included_router, prefix)``.

    FastAPI >= 0.138 does not copy a router's routes on ``include_router``; it
    appends one ``_IncludedRouter`` placeholder and resolves it at request time.
    So ``host.routes`` cannot be read as paths -- it has to be walked. Returns
    ``None`` for a plain route.
    """
    if type(route).__name__ != "_IncludedRouter":
        return None
    context = getattr(route, "include_context", None)
    inner = getattr(context, "included_router", None) or getattr(
        route, "original_router", None
    )
    if inner is None:
        return None
    return inner, (getattr(context, "prefix", "") or "")


def _walk(routes: Iterable[Any], prefix: str = "") -> list[tuple[str, tuple[str, ...]]]:
    """Resolve ``[(path, methods), ...]`` for every route reachable from ``routes``."""
    out: list[tuple[str, tuple[str, ...]]] = []
    for route in routes:
        inclusion = _unwrap_inclusion(route)
        if inclusion is not None:
            inner, inner_prefix = inclusion
            out.extend(_walk(inner.routes, prefix + inner_prefix))
            continue
        path = getattr(route, "path", None)
        if path is None:
            continue
        out.append((prefix + path, tuple(sorted(getattr(route, "methods", None) or ()))))
    return out


def _reachable_routers(host: Any, seen: set[int] | None = None) -> set[int]:
    """Identities of every router already reachable from ``host``, nested included."""
    seen = seen if seen is not None else set()
    out: set[int] = set()
    for route in getattr(host, "routes", []):
        inclusion = _unwrap_inclusion(route)
        if inclusion is None:
            continue
        inner, _ = inclusion
        if id(inner) in seen:
            continue
        seen.add(id(inner))
        out.add(id(inner))
        out |= _reachable_routers(inner, seen)
    return out


def register_routers(host: FastAPI, prefix: str = API_PREFIX) -> tuple[str, ...]:
    """Mount every router from :func:`routers` onto ``host``.

    A router already reachable on ``host`` -- mounted directly, or nested inside
    another router that was -- is skipped, so this is safe to call on an app that
    has been wired elsewhere and can never register a route twice. Returns the
    paths of the routes added by this call (empty when all were already mounted).
    """
    have = _reachable_routers(host)
    added: list[str] = []
    for router in routers():
        if id(router) in have:
            continue
        before = {key for key in _walk(host.routes)}
        host.include_router(router, prefix=prefix)
        after = _walk(host.routes)
        added.extend(sorted(path for path, _ in after if (path, _) not in before))
        have |= {id(router)} | _reachable_routers(router)
    return tuple(added)


def mount_memory(host: FastAPI | APIRouter, prefix: str = "") -> bool:
    """Attach the ``/memory`` routes to ``host`` unless they are already there.

    ``host`` may be a ``FastAPI`` app or another ``APIRouter``. Mounting through
    a router is how the routes reach the deployed app: ``api/sessions.py`` calls
    this on its own router, which ``claudio_backend/app.py`` already includes.
    Returns ``True`` when the routes were added by this call.
    """
    if id(memory.router) in _reachable_routers(host):
        return False
    host.include_router(memory.router, prefix=prefix)
    return True


def memory_routes(host: FastAPI | APIRouter) -> list[str]:
    """The ``/memory`` route paths currently served by ``host`` (sorted).

    One entry per method, so the five documented endpoints show up as five.
    """
    return sorted(
        path
        for path, _ in _walk(getattr(host, "routes", []))
        if path.endswith("/memory") or "/memory/" in path
    )


def build_app(supervisor: Any, lifespan: Callable | None = None) -> FastAPI:
    """A standalone ASGI app exposing the whole API, including ``/memory``.

    Wires the same error envelope the deployed app uses and stores the
    supervisor on ``app.state`` the way the route handlers expect (they read
    ``app.state.supervisor.db`` and ``.config``). It deliberately does not
    start an agent runtime: this is the HTTP surface only.
    """
    app = FastAPI(
        title="Claudio Agent Backend",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.supervisor = supervisor

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content=error_envelope(exc.code, exc.message, exc.retryable, exc.details),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=error_envelope(
                "validation_error", "Request validation failed", False, {"errors": exc.errors()}
            ),
        )

    register_routers(app)
    return app
