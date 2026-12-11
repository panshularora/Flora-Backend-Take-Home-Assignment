import logging
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone

import jwt
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AwareDatetime, BaseModel, Field

from app import config, db, policy, seal, security

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Start the hourly sealing job in the background when the API starts.
    if config.SEAL_INTERVAL_SECONDS > 0:
        threading.Thread(target=seal.run_every, args=(config.SEAL_INTERVAL_SECONDS,), daemon=True).start()
    yield


app = FastAPI(title="AWD sensor ingestion service", lifespan=lifespan)
bearer = HTTPBearer()


# ---------- who is calling ----------

def current_user(creds: HTTPAuthorizationCredentials = Depends(bearer)) -> int:
    """Users send `Authorization: Bearer <JWT>`. Returns the user id."""
    try:
        return security.user_id_from_token(creds.credentials)
    except jwt.PyJWTError:
        raise HTTPException(401, "invalid or expired token")


def current_sensor(x_device_key: str = Header(), conn=Depends(db.get_conn)) -> dict:
    """Sensors send `X-Device-Key: <key>`. We store only the key's hash, so we look up by hash."""
    sensor = conn.execute(
        "SELECT id, plot_id, revoked_at FROM sensors WHERE key_hash = %s",
        (security.hash_device_key(x_device_key),),
    ).fetchone()
    if sensor is None or sensor["revoked_at"] is not None:
        raise HTTPException(401, "unknown or revoked device key")
    return sensor


# ---------- login ----------

class LoginIn(BaseModel):
    email: str
    password: str


@app.post("/auth/login", tags=["auth"])
def login(body: LoginIn, conn=Depends(db.get_conn)):
    user = conn.execute("SELECT id, password_hash FROM users WHERE email = %s", (body.email,)).fetchone()
    if user is None or not security.check_password(body.password, user["password_hash"]):
        raise HTTPException(401, "wrong email or password")
    return {"access_token": security.make_token(user["id"]), "token_type": "bearer"}


# ---------- projects, plots, sensors, members ----------

@app.get("/projects", tags=["projects"])
def my_projects(user_id: int = Depends(current_user), conn=Depends(db.get_conn)):
    return conn.execute(
        """SELECT p.id, p.name, p.organisation_id, m.role
           FROM projects p JOIN project_members m ON m.project_id = p.id
           WHERE m.user_id = %s ORDER BY p.id""",
        (user_id,),
    ).fetchall()


@app.get("/projects/{project_id}/plots", tags=["projects"])
def list_plots(project_id: int, user_id: int = Depends(current_user), conn=Depends(db.get_conn)):
    policy.authorize(conn, user_id, "project", project_id, policy.READ)
    return conn.execute(
        "SELECT id, name, centre_lat, centre_lon FROM plots WHERE project_id = %s ORDER BY id", (project_id,)
    ).fetchall()


class PlotIn(BaseModel):
    name: str = Field(min_length=1)
    centre_lat: float = Field(ge=-90, le=90)
    centre_lon: float = Field(ge=-180, le=180)


@app.post("/projects/{project_id}/plots", status_code=201, tags=["projects"])
def create_plot(project_id: int, body: PlotIn, user_id: int = Depends(current_user), conn=Depends(db.get_conn)):
    policy.authorize(conn, user_id, "project", project_id, policy.ADMIN)
    return conn.execute(
        """INSERT INTO plots (project_id, name, centre_lat, centre_lon) VALUES (%s, %s, %s, %s)
           RETURNING id, project_id, name, centre_lat, centre_lon""",
        (project_id, body.name, body.centre_lat, body.centre_lon),
    ).fetchone()


class SensorIn(BaseModel):
    plot_id: int
    serial: str = Field(min_length=1)


