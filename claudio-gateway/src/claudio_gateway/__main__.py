"""``python -m claudio_gateway`` → run the gateway service.

``python -m claudio_gateway.main --healthcheck --config gateway.toml`` runs the
one-shot health report instead (see :func:`claudio_gateway.main.main`).
"""
from __future__ import annotations

from .main import main

__all__ = ["main"]

if __name__ == "__main__":  # pragma: no cover - process entrypoint
    raise SystemExit(main())
