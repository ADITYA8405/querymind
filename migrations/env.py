from logging.config import fileConfig

from alembic import context

from app.database.session import create_owner_engine

# Importing the package (not just Base) runs every model module, which is what
# registers each table on Base.metadata. Autogenerate compares this metadata
# with the live database to decide what the migration must create or change.
from app.models import Base

# QueryMind's internal tables use a separate metadata (and schema) so they never
# reach the Gemini schema context or the SQL validator; migrations manage both.
from app.models.internal import INTERNAL_SCHEMA, InternalBase

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = [Base.metadata, InternalBase.metadata]

MANAGED_SCHEMAS = {None, "public", INTERNAL_SCHEMA}


def include_name(name, type_, parent_names):
    """Autogenerate only looks at the application's schemas, never others."""
    if type_ == "schema":
        return name in MANAGED_SCHEMAS
    return True


CONFIGURE_OPTIONS = {
    "target_metadata": target_metadata,
    "include_schemas": True,
    "include_name": include_name,
}


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    Emits SQL to stdout (`alembic upgrade head --sql`) without connecting,
    which is how a migration can be reviewed before it is applied.
    """
    context.configure(
        url="postgresql+psycopg://",  # dialect only: offline mode never connects or needs credentials
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        **CONFIGURE_OPTIONS,
    )

    with context.begin_transaction():
        context.run_migrations()


def _run_with(connection) -> None:
    context.configure(connection=connection, **CONFIGURE_OPTIONS)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    A connection passed in config.attributes["connection"] is used as-is (the
    tests pass one to the isolated test database). Otherwise this connects as
    the owner role (OWNER_DB_USER, see app/database/session.py), which owns the
    schemas and tables. Never the runtime role: it cannot, and must not, change
    the schema.
    """
    connection = config.attributes.get("connection")
    if connection is not None:
        _run_with(connection)
        return

    connectable = create_owner_engine()  # unpooled: a migration run is a one-off process
    try:
        with connectable.connect() as connection:
            _run_with(connection)
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
