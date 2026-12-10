"""Shared fixtures. Database tests run on SQLite and, when KSB_TEST_PG_URL is set, on PostgreSQL."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session

from ksb.db.models import Base
from tests.support.world import World

PG_URL = os.environ.get("KSB_TEST_PG_URL")


def _sqlite_engine(path: Path) -> Engine:
    engine = create_engine(f"sqlite+pysqlite:///{path}")

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


@pytest.fixture(autouse=True)
def _no_unlocked_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests read secrets from the environment they set up, never from a real unlock."""
    monkeypatch.delenv("KSB_UNLOCK_DIR", raising=False)
    monkeypatch.delenv("KSB_SECRETS_FILE", raising=False)


@pytest.fixture(params=["sqlite", "postgresql"])
def engine(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Engine]:
    if request.param == "sqlite":
        eng = _sqlite_engine(tmp_path / "test.db")
    else:
        if not PG_URL:
            pytest.skip("KSB_TEST_PG_URL not set")
        eng = create_engine(PG_URL)
        Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    try:
        yield eng
    finally:
        Base.metadata.drop_all(eng)
        eng.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as db_session:
        yield db_session


@pytest.fixture
def world(engine: Engine) -> World:
    """A full engine on the simulated exchange, on each database."""
    return World.build(engine)
