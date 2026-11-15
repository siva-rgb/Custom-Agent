-- FR-191 (M55): a run's owner and the lease its Runner renews (P6-D5, P6-D13). Both NULL by
-- default: a run on the in-memory store takes none, and every row written before M55 has none.
-- An owner is host:pid:start, the Runner's id and a token fresh for each acquisition.
--
-- Idempotent (FR-17). schema.sql is NOT edited.
ALTER TABLE runs
    ADD COLUMN IF NOT EXISTS owner TEXT,
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ;
