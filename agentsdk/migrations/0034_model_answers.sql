-- FR-211 (M63): the recording a re-run serves (P6-D32). One `model_answers` row per model call of a
-- run, compaction calls included, written in its ModelCalled's transaction: `event_seq` is that
-- event's sequence_no (null under a sink that cannot join the transaction), `message_seq` the
-- assistant message's (null for a call that stored none), `request_hash` the SHA-256 of the request's
-- canonical JSON (null for a request that has none), `message` the model's answer before any
-- after_model hook, in the shape `messages` stores a message. Its tenancy is the run row's.
--
-- Interruptions gain the assistant message and position of the call they hold; rows written before
-- M63 have neither.
--
-- Idempotent (FR-17). Only a table and nullable columns are added (NFR-68). schema.sql is NOT edited.
CREATE TABLE IF NOT EXISTS model_answers (
    run_id            UUID        NOT NULL,
    tenant_id         TEXT        NOT NULL,
    project_id        TEXT        NOT NULL,
    ordinal           INTEGER     NOT NULL,
    event_seq         BIGINT,
    message_seq       BIGINT,
    turn              INTEGER     NOT NULL,
    purpose           TEXT        NOT NULL CHECK (purpose IN ('turn', 'compaction')),
    request_hash      TEXT,
    stop_reason       TEXT        NOT NULL,
    usage             JSONB       NOT NULL,
    cost_usd          NUMERIC,
    message           JSONB       NOT NULL,
    structured_output JSONB,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, ordinal),
    CONSTRAINT model_answers_event UNIQUE (run_id, event_seq),
    FOREIGN KEY (run_id, tenant_id, project_id) REFERENCES runs (run_id, tenant_id, project_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS model_answers_tenancy ON model_answers (tenant_id, project_id, run_id);

ALTER TABLE interruptions ADD COLUMN IF NOT EXISTS message_seq BIGINT;
ALTER TABLE interruptions ADD COLUMN IF NOT EXISTS position INTEGER;
