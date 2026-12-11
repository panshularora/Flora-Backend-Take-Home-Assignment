# Security

## How users authenticate

- `POST /auth/login` with email and password. Passwords are stored as bcrypt hashes (cost 12).
- On success the service returns a JWT signed with HS256 using `JWT_SECRET`. It holds `sub` (user id) and `exp` (12 hours by default). Every user endpoint requires `Authorization: Bearer <token>`.
- The token holds no roles. Roles are read from `project_members` on every request, so removing someone from a project or changing their role takes effect at once.

## How devices authenticate

- Sensors never log in as users. When an owner creates a sensor, the service makes a random 256-bit key (`secrets.token_urlsafe(32)`) and returns it **once**. Only its SHA-256 hash is stored.
- SHA-256, rather than bcrypt, is enough here. The key is long and random, so it can't be brute-forced like a human password, and a plain hash allows a direct indexed lookup.
- `/ingest` hashes the `X-Device-Key` header and looks the sensor up. Unknown or revoked keys get 401.
- An owner revokes a key with `POST /sensors/{id}/revoke`, which sets `revoked_at` and takes effect at once.
- A device key only lets the sensor add readings to its own plot. It can't read anything.

## How access is enforced

All checks live in `app/policy.py`. Each endpoint that touches one project's data calls one of `authorize_project / authorize_plot / authorize_sensor / authorize_reading` before doing anything else. Each check is one SQL query that joins the object to its project and to the caller's row in `project_members`. The two exceptions: `GET /projects`, which only lists the caller's own memberships, and `/verify`, which needs any valid token and returns only ids (see the production list below).

| Role | Read project data | Correct readings | Add plots, sensors, members; revoke keys |
|---|---|---|---|
| owner | yes | yes | yes |
| field | yes | yes | no |
| viewer | yes | no | no |
| not a member | 404 | 404 | 404 |

Non-members get 404 instead of 403, so they can't probe which plot ids exist.

**Why a central policy layer and not Postgres RLS.** One small module is easy to read, test and explain. The tests call every plot and reading endpoint as a member of another project, every write endpoint as a viewer, and every owner-only endpoint as field. The weakness is that a new endpoint that *forgets* to call the policy would leak. RLS would stop that at the database level, but it needs a per-request `SET app.user_id`, a non-superuser app role, and separate paths for ingest and the sealing job (which act for no user). I judged that too much for this scope. It's the first thing I would add before production (see below).

Readings are also protected inside the database: a trigger rejects every `UPDATE` and `DELETE` on `readings`, `seal_batches`, `seal_items` and `anchors`.

## Stolen device key

An attacker **could**:
- Send fake readings for that one sensor with sequence numbers it hasn't used yet. These would be stored, then sealed, and would look real.
- Claim sequence numbers the real sensor hasn't reached yet. When the real readings arrive later, they're skipped as duplicates. (Spotting this needs a check that seq numbers and timestamps move forward together, which isn't built.)
- Send up to 1,000 readings per request, with no rate limit, to fill the database.

An attacker **could not**:
- Read any data, or reach any other sensor, plot or project.
- Overwrite or delete existing readings. Sending a sequence number that's already stored is skipped as a duplicate, so stored history can't be replaced.
- Keep access after the owner revokes the key.

## Stolen user token

An attacker **could**, until the token expires (12 hours), use that user's role in that user's projects:
- read those projects' data (any role);
- add corrections to readings (field or owner). Each one is recorded under the victim's user id with a reason, and the original value is kept;
- add plots, sensors and members, or revoke keys (owner only). An owner token could add a new member, which gives lasting access.

An attacker **could not**:
- See or change anything in projects the user doesn't belong to.
- Edit or delete readings in place, or change sealed data without `/verify` catching it.
- Get the user's password. The token can't be turned back into it.

JWTs can't be revoked early in this version. The only server-side fix is to rotate `JWT_SECRET`, which logs everyone out.

## Threat outside the API: someone with database access

A database superuser can turn off the triggers and edit rows (the demo does this). `/verify` catches changed or deleted sealed readings, and a seal record changed to match them. Someone with full database access could still rewrite the whole chain *and* the `anchors` table consistently. That's why the anchor sits behind an interface: in production it would be written somewhere the database admin doesn't control. Readings inserted directly and never sent through `/ingest` would be sealed like any others.

## What I would change before production

1. Add Postgres RLS under the policy layer, with a non-superuser application role, so a forgotten check can't leak data.
2. Write anchors to a store outside this database (another account, a write-once object store, or a public chain).
3. Use short-lived access tokens with refresh tokens and a revocation list, and add a logout.
4. Rate limiting and request size limits on `/ingest` and `/auth/login`, and lockout after repeated failed logins.
5. Limit `/verify` to an auditor or owner role. It returns only ids today, but those ids come from every project.
6. Use HTTPS only, keep secrets in a secret manager (not env defaults), and require a strong `JWT_SECRET` at startup.
7. Per-device signing (an HMAC over each batch), so the key itself never travels over the network. Also key rotation, not only revocation.
8. Audit-log the admin actions (members added, sensors created or revoked). Today only reading corrections carry an author.
