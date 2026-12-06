-- Initial schema for the AWD sensor ingestion service.

CREATE TABLE organisations (
    id          bigserial PRIMARY KEY,
    name        text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE projects (
    id               bigserial PRIMARY KEY,
    organisation_id  bigint NOT NULL REFERENCES organisations(id),
    name             text NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE users (
    id             bigserial PRIMARY KEY,
    email          text NOT NULL UNIQUE,
    password_hash  text NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now()
);

-- A user belongs to projects with a role.
CREATE TABLE project_members (
    project_id  bigint NOT NULL REFERENCES projects(id),
    user_id     bigint NOT NULL REFERENCES users(id),
    role        text NOT NULL CHECK (role IN ('owner', 'field', 'viewer')),
    PRIMARY KEY (project_id, user_id)
);

-- A plot is described by its centre point.
CREATE TABLE plots (
    id          bigserial PRIMARY KEY,
    project_id  bigint NOT NULL REFERENCES projects(id),
    name        text NOT NULL,
    centre_lat  double precision NOT NULL CHECK (centre_lat BETWEEN -90 AND 90),
    centre_lon  double precision NOT NULL CHECK (centre_lon BETWEEN -180 AND 180),
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- A sensor is bound to exactly one plot at a time (plot_id).
-- Its device key is stored only as a SHA-256 hash; revoked_at disables it.
CREATE TABLE sensors (
    id          bigserial PRIMARY KEY,
    plot_id     bigint NOT NULL REFERENCES plots(id),
    serial      text NOT NULL UNIQUE,
    key_hash    text NOT NULL UNIQUE,
    revoked_at  timestamptz,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Readings are append-only. A reading is identified by (sensor_id, seq):
-- the device sequence number. A correction is a new row with version + 1
-- that points at the row it supersedes and records who changed it and why.
CREATE TABLE readings (
    id                 bigserial PRIMARY KEY,
    sensor_id          bigint NOT NULL REFERENCES sensors(id),
    plot_id            bigint NOT NULL REFERENCES plots(id),  -- plot the sensor was bound to at ingest
    seq                bigint NOT NULL,
    version            int NOT NULL DEFAULT 1,
    device_ts          timestamptz NOT NULL,
    level_cm           numeric(6, 2) NOT NULL,
    flags              text[] NOT NULL DEFAULT '{}',
    received_at        timestamptz NOT NULL DEFAULT now(),
    supersedes_id      bigint UNIQUE REFERENCES readings(id),
    corrected_by       bigint REFERENCES users(id),
    correction_reason  text,
    UNIQUE (sensor_id, seq, version),
    CHECK ((version = 1) = (supersedes_id IS NULL)),
    CHECK ((version = 1) = (corrected_by IS NULL AND correction_reason IS NULL))
);

CREATE INDEX readings_plot_ts ON readings (plot_id, device_ts);

-- The current value of each reading is the version nobody has superseded.
CREATE VIEW current_readings AS
SELECT r.*
FROM readings r
WHERE NOT EXISTS (SELECT 1 FROM readings c WHERE c.supersedes_id = r.id);

-- Tamper evidence: each run of the sealing job creates one batch.
-- batch_hash = sha256(prev_hash + hashes of the readings in the batch).
CREATE TABLE seal_batches (
    id             bigserial PRIMARY KEY,
    sealed_at      timestamptz NOT NULL,
    reading_count  int NOT NULL,
    prev_hash      text NOT NULL,
    batch_hash     text NOT NULL UNIQUE
);

-- The hash of every reading at the moment it was sealed. A reading is sealed once.
-- No foreign key to readings on purpose: a deleted reading must leave its seal behind.
CREATE TABLE seal_items (
    reading_id    bigint PRIMARY KEY,
    batch_id      bigint NOT NULL REFERENCES seal_batches(id),
    reading_hash  text NOT NULL
);

CREATE INDEX seal_items_batch ON seal_items (batch_id);

-- Where the default AnchorWriter writes batch hashes. A blockchain or other
-- external writer could replace it without touching the rest of the job.
CREATE TABLE anchors (
    batch_id     bigint PRIMARY KEY REFERENCES seal_batches(id),
    batch_hash   text NOT NULL,
    anchored_at  timestamptz NOT NULL DEFAULT now()
);

-- Readings and seal records can never be updated or deleted through normal SQL.
CREATE FUNCTION forbid_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'table % is append-only', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER readings_append_only BEFORE UPDATE OR DELETE ON readings
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER seal_batches_append_only BEFORE UPDATE OR DELETE ON seal_batches
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER seal_items_append_only BEFORE UPDATE OR DELETE ON seal_items
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER anchors_append_only BEFORE UPDATE OR DELETE ON anchors
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
