# AWD sensor ingestion service

A small FastAPI + PostgreSQL service. It takes water-level readings from AWD rice-plot sensors, stores them append-only with tamper evidence, and serves them only to members of the plot's project.

## Run it

You need Docker. No cloud accounts, and no setup: the defaults work on a laptop. To change them (database password, JWT secret, sealing interval), copy `.env.example` to `.env`.

```bash
docker compose up --build          # API on http://localhost:8000, OpenAPI page at /docs
```

In a second terminal, load the synthetic season and run the hourly sealing job once:

```bash
docker compose exec api python -m scripts.load_season
```

This creates demo users (password `demo-password`): `owner.a@example.com`, `field.a@example.com` and `viewer.a@example.com` on Project A (3 plots, 5 sensors), and `owner.b@example.com` on Project B (1 plot, 1 sensor). Plot ids and device keys go to `demo_keys.json` inside the API container (used by `scripts/resend_batch.py`). Start again from empty with `docker compose down -v`.

Run the tests (they use a separate `awd_test` database in the same Postgres):

```bash
docker compose exec api pytest -q
```

### Demo walkthrough (what the screen recording shows)

1. **Load the season**: `docker compose exec api python -m scripts.load_season`. It prints the duplicate, overlap and backlog uploads and their counts.
2. **Log in**: in `/docs`, call `POST /auth/login` as `owner.a@example.com`, then click *Authorize* and paste the token.
3. **Show a gap**: `GET /plots/1/gaps?from=2026-06-15T00:00:00Z&to=2026-09-23T00:00:00Z`. Sensor S2 (id 2) has a 120-hour monsoon gap (9 Jul 23:45 to 15 Jul 00:00). `GET /plots/1/daily?from=2026-07-08&to=2026-07-16` shows S2 at coverage 0 on 10–14 Jul while S1 stays at 1.0.
4. **Re-send a batch**: `docker compose exec api python -m scripts.resend_batch S3 20`. Result: `stored: 0, duplicates: 96`.
5. **Tamper with a row**, bypassing the append-only trigger as a database superuser could:
   ```bash
   docker compose exec db psql -U awd -c "SET session_replication_role = replica; UPDATE readings SET level_cm = 7.77 WHERE id = 1000;"
   ```
6. **Catch it**: `GET /verify` returns `ok: false, changed_readings: [1000]`.

## API

Full schema at `http://localhost:8000/docs`.

| Method | Path | Who |
|---|---|---|
| POST | `/auth/login` | anyone: email + password, returns a JWT |
| POST | `/ingest` | sensor: `X-Device-Key` header, up to 1,000 readings `{seq, ts, level_cm}` |
| GET | `/projects` | user: the projects you belong to |
| GET | `/projects/{id}/plots` | any member |
| POST | `/projects/{id}/plots`, `/projects/{id}/sensors`, `/projects/{id}/members` | owner |
| POST | `/sensors/{id}/revoke` | owner |
| GET | `/plots/{id}/readings?from&to&limit&offset` | any member |
| GET | `/plots/{id}/daily?from&to` (dates, inclusive) | any member |
| GET | `/plots/{id}/gaps?from&to&min_hours=6` | any member |
| POST | `/readings/{id}/corrections` | owner, field |
| GET | `/readings/{id}/history` | any member |
| GET | `/verify?from&to` | any logged-in user |

## Main design choices

- **Uniqueness.** A reading is identified by **(sensor, device sequence number)**. Ingest inserts each reading with `ON CONFLICT DO NOTHING`, inside one transaction per batch, so the same batch sent twice, an overlapping batch or a repeat inside one batch is counted as `duplicates`, never stored twice. The timestamp is not part of the key because device clocks drift. Late and out-of-order readings are just inserts.
- **Impossible values are flagged.** A level below −50 cm or above +40 cm, or a timestamp more than 5 minutes in the future, is stored with a `flags` array. Daily min/max/mean ignore flagged readings, but `readings` and `coverage` count them, and the flags are returned in the readings list.
- **Append-only readings.** A database trigger rejects `UPDATE` and `DELETE` on `readings`, `seal_batches`, `seal_items` and `anchors`. A correction inserts version *n+1* with `supersedes_id`, `corrected_by` and `correction_reason`. The `current_readings` view shows the latest version and `/history` shows all of them.
- **Access control in one place.** All checks go through `app/policy.py`. Each data endpoint first resolves the plot, sensor or reading to its project and the caller's role there, in a single SQL join. I chose this over Postgres RLS to keep it simple and easy to test; see SECURITY.md. A non-member gets 404, so other projects' ids aren't revealed. A member whose role is too low gets 403.
- **Tamper evidence.** The sealing job (in the API process, hourly; or `python -m app.seal`) takes every reading not sealed yet and hashes each row's fields. It then stores `batch_hash = sha256(prev_batch_hash ‖ reading hashes)`: a hash chain. The batch hash is passed to an anchor object (`TableAnchor`, which writes to an `anchors` table). A blockchain writer with the same `write`/`read` methods could replace it. `/verify` recomputes each reading's hash, the batch hash, the link to the previous batch and the anchor. It reports changed readings, deleted readings and broken batches. "Not sealed yet" means "no row in `seal_items`", not "id greater than the last one", so a reading from a slow transaction that commits late is never skipped.
- **Daily summary and gaps.** The daily summary has one row per sensor per UTC day, including empty days, with coverage = readings / 96. Gaps: for each sensor, walk its timestamps in order (with `from` and `to` added at the ends) and report every step longer than 6 hours. Because of the ends, a sensor silent at the start or end of the range, or the whole range, still shows up.
- **Simple stack.** Raw SQL with psycopg 3, plain `.sql` migrations with a short runner (`app/db.py`), no ORM. Small loops in Python where SQL would get clever.

## Assumptions

- Thresholds are inclusive: −50 cm and +40 cm are valid; a timestamp more than 5 minutes ahead of server time counts as "in the future".
- Device timestamps must include a timezone. Ones without are rejected with 422, not guessed.
- Days in the daily summary are UTC days.
- `/verify?from&to` filters batches by when they were sealed (`sealed_at`); without `from`/`to` it checks everything.
- Users, organisations and projects are created by the seed script; the API covers what the brief asks owners to do (add plots, sensors, members).

## Files

```
migrations/001_init.sql   schema, append-only triggers, current_readings view
app/main.py               all endpoints
app/policy.py             access rules (who may read/write what)
app/security.py           passwords, JWT, device keys
app/seal.py               sealing job, TableAnchor, verify
app/db.py, migrate.py     database connection and migration runner
scripts/generate.py       synthetic season
scripts/load_season.py    load the season through the API, seal once
scripts/resend_batch.py   re-send one batch (demo)
tests/                    pytest, against a real Postgres
```

## Libraries

FastAPI, Uvicorn, Pydantic (validation), psycopg 3, PyJWT, bcrypt, pytest, httpx; PostgreSQL 16.

## AI Tools Used

I have used chatgpt and gemini as the tools.
