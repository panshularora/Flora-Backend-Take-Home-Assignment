"""Tamper evidence: the hourly sealing job and /verify.

Each run of the job ("a seal") takes every reading that isn't sealed yet and:
  1. hashes each reading:                 reading_hash = sha256(all of its fields)
  2. hashes the batch, chained to the last:  batch_hash = sha256(prev_batch_hash + all reading hashes)
  3. stores the batch and every reading hash, and gives the batch hash to the anchor.
Changing any sealed reading changes its hash, so /verify can spot it.
Run on demand with: python -m app.seal
"""
import hashlib
import json
import logging
import time
from datetime import datetime, timezone

from app import db

GENESIS_HASH = "0" * 64  # the "previous hash" of the very first batch
log = logging.getLogger("seal")


class TableAnchor:
    """Where batch hashes are anchored: here, the `anchors` table.

    This is the interface the brief asks for: a blockchain writer with the same
    two methods (write, read) could replace this class without other changes.
    """

    def write(self, conn, batch_id: int, batch_hash: str) -> None:
        conn.execute("INSERT INTO anchors (batch_id, batch_hash) VALUES (%s, %s)", (batch_id, batch_hash))

    def read(self, conn, batch_id: int) -> str | None:
        row = conn.execute("SELECT batch_hash FROM anchors WHERE batch_id = %s", (batch_id,)).fetchone()
        return row["batch_hash"] if row else None


anchor = TableAnchor()


def utc(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).isoformat()


def reading_hash(r: dict) -> str:
    fields = [
        r["id"], r["sensor_id"], r["plot_id"], r["seq"], r["version"],
        utc(r["device_ts"]), str(r["level_cm"]), r["flags"], utc(r["received_at"]),
        r["supersedes_id"], r["corrected_by"], r["correction_reason"],
    ]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def batch_hash(prev_hash: str, reading_hashes: list[str]) -> str:
    return hashlib.sha256((prev_hash + "".join(reading_hashes)).encode()).hexdigest()


def seal_new_readings(conn) -> dict | None:
    """Seal every reading that isn't sealed yet. Returns None if there was nothing new."""
    with conn.transaction():
        # A lock so two runs at the same moment can't seal the same readings twice.
        conn.execute("SELECT pg_advisory_xact_lock(1)")
        readings = conn.execute(
            "SELECT * FROM readings WHERE id NOT IN (SELECT reading_id FROM seal_items) ORDER BY id"
        ).fetchall()
        if not readings:
            return None

        last = conn.execute("SELECT batch_hash FROM seal_batches ORDER BY id DESC LIMIT 1").fetchone()
        prev = last["batch_hash"] if last else GENESIS_HASH
        hashes = [reading_hash(r) for r in readings]
        new_hash = batch_hash(prev, hashes)
        sealed_at = datetime.now(timezone.utc)

        batch_id = conn.execute(
            "INSERT INTO seal_batches (sealed_at, reading_count, prev_hash, batch_hash) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            (sealed_at, len(readings), prev, new_hash),
        ).fetchone()["id"]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO seal_items (reading_id, batch_id, reading_hash) VALUES (%s, %s, %s)",
                [(r["id"], batch_id, h) for r, h in zip(readings, hashes)],
            )
        anchor.write(conn, batch_id, new_hash)

    return {"batch_id": batch_id, "sealed_at": sealed_at, "reading_count": len(readings), "batch_hash": new_hash}


def verify(conn, from_: datetime | None, to: datetime | None) -> dict:
    """Recompute the hashes of every batch sealed between from_ and to, and report what changed."""
    batches = conn.execute("SELECT * FROM seal_batches ORDER BY id").fetchall()
    changed, deleted, broken = [], [], []
    checked_batches = checked_readings = 0
    prev = GENESIS_HASH

    for b in batches:
        in_range = (from_ is None or b["sealed_at"] >= from_) and (to is None or b["sealed_at"] <= to)
        if in_range:
            checked_batches += 1
            items = conn.execute(
                "SELECT reading_id, reading_hash FROM seal_items WHERE batch_id = %s ORDER BY reading_id",
                (b["id"],),
            ).fetchall()
            checked_readings += len(items)
            current = {r["id"]: r for r in conn.execute(
                "SELECT * FROM readings WHERE id IN (SELECT reading_id FROM seal_items WHERE batch_id = %s)",
                (b["id"],),
            )}

            # 1. Every sealed reading must still exist and give the same hash.
            for item in items:
                r = current.get(item["reading_id"])
                if r is None:
                    deleted.append(item["reading_id"])
                elif reading_hash(r) != item["reading_hash"]:
                    changed.append(item["reading_id"])

            # 2. The batch itself must be intact, chained to the previous one, and match the anchor.
            reasons = []
            if b["prev_hash"] != prev:
                reasons.append("prev_hash does not match the previous batch")
            if batch_hash(b["prev_hash"], [i["reading_hash"] for i in items]) != b["batch_hash"]:
                reasons.append("batch hash does not match its sealed items")
            if anchor.read(conn, b["id"]) != b["batch_hash"]:
                reasons.append("batch hash does not match the anchor")
            if reasons:
                broken.append({"batch_id": b["id"], "reasons": reasons})
        prev = b["batch_hash"]

    return {
        "ok": not (changed or deleted or broken),
        "batches_checked": checked_batches,
        "readings_checked": checked_readings,
        "changed_readings": changed,
        "deleted_readings": deleted,
        "broken_batches": broken,
    }


def run_every(interval_seconds: int) -> None:
    """Background loop started with the API: seal once every interval."""
    while True:
        time.sleep(interval_seconds)
        try:
            with db.connect() as conn:
                log.info("seal run: %s", seal_new_readings(conn) or "nothing to seal")
        except Exception:
            log.exception("seal run failed")


if __name__ == "__main__":
    with db.connect() as conn:
        print(seal_new_readings(conn) or "nothing to seal")
