-- Queryable projection of every tracked PR (design §14.3). The LangGraph
-- checkpoint tables live in the same database but are owned by PostgresSaver.setup().

CREATE TABLE IF NOT EXISTS pr_pipeline (
    thread_id          text PRIMARY KEY,            -- <owner>/<repo>#<number>
    repo               text NOT NULL,
    number             integer NOT NULL,
    account            text NOT NULL,
    state              text NOT NULL CHECK (state IN (
                           'awaiting_review', 'ready_to_merge', 'merging', 'deploying',
                           'deploy_failed', 'awaiting_manual_test', 'promoting',
                           'done', 'abandoned')),
    state_since        timestamptz NOT NULL DEFAULT now(),

    -- GitHub-derived: rebuildable by a re-fetch (§11.2)
    title              text,
    url                text,
    head_ref           text,
    base_ref           text,
    mergeable          text,
    merge_state_status text,
    review_decision    text,
    checks             text,
    merge_sha          text,
    deploy_sha         text,
    run_id             bigint,
    run_url            text,
    run_status         text,
    blocking_reason    text,
    last_checked_at    timestamptz,
    promoted_pr        integer,

    -- Human-authored: never derived from the checkpoint, so reconcile cannot destroy them (§14.4)
    nudged_at          timestamptz,
    test_attempts      integer NOT NULL DEFAULT 0,
    test_passed_at     timestamptz,
    dismissed_at       timestamptz,
    promoted_from      text REFERENCES pr_pipeline (thread_id),

    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (repo, number)
);

CREATE INDEX IF NOT EXISTS pr_pipeline_state_idx ON pr_pipeline (state);

-- Single-use merge authorizations (§10.1), bound to the exact head commit shown.
CREATE TABLE IF NOT EXISTS pr_merge_tokens (
    token      text PRIMARY KEY,
    thread_id  text NOT NULL REFERENCES pr_pipeline (thread_id),
    account    text NOT NULL,
    head_sha   text NOT NULL,
    expires_at timestamptz NOT NULL,
    used_at    timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
