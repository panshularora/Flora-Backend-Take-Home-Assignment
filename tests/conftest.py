"""Tests run against a real Postgres, in a separate database (awd_test by default)."""
import os
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

BASE_URL = os.environ.get("DATABASE_URL", "postgresql://awd:awd@localhost:5432/awd")
TEST_URL = os.environ.get("TEST_DATABASE_URL", BASE_URL.rsplit("/", 1)[0] + "/awd_test")

# Must be set before the app is imported.
os.environ["DATABASE_URL"] = TEST_URL
os.environ["SEAL_INTERVAL_SECONDS"] = "0"
os.environ["BCRYPT_ROUNDS"] = "4"

from fastapi.testclient import TestClient  # noqa: E402

from app import db, security  # noqa: E402
from app.main import app  # noqa: E402

TABLES = "anchors, seal_items, seal_batches, readings, sensors, plots, project_members, users, projects, organisations"
T0 = datetime(2026, 7, 1, tzinfo=timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def test_database():
    admin_url = BASE_URL.rsplit("/", 1)[0] + "/postgres"
    name = TEST_URL.rsplit("/", 1)[1]
    with psycopg.connect(admin_url, autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    db.migrate(TEST_URL)


@pytest.fixture
def conn():
    with psycopg.connect(TEST_URL, row_factory=dict_row, autocommit=True) as c:
        c.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
        yield c


@pytest.fixture
def client(conn):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def world(conn):
    """Project A (owner, field, viewer; one plot; one sensor) and project B (owner; one plot; one sensor)."""
    w = {}
    org = conn.execute("INSERT INTO organisations (name) VALUES ('Org') RETURNING id").fetchone()["id"]
    for p in ("A", "B"):
        w[f"project_{p}"] = conn.execute(
            "INSERT INTO projects (organisation_id, name) VALUES (%s, %s) RETURNING id", (org, p)
        ).fetchone()["id"]
        w[f"plot_{p}"] = conn.execute(
            "INSERT INTO plots (project_id, name, centre_lat, centre_lon) VALUES (%s, 'plot', 0, 0) RETURNING id",
            (w[f"project_{p}"],),
        ).fetchone()["id"]
        key = security.new_device_key()
        w[f"sensor_{p}"] = conn.execute(
            "INSERT INTO sensors (plot_id, serial, key_hash) VALUES (%s, %s, %s) RETURNING id",
            (w[f"plot_{p}"], f"SN-{p}", security.hash_device_key(key)),
        ).fetchone()["id"]
        w[f"key_{p}"] = {"X-Device-Key": key}

    for name, project, role in [("owner_A", "A", "owner"), ("field_A", "A", "field"),
                                ("viewer_A", "A", "viewer"), ("owner_B", "B", "owner")]:
        uid = conn.execute(
            "INSERT INTO users (email, password_hash) VALUES (%s, %s) RETURNING id",
            (f"{name}@example.com", security.hash_password("pw")),
        ).fetchone()["id"]
        conn.execute("INSERT INTO project_members VALUES (%s, %s, %s)", (w[f"project_{project}"], uid, role))
        w[name] = {"Authorization": f"Bearer {security.make_token(uid)}"}
    return w


def readings(start_seq: int, count: int, start: datetime = T0, level: float = 5.0) -> list[dict]:
    """`count` consecutive readings, 15 minutes apart."""
    return [
        {"seq": start_seq + i, "ts": (start + timedelta(minutes=15 * (start_seq + i))).isoformat(), "level_cm": level}
        for i in range(count)
    ]
