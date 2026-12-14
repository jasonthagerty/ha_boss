"""The shipped example configs must load and use only settings that exist.

``Config`` ignores unknown keys, so a stale example (e.g. a removed ``healing:``
block) loads fine but silently does nothing. These tests catch that drift.
"""

import re
import typing
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from ha_boss.core.config import Config, RemovedKeysMixin, load_config

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
EXAMPLES = sorted([*CONFIG_DIR.glob("config*.yaml"), CONFIG_DIR / "config.yaml.example"])

# Removed settings that existing deployments may still carry; load_config tolerates them.
# Only the deployment-local config.yaml may carry them; shipped examples must not.
DEPRECATED_KEYS = {
    f"{model.CONFIG_PATH.replace('[]', '')}.{key}"
    for model in RemovedKeysMixin.__subclasses__()
    for key in model.REMOVED_KEYS
}


def _model_in(annotation: Any) -> type[BaseModel] | None:
    """Return the pydantic model inside an annotation (X, X | None, list[X], dict[str, X])."""
    for candidate in (annotation, *typing.get_args(annotation)):
        if isinstance(candidate, type) and issubclass(candidate, BaseModel):
            return candidate
    return None


def _unknown_keys(data: Any, model: type[BaseModel], prefix: str = "") -> list[str]:
    """Dotted paths of keys in ``data`` that ``model`` does not define."""
    if not isinstance(data, dict):
        return []
    unknown: list[str] = []
    for key, value in data.items():
        field = model.model_fields.get(key)
        if field is None:
            unknown.append(prefix + key)
            continue
        sub = _model_in(field.annotation)
        if sub is None:
            continue
        origin = typing.get_origin(field.annotation)
        if origin is dict and isinstance(value, dict):  # keyed by user ids (entity_id, ...)
            items = list(value.values())
        elif origin is list and isinstance(value, list):
            items = value
        else:
            items = [value]
        for item in items:
            unknown += _unknown_keys(item, sub, f"{prefix}{key}.")
    return unknown


def _set_placeholder_env(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every ${VAR} placeholder in the file a plausible value."""
    for var in set(re.findall(r"\$\{([A-Z0-9_]+)\}", path.read_text())):
        if "URL" in var:
            value = "http://homeassistant.local:8123"
        elif "MOBILE_PUSH" in var:
            value = "notify.mobile_app_test"
        else:
            value = "test-token"
        monkeypatch.setenv(var, value)


def test_examples_found() -> None:
    names = {p.name for p in EXAMPLES}
    assert {"config.yaml.example", "config-production.yaml"} <= names


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_example_loads(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_placeholder_env(path, monkeypatch)
    load_config(path)


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_example_has_no_unknown_keys(path: Path) -> None:
    import yaml

    data = yaml.safe_load(path.read_text()) or {}
    allowed = DEPRECATED_KEYS if path.name == "config.yaml" else set()
    unknown = [k for k in _unknown_keys(data, Config) if k not in allowed]
    assert unknown == []


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_example_absolute_data_paths_use_slash_data(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-container data lives under /data (docker-compose mounts ./data:/data)."""
    _set_placeholder_env(path, monkeypatch)
    config = load_config(path)
    for data_path in (config.database.path, config.logging.file):
        if data_path is not None and Path(data_path).is_absolute():
            assert Path(data_path).parts[:2] == ("/", "data"), data_path


# Templates that set ``mode`` on purpose. Every other template leaves it unset so the
# MODE environment variable can choose it (a key set in config.yaml wins over its variable).
MODE_PINNED = {
    "config.yaml": "deployment-local file, not a template",
    "config-dev.yaml": "pins the testing label for a dev instance",
}


@pytest.mark.parametrize(
    "path", [p for p in EXAMPLES if p.name not in MODE_PINNED], ids=lambda p: p.name
)
def test_example_mode_settable_by_env(
    path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MODE=dry_run takes effect with a shipped template (which leaves mode unset)."""
    monkeypatch.chdir(tmp_path)  # no stray .env
    _set_placeholder_env(path, monkeypatch)
    monkeypatch.setenv("MODE", "dry_run")

    assert load_config(path).mode == "dry_run"


def test_unknown_key_check_catches_stale_keys() -> None:
    """Guard against the checker itself going vacuous."""
    stale = {
        "healing": {"enabled": True},
        "notifications": {"on_healing_failure": True, "on_issue_detected": True},
        "home_assistant": {"url": "u", "token": "t", "instances": [{"url": "u", "token": "t"}]},
        "monitoring": {"entity_overrides": {"sensor.a": {"grace_period_seconds": 5, "bogus": 1}}},
    }
    assert _unknown_keys(stale, Config) == [
        "healing",
        "notifications.on_healing_failure",
        "home_assistant.instances",
        "monitoring.entity_overrides.bogus",
    ]
