"""One engine, one guardian and one Telegram bot per database.

Two engines on the same database would both send orders: the unique index
stops a second position on a slot, but not a second stop or a second exit. The
lock is taken at startup and checked at every pass: a process that loses it
stops at once.

- PostgreSQL: a session advisory lock on a connection kept open for the life of
  the process. If that connection drops, the server releases the lock, and the
  check notices even if the connection was silently replaced by a new one.
- SQLite (development): an exclusive ``flock`` on a file next to the database.
"""

from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path
from typing import ClassVar, Protocol

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

# Advisory lock keys: (namespace, process). Two int4 keys show up in pg_locks as
# classid / objid with objsubid = 2.
NAMESPACE = 0x4B5342  # "KSB"
KEYS = {"engine": 1, "guardian": 2, "telegram": 3}


class ProcessLock(Protocol):
    def acquire(self) -> bool:
        """Take the lock without waiting. False if another process holds it."""
        ...

    def held(self) -> bool:
        """True while the lock is still ours."""
        ...

    def release(self) -> None: ...


class AdvisoryLock:
    def __init__(self, engine: Engine, name: str) -> None:
        self.engine = engine
        self.key = KEYS[name]
        self._connection: Connection | None = None

    def acquire(self) -> bool:
        if self._connection is not None:
            return self.held()
        connection = self.engine.connect()
        try:
            got = connection.execute(
                text("SELECT pg_try_advisory_lock(:ns, :key)"), {"ns": NAMESPACE, "key": self.key}
            ).scalar_one()
            connection.commit()  # a session lock outlives the transaction
        except BaseException:
            connection.close()
            raise
        if not got:
            connection.close()
            return False
        self._connection = connection
        return True

    def held(self) -> bool:
        if self._connection is None:
            return False
        try:
            mine = self._connection.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                    "AND granted AND pid = pg_backend_pid() "
                    "AND classid = :ns AND objid = :key AND objsubid = 2)"
                ),
                {"ns": NAMESPACE, "key": self.key},
            ).scalar_one()
            self._connection.commit()
        except SQLAlchemyError:
            mine = False
        if not mine:
            self._drop()
        return bool(mine)

    def release(self) -> None:
        if self._connection is None:
            return
        try:
            self._connection.execute(
                text("SELECT pg_advisory_unlock(:ns, :key)"), {"ns": NAMESPACE, "key": self.key}
            )
            self._connection.commit()
        except SQLAlchemyError:
            pass  # the connection is gone, and the lock with it
        self._drop()

    def _drop(self) -> None:
        if self._connection is not None:
            with contextlib.suppress(SQLAlchemyError):
                self._connection.close()
            self._connection = None


class FileLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        import fcntl  # POSIX only: development on Linux or macOS

        if self._fd is not None:
            return True
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        if self._fd is None:
            return
        import fcntl

        fcntl.flock(self._fd, fcntl.LOCK_UN)
        os.close(self._fd)
        self._fd = None


class LocalLock:
    """For an in-memory database, which only one process can see anyway."""

    _taken: ClassVar[set[str]] = set()
    _guard: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self, name: str) -> None:
        self.name = name
        self._held = False

    def acquire(self) -> bool:
        with self._guard:
            if self._held:
                return True
            if self.name in self._taken:
                return False
            self._taken.add(self.name)
            self._held = True
            return True

    def held(self) -> bool:
        return self._held

    def release(self) -> None:
        with self._guard:
            if self._held:
                self._taken.discard(self.name)
                self._held = False


def lock_for(engine: Engine, name: str) -> ProcessLock:
    """The lock for ``name`` ("engine", "guardian" or "telegram") on this database."""
    if name not in KEYS:
        raise ValueError(f"unknown process: {name}")
    url = engine.url
    if url.get_backend_name() == "postgresql":
        return AdvisoryLock(engine, name)
    if url.get_backend_name() == "sqlite":
        database = url.database
        if database and database != ":memory:":
            return FileLock(Path(f"{database}.{name}.lock"))
        return LocalLock(f"{id(engine)}:{name}")
    raise ValueError(f"unsupported database: {url.get_backend_name()}")
