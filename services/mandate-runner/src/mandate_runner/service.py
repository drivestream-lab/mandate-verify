"""The polling loop: grade each open PR head once, re-check its review rules every poll.

- Commands run once per (repo, head sha, command set). The result is kept on disk,
  so an unchanged head is never graded twice, across restarts too.
- A head whose commands failed stays failed until a new push moves the head.
- Review rules are re-evaluated on every poll; a status is posted only when the
  state, description or link changes.
- Infrastructure errors are not cached: the head is retried on a later poll.

B0-02, after every merge into develop (develop_run in the config):
- The merged head is run once: deployed to the lab stack, then `make verify` against it.
  A head with no Dockerfile or no verify target records "nothing to deploy yet".
- A red run opens a bug issue on the repo as the runner App, linked to the merge
  commit and the run's log. While one is open, every PR into the task base fails
  with "develop is red" (see freeze.py). A green run closes it, lifting the freeze.

The sandbox is rebuilt from scratch once a day and after any run that did not pass.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Executor as Pool
from concurrent.futures import Future, ThreadPoolExecutor

from .config import BaseRules, Config, DevelopRun, RepoRules, WaveRun
from .executor import Executor
from .freeze import closes, freeze_issues, freeze_verdict
from .github import GitHub
from .models import CommandsResult, Diff, Issue, LabelEvent, PullRequest
from .paths import tool_settings_changed
from .rules import approved_by, evaluate, fit_description, is_wave_pr
from .store import Store, commands_digest, new_run_id
from .wave import WaveJudge

log = logging.getLogger(__name__)

PYPROJECT = "pyproject.toml"
REBUILD = ("sandbox", "rebuild", "")


def develop_digest(dr: DevelopRun) -> str:
    """Keys a develop run's result: a different command set or deploy switch runs the head again."""
    return "develop-" + commands_digest((*dr.commands, f"deploy={dr.deploy.enabled}"))


