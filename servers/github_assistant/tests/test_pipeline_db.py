from datetime import datetime, timedelta, timezone

import pytest

import github
import pipeline
import store
from conftest import requires_db

pytestmark = [requires_db, pytest.mark.db]

REPO = "alpha-corp/example-convert-text-encodings"
TID = f"{REPO}#7"


class World:
    pr = {}
    runs = {}
    open_prs = {"alice": [], "bob": []}
    notified = []
    ntfy_titles = []


class Deps(pipeline.LiveDeps):
    """Real projection writes and real token gate; GitHub reads faked."""

    def status(self, repo, number):
        return {"state": "OPEN", "isDraft": False, "reviewDecision": "APPROVED", "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN", "checks": "green", "mergeCommit": None,
                "headRefOid": "head1", "title": "Fix", "url": "u", "headRefName": "fix",
                "baseRefName": "develop", "fetched_at": github.now_iso(), "repo": repo,
                "number": number, **World.pr}

    def runs(self, repo, sha):
        st = World.runs.get(sha, "none")
        return {"status": st, "run_id": 1, "run_url": None, "failed_run_ids": [], "fetched_at": github.now_iso()}

    def ntfy(self, event, repo, number, title=None):
        World.notified.append(event)
        World.ntfy_titles.append(title)

    def promote(self, repo, head, base, title, body):
        return 8


@pytest.fixture
def dsn(clean_db, monkeypatch):
    World.pr, World.runs, World.notified, World.ntfy_titles = {}, {}, [], []
    World.open_prs = {"alice": [{"repo": REPO, "number": 7}], "bob": []}
    merged = []
    monkeypatch.setattr(github, "merge_squash", lambda repo, n, sha: merged.append((repo, n, sha)))
    monkeypatch.setattr(pipeline.notify, "notify_ntfy",
                        lambda *a, **k: World.notified.append(("remind", a, k)))
    World.merged = merged
    return clean_db


def sync(dsn):
    # .get so adding a work account does not break every test that syncs.
    return pipeline.sync(dsn, Deps, open_prs=lambda a: World.open_prs.get(a, []))


def row(dsn):
    with store.connect(dsn) as conn:
        return store.get_row(conn, TID)


def test_sync_adopts_and_lands_ready(dsn):
    out = sync(dsn)
    assert out["adopted"] == 1 and out["errors"] == []
    r = row(dsn)
    assert r["state"] == "ready_to_merge" and r["account"] == "alice" and r["last_checked_at"]


def test_unknown_owner_and_cross_account_prs_are_not_adopted(dsn):
    World.open_prs["alice"] += [{"repo": "someone-else/x", "number": 1},
                                  {"repo": "beta-group/y", "number": 2}]
    out = sync(dsn)
    assert out["adopted"] == 1
    assert any("no account mapping for someone-else" in e for e in out["errors"])
    assert any("beta-group/y#2" in e and "skipped" in e for e in out["errors"])


def test_merge_requires_a_live_token(dsn):
    sync(dsn)
    out = pipeline.act("example-convert", "merge", token="forged", dsn=dsn, deps_factory=Deps)
    assert "invalid, expired or already used" in out["note"]
    assert World.merged == []


def test_merge_with_preview_token_is_single_use_and_bound_to_head(dsn):
    sync(dsn)
    preview = pipeline.merge_preview("example-convert", dsn=dsn, deps_factory=Deps)
    assert preview["account"] == "alice" and preview["head_sha"] == "head1"
    World.pr = {"state": "MERGED", "mergeCommit": "m1"}  # what GitHub reports after the merge
    pipeline.act("example-convert", "merge", token=preview["token"], dsn=dsn, deps_factory=Deps)
    assert World.merged == [(REPO, 7, "head1")]
    assert row(dsn)["state"] == "deploying" and row(dsn)["merge_sha"] == "m1"
    with store.connect(dsn) as conn, pytest.raises(PermissionError):
        store.consume_merge_token(conn, preview["token"], TID)


