-- FR-204 (M60): a recovered run whose workspace is gone records the loss once, by marking the old
-- workspace's row removed with reason `lost`, so a second recovery writes no second notice.
--
-- Idempotent (FR-17): the column's CHECK is replaced by one that also allows `lost`. schema.sql is
-- NOT edited.
ALTER TABLE workspaces DROP CONSTRAINT IF EXISTS workspaces_removed_reason_check;
ALTER TABLE workspaces ADD CONSTRAINT workspaces_removed_reason_check
    CHECK (removed_reason IN ('run_ended', 'released', 'aclose', 'reaped', 'lost'));
