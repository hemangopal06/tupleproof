"""Alembic, pointed at the same database URL as the service."""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine

from tupleproof.service.settings import get_settings
from tupleproof.service.store import driver_url, metadata

url = driver_url(context.get_x_argument(as_dictionary=True).get("url") or get_settings().database_url)

if context.is_offline_mode():
    context.configure(url=url, target_metadata=metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    with create_engine(url).connect() as connection:
        context.configure(connection=connection, target_metadata=metadata, render_as_batch=url.startswith("sqlite"))
        with context.begin_transaction():
            context.run_migrations()
