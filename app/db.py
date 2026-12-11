from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from app import config

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def connect():
    # Rows come back as dicts, times are in UTC, and each statement commits on its own
    # unless it runs inside `with conn.transaction():`.
    return psycopg.connect(config.DATABASE_URL, row_factory=dict_row, autocommit=True,
                           options="-c timezone=UTC")


def get_conn():
    """FastAPI dependency: one database connection per request."""
    with connect() as conn:
        yield conn


def migrate() -> list[str]:
    """Apply migrations/*.sql in name order, each one once."""
    applied = []
    with connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY)")
        done = {row["name"] for row in conn.execute("SELECT name FROM schema_migrations")}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name not in done:
                with conn.transaction():
                    conn.execute(path.read_text(encoding="utf-8"))
                    conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
                applied.append(path.name)
    return applied
