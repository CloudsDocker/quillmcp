-- Morning approval queue (design 2026-10-29 §3). Human-authored columns: they are
-- deliberately outside store.PROJECTED_COLUMNS so reconcile() cannot clobber them (§14.4).
--
-- These only ever arm a reminder. Nothing in this feature merges without the
-- operator's explicit approval through pr_merge_preview + pr_merge (§0).

-- merge_nudged_at: the sweep repeats across the morning window (slots are jittered
-- inside it), so this is what stops a second buzz for the same PR on the same day
-- while still allowing a fresh nudge the next morning.

ALTER TABLE pr_pipeline
    ADD COLUMN IF NOT EXISTS merge_queued_at  timestamptz,
    ADD COLUMN IF NOT EXISTS merge_queued_sha text,
    ADD COLUMN IF NOT EXISTS merge_nudged_at  timestamptz;

-- The morning sweep asks for "ready_to_merge rows whose slot has arrived".
CREATE INDEX IF NOT EXISTS pr_pipeline_merge_queued_idx
    ON pr_pipeline (merge_queued_at)
    WHERE merge_queued_at IS NOT NULL;
