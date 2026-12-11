"""Shared pytest fixtures."""

from collections.abc import Iterator

import pytest

from ha_boss.core import config as config_module


@pytest.fixture(autouse=True)
def _reset_removed_key_warnings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Removed config keys warn once per process; give each test a fresh slate."""
    monkeypatch.setattr(config_module, "_warned_removed_keys", set())
    yield
