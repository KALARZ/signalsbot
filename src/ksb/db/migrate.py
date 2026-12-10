"""Schema migrations (Alembic): bring a database to the latest revision, or say why not.

- An empty database gets every migration.
- A database made by ``create_all`` before the migrations existed (Phases 1-4) is
  compared with the models: if it matches, it is marked as being at the latest
  revision without changes ("adopted"); if not, it is left untouched and the
  differences are listed.
- A versioned database gets the migrations it is missing.

Migrating is an explicit step (``ksb db upgrade``), never a side effect of starting
a process: the processes refuse a database that is not at the latest revision
(``problem``), so new code never runs on an old schema.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, inspect

from ksb.db.models import Base

MIGRATIONS = Path(__file__).with_name("migrations")
UPGRADE_HINT = "esegui 'ksb db upgrade'"


class SchemaMismatch(Exception):
    """A database made before the migrations that differs from the models."""

    def __init__(self, differences: list[str]) -> None:
        super().__init__("; ".join(differences))
        self.differences = differences


class UnknownRevision(Exception):
    """The database is at a revision this code does not know (it is newer)."""


@dataclass(frozen=True, slots=True)
class Upgrade:
    before: str | None  # None: not versioned (empty, or made before the migrations)
    after: str
    how: str  # created | adopted | migrated | current


def config(connection: Connection | None = None) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


def scripts() -> ScriptDirectory:
    return ScriptDirectory.from_config(config())


def head() -> str:
    revision = scripts().get_current_head()
    if revision is None:  # pragma: no cover - the baseline always exists
        raise RuntimeError("no migration found")
    return revision


def current(connection: Connection) -> str | None:
    return MigrationContext.configure(connection).get_current_revision()


def differences(connection: Connection) -> list[str]:
    """What differs between the database and the models (empty when they match)."""
    context = MigrationContext.configure(
        connection, opts={"compare_type": True, "compare_server_default": True}
    )
    return [_describe(diff) for diff in compare_metadata(context, Base.metadata)]


def upgrade(engine: Engine) -> Upgrade:
    """Bring the database to the latest revision, in one transaction."""
    latest = head()
    with engine.begin() as connection:
        before = current(connection)
        if before is not None and before not in _known():
            raise UnknownRevision(before)
        ours = set(inspect(connection).get_table_names()) & set(Base.metadata.tables)
        if before is None and ours:
            found = differences(connection)
            if found:
                raise SchemaMismatch(found)
            command.stamp(config(connection), "head")
            how = "adopted"
        else:
            command.upgrade(config(connection), "head")
            how = "created" if before is None else "current" if before == latest else "migrated"
    return Upgrade(before, latest, how)


def stamp_if_unversioned(engine: Engine) -> None:
    """Mark tables just made by ``create_all`` as the latest revision (tests, development)."""
    with engine.begin() as connection:
        if current(connection) is None:
            command.stamp(config(connection), "head")


def problem(engine: Engine) -> str | None:
    """Why a process must not start on this database, or None when it is up to date."""
    with engine.connect() as connection:
        revision = current(connection)
    latest = head()
    if revision == latest:
        return None
    if revision is None:
        return f"database creato prima delle migrazioni: {UPGRADE_HINT}"
    if revision not in _known():
        return unknown_revision(revision)
    return f"database alla revisione {revision}, il bot vuole la {latest}: {UPGRADE_HINT}"


def unknown_revision(revision: str) -> str:
    return (
        f"il database è alla revisione {revision}, che questa versione del bot non conosce: "
        "il database è più recente del codice"
    )


def _known() -> set[str]:
    return {script.revision for script in scripts().walk_revisions()}


def _describe(diff: Any) -> str:
    """A readable line for one difference found by Alembic."""
    if isinstance(diff, list):  # column changes come grouped
        return "; ".join(_describe(item) for item in diff)
    kind, *rest = diff
    names = []
    for item in rest:
        name = getattr(item, "name", None)
        if isinstance(name, str):
            names.append(name)
        elif isinstance(item, str):
            names.append(item)
    return f"{kind} {' '.join(names)}".strip()
