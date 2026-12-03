"""The published JSON Schema stays in sync with the model and works for external producers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from ksb.core.signal import Signal, signal_json_schema

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_FILE = ROOT / "schemas" / "signal.v1.schema.json"
EXAMPLES = sorted((ROOT / "schemas" / "examples").glob("*.json"))


def load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


@pytest.fixture(scope="module")
def validator() -> Draft202012Validator:
    schema = load(SCHEMA_FILE)
    Draft202012Validator.check_schema(schema)
    # Without a format checker, "format": "date-time" is only an annotation.
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def test_date_time_format_is_really_checked(validator: Draft202012Validator) -> None:
    assert validator.format_checker is not None
    assert not validator.format_checker.conforms("yesterday", "date-time")
    assert not validator.format_checker.conforms("2026-12-03T08:00:00", "date-time")  # no zone
    assert validator.format_checker.conforms("2026-12-03T08:00:00Z", "date-time")


def test_published_schema_matches_the_model() -> None:
    assert load(SCHEMA_FILE) == signal_json_schema(), (
        "schemas/signal.v1.schema.json is stale: run scripts/export_signal_schema.py"
    )


def test_examples_exist() -> None:
    assert {path.name for path in EXAMPLES} >= {
        "buy_internal.json",
        "close_internal.json",
        "buy_provider.json",
    }


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda path: path.name)
def test_examples_pass_both_schema_and_model(path: Path, validator: Draft202012Validator) -> None:
    data = load(path)
    validator.validate(data)
    Signal.model_validate(data)


@pytest.mark.parametrize(
    ("change", "case"),
    [
        ({"stop_loss": None}, "buy without stop"),
        ({"price": None}, "buy without price"),
        ({"stoploss": "88200.00"}, "unknown field"),
        ({"action": "close"}, "close carrying stop and target"),
        ({"timestamp": "yesterday"}, "bad timestamp"),
        ({"timestamp": "2026-12-03T08:00:00"}, "timestamp without timezone"),
        ({"symbol": "btcusdc"}, "bad symbol"),
    ],
)
def test_schema_rejects_common_mistakes(
    change: dict[str, Any], case: str, validator: Draft202012Validator
) -> None:
    data = load(ROOT / "schemas" / "examples" / "buy_internal.json")
    for key, value in change.items():
        if value is None:
            data.pop(key)
        else:
            data[key] = value
    assert not validator.is_valid(data), case
