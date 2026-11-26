from __future__ import annotations
from logging.config import fileConfig
from alembic import context
from local_api.database import Base, engine
from local_api import models  # noqa: F401

config = context.config
if config.config_file_name: fileConfig(config.config_file_name)
target_metadata = Base.metadata


def run_offline():
    context.configure(url=engine.url.render_as_string(hide_password=False), target_metadata=target_metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"}, compare_type=True)
    with context.begin_transaction(): context.run_migrations()


def run_online():
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction(): context.run_migrations()


run_offline() if context.is_offline_mode() else run_online()
