"""One engine per database: the lock on each backend."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, text

from ksb.runtime.locks import AdvisoryLock, FileLock, LocalLock, lock_for

PG_URL = os.environ.get("KSB_TEST_PG_URL")


def test_file_lock_has_one_holder(tmp_path: Path) -> None:
    first, second = FileLock(tmp_path / "x.lock"), FileLock(tmp_path / "x.lock")

    assert first.acquire()
    assert not second.acquire()
    assert first.held() and not second.held()
    first.release()
    assert second.acquire()
    second.release()


def test_local_lock_has_one_holder() -> None:
    first, second = LocalLock("test-local"), LocalLock("test-local")

    assert first.acquire()
    assert not second.acquire()
    first.release()
    assert second.acquire()
    second.release()


def test_each_database_gets_its_kind_of_lock(tmp_path: Path) -> None:
    assert isinstance(lock_for(create_engine(f"sqlite:///{tmp_path}/a.db"), "engine"), FileLock)
    assert isinstance(lock_for(create_engine("sqlite://"), "engine"), LocalLock)
    pg = create_engine("postgresql+psycopg://u:p@127.0.0.1:1/db")  # never connected
    assert isinstance(lock_for(pg, "guardian"), AdvisoryLock)
    assert isinstance(lock_for(pg, "telegram"), AdvisoryLock)
    with pytest.raises(ValueError):
        lock_for(pg, "api")  # not one of the processes that take a lock


@pytest.fixture
def pg() -> Iterator[Engine]:
    if not PG_URL:
        pytest.skip("KSB_TEST_PG_URL not set")
    engine = create_engine(PG_URL)
    yield engine
    engine.dispose()


def test_advisory_lock_has_one_holder_per_process_kind(pg: Engine) -> None:
    engine, again, guardian = (
        AdvisoryLock(pg, "engine"),
        AdvisoryLock(pg, "engine"),
        AdvisoryLock(pg, "guardian"),
    )

    assert engine.acquire()
    assert not again.acquire()
    assert guardian.acquire()  # a different process kind
    assert engine.held()
    engine.release()
    assert not engine.held()
    assert again.acquire()
    again.release()
    guardian.release()


def test_advisory_lock_is_lost_with_its_connection(pg: Engine) -> None:
    lock = AdvisoryLock(pg, "engine")
    assert lock.acquire()
    assert lock._connection is not None
    pid = lock._connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
    lock._connection.commit()

    with pg.connect() as other:
        other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        other.commit()

    assert not lock.held()
    successor = AdvisoryLock(pg, "engine")
    assert successor.acquire()  # the server released it with the session
    successor.release()
