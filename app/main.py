import logging
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone

import jwt
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AwareDatetime, BaseModel, Field

from app import config, db, policy, seal, security

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.open_pool(config.DATABASE_URL)
    stop = threading.Event()
    if config.SEAL_INTERVAL_SECONDS > 0:
        threading.Thread(
            target=seal.run_forever, args=(db.pool, stop, config.SEAL_INTERVAL_SECONDS), daemon=True
        ).start()
    yield
    stop.set()
    db.close_pool()


app = FastAPI(title="AWD sensor ingestion service", lifespan=lifespan)
bearer = HTTPBearer()


# ---------- authentication ----------

def current_user(creds: HTTPAuthorizationCredentials = Depends(bearer)) -> int:
    try:
        return security.user_id_from_token(creds.credentials)
    except jwt.PyJWTError:
        raise HTTPException(401, "invalid or expired token")


def current_sensor(x_device_key: str = Header(), conn=Depends(db.get_conn)) -> dict:
    row = conn.execute(
        "SELECT id, plot_id, revoked_at FROM sensors WHERE key_hash = %s",
        (security.hash_device_key(x_device_key),),
    ).fetchone()
    if row is None or row["revoked_at"] is not None:
        raise HTTPException(401, "unknown or revoked device key")
    return row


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
    policy.authorize_project(conn, user_id, project_id, policy.READ)
    return conn.execute(
        "SELECT id, name, centre_lat, centre_lon FROM plots WHERE project_id = %s ORDER BY id", (project_id,)
    ).fetchall()


class PlotIn(BaseModel):
    name: str = Field(min_length=1)
    centre_lat: float = Field(ge=-90, le=90)
    centre_lon: float = Field(ge=-180, le=180)


@app.post("/projects/{project_id}/plots", status_code=201, tags=["projects"])
def create_plot(project_id: int, body: PlotIn, user_id: int = Depends(current_user), conn=Depends(db.get_conn)):
    policy.authorize_project(conn, user_id, project_id, policy.ADMIN)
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
    policy.authorize_project(conn, user_id, project_id, policy.ADMIN)
    plot = conn.execute("SELECT project_id FROM plots WHERE id = %s", (body.plot_id,)).fetchone()
    if plot is None or plot["project_id"] != project_id:
        raise HTTPException(404, "plot not found in this project")
    key = security.new_device_key()
    try:
        row = conn.execute(
            "INSERT INTO sensors (plot_id, serial, key_hash) VALUES (%s, %s, %s) RETURNING id, plot_id, serial",
            (body.plot_id, body.serial, security.hash_device_key(key)),
        ).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "a sensor with this serial already exists")
    # The plain key is returned once; only its hash is stored.
    return {**row, "device_key": key}


@app.post("/sensors/{sensor_id}/revoke", tags=["projects"])
def revoke_sensor(sensor_id: int, user_id: int = Depends(current_user), conn=Depends(db.get_conn)):
    policy.authorize_sensor(conn, user_id, sensor_id, policy.ADMIN)
    conn.execute("UPDATE sensors SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL", (sensor_id,))
    return {"sensor_id": sensor_id, "revoked": True}


class MemberIn(BaseModel):
    email: str
    role: str = Field(pattern="^(owner|field|viewer)$")


@app.post("/projects/{project_id}/members", tags=["projects"])
def add_member(project_id: int, body: MemberIn, user_id: int = Depends(current_user), conn=Depends(db.get_conn)):
    policy.authorize_project(conn, user_id, project_id, policy.ADMIN)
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


def compute_flags(level_cm: float, ts: datetime, now: datetime) -> list[str]:
    flags = []
    if level_cm < config.LEVEL_MIN_CM or level_cm > config.LEVEL_MAX_CM:
        flags.append("level_out_of_range")
    if ts > now + timedelta(minutes=config.FUTURE_TOLERANCE_MINUTES):
        flags.append("future_timestamp")
    return flags


@app.post("/ingest", tags=["ingest"])
def ingest(body: IngestIn, sensor: dict = Depends(current_sensor), conn=Depends(db.get_conn)):
    """A reading is unique by (sensor, seq). Anything already stored is skipped as a duplicate."""
    now = datetime.now(timezone.utc)
    rs = body.readings
    flags = [",".join(compute_flags(r.level_cm, r.ts, now)) for r in rs]
    with conn.transaction():
        inserted = conn.execute(
            """INSERT INTO readings (sensor_id, plot_id, seq, device_ts, level_cm, flags)
               SELECT %s, %s, t.seq, t.ts, t.level, string_to_array(t.flags, ',')
               FROM unnest(%s::bigint[], %s::timestamptz[], %s::numeric[], %s::text[]) AS t(seq, ts, level, flags)
               ON CONFLICT (sensor_id, seq, version) DO NOTHING
               RETURNING cardinality(flags) > 0 AS flagged""",
            (sensor["id"], sensor["plot_id"], [r.seq for r in rs], [r.ts for r in rs],
             [r.level_cm for r in rs], flags),
        ).fetchall()
    stored = len(inserted)
    return {
        "received": len(rs),
        "stored": stored,
        "duplicates": len(rs) - stored,
        "flagged": sum(1 for row in inserted if row["flagged"]),
    }