@app.post("/projects/{project_id}/sensors", status_code=201, tags=["projects"])
def create_sensor(project_id: int, body: SensorIn, user_id: int = Depends(current_user), conn=Depends(db.get_conn)):
    policy.authorize(conn, user_id, "project", project_id, policy.ADMIN)
    plot = conn.execute("SELECT project_id FROM plots WHERE id = %s", (body.plot_id,)).fetchone()
    if plot is None or plot["project_id"] != project_id:
        raise HTTPException(404, "plot not found in this project")
    key = security.new_device_key()
    try:
        sensor = conn.execute(
            "INSERT INTO sensors (plot_id, serial, key_hash) VALUES (%s, %s, %s) RETURNING id, plot_id, serial",
            (body.plot_id, body.serial, security.hash_device_key(key)),
        ).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "a sensor with this serial already exists")
    # The plain key is shown this one time; only its hash is stored.
    return {**sensor, "device_key": key}


@app.post("/sensors/{sensor_id}/revoke", tags=["projects"])
def revoke_sensor(sensor_id: int, user_id: int = Depends(current_user), conn=Depends(db.get_conn)):
    policy.authorize(conn, user_id, "sensor", sensor_id, policy.ADMIN)
    conn.execute("UPDATE sensors SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL", (sensor_id,))
    return {"sensor_id": sensor_id, "revoked": True}


class MemberIn(BaseModel):
    email: str
    role: str = Field(pattern="^(owner|field|viewer)$")


@app.post("/projects/{project_id}/members", tags=["projects"])
def add_member(project_id: int, body: MemberIn, user_id: int = Depends(current_user), conn=Depends(db.get_conn)):
    policy.authorize(conn, user_id, "project", project_id, policy.ADMIN)
    user = conn.execute("SELECT id FROM users WHERE email = %s", (body.email,)).fetchone()
    if user is None:
        raise HTTPException(404, "user not found")
    conn.execute(
        """INSERT INTO project_members (project_id, user_id, role) VALUES (%s, %s, %s)
           ON CONFLICT (project_id, user_id) DO UPDATE SET role = EXCLUDED.role""",
        (project_id, user["id"], body.role),
    )
    return {"project_id": project_id, "user_id": user["id"], "role": body.role}


# ---------- ingestion ----------

class ReadingIn(BaseModel):
    seq: int = Field(ge=0, description="device sequence number")
    ts: AwareDatetime = Field(description="device timestamp, with timezone")
    level_cm: float = Field(ge=-9999, le=9999, description="water level; negative = below soil surface")


class IngestIn(BaseModel):
    readings: list[ReadingIn] = Field(min_length=1, max_length=config.MAX_BATCH)


def compute_flags(level_cm: float, ts: datetime) -> list[str]:
    """Physically impossible values are kept, but marked with flags."""
    flags = []
    if level_cm < config.LEVEL_MIN_CM or level_cm > config.LEVEL_MAX_CM:
        flags.append("level_out_of_range")
    if ts > datetime.now(timezone.utc) + timedelta(minutes=config.FUTURE_TOLERANCE_MINUTES):
        flags.append("future_timestamp")
    return flags


@app.post("/ingest", tags=["ingest"])
def ingest(body: IngestIn, sensor: dict = Depends(current_sensor), conn=Depends(db.get_conn)):
    """A reading is unique by (sensor, seq). If it's already stored, it's skipped as a duplicate."""
    stored = flagged = 0
    with conn.transaction():  # the whole batch is saved, or none of it
        for r in body.readings:
            flags = compute_flags(r.level_cm, r.ts)
            inserted = conn.execute(
                """INSERT INTO readings (sensor_id, plot_id, seq, device_ts, level_cm, flags)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (sensor_id, seq, version) DO NOTHING
                   RETURNING id""",
                (sensor["id"], sensor["plot_id"], r.seq, r.ts, r.level_cm, flags),
            ).fetchone()
            if inserted:
                stored += 1
                if flags:
                    flagged += 1
    received = len(body.readings)
    return {"received": received, "stored": stored, "duplicates": received - stored, "flagged": flagged}


# ---------- read API ----------

def check_range(from_, to) -> None:
    if to < from_:
        raise HTTPException(422, "'to' must not be before 'from'")