class Runner:
    def __init__(
        self,
        cfg: Config,
        github: GitHub,
        executor: Executor,
        store: Store,
        *,
        pool: Pool | None = None,
        clock: Callable[[], float] = time.time,
        wave_judge: WaveJudge | None = None,
    ):
        self._cfg = cfg
        self._wave_judge = wave_judge
        self._gh = github
        self._executor = executor
        self._store = store
        self._pool = pool or ThreadPoolExecutor(max_workers=1, thread_name_prefix="grade")
        self._clock = clock
        self._lock = threading.Lock()
        self._inflight: dict[tuple[str, str, str], Future[None]] = {}
        self._diffs: dict[tuple[str, int, str, str], Diff] = {}
        self._issues: list[Issue] | None = None  # open freeze issues, as last seen

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    def log_url(self, run_id: str) -> str:
        return f"{self._cfg.log_base_url}/runs/{run_id}.log"

    # --- one poll -----------------------------------------------------------

    def poll_once(self) -> None:
        self._maybe_rebuild()
        dr = self._cfg.develop_run
        if dr is not None:
            try:
                self._develop(dr)
            except Exception:
                log.exception("develop run on %s failed", dr.repo)
            try:
                self._issues = freeze_issues(self._gh.list_open_issues(dr.repo, dr.freeze_label), self._cfg)
            except Exception as exc:
                log.warning("listing freeze issues on %s failed: %s", dr.repo, exc)
                if self._issues is None:
                    return  # never grade without knowing whether develop is red
        try:
            self._wave_poll()
        except Exception:
            log.exception("wave run poll failed")
        for repo in self._cfg.repos:
            try:
                prs = self._gh.list_open_prs(repo.name)
            except Exception as exc:
                log.warning("listing open PRs on %s failed: %s", repo.name, exc)
                continue
            for pr in prs:
                try:
                    self.grade(repo, pr)
                except Exception:
                    log.exception("grading %s#%d at %s failed", pr.repo, pr.number, pr.head_sha[:12])

    def grade(self, repo: RepoRules, pr: PullRequest) -> None:
        base = self._cfg.bases.get(pr.base_ref)
        if base is None:
            return  # only PRs into a configured base are graded
        digest = commands_digest(base.commands)
        result = self._store.load_result(pr.repo, pr.head_sha, digest)
        if result is None:
            self._start(pr, base, digest)
            result = self._store.load_result(pr.repo, pr.head_sha, digest)

        issues = self._issues or []
        if issues:
            reviews = self._gh.list_reviews(pr.repo, pr.number) if all(closes(pr, i) for i in issues) else []
            frozen = freeze_verdict(pr, reviews, issues, self._cfg)
            if frozen is not None:
                self._post(pr, "failure", frozen.description, issues[0].url, None)
                return

        if result is None:
            self._post(pr, "pending", "Running " + ", ".join(base.commands), None, None)
            return

        url = self.log_url(result.run_id)
        if not result.passed:
            why = "timed out" if result.timed_out else "failed"
            self._post(pr, "failure", f"{result.failed_command} {why}", url, result.run_id)
            return

        verdict = evaluate(pr, self._gh.list_reviews(pr.repo, pr.number), self._diff(repo, pr), self._cfg)
        self._post(pr, "success" if verdict.ok else "failure", verdict.description, url, result.run_id)

    # --- commands -------------------------------------------------------------

    def _submit(self, key: tuple[str, str, str], fn: Callable[..., None], *args: object) -> None:
        with self._lock:
            if key in self._inflight:
                return
            future = self._pool.submit(fn, *args)
            if not future.done():
                self._inflight[key] = future
        if not future.done():
            future.add_done_callback(lambda _f: self._done(key))

    def _start(self, pr: PullRequest, base: BaseRules, digest: str) -> None:
        run_id = new_run_id(pr.repo, pr.head_sha)
        self._submit((pr.repo, pr.head_sha, digest), self._execute, pr, base, digest, run_id)

    def _done(self, key: tuple[str, str, str]) -> None:
        with self._lock:
            self._inflight.pop(key, None)

    def _execute(self, pr: PullRequest, base: BaseRules, digest: str, run_id: str) -> None:
        runlog = self._store.open_log(run_id)
        runlog.write(f"mandate-runner grading {pr.repo}#{pr.number} head {pr.head_sha} into {pr.base_ref}")
        runlog.write("pinned commands (runner config): " + ", ".join(base.commands))
        try:
            result = self._executor.run(pr.repo, pr.head_sha, base.commands, run_id, runlog)
        except Exception as exc:
            runlog.write(f"runner error, will retry on a later poll: {exc}")
            log.warning("run %s errored, will retry: %s", run_id, exc)
            self._rebuild_after_failure(run_id)
            return
        self._store.save_result(pr.repo, pr.head_sha, digest, result)
        runlog.write("commands passed" if result.passed else f"failed: {result.failed_command}")
        if not result.passed:
            self._rebuild_after_failure(run_id)

    # --- after a merge into develop -------------------------------------------

    def _develop(self, dr: DevelopRun) -> None:
        sha = self._gh.branch_head(dr.repo, dr.branch)
        if sha is None:
            return
        digest = develop_digest(dr)
        result = self._store.load_result(dr.repo, sha, digest)
        if result is None:
            run_id = new_run_id(dr.repo, sha)
            self._submit((dr.repo, sha, digest), self._execute_develop, dr, sha, digest, run_id)
            result = self._store.load_result(dr.repo, sha, digest)
        if result is not None and not self._store.develop_reported(dr.repo, sha):
            self._report_develop(dr, sha, result)

    def _execute_develop(self, dr: DevelopRun, sha: str, digest: str, run_id: str) -> None:
        runlog = self._store.open_log(run_id)
        runlog.write(f"mandate-runner after a merge into {dr.repo} {dr.branch}: head {sha}")
        runlog.write("deploy to the lab stack, then against it (runner config): " + ", ".join(dr.commands))
        try:
            result = self._executor.run_develop(dr.repo, sha, dr.commands, run_id, runlog, dr.deploy)
        except Exception as exc:
            runlog.write(f"runner error, will retry on a later poll: {exc}")
            log.warning("develop run %s errored, will retry: %s", run_id, exc)
            self._rebuild_after_failure(run_id)
            return
        self._store.save_result(dr.repo, sha, digest, result)
        if result.passed:
            runlog.write(f"develop is green: {result.note or 'deployed and make verify passed'}")
        else:
            runlog.write(f"develop is red: {result.failed_command} failed")
            self._rebuild_after_failure(run_id)

    def _report_develop(self, dr: DevelopRun, sha: str, result: CommandsResult) -> None:
        """Open, extend or close the freeze issue for this develop head. Done once per head."""
        issues = freeze_issues(self._gh.list_open_issues(dr.repo, dr.freeze_label), self._cfg)
        url = self.log_url(result.run_id)
        commit = f"https://github.com/{dr.repo}/commit/{sha}"
        if result.passed:
            for issue in issues:
                self._gh.close_issue(
                    dr.repo,
                    issue.number,
                    f"{dr.branch} is green again at [{sha[:12]}]({commit}) "
                    f"({result.note or 'deployed; make verify passed'}). [Run log]({url}). "
                    "Closing this lifts the merge freeze.",
                )
                log.info("freeze lifted: closed %s#%d (green at %s)", dr.repo, issue.number, sha[:12])
            self._store.save_develop_reported(dr.repo, sha, "closed" if issues else "green")
            return
        why = "timed out" if result.timed_out else "failed"
        what = f"{result.failed_command} {why}"
        if issues:
            self._gh.comment_issue(
                dr.repo,
                issues[0].number,
                f"Still red at [{sha[:12]}]({commit}): {what}. [Run log]({url}).",
            )
            self._store.save_develop_reported(dr.repo, sha, "commented")
            return
        second = f"a separate {self._cfg.identities.challenger_app_slug} Approve ({self._cfg.markers.second})"
        issue = self._gh.open_issue(
            dr.repo,
            f"develop is red at {sha[:12]}: {what}",
            "\n".join(
                [
                    f"After the merge of [{sha[:12]}]({commit}) into `{dr.branch}`, the runner's run is red: "
                    f"**{what}**.",
                    "",
                    f"- Merge commit: {commit}",
                    f"- Run log: {url}",
                    "",
                    f"**Merge freeze.** While this issue is open, every PR into `{dr.task_base}` fails "
                    '`mandate/build-verified` with "develop is red".',
                    "",
                    f"**To fix.** Open a PR whose body says `Fixes #<this issue>` (from another repo: "
                    f"`Fixes {dr.repo}#<this issue>`). It is graded as usual once {second} is on its head. "
                    f"After it merges and the next run on `{dr.branch}` is green, the runner closes this issue "
                    "and the freeze is lifted.",
                ]
            ),
            dr.freeze_label,
        )
        self._store.save_develop_reported(dr.repo, sha, "opened")
        log.warning("develop is red at %s: opened %s (freeze)", sha[:12], issue.url)

    # --- the wave run (the `verify-wave` label on the develop into main PR) ---------------

    def _wave_poll(self) -> None:
        wr = self._cfg.wave_run
        if wr is None or self._wave_judge is None:
            return
        for pr in self._gh.list_open_prs(wr.repo):
            if is_wave_pr(pr, self._cfg) and pr.head_ref == self._cfg.wave.head_branch and wr.label in pr.labels:
                self._wave_pr(wr, pr)

    def _label_event(self, wr: WaveRun, pr: PullRequest) -> tuple[LabelEvent | None, str | None]:
        """The event that applied the label, or why it does not count. Read from the issue timeline."""
        events = self._gh.label_events(pr.repo, pr.number, wr.label)
        if not events or events[-1].event != "labeled":
            return None, f"the {wr.label} label has no applying event on the timeline"
        last = events[-1]
        if last.actor not in wr.allowed_label_logins:
            return None, f"{wr.label} was applied by {last.actor or 'an unknown login'}, who may not start a wave run"
        return last, None

    def _wave_pr(self, wr: WaveRun, pr: PullRequest) -> None:
        event, why = self._label_event(wr, pr)
        if event is None:
            self._post_wave(wr, pr, "failure", why or "label not accepted", None)
            return
        event_id = event.id
        armed = self._store.load_armed(pr.repo, pr.number)
        if armed is None or armed["label_event"] != event_id:
            # First sight of this label event: the head must not have moved after it (a push made while
            # the runner was down). If that cannot be checked, the run is stale: fail closed.
            try:
                moved = self._gh.head_changed_since(pr.repo, pr.number, pr.head_sha, event.created_at)
            except Exception as exc:
                log.warning("cannot tell if %s#%d moved after the label: %s", pr.repo, pr.number, exc)
                moved = True
            if moved:
                self._post_wave(
                    wr,
                    pr,
                    "failure",
                    f"stale: the head moved after {wr.label}, or that cannot be checked; apply it again",
                    None,
                )
                return
            self._store.save_armed(pr.repo, pr.number, event_id, pr.head_sha)
            armed = {"label_event": event_id, "sha": pr.head_sha}
        if armed["sha"] != pr.head_sha:
            self._post_wave(
                wr, pr, "failure", f"stale: the head moved after {wr.label} was applied; apply the label again", None
            )
            return
        digest = f"wave-{event_id}"
        result = self._store.load_result(pr.repo, pr.head_sha, digest)
        if result is None:
            run_id = new_run_id(pr.repo, pr.head_sha)
            self._submit((pr.repo, pr.head_sha, digest), self._execute_wave, wr, pr, event_id, digest, run_id)
            result = self._store.load_result(pr.repo, pr.head_sha, digest)
        if result is None:
            self._post_wave(wr, pr, "pending", "Wave run in progress (develop runs queue behind it)", None)
            return
        bundle = f"{result.run_id}-wave-evidence"
        self._post_wave(
            wr, pr, "success" if result.passed else "failure", result.note or "wave run finished", self.log_url(bundle)
        )

    def _wave_still_valid(self, wr: WaveRun, pr: PullRequest, event_id: int) -> str | None:
        """At verdict time: the same head, the label still on it, applied by the same allowed event."""
        now = next((p for p in self._gh.list_open_prs(pr.repo) if p.number == pr.number), None)
        if now is None:
            return "stale: the wave PR is no longer open"
        if now.head_sha != pr.head_sha:
            return f"stale: the head moved from {pr.head_sha[:12]} to {now.head_sha[:12]} during the run"
        if wr.label not in now.labels:
            return f"stale: {wr.label} was removed during the run"
        current, why = self._label_event(wr, now)
        if current is None or current.id != event_id:
            return f"stale: {why or wr.label + ' was applied again during the run'}"
        return None

    def _roster_approved(self, wr: WaveRun) -> bool:
        """KD's approval: the merged PR that last changed the roster has an Approve from a roster_approvers login
        on its final head. No PR, no approval, or a lookup error all mean not approved (fail closed)."""
        try:
            merged = self._gh.merged_pr_touching(wr.roster_repo, wr.roster_branch, wr.roster_repo_path)
            if merged is None:
                return False
            reviews = self._gh.list_reviews(merged.repo, merged.number)
            return approved_by(merged, reviews, wr.roster_approvers)
        except Exception as exc:  # cannot tell: not approved
            log.warning("roster approval lookup failed: %s", exc)
            return False

    def _execute_wave(self, wr: WaveRun, pr: PullRequest, event_id: int, digest: str, run_id: str) -> None:
        assert self._wave_judge is not None
        runlog = self._store.open_log(run_id)
        runlog.write(f"mandate-runner wave run for {pr.repo}#{pr.number} head {pr.head_sha} (label event {event_id})")
        try:
            outcome = self._wave_judge.run(
                pr,
                run_id,
                runlog,
                lambda: self._wave_still_valid(wr, pr, event_id),
                lambda: self._roster_approved(wr),
            )
            result = CommandsResult(
                passed=outcome.green,
                failed_command=None if outcome.green else outcome.reason,
                run_id=run_id,
                note=outcome.summary,
            )
            bundle_url = self.log_url(outcome.bundle_name) if outcome.bundle_name else self.log_url(run_id)
            lines = "\n".join(f"- {line}" for line in outcome.lines)
            comment = f"Wave run at {pr.head_sha[:12]}:\n\n{lines}\n\n[Evidence bundle]({bundle_url})"
        except Exception as exc:  # red, never silently retried
            log.exception("wave run %s crashed", run_id)
            result = CommandsResult(
                passed=False, failed_command=f"wave judge error: {exc}", run_id=run_id, note="wave: red: judge error"
            )
            comment = (
                f"Wave run at {pr.head_sha[:12]} is red: the judge failed ({type(exc).__name__}). "
                f"Run log: {self.log_url(run_id)}"
            )
        self._store.save_result(pr.repo, pr.head_sha, digest, result)
        if not result.passed:
            self._rebuild_after_failure(run_id)
        try:
            self._gh.comment_issue(pr.repo, pr.number, comment)
        except Exception as exc:
            log.warning("commenting the wave verdict on %s#%d failed: %s", pr.repo, pr.number, exc)

    def _post_wave(self, wr: WaveRun, pr: PullRequest, state: str, description: str, url: str | None) -> None:
        description = fit_description(description)
        key = f"{pr.head_sha}-wave"
        if self._store.load_posted(pr.repo, key) == (state, description, url):
            return
        self._gh.post_status(pr.repo, pr.head_sha, state, description, url, wr.status_context)
        self._store.save_posted(pr.repo, key, state, description, url)
        log.info("%s#%d %s: %s %s", pr.repo, pr.number, wr.status_context, state, description)

    # --- a fresh sandbox ----------------------------------------------------------

    def _maybe_rebuild(self) -> None:
        now = self._clock()
        last = self._store.last_rebuild()
        if last is None or last > now:  # first start, or the clock went back
            self._store.save_rebuild(now)
            return
        if now - last >= self._cfg.sandbox.rebuild_interval_hours * 3600:
            self._submit(REBUILD, self._rebuild, "daily")

    def _rebuild_after_failure(self, run_id: str) -> None:
        if self._cfg.sandbox.rebuild_after_failure:
            self._rebuild(f"after {run_id}")

    def _rebuild(self, why: str) -> None:
        run_id = new_run_id("sandbox/rebuild", "0" * 12)
        runlog = self._store.open_log(run_id)
        runlog.write(f"sandbox rebuild ({why})")
        try:
            self._executor.rebuild_sandbox(runlog)
        except Exception as exc:
            runlog.write(f"sandbox rebuild failed: {exc}")
            log.warning("sandbox rebuild (%s) failed: %s", why, exc)
            return
        self._store.save_rebuild(self._clock())
        log.info("sandbox rebuilt (%s): %s", why, self.log_url(run_id))

    # --- diff facts -----------------------------------------------------------

    def _diff(self, repo: RepoRules, pr: PullRequest) -> Diff:
        key = (pr.repo, pr.number, pr.head_sha, pr.base_sha)
        cached = self._diffs.get(key)
        if cached is not None:
            return cached
        paths = tuple(self._gh.list_changed_paths(pr.repo, pr.number))
        tool_changed = False
        if repo.pyproject_tool_settings_protected and PYPROJECT in paths:
            merge_base = self._gh.merge_base(pr.repo, pr.base_sha, pr.head_sha)
            tool_changed = tool_settings_changed(
                self._gh.file_at(pr.repo, PYPROJECT, merge_base), self._gh.file_at(pr.repo, PYPROJECT, pr.head_sha)
            )
        diff = Diff(paths=paths, pyproject_tool_changed=tool_changed)
        self._diffs[key] = diff
        return diff

    # --- status -----------------------------------------------------------------

    def _post(self, pr: PullRequest, state: str, description: str, url: str | None, run_id: str | None) -> None:
        description = fit_description(description)
        if self._store.load_posted(pr.repo, pr.head_sha) == (state, description, url):
            return
        self._gh.post_status(pr.repo, pr.head_sha, state, description, url)
        self._store.save_posted(pr.repo, pr.head_sha, state, description, url)
        log.info("%s#%d %s: %s %s", pr.repo, pr.number, pr.head_sha[:12], state, description)
        if run_id is not None:
            self._store.open_log(run_id).write(f"posted {self._cfg.status_context} = {state}: {description}")