# ---------- read API ----------

def check_range(from_, to) -> None:
    if to < from_:
        raise HTTPException(422, "'to' must not be before 'from'")


def round_cm(value) -> float | None:
    return None if value is None else round(float(value), 2)

def reading_out(r: dict) -> dict:
    return {
        "id": r["id"], "sensor_id": r["sensor_id"], "seq": r["seq"], "version": r["version"],
        "ts": r["device_ts"], "level_cm": float(r["level_cm"]), "flags": r["flags"],
        "received_at": r["received_at"],
    }


@app.get("/plots/{plot_id}/readings", tags=["read"])
def plot_readings(
    plot_id: int,
    from_: datetime = Query(alias="from"),
    to: datetime = Query(),
    limit: int = Query(500, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    user_id: int = Depends(current_user),
    conn=Depends(db.get_conn),
):
    """Current version of each reading with from <= ts < to, ordered by device time."""
    policy.authorize_plot(conn, user_id, plot_id, policy.READ)
    check_range(from_, to)
    rows = conn.execute(
        """SELECT * FROM current_readings
           WHERE plot_id = %s AND device_ts >= %s AND device_ts < %s
           ORDER BY device_ts, sensor_id, seq
           LIMIT %s OFFSET %s""",
        (plot_id, from_, to, limit + 1, offset),
    ).fetchall()
    has_more = len(rows) > limit
    return {
        "items": [reading_out(r) for r in rows[:limit]],
        "next_offset": offset + limit if has_more else None,
    }


@app.get("/plots/{plot_id}/daily", tags=["read"])
def plot_daily(
    plot_id: int,
    from_: date = Query(alias="from"),
    to: date = Query(description="inclusive"),
    user_id: int = Depends(current_user),
    conn=Depends(db.get_conn),
):
    """One row per sensor per UTC day, including days with no readings.
    min/max/mean ignore flagged readings; coverage = readings / 96."""
    policy.authorize_plot(conn, user_id, plot_id, policy.READ)
    check_range(from_, to)
    rows = conn.execute(
        """WITH days AS (
               SELECT d::date AS day FROM generate_series(%(from)s::date, %(to)s::date, interval '1 day') d
           ),
           plot_sensors AS (
               SELECT id AS sensor_id FROM sensors WHERE plot_id = %(plot)s
               UNION SELECT DISTINCT sensor_id FROM readings WHERE plot_id = %(plot)s
           ),
           agg AS (
               SELECT sensor_id, device_ts::date AS day,
                      count(*) AS readings,
                      count(*) FILTER (WHERE cardinality(flags) > 0) AS flagged,
                      min(level_cm) FILTER (WHERE cardinality(flags) = 0) AS min_cm,
                      max(level_cm) FILTER (WHERE cardinality(flags) = 0) AS max_cm,
                      avg(level_cm) FILTER (WHERE cardinality(flags) = 0) AS mean_cm
               FROM current_readings
               WHERE plot_id = %(plot)s AND device_ts >= %(from)s::date AND device_ts < %(to)s::date + 1
               GROUP BY 1, 2
           )
           SELECT d.day, s.sensor_id, coalesce(a.readings, 0) AS readings, coalesce(a.flagged, 0) AS flagged,
                  a.min_cm, a.max_cm, a.mean_cm
           FROM days d CROSS JOIN plot_sensors s
           LEFT JOIN agg a ON a.day = d.day AND a.sensor_id = s.sensor_id
           ORDER BY d.day, s.sensor_id""",
        {"plot": plot_id, "from": from_, "to": to},
    ).fetchall()
    return [
        {
            "day": r["day"], "sensor_id": r["sensor_id"], "readings": r["readings"], "flagged": r["flagged"],
            "min_cm": round_cm(r["min_cm"]), "max_cm": round_cm(r["max_cm"]), "mean_cm": round_cm(r["mean_cm"]),
            "coverage": round(r["readings"] / config.EXPECTED_PER_DAY, 3),
        }
        for r in rows
    ]


@app.get("/plots/{plot_id}/gaps", tags=["read"])
def plot_gaps(
    plot_id: int,
    from_: datetime = Query(alias="from"),
    to: datetime = Query(),
    min_hours: float = Query(6, gt=0),
    user_id: int = Depends(current_user),
    conn=Depends(db.get_conn),
):
    """Per sensor, every stretch longer than min_hours with no reading, including a gap
    at the start (from -> first reading) or end (last reading -> to) of the range."""
    policy.authorize_plot(conn, user_id, plot_id, policy.READ)
    check_range(from_, to)
    rows = conn.execute(
        """WITH plot_sensors AS (
               SELECT id AS sensor_id FROM sensors WHERE plot_id = %(plot)s
               UNION SELECT DISTINCT sensor_id FROM readings WHERE plot_id = %(plot)s
           ),
           points AS (
               SELECT sensor_id, device_ts AS ts FROM current_readings
               WHERE plot_id = %(plot)s AND device_ts BETWEEN %(from)s AND %(to)s
                 AND NOT ('future_timestamp' = ANY(flags))
               UNION ALL SELECT sensor_id, %(from)s::timestamptz FROM plot_sensors
               UNION ALL SELECT sensor_id, %(to)s::timestamptz FROM plot_sensors
           ),
           steps AS (
               SELECT sensor_id, lag(ts) OVER (PARTITION BY sensor_id ORDER BY ts) AS gap_start, ts AS gap_end
               FROM points
           )
           SELECT sensor_id, gap_start, gap_end FROM steps
           WHERE gap_end - gap_start > make_interval(secs => %(secs)s)
           ORDER BY sensor_id, gap_start""",
        {"plot": plot_id, "from": from_, "to": to, "secs": min_hours * 3600},
    ).fetchall()
    return [
        {**r, "hours": round((r["gap_end"] - r["gap_start"]).total_seconds() / 3600, 2)}
        for r in rows
    ]


# ---------- corrections (audit trail) ----------

class CorrectionIn(BaseModel):
    level_cm: float = Field(ge=-9999, le=9999)
    reason: str = Field(min_length=3)


@app.post("/readings/{reading_id}/corrections", status_code=201, tags=["audit"])
def correct_reading(reading_id: int, body: CorrectionIn, user_id: int = Depends(current_user),
                    conn=Depends(db.get_conn)):
    """Adds a new version of the reading. The original row is never changed."""
    r = policy.authorize_reading(conn, user_id, reading_id, policy.WRITE_DATA)
    try:
        with conn.transaction():
            latest = conn.execute(
                "SELECT * FROM readings WHERE sensor_id = %s AND seq = %s ORDER BY version DESC LIMIT 1",
                (r["sensor_id"], r["seq"]),
            ).fetchone()
            new = conn.execute(
                """INSERT INTO readings (sensor_id, plot_id, seq, version, device_ts, level_cm, flags,
                                         supersedes_id, corrected_by, correction_reason)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                (latest["sensor_id"], latest["plot_id"], latest["seq"], latest["version"] + 1,
                 latest["device_ts"], body.level_cm,
                 compute_flags(body.level_cm, latest["device_ts"], datetime.now(timezone.utc)),
                 latest["id"], user_id, body.reason),
            ).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "the reading was corrected at the same time, retry")
    return {**reading_out(new), "supersedes_id": new["supersedes_id"],
            "corrected_by": new["corrected_by"], "reason": new["correction_reason"]}


@app.get("/readings/{reading_id}/history", tags=["audit"])
def reading_history(reading_id: int, user_id: int = Depends(current_user), conn=Depends(db.get_conn)):
    """All versions of a reading, oldest first."""
    r = policy.authorize_reading(conn, user_id, reading_id, policy.READ)
    rows = conn.execute(
        "SELECT * FROM readings WHERE sensor_id = %s AND seq = %s ORDER BY version",
        (r["sensor_id"], r["seq"]),
    ).fetchall()
    return [
        {**reading_out(x), "supersedes_id": x["supersedes_id"], "corrected_by": x["corrected_by"],
         "reason": x["correction_reason"]}
        for x in rows
    ]


# ---------- tamper evidence ----------

@app.get("/verify", tags=["tamper-evidence"], dependencies=[Depends(current_user)])
def verify(
    from_: datetime | None = Query(None, alias="from", description="sealed_at lower bound"),
    to: datetime | None = Query(None, description="sealed_at upper bound"),
    conn=Depends(db.get_conn),
):
    """Recompute the hashes of every batch sealed in the range and report readings
    that were changed or deleted after sealing. Returns ids only, no reading values."""
    return seal.verify(conn, from_, to)
