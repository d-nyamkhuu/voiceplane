"""Fixtures for the chart tests (helm template helpers live in tests/helm_render.py)."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from typing import Any

import helm_render
import pytest


@pytest.fixture
def render() -> Callable[..., list[dict[str, Any]]]:
    """helm_render.render: `render("key=value", ..., values_files=(), base=..., args=...)`."""
    if shutil.which("helm") is None:
        pytest.skip("helm binary not available in PATH")
    return helm_render.render
