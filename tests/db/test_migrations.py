"""Migrations: the baseline equals the models, old databases are adopted only if they match,
and no process starts on a database that is not at the latest revision."""

from __future__ import annotations

import json
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, inspect, select, text

from ksb import cli
from ksb.core.enums import CapitalEventKind, Mode
from ksb.db import migrate
from ksb.db.models import Base, CapitalEvent
from ksb.db.session import Database
from ksb.runtime import factory
from ksb.runtime.errors import StartupRefused
from tests.conftest import PG_URL

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "settings.example.yaml"


def _drop_everything(engine: Engine) -> None:
    Base.metadata.drop_all(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))


@pytest.fixture(params=["sqlite", "postgresql"])
def empty(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Engine]:
    """A database with no tables at all."""
    if request.param == "sqlite":
        engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'empty.db'}")
    else:
        if not PG_URL:
            pytest.skip("KSB_TEST_PG_URL not set")
        engine = create_engine(PG_URL)
    _drop_everything(engine)
    try:
        yield engine
    finally:
        _drop_everything(engine)
        engine.dispose()


def _schema(engine: Engine) -> dict[str, Any]:
    """Everything the database knows about the tables, comparable between two databases."""
    found = inspect(engine)
    tables: dict[str, Any] = {}
    for table in sorted(found.get_table_names()):
        if table == "alembic_version":
            continue
        tables[table] = json.loads(
            json.dumps(
                {
                    "columns": found.get_columns(table),
                    "pk": found.get_pk_constraint(table),
                    "fks": sorted(found.get_foreign_keys(table), key=lambda f: str(f["name"])),
                    "indexes": sorted(found.get_indexes(table), key=lambda i: str(i["name"])),
                    "uniques": sorted(
                        found.get_unique_constraints(table), key=lambda u: str(u["name"])
                    ),
                    "checks": sorted(
                        found.get_check_constraints(table), key=lambda c: str(c["name"])
                    ),
                },
                default=str,
                sort_keys=True,
            )
        )
    if engine.dialect.name == "sqlite":
        with engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT type, name, sql FROM sqlite_master WHERE tbl_name <> 'alembic_version'"
                )
            ).all()
        tables["sqlite_master"] = sorted(
            (kind, name, " ".join((sql or "").split())) for kind, name, sql in rows
        )
    return tables


def test_the_migrations_build_the_same_schema_as_the_models(empty: Engine) -> None:
    result = migrate.upgrade(empty)
    migrated = _schema(empty)
    with empty.connect() as connection:
        assert migrate.differences(connection) == []
    _drop_everything(empty)
    Base.metadata.create_all(empty)

    assert (result.before, result.after, result.how) == (None, migrate.head(), "created")
    assert migrated == _schema(empty)
    assert len(migrated) >= 12  # every table, not an empty comparison


def test_a_database_made_before_the_migrations_is_adopted_with_its_data(empty: Engine) -> None:
    Base.metadata.create_all(empty)
    db = Database(empty)
    db.ensure_system_state()
    with db.transaction() as s:
        s.add(
            CapitalEvent(
                mode=Mode.TESTNET,
                ts=_now(),
                kind=CapitalEventKind.DEPOSIT,
                amount=Decimal("1000"),
                asset="USDC",
                actor="test",
            )
        )
    assert migrate.problem(empty) is not None

    result = migrate.upgrade(empty)

    assert (result.before, result.how) == (None, "adopted")
    assert migrate.problem(empty) is None
    with db.transaction() as s:
        assert s.scalars(select(CapitalEvent.amount)).all() == [Decimal("1000")]


def test_an_old_database_that_differs_from_the_models_is_left_untouched(empty: Engine) -> None:
    Base.metadata.create_all(empty)
    with empty.begin() as connection:
        connection.execute(text("DROP INDEX ix_orders_status"))

    with pytest.raises(migrate.SchemaMismatch) as caught:
        migrate.upgrade(empty)

    assert any("ix_orders_status" in line for line in caught.value.differences)
    with empty.connect() as connection:
        assert migrate.current(connection) is None
    assert "alembic_version" not in inspect(empty).get_table_names()


def test_a_second_upgrade_changes_nothing(empty: Engine) -> None:
    migrate.upgrade(empty)
    before = _schema(empty)

    result = migrate.upgrade(empty)

    assert result.how == "current"
    assert _schema(empty) == before


def test_a_database_newer_than_the_code_is_refused(empty: Engine) -> None:
    migrate.upgrade(empty)
    with empty.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = '9999'"))

    with pytest.raises(migrate.UnknownRevision):
        migrate.upgrade(empty)
    assert "non conosce" in (migrate.problem(empty) or "")


def test_no_process_starts_on_a_database_that_is_not_up_to_date(empty: Engine) -> None:
    Base.metadata.create_all(empty)
    db = Database(empty)
    db.ensure_system_state()

    with pytest.raises(StartupRefused, match="ksb db upgrade"):
        factory.read_mode(db)

    migrate.upgrade(empty)
    assert factory.read_mode(db) is Mode.PAPER


def test_the_tables_of_the_tests_are_marked_as_up_to_date(empty: Engine) -> None:
    db = Database(empty)

    db.create_schema()
    db.create_schema()  # idempotent

    assert migrate.problem(empty) is None
    assert factory.read_mode(db) is Mode.PAPER


# ---------------------------------------------------------------------- command line


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite:///{tmp_path / 'ksb.db'}"
    monkeypatch.setenv("KSB_DATABASE_URL", url)
    monkeypatch.setenv("KSB_CONFIG", str(EXAMPLE))
    monkeypatch.setattr(cli, "configure_logging", lambda **_: None)
    return url


def test_db_upgrade_creates_then_finds_nothing_to_do(
    cli_env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["db", "upgrade"]) == 0
    assert "Database creato" in capsys.readouterr().out

    assert cli.main(["db", "init"]) == 0  # the old name does the same
    assert "già aggiornato" in capsys.readouterr().out


def test_db_upgrade_adopts_the_database_of_phase_4(
    cli_env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = create_engine(cli_env)
    Base.metadata.create_all(engine)
    Database(engine).ensure_system_state()

    assert cli.main(["status"]) == cli.EXIT_REFUSED
    assert "ksb db upgrade" in capsys.readouterr().err

    assert cli.main(["db", "upgrade"]) == 0
    assert "senza modifiche ai dati" in capsys.readouterr().out
    assert cli.main(["status"]) == 0


def test_db_upgrade_refuses_a_database_that_does_not_match(
    cli_env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = create_engine(cli_env)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP INDEX ix_orders_status"))

    assert cli.main(["db", "upgrade"]) == cli.EXIT_REFUSED

    assert "ix_orders_status" in capsys.readouterr().err


def _now() -> Any:
    from datetime import UTC, datetime

    return datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
