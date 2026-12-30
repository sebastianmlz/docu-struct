"""Tests for the root Vercel ASGI entrypoint."""

import importlib.util
import sys
from pathlib import Path

import pytest

from docustruct.main import app as main_app

REPO_ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT_PATH = REPO_ROOT / "app.py"
SRC_DIR = str(REPO_ROOT / "src")


def _load_entrypoint(module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, ENTRYPOINT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_vercel_entrypoint_exposes_fastapi_app() -> None:
    module = _load_entrypoint("_test_vercel_app_entrypoint")
    assert module.app is main_app


def test_vercel_entrypoint_inserts_src_into_sys_path(monkeypatch: pytest.MonkeyPatch) -> None:
    filtered_path = [entry for entry in sys.path if entry != SRC_DIR]
    monkeypatch.setattr(sys, "path", filtered_path)

    module = _load_entrypoint("_test_vercel_app_entrypoint_sys_path")

    assert sys.path[0] == SRC_DIR
    assert module.app is main_app
