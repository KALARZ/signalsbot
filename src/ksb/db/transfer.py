"""Copy the bot's data into another, empty database (``ksb db copy``): from the SQLite
file of a first installation to PostgreSQL, with the whole history.

- The source is only read, in one transaction: a consistent picture of it.
- The target gets everything in one transaction: all of it, checked, or nothing.
- Rows keep their ids; on PostgreSQL the id sequences then continue after the largest.
- JSON values travel as text, so a JSON null stays a JSON null and a missing value stays
  NULL. Every other column goes through the models' types (exact decimals, UTC times).
- Before the commit, every table of the target is read back and compared with the source.

The processes must be stopped on both databases: the caller holds their locks.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import (
    JSON,
    Column,
    ColumnElement,
    Connection,
    Engine,
    Select,
    String,
    Table,
    Text,
    bindparam,
    cast,
    delete,
    func,
    insert,
    inspect,
    literal,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError

from ksb.db import migrate
from ksb.db.models import Base, SystemState

BATCH = 500
SINGLETON = SystemState.__tablename__  # ksb db upgrade leaves its default row in the target
DIGEST_MODULUS = 2**64
NOTHING_SAVED = "nel database di destinazione non è stato salvato nulla"


class CopyRefused(Exception):
    """The copy did not happen, and the message says why. No row reached the target."""


@dataclass(frozen=True, slots=True)
class Copied:
    rows: dict[str, int]  # table -> rows copied, in the order of the copy

    @property
    def total(self) -> int:
        return sum(self.rows.values())


def copy_database(source: Engine, target: Engine) -> Copied:
    """Copy every row of ``source`` into ``target``.

    The target is brought to the latest migration first, and must hold no data: at
    most the default ``system_state`` row, which is replaced by the source's.
    """
    try:
        with source.connect() as reading:
            problem = source_problem(reading)
    except DBAPIError as exc:
        raise CopyRefused(f"non riesco a leggere il database di origine: {_reason(exc)}") from None
    if problem:
        raise CopyRefused(f"database di origine: {problem}")
    try:
        migrate.upgrade(target)
    except migrate.SchemaMismatch as exc:
        raise CopyRefused(
            "il database di destinazione non corrisponde allo schema atteso: "
            + "; ".join(exc.differences)
        ) from None
    except migrate.UnknownRevision as exc:
        raise CopyRefused(
            f"database di destinazione: {migrate.unknown_revision(str(exc))}"
        ) from None
    with source.connect() as reading, reading.begin(), target.begin() as writing:
        filled = tables_with_rows(writing)
        if filled:
            raise CopyRefused(
                f"il database di destinazione contiene già dati ({', '.join(filled)}): "
                "la copia si fa solo in un database vuoto"
            )
        writing.execute(delete(SystemState))
        rows = {table.name: _copy_table(table, reading, writing) for table in _tables()}
        _continue_ids(writing)
        for table in _tables():
            expected, found = _digest(table, reading), _digest(table, writing)
            if found != expected:
                raise CopyRefused(
                    f"la verifica della copia non torna nella tabella {table.name} "
                    f"({expected[0]} righe nell'origine, {found[0]} nella destinazione): "
                    f"{NOTHING_SAVED}"
                )
    return Copied(rows)


def source_problem(connection: Connection) -> str | None:
    """Why the bot's data cannot be copied from this database, or None."""
    if not set(inspect(connection).get_table_names()) & set(Base.metadata.tables):
        return "non contiene le tabelle del bot"
    revision = migrate.current(connection)
    latest = migrate.head()
    if revision is not None and revision != latest:
        return f"è alla revisione {revision}, questa versione del bot vuole la {latest}"
    found = migrate.differences(connection)
    if found:
        return "non corrisponde allo schema atteso: " + "; ".join(found)
    return None


def tables_with_rows(connection: Connection) -> list[str]:
    """The tables that hold data, apart from the single ``system_state`` row."""
    return [
        table.name
        for table in _tables()
        if table.name != SINGLETON
        and connection.execute(select(literal(1)).select_from(table).limit(1)).first() is not None
    ]


