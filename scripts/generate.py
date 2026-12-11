"""Synthetic season generator. Deterministic (fixed random seed), so every run is identical.

One kharif-like season (15 Jun - 22 Sep 2026, 100 days), readings every 15 minutes.
Project A: 3 plots, 5 sensors.  Project B: 1 plot, 1 sensor (used to show isolation).

Built-in messiness:
  - S2: 5-day monsoon outage (10-15 Jul), the data never arrives       -> a real gap
  - S4: 3 days without signal (1-4 Aug), backlog uploaded late          -> out-of-order upload
  - S1: one day's batch arrives shuffled                                -> out-of-order within a batch
  - S3: one day's batch is sent twice                                   -> duplicate batch
  - S5: one batch overlaps half of the previous day                     -> overlapping batch
  - S5: its clock drifts +30 s per day
  - 5 impossible readings: 4 out-of-range levels, 1 timestamp in 2027
Run `python -m scripts.generate` to print a summary.
"""
import random
from datetime import datetime, timedelta, timezone

SEASON_START = datetime(2026, 6, 15, tzinfo=timezone.utc)
SEASON_DAYS = 100
STEP = timedelta(minutes=15)
PER_DAY = 96

# Made-up names, and coordinates near 0,0 (open ocean) so they can't be mistaken for real fields.
PLOTS = {
    "A-P1": {"project": "A", "name": "Plot North", "lat": 0.003, "lon": 0.001},
    "A-P2": {"project": "A", "name": "Plot East", "lat": 0.002, "lon": 0.003},
    "A-P3": {"project": "A", "name": "Plot South", "lat": 0.001, "lon": 0.002},
    "B-P1": {"project": "B", "name": "Plot West", "lat": 0.010, "lon": 0.010},
}
SENSORS = {"S1": "A-P1", "S2": "A-P1", "S3": "A-P2", "S4": "A-P2", "S5": "A-P3", "S6": "B-P1"}

OUTAGE_S2 = (datetime(2026, 7, 10, tzinfo=timezone.utc), datetime(2026, 7, 15, tzinfo=timezone.utc))
BACKLOG_S4_DAYS = [47, 48, 49]  # 1, 2, 3 Aug: buffered on the device, uploaded after day 52
SHUFFLED_S1_DAY = 5
DUPLICATE_S3_DAY = 20
OVERLAP_S5_DAY = 31  # batch for day 31 also carries the second half of day 30


def awd_levels(rng: random.Random, n: int) -> list[float]:
    """Alternate wetting and drying: flood to ~+8 cm, dry slowly to ~-18 cm, re-flood quickly."""
    levels, level, flooding = [], 8.0, False
    dry_rate = rng.uniform(1.2, 2.0) / PER_DAY  # cm per 15 min
    for _ in range(n):
        if flooding:
            level += 1.0
            if level >= 8:
                flooding = False
        else:
            level -= dry_rate
            if level <= -18:
                flooding = True
        levels.append(level)
    return levels


def generate_season(seed: int = 42) -> list[dict]:
    """Returns uploads in the order they should be sent: [{"sensor": "S1", "label": ..., "readings": [...]}]."""
    rng = random.Random(seed)
    n = SEASON_DAYS * PER_DAY
    plot_levels = {plot: awd_levels(rng, n) for plot in PLOTS}

    per_sensor_days: dict[str, list[list[dict]]] = {}
    for sensor, plot in SENSORS.items():
        days = [[] for _ in range(SEASON_DAYS)]
        for i in range(n):
            true_ts = SEASON_START + i * STEP
            if sensor == "S2" and OUTAGE_S2[0] <= true_ts < OUTAGE_S2[1]:
                continue  # sensor was down: nothing recorded
            drift = timedelta(seconds=30 * (i / PER_DAY)) if sensor == "S5" else timedelta(0)
            level = plot_levels[plot][i] + rng.gauss(0, 0.3)
            days[i // PER_DAY].append({"seq": i + 1, "ts": (true_ts + drift).isoformat(), "level_cm": round(level, 2)})
        per_sensor_days[sensor] = days

    # Impossible values (kept and flagged by the service).
    per_sensor_days["S1"][12][40]["level_cm"] = -85.0
    per_sensor_days["S1"][33][10]["level_cm"] = 55.0
    per_sensor_days["S1"][70][77]["level_cm"] = 120.0
    per_sensor_days["S5"][60][5]["level_cm"] = -60.0
    per_sensor_days["S3"][41][20]["ts"] = datetime(2027, 3, 1, tzinfo=timezone.utc).isoformat()

    uploads = []
    for day in range(SEASON_DAYS):
        for sensor in SENSORS:
            batch = per_sensor_days[sensor][day]
            if not batch:
                continue
            if sensor == "S4" and day in BACKLOG_S4_DAYS:
                continue  # held back, sent later
            label = f"day {day}"
            if sensor == "S1" and day == SHUFFLED_S1_DAY:
                batch = batch[:]
                rng.shuffle(batch)
                label += " (shuffled)"
            if sensor == "S5" and day == OVERLAP_S5_DAY:
                batch = per_sensor_days["S5"][day - 1][48:] + batch
                label += " (overlaps previous day)"
            uploads.append({"sensor": sensor, "label": label, "readings": batch})
            if sensor == "S3" and day == DUPLICATE_S3_DAY:
                uploads.append({"sensor": sensor, "label": label + " (duplicate re-send)", "readings": batch})
        if day == BACKLOG_S4_DAYS[-1] + 3:
            backlog = [r for d in BACKLOG_S4_DAYS for r in per_sensor_days["S4"][d]]
            rng.shuffle(backlog)
            uploads.append({"sensor": "S4", "label": "backlog days 47-49 (late, shuffled)", "readings": backlog})
    return uploads


def day_batch(sensor: str, day: int, seed: int = 42) -> list[dict]:
    """The plain batch a sensor sent for one day (used to re-send a batch in the demo)."""
    for u in generate_season(seed):
        if u["sensor"] == sensor and u["label"].startswith(f"day {day}"):
            return u["readings"]
    raise ValueError(f"no batch for {sensor} day {day}")


if __name__ == "__main__":
    uploads = generate_season()
    sent = sum(len(u["readings"]) for u in uploads)
    unique = len({(u["sensor"], r["seq"]) for u in uploads for r in u["readings"]})
    print(f"{len(uploads)} uploads, {sent} readings sent, {unique} unique, {sent - unique} duplicates")
    for u in uploads:
        if "(" in u["label"] or "backlog" in u["label"]:
            print(f"  {u['sensor']}: {u['label']}, {len(u['readings'])} readings")
