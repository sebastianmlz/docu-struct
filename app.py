"""Vercel ASGI entrypoint for the DocuStruct FastAPI application."""

import sys
from pathlib import Path

_SRC_DIR = str(Path(__file__).resolve().parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from docustruct.main import app  # noqa: E402

__all__ = ["app"]