def test_expired_or_foreign_token_is_refused(dsn):
    sync(dsn)
    with store.connect(dsn) as conn:
        token, _ = store.mint_merge_token(conn, TID, "alice", "head1")
        conn.execute("UPDATE pr_merge_tokens SET expires_at = now() - interval '1 second'")
        conn.commit()
        with pytest.raises(PermissionError):
            store.consume_merge_token(conn, token, TID)
        store.adopt(conn, "alpha-corp/other", 1, "alice")
        token, _ = store.mint_merge_token(conn, TID, "alice", "head1")
        conn.commit()
        with pytest.raises(PermissionError):
            store.consume_merge_token(conn, token, "alpha-corp/other#1")


def test_preview_refused_unless_ready(dsn):
    World.pr = {"reviewDecision": "REVIEW_REQUIRED", "mergeStateStatus": "BLOCKED"}
    sync(dsn)
    with pytest.raises(ValueError, match="not ready_to_merge"):
        pipeline.merge_preview("example-convert", dsn=dsn, deps_factory=Deps)


def test_act_refuses_command_the_stage_does_not_accept(dsn):
    sync(dsn)
    with pytest.raises(ValueError, match="accepts: tick, merge, nudge, abandon"):
        pipeline.act("example-convert", "test_passed", dsn=dsn, deps_factory=Deps)


def test_ambiguous_target_is_refused(dsn):
    World.open_prs["alice"].append({"repo": "alpha-corp/example-other", "number": 3})
    sync(dsn)
    with pytest.raises(LookupError, match="ambiguous"):
        pipeline.act("acme", "abandon", dsn=dsn, deps_factory=Deps)


def test_dismissed_row_survives_resync(dsn):
    sync(dsn)
    pipeline.act("example-convert", "abandon", dsn=dsn, deps_factory=Deps)
    sync(dsn)
    r = row(dsn)
    assert r["state"] == "abandoned" and r["dismissed_at"] is not None


def test_drift_is_corrected_from_checkpoint_keeping_human_columns(dsn):
    sync(dsn)
    nudged = datetime(2026, 10, 1, tzinfo=timezone.utc)
    with store.connect(dsn) as conn:
        store.project(conn, TID, state="deploying", nudged_at=nudged)  # simulated crash drift
    sync(dsn)
    r = row(dsn)
    assert r["state"] == "ready_to_merge" and r["nudged_at"] == nudged


# --- ungated repos (2026-10-30) ---------------------------------------------

def test_a_pr_needing_no_review_is_mergeable(dsn):
    """An empty reviewDecision means the branch requires no review, not "unreviewed":
    GitHub will merge it, so the board must offer it (beta-group/ops-airflow#3126)."""
    World.pr = {"reviewDecision": "", "mergeStateStatus": "CLEAN"}
    sync(dsn)
    r = row(dsn)
    assert r["state"] == "ready_to_merge" and r["blocking_reason"] is None
    # Nothing was approved, so it surfaces on the board without a false push.
    assert "review_approved" not in World.notified
    # And it can actually be merged, rather than being refused as awaiting_review.
    preview = pipeline.merge_preview("example-convert", dsn=dsn, deps_factory=Deps)
    assert preview["head_sha"] == "head1"


def test_a_gated_pr_still_waits_for_its_approvals(dsn):
    """infra-terraform#5917: 1 of 2 approvals reports REVIEW_REQUIRED, not ''."""
    World.pr = {"reviewDecision": "REVIEW_REQUIRED", "mergeStateStatus": "BLOCKED"}
    sync(dsn)
    assert row(dsn)["state"] == "awaiting_review"
    World.pr = {"reviewDecision": "CHANGES_REQUESTED", "mergeStateStatus": "BLOCKED"}
    pipeline.tick("awaiting_review", dsn, Deps)
    assert row(dsn)["state"] == "awaiting_review"


# --- approval notification (2026-10-30) -------------------------------------

def test_approval_pushes_once_with_the_pr_title(dsn):
    """The 2nd approval landing is what the user wants to hear about."""
    World.pr = {"reviewDecision": "REVIEW_REQUIRED", "mergeStateStatus": "BLOCKED"}
    sync(dsn)
    assert row(dsn)["state"] == "awaiting_review"
    assert "review_approved" not in World.notified

    World.pr = {}  # the last required approval lands -> reviewDecision APPROVED
    pipeline.tick("awaiting_review", dsn, Deps)
    assert row(dsn)["state"] == "ready_to_merge"
    assert World.notified.count("review_approved") == 1
    assert World.ntfy_titles[-1] == "Fix"  # the PR title rides along (2026-10-30)

    # Still ready on the next poll: no second buzz for the same approval.
    pipeline.tick("awaiting_review", dsn, Deps)
    assert World.notified.count("review_approved") == 1


