"""The wave trigger: the `verify-wave` label, who applied it, and the head it is bound to."""

from __future__ import annotations

from dataclasses import replace

from conftest import HEAD, pr, review
from test_service import FakeExecutor, FakeGitHub, InlinePool
from test_wave import Setup

from mandate_runner.models import LabelEvent
from mandate_runner.service import Runner
from mandate_runner.store import Store

MANDATE = "drivestream-lab/mandate"
NEW = "d" * 40


def wave_pr(sha=HEAD, labels=("verify-wave",), number=9):
    return pr(base="main", head_ref="develop", sha=sha, labels=labels, number=number)


class WaveGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.prs[MANDATE] = [wave_pr()]
        self.events = [LabelEvent(id=11, event="labeled", actor="nikd10x", label="verify-wave")]
        self.merged = None
        self.comments_on_pr = []
        self.contexts = []

    def label_events(self, repo, number, label):
        return list(self.events)

    def merged_pr_touching(self, repo, branch, path):
        return self.merged

    def comment_issue(self, repo, number, body):
        self.comments_on_pr.append((number, body))


def setup(cfg, tmp_path, **kw):
    gh = WaveGitHub()
    # the roster on record needs KD's approval: a merged roster PR with an Approve on its final head
    gh.merged = pr(repo="drivestream-lab/mandate-verify", base="develop", sha="e" * 40, number=30)
    gh.reviews[30] = [review("nikd10x", commit="e" * 40)]
    s = Setup(cfg, tmp_path, **kw)
    runner = Runner(cfg, gh, FakeExecutor(), Store(tmp_path / "svc"), pool=InlinePool(), wave_judge=s.judge)
    return runner, gh, s


def wave_statuses(gh):
    return [(st[2], st[3], c) for st, c in zip(gh.statuses, gh.contexts, strict=True) if c == "mandate/wave-verified"]


def test_an_allowed_login_label_runs_the_wave_and_posts_the_wave_context_only(cfg, tmp_path):
    runner, gh, s = setup(cfg, tmp_path)
    runner._wave_poll()
    runner._wave_poll()
    state, description, _ = wave_statuses(gh)[-1]
    assert (state, description) == ("success", "health: verified; wave: green")
    assert s.dep.calls.count("deploy") == 1  # once per label event and head
    assert gh.statuses[-1][4].endswith("-wave-evidence.log")
    assert (
        gh.comments_on_pr and "wave: green" in gh.comments_on_pr[0][1] and "Evidence bundle" in gh.comments_on_pr[0][1]
    )
    assert all(c == "mandate/wave-verified" for c in gh.contexts)  # never mandate/build-verified


def test_a_label_applied_by_anyone_else_does_not_start_a_run(cfg, tmp_path):
    runner, gh, s = setup(cfg, tmp_path)
    gh.events = [LabelEvent(id=12, event="labeled", actor="mandate-runner[bot]", label="verify-wave")]
    runner._wave_poll()
    assert s.dep.calls == []
    state, description, _ = wave_statuses(gh)[-1]
    assert state == "failure" and "may not start a wave run" in description


def test_the_label_needs_an_event_on_the_timeline(cfg, tmp_path):
    runner, gh, s = setup(cfg, tmp_path)
    gh.events = []
    runner._wave_poll()
    assert s.dep.calls == [] and wave_statuses(gh)[-1][0] == "failure"


def test_a_pr_without_the_label_or_not_a_wave_pr_is_ignored(cfg, tmp_path):
    runner, gh, s = setup(cfg, tmp_path)
    gh.prs[MANDATE] = [wave_pr(labels=()), pr(base="develop", labels=("verify-wave",))]
    runner._wave_poll()
    assert s.dep.calls == [] and gh.statuses == []


def test_a_head_that_moved_after_the_label_is_stale_even_if_the_runner_never_saw_it(cfg, tmp_path):
    runner, gh, s = setup(cfg, tmp_path)
    gh.head_changed_since = lambda repo, number, sha, since: True  # pushed while the runner was down
    runner._wave_poll()
    state, description, _ = wave_statuses(gh)[-1]
    assert state == "failure" and description.startswith("stale: the head moved after verify-wave")
    assert s.dep.calls == [] and runner._store.load_armed(MANDATE, 9) is None


def test_a_head_check_that_cannot_be_made_fails_closed(cfg, tmp_path):
    runner, gh, s = setup(cfg, tmp_path)

    def broken(*a):
        raise RuntimeError("timeline unavailable")

    gh.head_changed_since = broken
    runner._wave_poll()
    assert wave_statuses(gh)[-1][0] == "failure" and "cannot be checked" in wave_statuses(gh)[-1][1]
    assert s.dep.calls == []


