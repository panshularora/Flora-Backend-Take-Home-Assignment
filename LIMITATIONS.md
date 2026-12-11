# Limitations

Every core requirement in the brief is built and tested. Nothing required was dropped. Below: what works, where it falls short of the real world, what I left out on purpose (all of it optional or an either/or choice the brief allows), and what I'd do next.

## What works and is tested

- Ingest with device keys: duplicate, overlapping and repeated-within-batch readings are skipped and counted. Late and out-of-order readings are accepted. Impossible levels and future timestamps are stored and flagged. Batches over 1,000 readings and timestamps without a timezone are rejected (422). Revoked and unknown keys get 401.
- Access rules: another project's plot or reading returns 404. Viewer writes and field admin actions return 403.
- Readings list with pagination, daily summary with empty days shown, and gaps (including at the range edges and for a sensor that never reported).
- Corrections as new versions, with author and reason. Direct `UPDATE`/`DELETE` blocked by a trigger.
- Hash-chain sealing, and `/verify` catching an edited reading, a deleted reading and a tampered seal record.
- Synthetic season generator and loader, running through the real API.

## What doesn't work, or works only partly

- **Moving a sensor to another plot is not supported.** `sensors.plot_id` can only be set when the sensor is created, and there is no rebind endpoint or assignment history. Each reading stores the plot it was ingested for. So if a sensor were moved, a backlog recorded at the old plot but uploaded after the move would be attributed to the new plot. The proper fix is a `sensor_assignments` table with time ranges, choosing the plot by the reading's device timestamp.
- **A device sequence reset (for example after a firmware reflash) looks like duplicates.** New readings would reuse old seq numbers and be skipped. The fix would be a device "boot id" or epoch in the uniqueness key.
- **Same seq, different values is reported only as a duplicate.** If a device sends seq 100 again with another level, the second value is skipped and counted as a duplicate, with no sign that it differed. It should be counted separately as a conflict and stored for review.
- **Clock drift is flagged only when a timestamp is in the future.** A sensor that is a few minutes off is stored as reported. A timestamp in the past (for example the 1970 clock-reset case) is not flagged.
- **A flagged future reading still counts as data** (towards coverage, and as "not a gap") if someone asks about that future period.
- **Ingest inserts readings one at a time** inside one transaction. A 1,000-reading batch is still fast locally, and the full season loads in about 30 seconds. A bulk insert would be faster but harder to read. I chose readability.
- **Pagination uses limit/offset.** If a backlog with earlier timestamps arrives while a client is paging, rows can shift between pages. Keyset pagination on `(device_ts, id)` would be better, but it has the same problem for backfilled data, so I kept the simpler one.
- **`/verify` ranges are by seal time (`sealed_at`), not by reading time.** I assumed "verify what was sealed between these times". An auditor asking about a season by device time would verify everything, or would need a lookup from reading time to batches.
- **The first seal after loading a season is one large batch** (about 57k readings). It's fine at this size, but a real job would cap batch size.
- **A `TRUNCATE` of `readings` is not blocked by the trigger** (row triggers don't fire on truncate). The tests rely on truncate, and `/verify` would still report every sealed reading as deleted.
- **Readings inserted directly into the database get sealed like real ones.** Sealing proves "unchanged since sealing", not "came through `/ingest`".
- **Daily summaries use UTC days**, not the plot's local day.
- **JWTs can't be revoked early, and there's no rate limiting** (see SECURITY.md).
- **The sealing loop runs inside the API process.** With several API replicas, each would run it. An advisory lock keeps this correct, but it's wasteful.

## What I skipped on purpose, and why

- **Postgres row-level security.** The brief allows RLS, a central policy layer, or both. I chose the policy layer alone because it's simpler to read, test and change live. I'd add RLS before production (reasons in SECURITY.md).
- **Plot boundaries as polygons.** The brief allows "a simple boundary or centre point". A centre point is enough for anything the service computes.
- **Sign-up and user/organisation management endpoints.** The brief asks that users sign in, not sign up. Users, organisations and projects are created by the seed script. Owners add plots, sensors and members through the API, as asked.
- **All optional stretch goals** (AWD drying events, rate and size limits on `/ingest`, structured logs and `/health`, CI). The brief says they're only for after the core is done and "none of these is needed for a strong score". It also asks for a smaller finished service over a larger one. I spent the time on tests and these notes instead.
- **Moving a sensor between plots.** The brief asks that a sensor be bound to one plot at a time, and it is. Moving one wasn't asked for, and doing it properly needs the assignment history described above.

## With another week

1. A `sensor_assignments` table with time ranges, plus a rebind endpoint.
2. RLS as defence in depth, and an auditor role for `/verify`.
3. Count conflicting duplicates separately, and handle device sequence resets.
4. Move the sealing job into its own worker or cron container, cap batch size, and anchor to an external store.
5. Rate limiting, size limits, structured logs and a CI workflow running the tests.
6. AWD drying-event analytics (dry spells below −15 cm and re-flooding), per plot and season.
7. Keyset pagination and plot-local time zones for the daily summary.
