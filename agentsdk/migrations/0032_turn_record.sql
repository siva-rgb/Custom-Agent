-- FR-202 (M59): the turn record (P6-D25). `paused_turns` now holds every tool turn of a recoverable
-- run, written with its assistant message; `paused` is true once the turn pauses for approval, set
-- by the transaction that records the pause's interruptions. The rows that exist were all written by
-- a pause (FR-196), so they are paused. The table keeps its name (P6-D25, NFR-64).
--
-- Idempotent (FR-17): the column is added, and the existing rows marked, only when it is missing, so
-- a rerun never marks a running turn's row paused. schema.sql is NOT edited.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_name = 'paused_turns' AND column_name = 'paused'
                     AND table_schema = current_schema()) THEN
        ALTER TABLE paused_turns ADD COLUMN paused BOOLEAN NOT NULL DEFAULT true;
        ALTER TABLE paused_turns ALTER COLUMN paused SET DEFAULT false;
    END IF;
END
$$;
