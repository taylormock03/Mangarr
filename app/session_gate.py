"""Session resolution and authentication gate for the Web_App."""
from __future__ import annotations

from fastapi import FastAPI


def install(app: FastAPI) -> None:
    """Add the session gate middleware to ``app``; a no-op until it is implemented."""
