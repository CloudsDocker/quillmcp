import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from graph import build_graph

REPO, NUM, TID = "alpha-corp/acme", 7, "alpha-corp/acme#7"


class FakeDeps:
    """GitHub as a mutable dict; records every side effect."""

    def __init__(self):
        self.pr = {"state": "OPEN", "isDraft": False, "reviewDecision": "REVIEW_REQUIRED",
                   "mergeable": "MERGEABLE", "mergeStateStatus": "BLOCKED", "checks": "green",
                   "mergeCommit": None, "headRefOid": "head1"}
        self.run_status = {}          # sha -> none|running|success|failure
        self.tip = None
        self.projected = []           # (tid, fields)
        self.notified = []
        self.emails = []
        self.merges = []
        self.promoted = []
        self.attempts = 0
        self.merge_error = None

    def status(self, repo, number):
        return {**self.pr, "title": "Fix encoding", "url": "u", "headRefName": "fix",
                "baseRefName": "develop", "fetched_at": "t"}

    def runs(self, repo, sha):
        st = self.run_status.get(sha, "none")
        return {"status": st, "run_id": 99 if st != "none" else None, "run_url": None,
                "failed_run_ids": [99] if st == "failure" else [], "fetched_at": "t"}

    def branch_tip(self, repo, branch):
        return self.tip

    def merge(self, tid, token, repo, number):
        if self.merge_error:
            raise PermissionError(self.merge_error)
        self.merges.append(token)
        self.pr.update(state="MERGED", mergeCommit="m1")

    def rerun(self, repo, run_ids):
        self.reran = run_ids

    def mark_ready(self, repo, number):
        self.pr["isDraft"] = False

    def promote(self, repo, head, base, title, body):
        self.promoted.append((head, base))
        return 8

    def adopt_promoted(self, repo, number, account, promoted_from):
        self.adopted = (repo, number, account, promoted_from)

    def project(self, tid, **fields):
        self.projected.append((tid, fields))

    def bump_attempts(self, tid):
        self.attempts += 1

    def ntfy(self, event, repo, number, title=None):
        self.notified.append(event)

    def email(self, pr, account):
        self.emails.append((pr["title"], account))

    @property
    def state(self):
        return [f["state"] for _, f in self.projected if "state" in f][-1]


def setup():
    deps = FakeDeps()
    graph = build_graph(deps, InMemorySaver())
    cfg = {"configurable": {"thread_id": TID}}
    graph.invoke({"thread_id": TID, "repo": REPO, "number": NUM, "account": "alice"}, cfg)
    return deps, graph, cfg


def send(graph, cfg, action, **extra):
    graph.invoke(Command(resume={"action": action, **extra}, update={"note": None}), cfg)
    return graph.get_state(cfg)


def waiting(graph, cfg):
    snap = graph.get_state(cfg)
    return snap.interrupts[0].value["stage"] if snap.interrupts else None


def test_full_loop_including_failed_test_and_promotion():
    deps, graph, cfg = setup()
    assert waiting(graph, cfg) == "awaiting_review" and deps.state == "awaiting_review"

    send(graph, cfg, "nudge")
    assert deps.emails == [("Fix encoding", "alice")]
    assert any("nudged_at" in f for _, f in deps.projected)

    deps.pr.update(reviewDecision="APPROVED", mergeStateStatus="CLEAN")
    send(graph, cfg, "tick")
    assert waiting(graph, cfg) == "ready_to_merge"

    send(graph, cfg, "merge", token="tok")
    assert deps.merges == ["tok"]
    assert waiting(graph, cfg) == "deploying"
    assert deps.state == "deploying"

    deps.run_status["m1"] = "running"
    send(graph, cfg, "tick")
    assert waiting(graph, cfg) == "deploying"

    deps.run_status["m1"] = "success"
    send(graph, cfg, "tick")
    assert waiting(graph, cfg) == "awaiting_manual_test"
    # review_approved fires on the way through ready_to_merge (2026-10-30).
    assert deps.notified == ["review_approved", "deploy_succeeded"]

    send(graph, cfg, "tick")  # the daily reminder's tick changes nothing
    assert waiting(graph, cfg) == "awaiting_manual_test"

    # Failed test: the fix goes on the same branch, so wait for a new tip (§10.6).
    deps.tip = "m1"
    send(graph, cfg, "test_failed")
    assert deps.attempts == 1 and waiting(graph, cfg) == "deploying"
    deps.tip, deps.run_status["fix2"] = "fix2", "success"
    send(graph, cfg, "tick")
    assert waiting(graph, cfg) == "awaiting_manual_test"

    send(graph, cfg, "test_passed")
    assert deps.promoted == [("develop", "master")]
    assert deps.adopted == (REPO, 8, "alice", TID)
    assert deps.state == "done" and waiting(graph, cfg) is None


