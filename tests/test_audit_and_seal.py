import psycopg
import pytest

from app import seal
from tests.conftest import T0, readings

RANGE = {"from": T0.isoformat(), "to": "2026-07-02T00:00:00Z"}


@pytest.fixture
def loaded(client, world):
    client.post("/ingest", headers=world["key_A"], json={"readings": readings(1, 20)})
    return world


def first_id(conn):
    return conn.execute("SELECT min(id) AS id FROM readings").fetchone()["id"]


def tamper(conn, statement, params=()):
    """What an attacker with database superuser access could do: switch off triggers and edit."""
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute(statement, params)


# ---------- audit trail ----------

def test_correction_is_a_new_version_and_keeps_the_original(client, conn, loaded):
    rid = first_id(conn)
    r = client.post(f"/readings/{rid}/corrections", headers=loaded["field_A"],
                    json={"level_cm": 3.5, "reason": "sensor recalibrated"})
    assert r.status_code == 201
    assert r.json()["version"] == 2 and r.json()["supersedes_id"] == rid

    history = client.get(f"/readings/{rid}/history", headers=loaded["viewer_A"]).json()
    assert [(h["version"], h["level_cm"]) for h in history] == [(1, 5.0), (2, 3.5)]
    assert history[1]["reason"] == "sensor recalibrated" and history[1]["corrected_by"] is not None

    # The read API returns only the current version.
    items = client.get(f"/plots/{loaded['plot_A']}/readings", params=RANGE, headers=loaded["viewer_A"]).json()["items"]
    assert len(items) == 20
    assert [i["level_cm"] for i in items if i["seq"] == 1] == [3.5]


def test_correcting_twice_chains_versions(client, conn, loaded):
    rid = first_id(conn)
    client.post(f"/readings/{rid}/corrections", headers=loaded["owner_A"], json={"level_cm": 1, "reason": "one"})
    r = client.post(f"/readings/{rid}/corrections", headers=loaded["owner_A"], json={"level_cm": 2, "reason": "two"})
    assert r.json()["version"] == 3


def test_resending_a_corrected_reading_is_still_a_duplicate(client, conn, loaded):
    client.post(f"/readings/{first_id(conn)}/corrections", headers=loaded["owner_A"],
                json={"level_cm": 1, "reason": "fix"})
    r = client.post("/ingest", headers=loaded["key_A"], json={"readings": readings(1, 1)})
    assert r.json()["duplicates"] == 1


def test_readings_cannot_be_updated_or_deleted_in_place(conn, loaded):
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("UPDATE readings SET level_cm = 0")
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("DELETE FROM readings")


# ---------- sealing and /verify ----------

def test_seal_then_verify_is_clean(client, conn, loaded):
    info = seal.seal_new_readings(conn)
    assert info["reading_count"] == 20
    assert seal.seal_new_readings(conn) is None  # nothing new

    client.post("/ingest", headers=loaded["key_A"], json={"readings": readings(21, 5)})
    second = seal.seal_new_readings(conn)
    assert second["reading_count"] == 5
    assert conn.execute("SELECT prev_hash FROM seal_batches WHERE id = 2").fetchone()["prev_hash"] == info["batch_hash"]

    r = client.get("/verify", headers=loaded["viewer_A"])
    assert r.status_code == 200
    assert r.json() == {"ok": True, "batches_checked": 2, "readings_checked": 25,
                        "changed_readings": [], "deleted_readings": [], "broken_batches": []}


def test_verify_catches_a_reading_edited_in_the_database(client, conn, loaded):
    seal.seal_new_readings(conn)
    rid = first_id(conn)
    tamper(conn, "UPDATE readings SET level_cm = 9.99 WHERE id = %s", (rid,))
    body = client.get("/verify", headers=loaded["viewer_A"]).json()
    assert body["ok"] is False
    assert body["changed_readings"] == [rid]


def test_verify_catches_a_deleted_reading(client, conn, loaded):
    seal.seal_new_readings(conn)
    rid = first_id(conn)
    tamper(conn, "DELETE FROM readings WHERE id = %s", (rid,))
    body = client.get("/verify", headers=loaded["viewer_A"]).json()
    assert body["ok"] is False
    assert body["deleted_readings"] == [rid]


def test_verify_catches_an_edited_seal_record(client, conn, loaded):
    seal.seal_new_readings(conn)
    rid = first_id(conn)
    # Attacker changes the reading AND its stored hash so they still match.
    tamper(conn, "UPDATE readings SET level_cm = 1 WHERE id = %s", (rid,))
    row = conn.execute("SELECT * FROM readings WHERE id = %s", (rid,)).fetchone()
    tamper(conn, "UPDATE seal_items SET reading_hash = %s WHERE reading_id = %s", (seal.reading_hash(row), rid))
    body = client.get("/verify", headers=loaded["viewer_A"]).json()
    assert body["ok"] is False and body["changed_readings"] == []
    assert body["broken_batches"][0]["reasons"] == ["batch hash does not match its sealed items"]


def test_corrections_after_sealing_do_not_break_verify(client, conn, loaded):
    seal.seal_new_readings(conn)
    client.post(f"/readings/{first_id(conn)}/corrections", headers=loaded["owner_A"],
                json={"level_cm": 2, "reason": "recalibrated"})
    seal.seal_new_readings(conn)
    assert client.get("/verify", headers=loaded["viewer_A"]).json()["ok"] is True


def test_verify_requires_login(client, conn, loaded):
    assert client.get("/verify").status_code in (401, 403)
