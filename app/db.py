from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

pool: ConnectionPool | None = None


def open_pool(url: str) -> None:
    global pool
    # autocommit: writes are wrapped in explicit `with conn.transaction():` blocks.
    pool = ConnectionPool(
        url,
        kwargs={"row_factory": dict_row, "autocommit": True, "options": "-c timezone=UTC"},
        open=True,
    )


def close_pool() -> None:
    if pool is not None:
        pool.close()


def get_conn():
    """FastAPI dependency: one pooled connection per request."""
    with pool.connection() as conn:
        yield conn


def migrate(url: str) -> list[str]:
    """Apply migrations/*.sql in name order, each once, each in its own transaction."""
    applied = []
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {row[0] for row in conn.execute("SELECT name FROM schema_migrations")}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in done:
                continue
            with conn.transaction():
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
            applied.append(path.name)
    return applied