def round_cm(value) -> float | None:
    return None if value is None else round(float(value), 2)


def plot_sensor_ids(conn, plot_id: int) -> list[int]:
    return [s["id"] for s in conn.execute("SELECT id FROM sensors WHERE plot_id = %s ORDER BY id", (plot_id,))]


def reading_out(r: dict) -> dict:
    return {
        "id": r["id"], "sensor_id": r["sensor_id"], "seq": r["seq"], "version": r["version"],
        "ts": r["device_ts"], "level_cm": float(r["level_cm"]), "flags": r["flags"],
        "received_at": r["received_at"], "supersedes_id": r["supersedes_id"],
        "corrected_by": r["corrected_by"], "reason": r["correction_reason"],
    }


@app.get("/plots/{plot_id}/readings", tags=["read"])
def plot_readings(
    plot_id: int,
    from_: AwareDatetime = Query(alias="from"),
    to: AwareDatetime = Query(),
    limit: int = Query(500, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    user_id: int = Depends(current_user),
    conn=Depends(db.get_conn),
):
    """Readings with from <= ts < to (latest version of each), ordered by device time."""
    policy.authorize(conn, user_id, "plot", plot_id, policy.READ)
    check_range(from_, to)
    rows = conn.execute(
        """SELECT * FROM current_readings
           WHERE plot_id = %s AND device_ts >= %s AND device_ts < %s
           ORDER BY device_ts, sensor_id
           LIMIT %s OFFSET %s""",
        (plot_id, from_, to, limit, offset),
    ).fetchall()
    return {
        "items": [reading_out(r) for r in rows],
        "next_offset": offset + limit if len(rows) == limit else None,
    }


@app.get("/plots/{plot_id}/daily", tags=["read"])
def plot_daily(
    plot_id: int,
    from_: date = Query(alias="from"),
    to: date = Query(description="inclusive"),
    user_id: int = Depends(current_user),
    conn=Depends(db.get_conn),
):
    """One row per sensor per day (UTC), including days with no readings.
    min/max/mean leave out flagged readings; coverage = readings / 96."""
    policy.authorize(conn, user_id, "plot", plot_id, policy.READ)
    check_range(from_, to)
    start = datetime.combine(from_, time(), timezone.utc)
    end = datetime.combine(to + timedelta(days=1), time(), timezone.utc)
    rows = conn.execute(
        """SELECT sensor_id, device_ts::date AS day,
                  count(*) AS readings,
                  count(*) FILTER (WHERE cardinality(flags) > 0) AS flagged,
                  min(level_cm) FILTER (WHERE cardinality(flags) = 0) AS min_cm,
                  max(level_cm) FILTER (WHERE cardinality(flags) = 0) AS max_cm,
                  avg(level_cm) FILTER (WHERE cardinality(flags) = 0) AS mean_cm
           FROM current_readings
           WHERE plot_id = %s AND device_ts >= %s AND device_ts < %s
           GROUP BY sensor_id, day""",
        (plot_id, start, end),
    ).fetchall()
    stats = {(r["sensor_id"], r["day"]): r for r in rows}
    sensor_ids = plot_sensor_ids(conn, plot_id)

    summary = []
    day = from_
    while day <= to:
        for sensor_id in sensor_ids:
            s = stats.get((sensor_id, day))  # None means no readings that day: still shown
            count = s["readings"] if s else 0
            summary.append({
                "day": day, "sensor_id": sensor_id, "readings": count,
                "flagged": s["flagged"] if s else 0,
                "min_cm": round_cm(s["min_cm"]) if s else None,
                "max_cm": round_cm(s["max_cm"]) if s else None,
                "mean_cm": round_cm(s["mean_cm"]) if s else None,
                "coverage": round(count / config.EXPECTED_PER_DAY, 3),
            })
        day += timedelta(days=1)
    return summary


@app.get("/plots/{plot_id}/gaps", tags=["read"])
def plot_gaps(
    plot_id: int,
    from_: AwareDatetime = Query(alias="from"),
    to: AwareDatetime = Query(),
    min_hours: float = Query(6, gt=0),
    user_id: int = Depends(current_user),
    conn=Depends(db.get_conn),
):
    """For each sensor, every stretch longer than min_hours with no reading.
    The range edges count: a sensor silent from `from` or until `to` shows a gap too."""
    policy.authorize(conn, user_id, "plot", plot_id, policy.READ)
    check_range(from_, to)
    gaps = []
    for sensor_id in plot_sensor_ids(conn, plot_id):
        times = [r["device_ts"] for r in conn.execute(
            """SELECT device_ts FROM current_readings
               WHERE sensor_id = %s AND device_ts BETWEEN %s AND %s ORDER BY device_ts""",
            (sensor_id, from_, to),
        )]
        points = [from_] + times + [to]
        for start, end in zip(points, points[1:]):  # each pair of neighbouring times
            if end - start > timedelta(hours=min_hours):
                gaps.append({"sensor_id": sensor_id, "gap_start": start, "gap_end": end,
                             "hours": round((end - start).total_seconds() / 3600, 2)})
    return gaps


# ---------- corrections (audit trail) ----------

class CorrectionIn(BaseModel):
    level_cm: float = Field(ge=-9999, le=9999)
    reason: str = Field(min_length=3)


@app.post("/readings/{reading_id}/corrections", status_code=201, tags=["audit"])
def correct_reading(reading_id: int, body: CorrectionIn, user_id: int = Depends(current_user),
                    conn=Depends(db.get_conn)):
    """Adds a new version of the reading that points at the old one. Nothing is overwritten."""
    policy.authorize(conn, user_id, "reading", reading_id, policy.WRITE_DATA)
    original = conn.execute("SELECT sensor_id, seq FROM readings WHERE id = %s", (reading_id,)).fetchone()
    try:
        with conn.transaction():
            latest = conn.execute(
                "SELECT * FROM readings WHERE sensor_id = %s AND seq = %s ORDER BY version DESC LIMIT 1",
                (original["sensor_id"], original["seq"]),
            ).fetchone()
            new = conn.execute(
                """INSERT INTO readings (sensor_id, plot_id, seq, version, device_ts, level_cm, flags,
                                         supersedes_id, corrected_by, correction_reason)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                (latest["sensor_id"], latest["plot_id"], latest["seq"], latest["version"] + 1,
                 latest["device_ts"], body.level_cm, compute_flags(body.level_cm, latest["device_ts"]),
                 latest["id"], user_id, body.reason),
            ).fetchone()
    except psycopg.errors.UniqueViolation:  # someone else corrected it at the same moment
        raise HTTPException(409, "the reading was corrected at the same time, retry")
    return reading_out(new)


@app.get("/readings/{reading_id}/history", tags=["audit"])
def reading_history(reading_id: int, user_id: int = Depends(current_user), conn=Depends(db.get_conn)):
    """All versions of a reading, oldest first."""
    policy.authorize(conn, user_id, "reading", reading_id, policy.READ)
    original = conn.execute("SELECT sensor_id, seq FROM readings WHERE id = %s", (reading_id,)).fetchone()
    rows = conn.execute(
        "SELECT * FROM readings WHERE sensor_id = %s AND seq = %s ORDER BY version",
        (original["sensor_id"], original["seq"]),
    ).fetchall()
    return [reading_out(r) for r in rows]


# ---------- tamper evidence ----------

@app.get("/verify", tags=["tamper-evidence"], dependencies=[Depends(current_user)])
def verify(
    from_: AwareDatetime | None = Query(None, alias="from", description="only batches sealed at or after this"),
    to: AwareDatetime | None = Query(None, description="only batches sealed at or before this"),
    conn=Depends(db.get_conn),
):
    """Recompute the hashes and report readings changed or deleted after sealing (ids only)."""
    return seal.verify(conn, from_, to)
