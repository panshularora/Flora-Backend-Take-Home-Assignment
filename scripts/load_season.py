"""Load the generated season through the real API, then run the sealing job once.

Run inside the API container on a fresh database:
    docker compose exec api python scripts/load_season.py

1. Creates the organisation, two projects and demo users directly in the database
   (there is no sign-up endpoint).
2. Creates plots and sensors through the API as the project owners.
3. Sends every generated upload to POST /ingest with the sensor's device key.
4. Runs the sealing job once.
Device keys and ids are written to demo_keys.json for the demo.
"""
import json
import os
import sys
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import config, seal, security  # noqa: E402
from scripts.generate import PLOTS, SENSORS, generate_season  # noqa: E402

API_URL = os.environ.get("API_URL", "http://localhost:8000")
PASSWORD = "demo-password"  # synthetic demo users only
USERS = {
    "owner.a@example.com": ("A", "owner"),
    "field.a@example.com": ("A", "field"),
    "viewer.a@example.com": ("A", "viewer"),
    "owner.b@example.com": ("B", "owner"),
}
KEYS_FILE = Path(__file__).resolve().parent.parent / "demo_keys.json"


def seed_database(conn) -> dict[str, int]:
    if conn.execute("SELECT 1 FROM organisations WHERE name = 'Demo Org'").fetchone():
        sys.exit("Demo data already loaded. Start from an empty database: docker compose down -v")
    with conn.transaction():
        org = conn.execute("INSERT INTO organisations (name) VALUES ('Demo Org') RETURNING id").fetchone()["id"]
        projects = {}
        for key in ("A", "B"):
            projects[key] = conn.execute(
                "INSERT INTO projects (organisation_id, name) VALUES (%s, %s) RETURNING id",
                (org, f"Project {key}"),
            ).fetchone()["id"]
        for email, (project, role) in USERS.items():
            uid = conn.execute(
                "INSERT INTO users (email, password_hash) VALUES (%s, %s) RETURNING id",
                (email, security.hash_password(PASSWORD)),
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO project_members (project_id, user_id, role) VALUES (%s, %s, %s)",
                (projects[project], uid, role),
            )
    return projects


def login(client: httpx.Client, email: str) -> dict:
    r = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def main() -> None:
    with psycopg.connect(config.DATABASE_URL, row_factory=dict_row, autocommit=True) as conn, \
            httpx.Client(base_url=API_URL, timeout=60) as client:
        projects = seed_database(conn)
        owners = {"A": login(client, "owner.a@example.com"), "B": login(client, "owner.b@example.com")}

        plot_ids, keys, sensor_ids = {}, {}, {}
        for code, p in PLOTS.items():
            r = client.post(f"/projects/{projects[p['project']]}/plots", headers=owners[p["project"]],
                            json={"name": p["name"], "centre_lat": p["lat"], "centre_lon": p["lon"]})
            r.raise_for_status()
            plot_ids[code] = r.json()["id"]
        for sensor, plot in SENSORS.items():
            project = PLOTS[plot]["project"]
            r = client.post(f"/projects/{projects[project]}/sensors", headers=owners[project],
                            json={"plot_id": plot_ids[plot], "serial": f"DEMO-{sensor}"})
            r.raise_for_status()
            keys[sensor], sensor_ids[sensor] = r.json()["device_key"], r.json()["id"]

        totals = {"received": 0, "stored": 0, "duplicates": 0, "flagged": 0}
        uploads = generate_season()
        for u in uploads:
            r = client.post("/ingest", headers={"X-Device-Key": keys[u["sensor"]]}, json={"readings": u["readings"]})
            r.raise_for_status()
            body = r.json()
            for k in totals:
                totals[k] += body[k]
            if "(" in u["label"] or "backlog" in u["label"]:
                print(f"{u['sensor']} {u['label']}: {body}")
        print(f"\n{len(uploads)} uploads -> {totals}")

        info = seal.seal_new_readings(conn)
        print(f"sealed batch: {info}")

    KEYS_FILE.write_text(json.dumps({
        "projects": projects, "plots": plot_ids, "sensors": sensor_ids, "device_keys": keys,
        "users": list(USERS), "password": PASSWORD,
    }, indent=2))
    print(f"\nids and device keys written to {KEYS_FILE.name}")
    print(f"plots: {plot_ids}")


if __name__ == "__main__":
    main()
