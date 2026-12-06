"""Background_Worker offline banner for signed-in pages."""
from __future__ import annotations

from fastapi import FastAPI


def install(app: FastAPI) -> None:
    """Add the worker banner middleware to ``app``; a no-op until it is implemented."""
