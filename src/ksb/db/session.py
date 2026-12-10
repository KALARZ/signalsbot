"""Database connection: engine, sessions, schema creation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, Update, create_engine, event, select
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session, sessionmaker

from ksb.core.enums import Mode
from ksb.db.models import Base, SystemState

# The database cannot be reached (or is overloaded): nothing can be saved, and the
# same operation may well work a moment later. Every other error is a fault.
DATABASE_DOWN = (OperationalError, InterfaceError, PoolTimeout)


def make_engine(url: str, **kwargs: Any) -> Engine:
    """Create an engine. SQLite gets foreign keys, WAL and a busy timeout (several writers)."""
    if url.startswith("sqlite"):
        engine = create_engine(url, **kwargs)

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()

        return engine
    return create_engine(url, pool_pre_ping=True, **kwargs)


class Database:
    """Session factory bound to one engine. Sessions never expire loaded objects on commit."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self._factory = sessionmaker(engine, expire_on_commit=False)

    @classmethod
    def from_url(cls, url: str) -> Database:
        return cls(make_engine(url))

    def session(self) -> Session:
        return self._factory()

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        """A session inside a transaction: committed on success, rolled back on error."""
        with self._factory() as session, session.begin():
            yield session

    def create_schema(self) -> None:
        """Tests and development: the tables straight from the models, marked as the latest
        migration, and the system_state row. Idempotent. The servers use migrations
        (``ksb db upgrade``)."""
        from ksb.db import migrate  # Alembic is needed here only

        Base.metadata.create_all(self.engine)
        migrate.stamp_if_unversioned(self.engine)
        self.ensure_system_state()

    def ensure_system_state(self) -> None:
        """The single system_state row, in paper mode, if it is missing."""
        with self.transaction() as session:
            if session.get(SystemState, 1) is None:
                session.add(SystemState(id=1, mode=Mode.PAPER))


def system_state(session: Session, *, for_update: bool = False) -> SystemState:
    """Return the single system_state row (created by ``create_schema``)."""
    query = select(SystemState).where(SystemState.id == 1)
    if for_update:
        query = query.with_for_update()
    state = session.scalars(query).one_or_none()
    if state is None:
        raise RuntimeError("system_state is missing: run 'ksb db upgrade'")
    return state


def rows_updated(session: Session, statement: Update) -> int:
    """Run a conditional UPDATE and return the rows it changed: 0 when the condition failed.

    The way to take a row from one state to the next when two processes may race for it.
    """
    result = session.execute(statement.execution_options(synchronize_session=False))
    return cast("CursorResult[Any]", result).rowcount
