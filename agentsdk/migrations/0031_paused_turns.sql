-- FR-196 (M57): the paused turn (P6-D16). A row per top-level leased run paused on tool approval,
-- written in the transaction that records the pause's interruptions and removed in the one that
-- appends the turn's TOOL message. `sequence_no` is the paused assistant message's. By position:
-- `finished` holds each call's result as the TOOL message will hold it, `prepared` each call still
-- to run (its post-hook call and the interruption that holds it, if any), `started` the positions
-- of prepared calls past their slot and before their step 6.
--
-- Idempotent (FR-17). schema.sql is NOT edited.
CREATE TABLE IF NOT EXISTS paused_turns (
    run_id      UUID        PRIMARY KEY REFERENCES runs (run_id) ON DELETE CASCADE,
    tenant_id   TEXT        NOT NULL,
    project_id  TEXT        NOT NULL,
    sequence_no INTEGER     NOT NULL,
    finished    JSONB       NOT NULL DEFAULT '{}'::jsonb,
    prepared    JSONB       NOT NULL DEFAULT '{}'::jsonb,
    started     JSONB       NOT NULL DEFAULT '[]'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