def _tables() -> Sequence[Table]:
    """Every table of the models, each after the tables it refers to."""
    return Base.metadata.sorted_tables


def _copy_table(table: Table, reading: Connection, writing: Connection) -> int:
    statement = insert(table).values(
        {column.key: _written(column, writing) for column in table.columns}
    )
    copied = 0
    for batch in reading.execute(_read(table)).partitions():
        values = [dict(row._mapping) for row in batch]
        _check_lengths(table, values)
        try:
            writing.execute(statement, [_params(row) for row in values])
        except DBAPIError as exc:
            raise CopyRefused(
                f"scrittura della tabella {table.name} non riuscita ({_reason(exc)}): "
                f"{NOTHING_SAVED}"
            ) from None
        copied += len(values)
    return copied


def _read(table: Table) -> Select[Any]:
    """Every column of the table, JSON as text; read in batches."""
    columns = [_readable(column) for column in table.columns]
    return select(*columns).execution_options(yield_per=BATCH)


def _readable(column: Column[Any]) -> ColumnElement[Any]:
    return cast(column, Text).label(column.key) if _is_json(column) else column


def _written(column: Column[Any], connection: Connection) -> ColumnElement[Any]:
    if not _is_json(column):
        return bindparam(_param(column.key), type_=column.type)
    text = bindparam(_param(column.key), type_=Text())
    return cast(text, JSONB) if connection.dialect.name == "postgresql" else text


def _param(key: str) -> str:
    """A parameter name of its own: SQLAlchemy keeps the column names for itself."""
    return f"copy_{key}"


def _params(row: dict[str, Any]) -> dict[str, Any]:
    return {_param(key): value for key, value in row.items()}


def _is_json(column: Column[Any]) -> bool:
    return isinstance(column.type, JSON)


def _check_lengths(table: Table, rows: Sequence[dict[str, Any]]) -> None:
    """SQLite stores text of any length, PostgreSQL refuses what exceeds the column."""
    for column in table.columns:
        limit = column.type.length if isinstance(column.type, String) else None
        if limit is None:
            continue
        for row in rows:
            value = row[column.key]
            if isinstance(value, str) and len(value) > limit:
                key = ", ".join(str(row[part.key]) for part in table.primary_key.columns)
                raise CopyRefused(
                    f"{table.name}.{column.name} della riga {key}: {len(value)} caratteri, "
                    f"la colonna ne ammette {limit}: {NOTHING_SAVED}"
                )


def _continue_ids(connection: Connection) -> None:
    """Rows were written with their ids: PostgreSQL's sequences must start past the largest."""
    if connection.dialect.name != "postgresql":
        return  # SQLite takes the next id from the largest in the table
    for table in _tables():
        column = table.autoincrement_column
        if column is None:
            continue
        sequence = func.pg_get_serial_sequence(table.name, column.name)
        following = func.coalesce(func.max(column), 0) + 1
        connection.execute(select(func.setval(sequence, following, False)))


def _digest(table: Table, connection: Connection) -> tuple[int, int]:
    """How many rows, and a digest of their values that does not depend on their order."""
    rows = 0
    total = 0
    for row in connection.execute(_read(table)):
        values = tuple(_comparable(column, row._mapping[column.key]) for column in table.columns)
        digest = hashlib.sha256(repr(values).encode()).digest()
        total = (total + int.from_bytes(digest[:8], "big")) % DIGEST_MODULUS
        rows += 1
    return rows, total


def _comparable(column: Column[Any], value: Any) -> Any:
    """JSON compared by content: PostgreSQL stores it in its own order and spacing."""
    if not _is_json(column) or value is None:
        return value
    return ("json", json.dumps(json.loads(value), sort_keys=True))


def _reason(exc: DBAPIError) -> str:
    """The database's message, first line only (PostgreSQL adds the failing row after it)."""
    return str(exc.orig).strip().splitlines()[0] if exc.orig is not None else type(exc).__name__
