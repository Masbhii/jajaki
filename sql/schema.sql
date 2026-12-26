-- Idempotent. Untuk pengembangan; produksi lewat Alembic.
CREATE TABLE IF NOT EXISTS leads (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source           text NOT NULL CHECK (source IN ('osm','csv','manual','places','gmaps','api')),
    source_ref       text NOT NULL,
    name             text NOT NULL,
    category         text,
    address          text,
    city             text,
    lat              double precision CHECK (lat BETWEEN -90 AND 90),
    lon              double precision CHECK (lon BETWEEN -180 AND 180),
    website          text CHECK (website IS NULL OR website ~ '^https?://'),
    phone            text CHECK (phone IS NULL OR phone ~ '^\+[1-9][0-9]{7,14}$'),
    wa_number        text CHECK (wa_number IS NULL OR wa_number ~ '^\+[1-9][0-9]{7,14}$'),
    email            text CHECK (email = lower(email)),
    email_source     text CHECK (email_source IN ('osm','csv','manual','scrape','places')),
    employees        int CHECK (employees > 0),
    size_bucket      text,
    wa_opt_in_at     timestamptz,
    wa_opt_in_note   text,
    fetched_at       timestamptz,
    last_activity_at timestamptz,
    deleted_at       timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, source_ref),
    CHECK (wa_opt_in_at IS NULL OR wa_opt_in_note IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS leads_live_idx ON leads (id) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS leads_email_idx ON leads (email) WHERE email IS NOT NULL;
CREATE INDEX IF NOT EXISTS leads_retention_idx ON leads (last_activity_at NULLS FIRST);

CREATE TABLE IF NOT EXISTS suppressions (
    address    text NOT NULL CHECK (address = lower(address)),
    channel    text NOT NULL DEFAULT 'email' CHECK (channel IN ('email','whatsapp')),
    reason     text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (address, channel)
);

CREATE TABLE IF NOT EXISTS campaigns (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name             text NOT NULL UNIQUE,
    subject_template text,
    body_template    text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS outbox (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    campaign    text NOT NULL REFERENCES campaigns (name) ON UPDATE CASCADE,
    lead_id     bigint NOT NULL REFERENCES leads (id) ON DELETE CASCADE,
    to_address  text NOT NULL CHECK (to_address = lower(to_address)),
    subject     text NOT NULL,
    body        text NOT NULL,
    status      text NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft','approved','sending','sent','failed','unknown','blocked')),
    attempts    int NOT NULL DEFAULT 0,
    claimed_at  timestamptz,
    sent_at     timestamptz,
    opened_at   timestamptz,
    replied_at  timestamptz,
    provider_id text,
    error       text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (campaign, to_address)
);
CREATE INDEX IF NOT EXISTS outbox_ready_idx ON outbox (id) WHERE status = 'approved';
CREATE INDEX IF NOT EXISTS outbox_claimed_idx ON outbox (claimed_at);

CREATE TABLE IF NOT EXISTS events (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    outbox_id  bigint REFERENCES outbox (id) ON DELETE CASCADE,
    lead_id    bigint,
    kind       text NOT NULL,
    detail     text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION touch_updated_at() RETURNS trigger AS $$
BEGIN NEW.updated_at = clock_timestamp(); RETURN NEW; END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS leads_touch ON leads;
CREATE TRIGGER leads_touch BEFORE UPDATE ON leads
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
DROP TRIGGER IF EXISTS outbox_touch ON outbox;
CREATE TRIGGER outbox_touch BEFORE UPDATE ON outbox
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
