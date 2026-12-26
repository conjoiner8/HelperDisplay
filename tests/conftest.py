"""Shared pytest fixtures and helpers."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from helperdisplay.config import (
    ConfigValidationError,
    config_to_json_bytes,
    default_config_bytes,
    load_default_config,
)


@pytest.fixture
def config_dict() -> dict[str, Any]:
    """A fresh, mutable copy of the approved default config as a dict."""

    return json.loads(default_config_bytes().decode("utf-8"))


@pytest.fixture
def default_config():
    return load_default_config()


def written_config_bytes(config: dict[str, Any]) -> bytes:
    return (json.dumps(config, indent=2) + "\n").encode("utf-8")


def write_config(path: Path, config: dict[str, Any]) -> bytes:
    data = written_config_bytes(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def schema_issues(config: dict[str, Any]):
    """Validate a dict and return the list of ConfigIssue (fails if valid)."""

    with pytest.raises(ConfigValidationError) as error:
        from helperdisplay.config import validate_config_data

        validate_config_data(config)
    return list(error.value.issues)


def issue_paths(config: dict[str, Any]) -> set[str]:
    return {issue.path for issue in schema_issues(config)}


def issue_types(config: dict[str, Any]) -> set[str]:
    return {issue.type for issue in schema_issues(config)}


def clone(config: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(config)


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name: str) -> Any:
    """Load a sanitised JSON fixture from tests/fixtures."""

    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))
