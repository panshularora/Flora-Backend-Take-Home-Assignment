# Limitations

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
- **Same seq, different values is reported only as a duplicate.** If a device sends seq 100 again with another level, the second value is skipped silently, apart from being counted. It should be a separate `conflicts` count and stored for review.
- **Clock drift is flagged only when a timestamp is in the future.** A sensor that is a few minutes off is stored as reported. A timestamp in the past (for example the 1970 clock-reset case) is not flagged.
- **Timestamps far in the future count towards that day's readings and coverage** in the daily summary for that future day, though they are flagged. The gaps endpoint ignores them.
- **Pagination uses limit/offset.** If a backlog with earlier timestamps arrives while a client is paging, rows can shift between pages. Keyset pagination on `(device_ts, id)` would be better, but it has the same problem for backfilled data, so I kept the simpler one.
- **`/verify` ranges are by seal time (`sealed_at`), not by reading time.** I assumed "verify what was sealed between these times". An auditor asking about a season by device time would verify everything, or would need a lookup from reading time to batches.
- **The first seal after loading a season is one large batch** (about 57k readings). It's fine at this size, but a real job would cap batch size.
- **A `TRUNCATE` of `readings` is not blocked by the trigger** (row triggers don't fire on truncate). The tests rely on truncate, and `/verify` would still report every sealed reading as deleted.
- **Readings inserted directly into the database get sealed like real ones.** Sealing proves "unchanged since sealing", not "came through `/ingest`".
- **Daily summaries use UTC days**, not the plot's local day.
- **No sign-up or user management endpoints.** Users and organisations/projects are created by the seed script.
- **JWTs can't be revoked early, and there's no rate limiting** (see SECURITY.md).
- **Not production-hardened:** the sealing loop runs in the API process (several API replicas would each run it; the advisory lock keeps it correct but wasteful). There are no structured logs, metrics or CI.

## What I skipped on purpose

- Postgres row-level security. I used a central policy layer instead (reasons in SECURITY.md).
- Plot boundaries as polygons. A centre point is enough for the brief.
- All optional stretch goals: AWD drying events, rate limits, structured logs and `/health`, and CI.

## With another week

1. A `sensor_assignments` table with time ranges, plus a rebind endpoint.
2. RLS as defence in depth, and an auditor role for `/verify`.
3. Count conflicting duplicates separately, and handle device sequence resets.
4. Move the sealing job into its own worker or cron container, cap batch size, and anchor to an external store.
5. Rate limiting, size limits, structured logs and a CI workflow running the tests.
6. AWD drying-event analytics (dry spells below −15 cm and re-flooding), per plot and season.
7. Keyset pagination and plot-local time zones for the daily summary.