def test_the_head_check_gets_the_label_event_time(cfg, tmp_path):
    runner, gh, s = setup(cfg, tmp_path)
    gh.events = [
        LabelEvent(id=11, event="labeled", actor="nikd10x", label="verify-wave", created_at="2026-12-02T10:00:00Z")
    ]
    seen = []
    gh.head_changed_since = lambda repo, number, sha, since: seen.append((number, sha, since)) or False
    runner._wave_poll()
    assert seen == [(9, HEAD, "2026-12-02T10:00:00Z")] and s.dep.calls.count("deploy") == 1


def test_a_push_after_the_label_makes_the_run_stale_and_needs_a_relabel(cfg, tmp_path):
    runner, gh, s = setup(cfg, tmp_path)
    runner._wave_poll()
    gh.prs[MANDATE] = [wave_pr(sha=NEW)]
    runner._wave_poll()
    state, description, _ = wave_statuses(gh)[-1]
    assert state == "failure" and description.startswith("stale: the head moved")
    assert s.dep.calls.count("deploy") == 1  # nothing ran for the new head
    gh.events.append(LabelEvent(id=13, event="labeled", actor="nikd10x", label="verify-wave"))
    runner._wave_poll()
    assert s.dep.calls.count("deploy") == 2 and wave_statuses(gh)[-1][0] == "success"


def test_the_label_and_head_are_read_again_at_verdict_time(cfg, tmp_path):
    runner, gh, s = setup(cfg, tmp_path)
    original = s.dep.wave_baseline

    def baseline_then_push(run_id):
        gh.prs[MANDATE] = [wave_pr(sha=NEW)]  # pushed while the wave runs
        return original(run_id)

    s.dep.wave_baseline = baseline_then_push
    runner._wave_poll()
    state, description, _ = wave_statuses(gh)[-1]
    assert state == "failure" and "stale" in description


def test_a_label_removed_during_the_run_is_red(cfg, tmp_path):
    runner, gh, s = setup(cfg, tmp_path)
    original = s.dep.wave_baseline

    def baseline_then_unlabel(run_id):
        gh.prs[MANDATE] = [wave_pr(labels=())]
        return original(run_id)

    s.dep.wave_baseline = baseline_then_unlabel
    runner._wave_poll()
    assert wave_statuses(gh)[-1][0] == "failure"


def test_a_judge_that_crashes_is_red_not_retried_forever(cfg, tmp_path):
    runner, gh, s = setup(cfg, tmp_path)
    s.judge.run = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    runner._wave_poll()
    runner._wave_poll()
    assert wave_statuses(gh)[-1] == ("failure", "wave: red: judge error", "mandate/wave-verified")


def test_roster_approval_is_an_approve_from_a_listed_login_on_the_final_head(cfg, tmp_path):
    runner, gh, _ = setup(cfg, tmp_path)
    wr = cfg.wave_run
    final = "e" * 40
    assert wr.roster_approvers == ("nikd10x",)
    gh.merged, gh.reviews[30] = None, []
    assert not runner._roster_approved(wr)  # a direct push: no PR, so fail closed
    gh.merged = pr(repo="drivestream-lab/mandate-verify", base="develop", sha=final, number=30)
    gh.reviews[30] = []
    assert not runner._roster_approved(wr)  # a missing approval fails closed
    gh.reviews[30] = [review("mandate-challenger[bot]", body="Challenger: second", commit=final)]
    assert not runner._roster_approved(wr)  # a challenger marker, however many, is not KD
    gh.reviews[30] = [review("someone-else", commit=final)]
    assert not runner._roster_approved(wr)  # an approve from a login that is not listed
    gh.reviews[30] = [review("nikd10x", commit="f" * 40)]
    assert not runner._roster_approved(wr)  # an approve on an older head
    gh.reviews[30] = [review("nikd10x", commit=final)]
    assert runner._roster_approved(wr)
    gh.reviews[30].append(review("nikd10x", state="CHANGES_REQUESTED", commit=final))
    assert not runner._roster_approved(wr)  # a later request for changes cancels it


def test_a_failing_approval_lookup_is_not_approval(cfg, tmp_path):
    runner, gh, _ = setup(cfg, tmp_path)

    def boom(*a):
        raise RuntimeError("404")

    gh.merged_pr_touching = boom
    assert not runner._roster_approved(cfg.wave_run)


def test_a_runner_without_a_judge_ignores_the_label(cfg, tmp_path):
    gh = WaveGitHub()
    runner = Runner(replace(cfg), gh, FakeExecutor(), Store(tmp_path), pool=InlinePool())
    runner._wave_poll()
    assert gh.statuses == []
