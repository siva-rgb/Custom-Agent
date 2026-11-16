-- FR-195 (M56): a claim-lock's hold across processes is a lease row, not a session-level advisory
-- lock on a pooled connection (P6-D8, P6-D17). A row per held key: a holder token unique to the
-- acquisition and an expiry the holder's renewer extends, judged by the database's clock. Taken
-- when free or lapsed, deleted by its holder when its operation ends; a dead holder's row stays
-- until its key is taken again.
--
-- Idempotent (FR-17). schema.sql is NOT edited.
CREATE TABLE IF NOT EXISTS claim_leases (
    lock_key   TEXT PRIMARY KEY,
    holder     UUID NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);
