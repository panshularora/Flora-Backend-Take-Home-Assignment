from datetime import timedelta

from tests.conftest import T0, readings


def test_readings_in_range_are_paginated_and_ordered(client, world):
    client.post("/ingest", headers=world["key_A"], json={"readings": readings(0, 96)[::-1]})  # one day, reversed
    params = {"from": T0.isoformat(), "to": (T0 + timedelta(days=1)).isoformat(), "limit": 40}
    seen, offset = [], 0
    while offset is not None:
        r = client.get(f"/plots/{world['plot_A']}/readings", params={**params, "offset": offset},
                       headers=world["viewer_A"]).json()
        seen += [item["seq"] for item in r["items"]]
        offset = r["next_offset"]
    assert seen == list(range(96))


def test_daily_summary(client, world):
    rows = readings(0, 48, level=4.0) + readings(48, 47, level=-6.0)  # 95 good readings on 1 Jul
    rows.append({"seq": 95, "ts": (T0 + timedelta(minutes=15 * 95)).isoformat(), "level_cm": -99})  # flagged
    client.post("/ingest", headers=world["key_A"], json={"readings": rows})
    r = client.get(f"/plots/{world['plot_A']}/daily", params={"from": "2026-07-01", "to": "2026-07-02"},
                   headers=world["viewer_A"])
    assert r.status_code == 200
    day1, day2 = r.json()
    assert day1["day"] == "2026-07-01"
    assert day1["readings"] == 96 and day1["flagged"] == 1 and day1["coverage"] == 1.0
    assert day1["min_cm"] == -6.0 and day1["max_cm"] == 4.0  # flagged -99 is ignored
    assert day1["mean_cm"] == round((48 * 4 - 47 * 6) / 95, 2)
    # A day with no data is shown, not hidden.
    assert day2 == {"day": "2026-07-02", "sensor_id": world["sensor_A"], "readings": 0, "flagged": 0,
                    "min_cm": None, "max_cm": None, "mean_cm": None, "coverage": 0.0}


def test_gaps_longer_than_6_hours(client, world):
    # Data 00:00-05:45 on day 1, nothing until day 3 00:00, then until 05:45.
    rows = readings(0, 24) + readings(192, 24)
    client.post("/ingest", headers=world["key_A"], json={"readings": rows})
    params = {"from": T0.isoformat(), "to": (T0 + timedelta(days=2, hours=6)).isoformat()}
    gaps = client.get(f"/plots/{world['plot_A']}/gaps", params=params, headers=world["viewer_A"]).json()
    assert len(gaps) == 1
    assert gaps[0]["sensor_id"] == world["sensor_A"]
    assert gaps[0]["hours"] == 42.25  # 05:45 on day 1 -> 00:00 on day 3


def test_gap_at_end_of_range_and_silent_sensor_are_reported(client, world):
    client.post("/ingest", headers=world["key_A"], json={"readings": readings(0, 4)})  # 00:00-00:45
    params = {"from": T0.isoformat(), "to": (T0 + timedelta(days=7)).isoformat()}
    gaps = client.get(f"/plots/{world['plot_A']}/gaps", params=params, headers=world["viewer_A"]).json()
    assert len(gaps) == 1 and gaps[0]["hours"] == 7 * 24 - 0.75

    # Project B's sensor sent nothing at all: the whole range is a gap.
    gaps = client.get(f"/plots/{world['plot_B']}/gaps", params=params, headers=world["owner_B"]).json()
    assert len(gaps) == 1 and gaps[0]["hours"] == 7 * 24


def test_short_gaps_are_not_reported(client, world):
    rows = readings(0, 10) + readings(30, 10)  # 5h gap
    client.post("/ingest", headers=world["key_A"], json={"readings": rows})
    params = {"from": T0.isoformat(), "to": (T0 + timedelta(minutes=15 * 39)).isoformat()}
    assert client.get(f"/plots/{world['plot_A']}/gaps", params=params, headers=world["viewer_A"]).json() == []