def test_failed_merge_reports_and_stays_ready():
    deps, graph, cfg = setup()
    deps.pr.update(reviewDecision="APPROVED", mergeStateStatus="CLEAN")
    send(graph, cfg, "tick")
    deps.merge_error = "merge token is invalid, expired or already used"
    snap = send(graph, cfg, "merge", token="stale")
    assert "already used" in snap.values["note"]
    assert waiting(graph, cfg) == "ready_to_merge"


def test_merged_outside_the_tool_is_picked_up():
    deps, graph, cfg = setup()
    deps.pr.update(state="MERGED", mergeCommit="ext")
    send(graph, cfg, "tick")
    assert waiting(graph, cfg) == "deploying"
    assert graph.get_state(cfg).values["deploy_sha"] == "ext"


def test_deploy_failure_notifies_once_and_rerun_recovers():
    deps, graph, cfg = setup()
    deps.pr.update(state="MERGED", mergeCommit="m1")
    deps.run_status["m1"] = "failure"
    send(graph, cfg, "tick")
    assert waiting(graph, cfg) == "deploy_failed"
    send(graph, cfg, "tick")
    send(graph, cfg, "tick")
    assert deps.notified == ["deploy_failed"]
    deps.run_status["m1"] = "success"
    send(graph, cfg, "rerun")
    assert deps.reran == [99]
    assert waiting(graph, cfg) == "awaiting_manual_test"


def test_abandon_and_closed_are_terminal():
    deps, graph, cfg = setup()
    send(graph, cfg, "abandon")
    assert deps.state == "abandoned" and waiting(graph, cfg) is None
    assert any("dismissed_at" in f for _, f in deps.projected)

    deps, graph, cfg = FakeDeps(), None, {"configurable": {"thread_id": "x"}}
    deps.pr["state"] = "CLOSED"
    graph = build_graph(deps, InMemorySaver())
    graph.invoke({"thread_id": "x", "repo": REPO, "number": 1, "account": "alice"}, cfg)
    assert deps.state == "abandoned" and waiting(graph, cfg) is None


def test_base_without_promotion_ends_done():
    deps, graph, cfg = setup()
    deps.status = lambda r, n: {**FakeDeps.status(deps, r, n), "baseRefName": "master"}
    deps.pr.update(state="MERGED", mergeCommit="m1")
    deps.run_status["m1"] = "success"
    send(graph, cfg, "tick")
    send(graph, cfg, "test_passed")
    assert deps.promoted == [] and deps.state == "done"


def test_resume_after_mid_step_crash():
    deps, graph, cfg = setup()
    # Simulate a crash inside review_check on tick:
    # First, configure status to raise an error
    def crashing_status(repo, number):
        raise RuntimeError("simulated network error during node execution")
    deps.status = crashing_status

    # Sending tick raises RuntimeError
    with pytest.raises(RuntimeError, match="simulated network error"):
        send(graph, cfg, "tick")

    # Checkpoint is now in a half-step state: next is review_check, but interrupts is empty
    snap = graph.get_state(cfg)
    assert snap.next == ("review_check",)
    assert not snap.interrupts

    # Restore normal status and invoke(None) to recover
    deps.status = FakeDeps().status
    graph.invoke(None, cfg)
    snap_after = graph.get_state(cfg)
    assert snap_after.interrupts
    assert snap_after.interrupts[0].value["stage"] == "awaiting_review"
