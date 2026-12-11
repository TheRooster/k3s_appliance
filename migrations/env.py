import os

from alembic import context
from sqlalchemy import create_engine

config = context.config
# SQLAlchemy 2.1 picks psycopg 3 for a bare postgresql:// URL, but requirements.txt installs psycopg2.
url = os.environ["DATABASE_URL"].replace("postgresql://", "postgresql+psycopg2://", 1)


def run_migrations_offline():
    context.configure(url=url, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    engine = create_engine(url)
    with engine.connect() as connection:
        context.configure(connection=connection)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
