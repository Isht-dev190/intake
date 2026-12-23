"""Alembic environment: synchronous psycopg, run as the `migrator` role."""

from alembic import context
from sqlalchemy import create_engine, pool

from intake_api.dbadmin import AdminSettings
from intake_api.schema import metadata

config = context.config
url = config.get_main_option("sqlalchemy.url") or AdminSettings().migrator_database_url

engine = create_engine(url, poolclass=pool.NullPool)
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=metadata)
    with context.begin_transaction():
        context.run_migrations()
