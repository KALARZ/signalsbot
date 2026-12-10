"""ksb db copy: every row of a SQLite file into an empty database, checked, or nothing."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import JSON, Connection, Engine, Table, func, inspect, select, text, update

from ksb import cli
from ksb.core.enums import CloseReason, Mode, Priority
from ksb.db import migrate, transfer
from ksb.db.models import (
    Base,
    Command,
    Event,
    Heartbeat,
    Notification,
    RuntimeSetting,
    SignalRecord,
)
from ksb.db.session import Database, make_engine, system_state
from ksb.runtime.locks import lock_for
from tests.conftest import PG_URL
from tests.support import factories
from tests.support.world import World

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "settings.example.yaml"


def _drop_everything(engine: Engine) -> None:
    Base.metadata.drop_all(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))


@pytest.fixture
def source_file(tmp_path: Path) -> Path:
    """The SQLite file of a bot that ran in paper before the migrations (Phases 1-4)."""
    path = tmp_path / "data" / "ksb.db"
    path.parent.mkdir()
    engine = make_engine(f"sqlite:///{path}")
    world = World.build(engine)
    closed = world.open_position()
    world.tick()
    world.engine.close_position(closed, CloseReason.MANUAL)
    world.tick()
    world.open_position(
        symbol=factories.ETH, quantity="0.5", limit="3010", stop="2900", take_profit=None
    )
    world.add_snapshot(ago=timedelta(hours=1), equity="10000")
    now = world.clock.now()
    with world.db.transaction() as s:
        state = system_state(s, for_update=True)
        state.paused, state.paused_at, state.paused_by = True, now, "telegram:1"
        expires = now + timedelta(minutes=1)
        s.add(Command(user_id=1, chat_id=1, name="status", expires_at=expires))  # result: NULL
        result = {"ok": True, "price": "90000.5", "rows": [{"b": 1.5, "a": None}]}
        s.add(Command(user_id=1, chat_id=1, name="pause", expires_at=expires, result=result))
        s.add(Heartbeat(component="engine", status="running", started_at=now, last_beat_at=now))
        s.add(RuntimeSetting(key="strategy.trend.enabled", value=True, updated_by="telegram:1"))
        s.add(Event(actor="test", event_type="note", data={"testo": "àèìòù €"}))
        s.add(Notification(priority=Priority.INFO, kind="test", body="Prova: à è ì ò ù 🚀"))
    with engine.begin() as connection:
        # One payload missing (SQL NULL), next to the others that hold a JSON null.
        first = connection.scalar(select(func.min(SignalRecord.id)))
        connection.execute(
            text("UPDATE signals SET raw_payload = NULL WHERE id = :id"), {"id": first}
        )
        connection.execute(text("DROP TABLE alembic_version"))  # made before the migrations
    engine.dispose()
    return path


@pytest.fixture
def source(source_file: Path) -> Iterator[Engine]:
    engine = make_engine(f"sqlite:///{source_file}")
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(params=["sqlite", "postgresql"])
def target(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Engine]:
    """An empty database: no tables at all."""
    if request.param == "sqlite":
        engine = make_engine(f"sqlite:///{tmp_path / 'target.db'}")
    else:
        if not PG_URL:
            pytest.skip("KSB_TEST_PG_URL not set")
        engine = make_engine(PG_URL)
    _drop_everything(engine)
    try:
        yield engine
    finally:
        _drop_everything(engine)
        engine.dispose()


def _snapshot(engine: Engine) -> dict[str, dict[tuple[Any, ...], tuple[Any, ...]]]:
    """Every row of every table as the models read it, by primary key. For JSON columns
    also whether the value is missing (SQL NULL), which reads as None like a JSON null."""
    tables: dict[str, dict[tuple[Any, ...], tuple[Any, ...]]] = {}
    with engine.connect() as connection:
        for table in Base.metadata.sorted_tables:
            missing = [
                column.is_(None).label(f"{column.name}_missing")
                for column in table.columns
                if isinstance(column.type, JSON)
            ]
            rows = {}
            for row in connection.execute(select(*table.columns, *missing)):
                values = row._mapping
                key = tuple(values[column.key] for column in table.primary_key.columns)
                rows[key] = tuple(
                    bool(value) if name.endswith("_missing") else value
                    for name, value in values.items()
                )
            tables[table.name] = rows
    return tables


def _empty(engine: Engine) -> bool:
    """No row at all: not even the system_state row."""
    with engine.connect() as connection:
        if not set(inspect(connection).get_table_names()) & set(Base.metadata.tables):
            return True
        state = select(func.count()).select_from(Base.metadata.tables["system_state"])
        return transfer.tables_with_rows(connection) == [] and connection.scalar(state) == 0


# ---------------------------------------------------------------------- the copy


def test_every_row_reads_back_as_it_was(source: Engine, target: Engine) -> None:
    before = _snapshot(source)

    copied = transfer.copy_database(source, target)

    assert _snapshot(target) == before
    assert copied.total == sum(len(rows) for rows in before.values())
    assert copied.rows["fills"] >= 2 and copied.rows["positions"] == 2
    signals = before["signals"].values()
    assert sum(1 for row in signals if row[-1]) == 1  # the last flag: raw_payload missing
    assert migrate.problem(target) is None
    with Database(target).transaction() as s:
        state = system_state(s)
        assert (state.mode, state.paused, state.paused_by) == (Mode.PAPER, True, "telegram:1")


def test_the_source_is_left_as_it_was(source: Engine, target: Engine) -> None:
    before = _snapshot(source)

    transfer.copy_database(source, target)

    assert _snapshot(source) == before
    with source.connect() as connection:
        assert migrate.current(connection) is None


def test_new_rows_get_ids_after_the_copied_ones(source: Engine, target: Engine) -> None:
    transfer.copy_database(source, target)

    added = [
        Notification(priority=Priority.INFO, kind="test", body="dopo la copia"),
        Event(actor="test", event_type="note"),
        SignalRecord.from_signal(factories.signal(ts=datetime.now(UTC)), Mode.PAPER),
    ]
    with Database(target).transaction() as s:
        for row in added:
            largest = s.scalar(select(func.max(type(row).id)))
            s.add(row)
            s.flush()
            assert largest is not None and row.id == largest + 1


def test_the_default_state_left_by_db_upgrade_is_replaced(source: Engine, target: Engine) -> None:
    migrate.upgrade(target)
    Database(target).ensure_system_state()  # what 'ksb db upgrade' leaves: paper, not paused

    transfer.copy_database(source, target)

    with Database(target).transaction() as s:
        assert system_state(s).paused is True


def test_a_target_with_data_is_refused_and_keeps_it(source: Engine, target: Engine) -> None:
    migrate.upgrade(target)
    Database(target).ensure_system_state()
    with Database(target).transaction() as s:
        s.add(Notification(priority=Priority.INFO, kind="test", body="già qui"))
    before = _snapshot(target)

    with pytest.raises(transfer.CopyRefused, match="contiene già dati \\(notifications\\)"):
        transfer.copy_database(source, target)

    assert _snapshot(target) == before


def test_a_source_that_differs_from_the_models_is_refused(source: Engine, target: Engine) -> None:
    with source.begin() as connection:
        connection.execute(text("DROP INDEX ix_orders_status"))

    with pytest.raises(transfer.CopyRefused, match="ix_orders_status"):
        transfer.copy_database(source, target)

    with target.connect() as connection:
        assert inspect(connection).get_table_names() == []  # not even the tables


def test_a_value_too_long_for_the_target_stops_the_copy_before_anything_is_saved(
    source: Engine, target: Engine
) -> None:
    with source.begin() as connection:  # SQLite does not check the length; PostgreSQL does
        connection.execute(text("UPDATE orders SET last_error = :e"), {"e": "x" * 501})

    with pytest.raises(transfer.CopyRefused, match=r"orders\.last_error .*501 caratteri.* 500"):
        transfer.copy_database(source, target)

    assert _empty(target)  # signals and positions were written before orders: undone


def test_a_copy_that_does_not_read_back_the_same_is_undone(
    source: Engine, target: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = transfer._copy_table

    def altering(table: Table, reading: Connection, writing: Connection) -> int:
        copied = original(table, reading, writing)
        if table.name == "notifications":  # one character changed, same number of rows
            writing.execute(update(Notification).values(body=Notification.body + "."))
        return copied

    monkeypatch.setattr(transfer, "_copy_table", altering)

    with pytest.raises(transfer.CopyRefused, match=r"verifica della copia .* notifications"):
        transfer.copy_database(source, target)

    assert _empty(target)


# ---------------------------------------------------------------------- command line


@pytest.fixture
def configured(target: Engine, monkeypatch: pytest.MonkeyPatch) -> Engine:
    """The target as the database of the command line."""
    monkeypatch.setenv("KSB_DATABASE_URL", target.url.render_as_string(hide_password=False))
    monkeypatch.setenv("KSB_CONFIG", str(EXAMPLE))
    monkeypatch.setattr(cli, "configure_logging", lambda **_: None)
    return target


def test_ksb_db_copy_then_the_bot_works_on_the_new_database(
    source_file: Path, configured: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["db", "copy", str(source_file)]) == cli.EXIT_OK

    out = capsys.readouterr().out
    assert "Copia riuscita" in out and "Modalità: paper" in out and "resta com'è" in out
    assert cli.main(["status"]) == cli.EXIT_OK
    assert cli.main(["db", "upgrade"]) == cli.EXIT_OK
    assert "già aggiornato" in capsys.readouterr().out


@pytest.mark.parametrize("process", ["engine", "guardian", "telegram"])
def test_ksb_db_copy_refuses_while_a_process_runs_on_the_source(
    process: str, source_file: Path, configured: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    running = lock_for(make_engine(f"sqlite:///{source_file}"), process)
    assert running.acquire()
    try:
        assert cli.main(["db", "copy", str(source_file)]) == cli.EXIT_REFUSED
    finally:
        running.release()

    assert f"database di origine è ancora acceso il processo {process}" in capsys.readouterr().err
    assert _empty(configured)


def test_ksb_db_copy_refuses_while_a_process_runs_on_the_target(
    source_file: Path, configured: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    running = lock_for(configured, "engine")
    assert running.acquire()
    try:
        assert cli.main(["db", "copy", str(source_file)]) == cli.EXIT_REFUSED
    finally:
        running.release()

    assert "database di destinazione è ancora acceso il processo engine" in capsys.readouterr().err
    assert _empty(configured)


def test_ksb_db_copy_says_who_must_own_a_folder_it_cannot_write(
    source_file: Path,
    configured: Engine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # What happens in the container when data/ still belongs to root: the lock files
    # next to the database cannot be created.
    class Unwritable:
        def acquire(self) -> bool:
            raise PermissionError(13, "Permission denied")

        def release(self) -> None:
            raise AssertionError("nothing was taken")

    monkeypatch.setattr(cli, "lock_for", lambda *_: Unwritable())

    assert cli.main(["db", "copy", str(source_file)]) == cli.EXIT_REFUSED

    err = capsys.readouterr().err
    assert f"la cartella {source_file.parent} e i suoi file" in err
    assert f"(uid {os.getuid()})" in err
    assert _empty(configured)


def test_ksb_db_copy_refuses_a_missing_file_or_one_that_is_not_a_database(
    tmp_path: Path, configured: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["db", "copy", str(tmp_path / "manca.db")]) == cli.EXIT_REFUSED
    assert "file non trovato" in capsys.readouterr().err

    note = tmp_path / "note.db"
    note.write_text("non sono un database\n" * 100)
    assert cli.main(["db", "copy", str(note)]) == cli.EXIT_REFUSED
    assert "non riesco a leggere il database di origine" in capsys.readouterr().err

    other = tmp_path / "altro.db"
    with make_engine(f"sqlite:///{other}").begin() as connection:
        connection.execute(text("CREATE TABLE ricette (nome TEXT)"))
    assert cli.main(["db", "copy", str(other)]) == cli.EXIT_REFUSED
    assert "non contiene le tabelle del bot" in capsys.readouterr().err
    assert _empty(configured)


def test_ksb_db_copy_refuses_to_copy_the_configured_database_onto_itself(
    source_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("KSB_DATABASE_URL", f"sqlite:///{source_file}")
    monkeypatch.setattr(cli, "configure_logging", lambda **_: None)

    assert cli.main(["db", "copy", str(source_file)]) == cli.EXIT_REFUSED

    assert "è il database configurato" in capsys.readouterr().err