def test_tick_can_be_scoped_to_one_account(dsn):
    """The scheduled poll runs per contractor folder, so it must not cross accounts."""
    World.pr = {"reviewDecision": "REVIEW_REQUIRED", "mergeStateStatus": "BLOCKED"}
    sync(dsn)
    World.pr = {}
    out = pipeline.tick("awaiting_review", dsn, Deps, account="bob")
    assert out["rows"] == [] and "review_approved" not in World.notified
    pipeline.tick("awaiting_review", dsn, Deps, account="alice")
    assert World.notified.count("review_approved") == 1


# --- morning approval queue (design 2026-10-29) -----------------------------

def queue_due(dsn, sha="head1"):
    """A PR queued for a morning nudge whose slot has already arrived."""
    with store.connect(dsn) as conn:
        store.queue_morning_merge(conn, TID, datetime.now(timezone.utc) - timedelta(minutes=1), sha)


def tokens(dsn):
    with store.connect(dsn) as conn:
        return conn.execute("SELECT count(*) AS n FROM pr_merge_tokens").fetchone()["n"]


def test_queue_records_a_future_business_day_slot_and_the_head(dsn):
    sync(dsn)
    out = pipeline.queue_morning_merge(
        "example-convert", dsn=dsn, deps_factory=Deps,
        now=datetime(2026, 10, 29, 21, 0, tzinfo=timezone.utc),  # Thursday 9pm
    )
    assert out["head_sha"] == "head1"
    r = row(dsn)
    assert r["merge_queued_sha"] == "head1"
    assert r["merge_queued_at"].date() == datetime(2026, 10, 30).date()  # Friday morning
    assert r["state"] == "ready_to_merge"  # queuing is not a transition


def test_queue_is_refused_unless_ready(dsn):
    World.pr = {"reviewDecision": "REVIEW_REQUIRED", "mergeStateStatus": "BLOCKED"}
    sync(dsn)
    with pytest.raises(ValueError, match="not ready_to_merge"):
        pipeline.queue_morning_merge("example-convert", dsn=dsn, deps_factory=Deps)
    assert row(dsn)["merge_queued_at"] is None


def test_morning_nudge_notifies_and_never_merges(dsn):
    """The §0 guard: the dawn sweep must not merge, mint or spend anything."""
    sync(dsn)
    queue_due(dsn)
    out = pipeline.morning_nudge(dsn, Deps)
    assert out == {"nudged": [TID], "cleared": [], "errors": []}
    assert World.merged == []            # nothing merged
    assert tokens(dsn) == 0              # no token minted or spent
    assert World.notified[-1] == "morning_merge_due"
    r = row(dsn)
    assert r["state"] == "ready_to_merge"        # untouched, still waiting for the user
    assert r["merge_queued_at"] is not None      # stays queued until he acts


def test_morning_nudge_flags_a_changed_head_but_still_does_not_merge(dsn):
    sync(dsn)
    queue_due(dsn, sha="an-older-head")
    out = pipeline.morning_nudge(dsn, Deps)
    assert out["nudged"] == [TID]
    assert World.notified[-1] == "morning_merge_head_changed"
    assert World.merged == [] and tokens(dsn) == 0


def test_morning_nudge_unqueues_a_pr_that_stopped_being_ready(dsn):
    sync(dsn)
    queue_due(dsn)
    World.pr = {"reviewDecision": "REVIEW_REQUIRED", "mergeStateStatus": "BLOCKED"}
    out = pipeline.morning_nudge(dsn, Deps)
    assert out["cleared"] == [TID] and out["nudged"] == []
    assert World.notified[-1] == "morning_merge_cleared"
    assert World.merged == []
    r = row(dsn)
    assert r["merge_queued_at"] is None and r["merge_queued_sha"] is None


