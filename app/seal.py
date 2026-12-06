"""Tamper-evidence: the hourly sealing job and /verify.

Every run takes all readings not sealed yet, hashes each one, and builds
    batch_hash = sha256(prev_batch_hash + reading_hash_1 + reading_hash_2 + ...)
so the batches form a hash chain. The batch hash is handed to an AnchorWriter.
Run on demand with: python -m app.seal
"""
import hashlib
import json
import logging
import threading
from datetime import datetime, timezone
from typing import Protocol

GENESIS_HASH = "0" * 64
SEAL_LOCK_ID = 7001  # pg advisory lock so two runs can never seal at the same time

log = logging.getLogger("seal")


class AnchorWriter(Protocol):
    """Where batch hashes are published. Swap in a blockchain writer later."""

    def write(self, conn, batch_id: int, batch_hash: str) -> None: ...

    def read(self, conn, batch_id: int) -> str | None: ...


class TableAnchorWriter:
    """Default writer: an append-only table in the same database."""

    def write(self, conn, batch_id: int, batch_hash: str) -> None:
        conn.execute("INSERT INTO anchors (batch_id, batch_hash) VALUES (%s, %s)", (batch_id, batch_hash))

    def read(self, conn, batch_id: int) -> str | None:
        row = conn.execute("SELECT batch_hash FROM anchors WHERE batch_id = %s", (batch_id,)).fetchone()
        return row["batch_hash"] if row else None


def _ts(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def reading_hash(r: dict) -> str:
    """Hash of every stored field of a reading, in a fixed order."""
    fields = [
        r["id"], r["sensor_id"], r["plot_id"], r["seq"], r["version"],
        _ts(r["device_ts"]), str(r["level_cm"]), sorted(r["flags"]), _ts(r["received_at"]),
        r["supersedes_id"], r["corrected_by"], r["correction_reason"],
    ]
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def batch_hash(prev_hash: str, reading_hashes: list[str]) -> str:
    return hashlib.sha256((prev_hash + "".join(reading_hashes)).encode()).hexdigest()


def seal_new_readings(conn, anchor: AnchorWriter | None = None) -> dict | None:
    """Seal every reading that is not sealed yet. Returns None if there was nothing to seal."""
    anchor = anchor or TableAnchorWriter()
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (SEAL_LOCK_ID,))
        rows = conn.execute(
            """SELECT r.* FROM readings r
               WHERE NOT EXISTS (SELECT 1 FROM seal_items s WHERE s.reading_id = r.id)
               ORDER BY r.id"""
        ).fetchall()
        if not rows:
            return None

        last = conn.execute("SELECT batch_hash FROM seal_batches ORDER BY id DESC LIMIT 1").fetchone()
        prev = last["batch_hash"] if last else GENESIS_HASH
        hashes = [reading_hash(r) for r in rows]
        new_hash = batch_hash(prev, hashes)
        sealed_at = datetime.now(timezone.utc)

        batch_id = conn.execute(
            """INSERT INTO seal_batches (sealed_at, reading_count, prev_hash, batch_hash)
               VALUES (%s, %s, %s, %s) RETURNING id""",
            (sealed_at, len(rows), prev, new_hash),
        ).fetchone()["id"]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO seal_items (reading_id, batch_id, reading_hash) VALUES (%s, %s, %s)",
                [(r["id"], batch_id, h) for r, h in zip(rows, hashes)],
            )
        anchor.write(conn, batch_id, new_hash)

    return {"batch_id": batch_id, "sealed_at": sealed_at, "reading_count": len(rows), "batch_hash": new_hash}


def verify(conn, from_: datetime | None, to: datetime | None, anchor: AnchorWriter | None = None) -> dict:
    """Recompute everything for batches sealed in [from_, to] and report what no longer matches."""
    anchor = anchor or TableAnchorWriter()
    batches = conn.execute(
        """SELECT * FROM seal_batches
           WHERE (%(from)s::timestamptz IS NULL OR sealed_at >= %(from)s)
             AND (%(to)s::timestamptz IS NULL OR sealed_at <= %(to)s)
           ORDER BY id""",
        {"from": from_, "to": to},
    ).fetchall()

    result = {"ok": True, "batches_checked": len(batches), "readings_checked": 0,
              "changed_readings": [], "deleted_readings": [], "broken_batches": []}
    if not batches:
        return result

    before = conn.execute(
        "SELECT batch_hash FROM seal_batches WHERE id < %s ORDER BY id DESC LIMIT 1", (batches[0]["id"],)
    ).fetchone()
    expected_prev = before["batch_hash"] if before else GENESIS_HASH

    items = conn.execute(
        """SELECT s.batch_id, s.reading_id AS sealed_id, s.reading_hash AS sealed_hash, r.*
           FROM seal_items s LEFT JOIN readings r ON r.id = s.reading_id
           WHERE s.batch_id = ANY(%s)
           ORDER BY s.batch_id, s.reading_id""",
        ([b["id"] for b in batches],),
    ).fetchall()
    by_batch: dict[int, list[dict]] = {}
    for item in items:
        by_batch.setdefault(item["batch_id"], []).append(item)

    for b in batches:
        batch_items = by_batch.get(b["id"], [])
        result["readings_checked"] += len(batch_items)

        # 1. Each sealed reading must still exist and hash to the same value.
        for item in batch_items:
            if item["id"] is None:
                result["deleted_readings"].append(item["sealed_id"])
            elif reading_hash(item) != item["sealed_hash"]:
                result["changed_readings"].append(item["sealed_id"])

        # 2. The batch record itself must be intact and linked to the previous batch.
        reasons = []
        if b["prev_hash"] != expected_prev:
            reasons.append("prev_hash does not match the previous batch")
        if len(batch_items) != b["reading_count"]:
            reasons.append("number of sealed items changed")
        if batch_hash(b["prev_hash"], [i["sealed_hash"] for i in batch_items]) != b["batch_hash"]:
            reasons.append("batch hash does not match its sealed items")
        if anchor.read(conn, b["id"]) != b["batch_hash"]:
            reasons.append("batch hash does not match the anchor")
        if reasons:
            result["broken_batches"].append({"batch_id": b["id"], "reasons": reasons})
        expected_prev = b["batch_hash"]

    result["ok"] = not (result["changed_readings"] or result["deleted_readings"] or result["broken_batches"])
    return result


def run_forever(pool, stop: threading.Event, interval_seconds: int) -> None:
    """Background loop started by the API: seal every `interval_seconds`."""
    while not stop.wait(interval_seconds):
        try:
            with pool.connection() as conn:
                info = seal_new_readings(conn)
            log.info("seal run: %s", info or "nothing to seal")
        except Exception:
            log.exception("seal run failed")


if __name__ == "__main__":
    import psycopg
    from psycopg.rows import dict_row

    from app import config

    with psycopg.connect(config.DATABASE_URL, row_factory=dict_row, autocommit=True) as c:
        print(seal_new_readings(c) or "nothing to seal")
