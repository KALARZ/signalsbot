"""Alembic's entry point. ksb.db.migrate passes the connection to use: no alembic.ini,
no logging configuration of Alembic's own (the logs stay JSON and redacted)."""

from __future__ import annotations

from alembic import context

from ksb.db.models import Base

connection = context.config.attributes["connection"]
context.configure(
    connection=connection,
    target_metadata=Base.metadata,
    render_as_batch=True,  # SQLite changes tables by copying them
    compare_type=True,
    compare_server_default=True,
)
with context.begin_transaction():
    context.run_migrations()