def test_nothing_is_due_before_the_slot(dsn):
    sync(dsn)
    pipeline.queue_morning_merge("example-convert", dsn=dsn, deps_factory=Deps)
    before = len(World.notified)
    assert pipeline.morning_nudge(dsn, Deps) == {"nudged": [], "cleared": [], "errors": []}
    assert len(World.notified) == before


def test_the_sweep_buzzes_once_a_day_not_once_a_run(dsn):
    """The sweep repeats across the window, so a second run the same morning is silent."""
    sync(dsn)
    queue_due(dsn)
    assert pipeline.morning_nudge(dsn, Deps)["nudged"] == [TID]
    before = len(World.notified)
    assert pipeline.morning_nudge(dsn, Deps)["nudged"] == []
    assert len(World.notified) == before


def test_an_unactioned_pr_is_nudged_again_the_next_morning(dsn):
    sync(dsn)
    queue_due(dsn)
    pipeline.morning_nudge(dsn, Deps)
    with store.connect(dsn) as conn:
        conn.execute("UPDATE pr_pipeline SET merge_nudged_at = now() - interval '1 day'")
    assert pipeline.morning_nudge(dsn, Deps)["nudged"] == [TID]
    assert World.merged == []


def test_the_sweep_only_sees_its_own_account(dsn):
    """One contractor's scheduled job must never reach the other's PRs."""
    sync(dsn)
    queue_due(dsn)
    assert pipeline.morning_nudge(dsn, Deps, account="bob")["nudged"] == []
    assert pipeline.morning_nudge(dsn, Deps, account="alice")["nudged"] == [TID]


def test_cancel_clears_the_queue_and_leaves_the_pr_alone(dsn):
    sync(dsn)
    pipeline.queue_morning_merge("example-convert", dsn=dsn, deps_factory=Deps)
    pipeline.cancel_morning_merge("example-convert", dsn=dsn)
    r = row(dsn)
    assert r["merge_queued_at"] is None and r["state"] == "ready_to_merge"


def test_the_queue_survives_a_resync(dsn):
    """merge_queued_* are human-authored, so reconcile must not clobber them (§3)."""
    sync(dsn)
    pipeline.queue_morning_merge("example-convert", dsn=dsn, deps_factory=Deps)
    queued = row(dsn)["merge_queued_at"]
    sync(dsn)
    assert row(dsn)["merge_queued_at"] == queued


def test_approval_after_a_nudge_still_goes_through_the_normal_token_gate(dsn):
    """End to end: nudge surfaces it, the user approves, only then does it merge."""
    sync(dsn)
    queue_due(dsn)
    pipeline.morning_nudge(dsn, Deps)
    assert World.merged == []
    preview = pipeline.merge_preview("example-convert", dsn=dsn, deps_factory=Deps)
    World.pr = {"state": "MERGED", "mergeCommit": "m1"}
    pipeline.act("example-convert", "merge", token=preview["token"], dsn=dsn, deps_factory=Deps)
    assert World.merged == [(REPO, 7, "head1")]


def test_reminder_only_while_awaiting_manual_test(dsn):
    World.pr = {"state": "MERGED", "mergeCommit": "m1"}
    World.runs = {"m1": "success"}
    sync(dsn)
    assert row(dsn)["state"] == "awaiting_manual_test"
    assert World.notified == ["deploy_succeeded"]
    with store.connect(dsn) as conn:
        conn.execute("UPDATE pr_pipeline SET state_since = now() - interval '4 days'")
    assert "day 5" in pipeline.remind(TID, dsn)
    assert World.notified[-1][2] == {"day": 5, "priority": 4}

    pipeline.act("example-convert", "test_passed", dsn=dsn, deps_factory=Deps)
    before = len(World.notified)
    assert "no reminder sent" in pipeline.remind(TID, dsn)
    assert len(World.notified) == before
    r = row(dsn)
    assert r["state"] == "done" and r["promoted_pr"] == 8 and r["test_passed_at"]
    with store.connect(dsn) as conn:
        promo = store.get_row(conn, f"{REPO}#8")
    assert promo["promoted_from"] == TID and promo["state"] == "awaiting_review"
