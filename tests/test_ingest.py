from datetime import datetime, timedelta, timezone

from tests.conftest import readings


def ingest(client, key, rows):
    return client.post("/ingest", headers=key, json={"readings": rows})


def count(conn):
    return conn.execute("SELECT count(*) AS n FROM readings").fetchone()["n"]


def test_new_batch_is_stored(client, conn, world):
    r = ingest(client, world["key_A"], readings(1, 10))
    assert r.status_code == 200
    assert r.json() == {"received": 10, "stored": 10, "duplicates": 0, "flagged": 0}
    assert count(conn) == 10


def test_resending_same_batch_creates_no_duplicates(client, conn, world):
    batch = readings(1, 50)
    ingest(client, world["key_A"], batch)
    r = ingest(client, world["key_A"], batch)
    assert r.json() == {"received": 50, "stored": 0, "duplicates": 50, "flagged": 0}
    assert count(conn) == 50


def test_overlapping_batch_stores_only_new_readings(client, conn, world):
    ingest(client, world["key_A"], readings(1, 50))      # seq 1..50
    r = ingest(client, world["key_A"], readings(31, 40))  # seq 31..70
    assert r.json() == {"received": 40, "stored": 20, "duplicates": 20, "flagged": 0}
    assert count(conn) == 70


def test_duplicates_inside_one_batch(client, conn, world):
    batch = readings(1, 5)
    r = ingest(client, world["key_A"], batch + batch)
    assert r.json()["stored"] == 5 and r.json()["duplicates"] == 5


def test_same_seq_from_another_sensor_is_not_a_duplicate(client, conn, world):
    ingest(client, world["key_A"], readings(1, 5))
    r = ingest(client, world["key_B"], readings(1, 5))
    assert r.json()["stored"] == 5


def test_out_of_order_and_late_readings_are_accepted(client, conn, world):
    shuffled = readings(1, 20)[::-1]
    assert ingest(client, world["key_A"], shuffled).json()["stored"] == 20
    # A late backlog: older readings arriving after newer ones.
    ingest(client, world["key_A"], readings(500, 10))
    r = ingest(client, world["key_A"], readings(100, 10))
    assert r.json()["stored"] == 10
    assert count(conn) == 40


def test_impossible_values_are_kept_and_flagged(client, conn, world):
    future = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    rows = [
        {"seq": 1, "ts": "2026-07-01T00:00:00+00:00", "level_cm": -80},
        {"seq": 2, "ts": "2026-07-01T00:15:00+00:00", "level_cm": 41},
        {"seq": 3, "ts": future, "level_cm": 5},
        {"seq": 4, "ts": "2026-07-01T00:45:00+00:00", "level_cm": -50},  # boundary is allowed
        {"seq": 5, "ts": "2026-07-01T01:00:00+00:00", "level_cm": 40},
    ]
    r = ingest(client, world["key_A"], rows)
    assert r.json() == {"received": 5, "stored": 5, "duplicates": 0, "flagged": 3}
    flags = {x["seq"]: x["flags"] for x in conn.execute("SELECT seq, flags FROM readings").fetchall()}
    assert flags[1] == ["level_out_of_range"]
    assert flags[2] == ["level_out_of_range"]
    assert flags[3] == ["future_timestamp"]
    assert flags[4] == [] and flags[5] == []


def test_batch_over_1000_is_rejected(client, conn, world):
    r = ingest(client, world["key_A"], readings(1, 1001))
    assert r.status_code == 422
    assert count(conn) == 0


def test_timestamp_without_timezone_is_rejected(client, world):
    r = ingest(client, world["key_A"], [{"seq": 1, "ts": "2026-07-01T00:00:00", "level_cm": 1}])
    assert r.status_code == 422


def test_unknown_device_key_is_rejected(client, world):
    assert ingest(client, {"X-Device-Key": "nope"}, readings(1, 1)).status_code == 401


def test_revoked_device_key_is_rejected(client, conn, world):
    assert ingest(client, world["key_A"], readings(1, 1)).status_code == 200
    r = client.post(f"/sensors/{world['sensor_A']}/revoke", headers=world["owner_A"])
    assert r.status_code == 200
    r = ingest(client, world["key_A"], readings(2, 1))
    assert r.status_code == 401
    assert count(conn) == 1


def test_reading_is_attributed_to_sensor_and_plot(client, conn, world):
    ingest(client, world["key_A"], readings(1, 1))
    row = conn.execute("SELECT sensor_id, plot_id FROM readings").fetchone()
    assert row == {"sensor_id": world["sensor_A"], "plot_id": world["plot_A"]}
