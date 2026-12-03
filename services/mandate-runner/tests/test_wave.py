"""The wave judge (TASK-W2-23): fixed steps, one line per journey, red unless every rostered journey is verified."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from conftest import HEAD, config_path, pr

from mandate_runner import roster as roster_mod
from mandate_runner.deployer import REPORT_FILE, RUN_REFS_FILE, DeployerError, JobResult
from mandate_runner.executor import InfraError
from mandate_runner.secrets import Redactor
from mandate_runner.store import Store
from mandate_runner.wave import BUNDLE_SUFFIX, WaveJudge, log_events, mint_run_refs, read_report, write_private

NOW = 1_000_000.0
SECRET = "hunter2-planted-secret-value"


def iso(t: float = NOW) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat()


class Clock:
    def __init__(self):
        self.t = NOW

    def __call__(self) -> float:
        return self.t


def roster_of(*journeys: dict) -> roster_mod.Roster:
    return roster_mod.parse({"journey": list(journeys)})


HEALTH = {
    "id": "health", "kind": "probe", "probe_path": "/health", "probe_status": 200,
    "checks": ["alembic_version", "tables", "ledger_chain"],
}  # fmt: skip
SIGN = {
    "id": "sign", "kind": "driver", "ledger_entry_types": ["gate_signed"], "log_events": ["gate_signed_logged"],
    "negative_controls": [{"ledger_entry_type": "gate_voided"}],
}  # fmt: skip


def good_data(**over):
    data = {
        "baseline_sequence": 5,
        "tables": ["ledger.entries", "inbound.events"],
        "alembic_version": ["3c7e91a5d2b8"],
        "ledger": [],
        "chain": {"total": 5, "reached": 5, "unhashed": 0},
        "rows": {},
        "truncated": [],
        "logs": {"wave-mandate": ""},
    }
    data.update(over)
    return data


class FakeDeployer:
    def __init__(self, workspace, clock, data=None, fail=None, report=None, clean_ok=True, fail_log=""):
        self.calls = []
        self.workspace, self.clock = workspace, clock
        self.data = data if data is not None else good_data()
        self.fail, self.report, self.clean_ok, self.fail_log = fail, report, clean_ok, fail_log
        self.refs = {}

    def _r(self, name, run_id=None, sha=None):
        self.calls.append(name)
        if self.fail == name:
            return JobResult(False, f"{name} is broken", self.fail_log)
        return JobResult(True, f"{name} ok")

    def wave_health(self, run_id):
        return self._r("health")

    def wave_deploy(self, sha, run_id):
        if self.fail == "slow":
            self.clock.t += 10_000
        return self._r("deploy")

    def wave_baseline(self, run_id):
        return self._r("baseline")

    def wave_verify(self, sha, run_id, timeout):
        self.calls.append("driver")
        self.refs = json.loads((self.workspace / RUN_REFS_FILE).read_text())
        if self.fail == "driver":
            return JobResult(False, "make wave-verify failed")
        if callable(self.report):
            (self.workspace / REPORT_FILE).write_text(json.dumps(self.report(self.refs)))
        return JobResult(True, "driver ok")

    def wave_collect(self, run_id):
        self.calls.append("collect")
        if self.fail == "collect":
            return JobResult(False, "collect is broken")
        data = self.data(self.refs) if callable(self.data) else self.data
        return JobResult(True, "collected", data=json.loads(json.dumps(data)))

    def wave_clean(self, run_id):
        self.calls.append("clean")
        if self.fail == "clean-down":
            raise DeployerError("the deployer did not finish wave-clean")
        return JobResult(self.clean_ok, "clean ok" if self.clean_ok else "deleting the wave company failed")


class FakeExecutor:
    def __init__(self, workspace, build=None):
        self.workspace, self.build, self.calls = workspace, build, []
        workspace.mkdir(parents=True, exist_ok=True)

    def prepare_wave(self, repo, sha, run_id, runlog):
        self.calls.append("prepare")
        return self.build

    def wave_state_dir(self, run_id):
        return self.workspace

    def cleanup_wave(self, run_id, runlog):
        self.calls.append("cleanup")


class Setup:
    def __init__(self, cfg, tmp_path, roster=None, redactor=None, probe=None, **dep):
        self.clock = Clock()
        self.store = Store(tmp_path / "data")
        self.ex = FakeExecutor(tmp_path / "ws")
        self.dep = FakeDeployer(self.ex.workspace, self.clock, **dep)
        self.roster = roster or roster_of(HEALTH)
        self.judge = WaveJudge(
            cfg,
            self.dep,
            self.ex,
            self.store,
            lambda: redactor or Redactor([SECRET]),
            roster_loader=lambda _p: self.roster,
            probe=probe or (lambda url, ref, timeout: 200),
            clock=self.clock,
            mint=lambda: "abc123",
        )

    def run(self, pr_=None, valid=None, approved=True):
        runlog = self.store.open_log("run1")
        return self.judge.run(
            pr_ or pr(base="main", head_ref="develop", sha=HEAD), "run1", runlog, lambda: valid, lambda: approved
        )

    def bundle(self, outcome):
        return (self.store.logs_dir / f"{outcome.bundle_name}.log").read_text()


def test_health_journey_verified_and_the_wave_is_green_with_a_bundle(cfg, tmp_path):
    s = Setup(cfg, tmp_path)
    out = s.run()
    assert out.lines == ("health: verified", "wave: green")
    assert out.green and out.bundle_name.endswith(BUNDLE_SUFFIX)
    assert s.dep.calls == ["health", "deploy", "baseline", "collect", "clean"]
    assert s.ex.calls == ["prepare", "cleanup"]
    bundle = json.loads(s.bundle(out))
    assert bundle["wave"] == "green" and bundle["head_sha"] == HEAD
    assert bundle["journeys"]["health"]["verdict"] == "health: verified"


@pytest.mark.parametrize("stage", ["health", "deploy", "baseline", "collect"])
def test_a_failing_stage_is_red_never_not_run_and_clean_still_runs(cfg, tmp_path, stage):
    s = Setup(cfg, tmp_path, fail=stage)
    out = s.run()
    assert not out.green
    assert out.lines[0].startswith("health: failed: ") and f"{stage} is broken" in out.lines[0]
    assert out.lines[-1].startswith("wave: red")
    assert s.dep.calls[-1] == "clean" and s.ex.calls[-1] == "cleanup"
    assert out.bundle_name


def test_an_unhealthy_stack_stops_before_anything_is_deployed(cfg, tmp_path):
    s = Setup(cfg, tmp_path, fail="health")
    s.run()
    assert s.dep.calls == ["health", "clean"] and s.ex.calls == ["cleanup"]


def test_a_failed_build_is_red(cfg, tmp_path):
    s = Setup(cfg, tmp_path)
    s.ex.build = "deploy (docker build)"
    out = s.run()
    assert not out.green and "docker build" in out.lines[0]


def test_a_clean_that_fails_makes_a_verified_wave_red(cfg, tmp_path):
    s = Setup(cfg, tmp_path, clean_ok=False)
    out = s.run()
    assert not out.green and "clean" in out.reason and out.lines[0].startswith("health: failed")


def test_a_deployer_that_never_answers_is_an_infrastructure_error_and_red(cfg, tmp_path):
    s = Setup(cfg, tmp_path, fail="clean-down")
    out = s.run()
    assert not out.green and "clean" in out.reason


def test_a_timeout_is_red(cfg, tmp_path):
    s = Setup(cfg, tmp_path, fail="slow")
    out = s.run()
    assert not out.green and "timed out" in out.reason


def test_zero_journeys_is_red(cfg, tmp_path):
    s = Setup(cfg, tmp_path, roster=roster_of())
    out = s.run()
    assert not out.green and out.lines == ("wave: red: the roster lists no journeys",)
    assert s.dep.calls == ["clean"] or "deploy" not in s.dep.calls


def test_a_head_that_moved_or_a_removed_label_is_stale_and_red(cfg, tmp_path):
    s = Setup(cfg, tmp_path)
    out = s.run(valid="stale: the head moved from aaaaaaaaaaaa to bbbbbbbbbbbb during the run")
    assert not out.green and out.lines[0].startswith("health: failed: stale")


def test_the_pr_body_may_only_list_journeys_on_the_roster(cfg, tmp_path):
    s = Setup(cfg, tmp_path)
    body = replace(pr(base="main", head_ref="develop", sha=HEAD), body="Journey: health\nJourneys: sign, other")
    out = s.run(body)
    assert not out.green and "sign, other" in out.reason
    assert "deploy" not in s.dep.calls
    ok = replace(pr(base="main", head_ref="develop", sha=HEAD), body="- Journey: health")
    assert Setup(cfg, tmp_path / "b").run(ok).green


def test_dropping_a_journey_needs_approval(cfg, tmp_path):
    ping = {"id": "ping", "kind": "probe", "probe_path": "/ping", "probe_status": 200}
    s = Setup(cfg, tmp_path, roster=roster_of(HEALTH, ping))
    assert s.run().green  # first use: approved, so it is recorded
    s.roster = roster_of(HEALTH)
    out = s.run(approved=False)
    assert not out.green and "loosened without approval" in out.reason and "journey ping dropped" in out.reason
    assert s.run(approved=True).green
    assert s.run(approved=False).green  # the approved roster is now the baseline


def test_dropping_an_expectation_needs_approval(cfg, tmp_path):
    s = Setup(cfg, tmp_path, roster=roster_of({**HEALTH, "log_events": ["up"]}))
    s.dep.data = good_data(logs={"wave-mandate": json.dumps({"event": "up", "run_ref": "x"})})
    s.run()
    s.roster = roster_of(HEALTH)
    out = s.run(approved=False)
    assert not out.green and "log event up dropped" in out.reason


def test_a_probe_with_the_wrong_status_or_no_answer_is_red(cfg, tmp_path):
    out = Setup(cfg, tmp_path, probe=lambda u, r, t: 503).run()
    assert out.lines[0] == "health: failed: probe /health answered 503, expected 200"

    def down(url, ref, timeout):
        raise httpx.ConnectError("no route")

    out = Setup(cfg, tmp_path / "b", probe=down).run()
    assert "no answer (ConnectError)" in out.lines[0]


def test_a_broken_chain_or_two_alembic_revisions_is_red(cfg, tmp_path):
    out = Setup(cfg, tmp_path, data=good_data(chain={"total": 5, "reached": 3, "unhashed": 0})).run()
    assert "hash chain does not hold from genesis" in out.lines[0]
    out = Setup(cfg, tmp_path / "b", data=good_data(alembic_version=["a", "b"])).run()
    assert "alembic version" in out.lines[0]


# --- driver journeys: run_refs, windows, rows ---------------------------------------------------


def ledger_row(ref, seq, entry_type="gate_signed", t=NOW, **extra):
    return {"sequence": seq, "entry_id": f"e{seq}", "entry_type": entry_type, "run_ref": ref, "recorded_at": iso(t),
            "payload": {"run_ref": ref}, **extra}  # fmt: skip


def event(ref, name="gate_signed_logged", **extra):
    return json.dumps({"event": name, "run_ref": ref, **extra})


def driver_setup(cfg, tmp_path, ledger, logs, report=None, roster=None):
    def report_fn(refs):
        return (
            report(refs) if report else {"journeys": {"sign": {"started_at": NOW, "finished_at": NOW, "artifacts": []}}}
        )

    def data(refs):
        ref = refs.get("sign", "none")
        return good_data(ledger=ledger(ref), logs={"wave-mandate": "\n".join(logs(ref))})

    return Setup(cfg, tmp_path, roster=roster or roster_of(HEALTH, SIGN), report=report_fn, data=data)


def test_a_driver_journey_is_verified_by_rows_and_events_that_carry_its_run_ref(cfg, tmp_path):
    s = driver_setup(cfg, tmp_path, lambda r: [ledger_row(r, 6)], lambda r: [event(r, entry_id="e6")])
    out = s.run()
    assert out.lines == ("health: verified", "sign: verified", "wave: green"), out.lines
    assert s.dep.calls.count("driver") == 1
    assert s.dep.refs["sign"].startswith("wv") and "-sign-abc123" in s.dep.refs["sign"]


@pytest.mark.parametrize(
    ("ledger", "why"),
    [
        (lambda r: [ledger_row("another-ref", 6)], "ledger entry gate_signed missing"),
        (lambda r: [ledger_row(r, 5)], "ledger entry gate_signed missing"),  # at the baseline, not after it
        (lambda r: [ledger_row(r, 6, t=NOW + 3600)], "ledger entry gate_signed missing"),  # outside the window
        (lambda r: [ledger_row(r, 6), ledger_row(r, 7, "gate_voided")], "negative control failed"),
    ],
)
def test_rows_count_only_with_the_run_ref_after_the_baseline_inside_the_window(cfg, tmp_path, ledger, why):
    s = driver_setup(cfg, tmp_path, ledger, lambda r: [event(r)])
    out = s.run()
    assert not out.green and why in out.lines[1]


def test_a_missing_log_event_is_red(cfg, tmp_path):
    s = driver_setup(cfg, tmp_path, lambda r: [ledger_row(r, 6)], lambda r: [event("other-ref")])
    assert "log event gate_signed_logged missing" in s.run().lines[1]


def test_a_log_event_that_names_a_ledger_entry_needs_that_row(cfg, tmp_path):
    s = driver_setup(cfg, tmp_path, lambda r: [ledger_row(r, 6)], lambda r: [event(r, entry_id="e999")])
    assert "names ledger entry e999, which has no row" in s.run().lines[1]


def test_a_run_ref_seen_in_two_journeys_is_red(cfg, tmp_path):
    other = {**SIGN, "id": "other"}

    def report(refs):
        return {
            "journeys": {
                "sign": {"started_at": NOW, "finished_at": NOW, "artifacts": [{"run_ref": refs["other"]}]},
                "other": {"started_at": NOW, "finished_at": NOW, "artifacts": []},
            }
        }

    s = driver_setup(
        cfg, tmp_path, lambda r: [ledger_row(r, 6)], lambda r: [event(r)], report, roster_of(HEALTH, SIGN, other)
    )
    out = s.run()
    assert "run_ref was seen in two journeys" in out.lines[1]


def test_a_journey_the_driver_reports_nothing_for_is_red(cfg, tmp_path):
    s = driver_setup(cfg, tmp_path, lambda r: [ledger_row(r, 6)], lambda r: [event(r)], lambda refs: {"journeys": {}})
    assert "no time window" in s.run().lines[1]


def test_a_driver_that_fails_or_writes_no_report_is_red(cfg, tmp_path):
    s = driver_setup(cfg, tmp_path, lambda r: [], lambda r: [])
    s.dep.fail = "driver"
    assert not s.run().green
    s2 = driver_setup(cfg, tmp_path / "b", lambda r: [], lambda r: [])
    s2.dep.report = None
    assert "no readable report" in s2.run().lines[0]


def test_the_driver_cannot_widen_its_window(cfg, tmp_path):
    def report(refs):
        return {"journeys": {"sign": {"started_at": 0, "finished_at": 9e12, "artifacts": []}}}

    s = driver_setup(cfg, tmp_path, lambda r: [ledger_row(r, 6, t=NOW + 3600)], lambda r: [event(r)], report)
    assert "ledger entry gate_signed missing" in s.run().lines[1]


def test_the_runner_mints_distinct_refs_the_driver_cannot_choose():
    counter = iter(range(100))
    refs = mint_run_refs("a__b-abcdef123456-20261202T101010000000Z", ["a", "b"], lambda: str(next(counter)))
    assert len(set(refs.values())) == 2 and refs["a"].endswith("-a-0")


def test_read_report_ignores_unknown_journeys_and_oversize(tmp_path):
    path = tmp_path / REPORT_FILE
    path.write_text(json.dumps({"journeys": {"x": {}, "evil": {}}}))
    assert read_report(tmp_path, REPORT_FILE, {"x": "r"}) == ({"x": {}}, "")
    path.write_text("[]")
    assert read_report(tmp_path, REPORT_FILE, {"x": "r"})[1]
    assert "readable" in read_report(tmp_path, "missing.json", {"x": "r"})[1]


def test_log_events_reads_json_lines_only():
    logs = {"c": 'plain text\n2026-12-02T10:00:00Z {"event": "up", "run_ref": "r"}\n{"nope": 1}\n{bad'}
    assert [e["event"] for e in log_events(logs)] == ["up"]


# --- redaction ------------------------------------------------------------------------------------


def test_a_planted_secret_in_a_log_line_and_a_db_row_is_absent_from_the_bundle(cfg, tmp_path):
    key = "pcp_board_AbCdEf0123456789xyz"
    url = "postgresql://mandate_app:" + SECRET + "@lab-postgres:5432/mandate_wave"

    def data(refs):
        return good_data(
            ledger=[ledger_row(refs["sign"], 6, payload={"note": f"token {SECRET}", "key": key})],
            rows={"inbound.events": [{"payload": {"url": url, "password": "p4ss-word-value"}}]},
            logs={"wave-mandate": "\n".join([event(refs["sign"], note=SECRET), f"connecting {url} with {key}"])},
        )

    s = Setup(cfg, tmp_path, roster=roster_of(HEALTH, SIGN), data=data,
              report=lambda refs: {"journeys": {"sign": {"started_at": NOW, "finished_at": NOW}}})  # fmt: skip
    out = s.run()
    text = s.bundle(out)
    for planted in (SECRET, key, "p4ss-word-value", "mandate_app:"):
        assert planted not in text
    assert "[redacted]" in text
    assert out.lines[0] == "health: verified"  # evidence still matched: the run_ref is not a secret


def test_the_redactor_knows_the_runners_env_and_mounted_secrets(tmp_path):
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "private-key.pem").write_text("-----BEGIN PRIVATE KEY-----\nabcdef\n-----END PRIVATE KEY-----\n")
    (tmp_path / "s" / "app-password").write_text("mounted-secret-value\n")
    red = Redactor.from_runner(
        {"GH_TOKEN": "env-token-value-123", "PATH": "/usr/bin", "MANDATE_RUNNER_TEST_SECRETS": "0"}, [tmp_path / "s"],
        extra=["installation-token-xyz"],
    )  # fmt: skip
    text = "a env-token-value-123 b mounted-secret-value c installation-token-xyz d /usr/bin 0 abcdef"
    out = red.text(text)
    assert "env-token-value-123" not in out and "mounted-secret-value" not in out
    assert "installation-token-xyz" not in out and "abcdef" not in out
    assert "/usr/bin" in out  # not a secret


def test_the_bundle_keeps_its_size_cap(cfg, tmp_path):
    small = replace(cfg.wave_run, collect=replace(cfg.wave_run.collect, max_bytes=2_000))
    cfg2 = replace(cfg, wave_run=small)
    s = Setup(cfg2, tmp_path, data=good_data(logs={"wave-mandate": "line\n" * 5000}))
    out = s.run()
    assert len(s.bundle(out)) < 2 * 2_000 + 3_000
    assert "trimmed to the size cap" in s.bundle(out)


def test_the_real_roster_has_the_health_journey(real_cfg):
    roster = roster_mod.load(config_path().parent / "roster.toml")
    health = roster.get("health")
    assert health is not None and health.kind == "probe" and health.probe_status == 200
    assert set(health.checks) == set(roster_mod.CHECKS)


def test_no_approved_roster_on_record_is_red_until_it_is_approved(cfg, tmp_path):
    s = Setup(cfg, tmp_path)
    out = s.run(approved=False)
    assert not out.green and "no approved roster on record" in out.reason
    assert s.dep.calls == ["clean"]  # nothing was deployed
    assert s.store.load_roster() is None
    assert s.run(approved=True).green and s.store.load_roster() is not None


def test_collected_data_without_a_baseline_sequence_is_red_not_zero(cfg, tmp_path):
    data = good_data()
    del data["baseline_sequence"]
    out = Setup(cfg, tmp_path, data=data).run()
    assert not out.green and "no baseline sequence" in out.lines[0]


# --- the run log is redacted, whatever the deployer says -------------------------------------------------


def test_a_secret_in_a_failing_deploy_log_never_reaches_the_run_log(cfg, tmp_path):
    key = "pcp_board_AbCdEf0123456789xyz"
    leak = f"psql: could not connect with {SECRET}\nkey {key} url postgresql://u:{SECRET}@h/db"
    s = Setup(cfg, tmp_path, fail="deploy", fail_log=leak)
    out = s.run()
    text = (s.store.logs_dir / "run1.log").read_text()
    assert "could not connect" in text  # the line is kept, the secret is not
    assert SECRET not in text and key not in text and "u:" + SECRET not in text
    assert SECRET not in "\n".join(out.lines) and SECRET not in out.reason
    assert SECRET not in s.bundle(out)


def test_every_wave_write_to_the_run_log_is_redacted(cfg, tmp_path):
    class Probing(FakeExecutor):
        def prepare_wave(self, repo, sha, run_id, runlog):
            runlog.write(f"executor says {SECRET}")  # the executor writes through the same redacted log
            return None

    s = Setup(cfg, tmp_path, probe=lambda url, ref, timeout: 200)
    s.ex = s.judge._executor = Probing(s.ex.workspace)
    s.run()
    text = (s.store.logs_dir / "run1.log").read_text()
    assert "executor says" in text and SECRET not in text


# --- files the runner writes and reads in the shared volume --------------------------------------------------


def test_the_run_refs_file_replaces_a_planted_symlink_and_never_writes_through_it(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    state = tmp_path / "state"
    state.mkdir()
    (state / RUN_REFS_FILE).symlink_to(victim)
    write_private(state, RUN_REFS_FILE, '{"a": "r"}')
    assert victim.read_text() == "keep me"
    assert not (state / RUN_REFS_FILE).is_symlink() and (state / RUN_REFS_FILE).read_text() == '{"a": "r"}'


def test_the_run_refs_file_is_not_written_into_a_symlinked_folder(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(InfraError):
        write_private(link, RUN_REFS_FILE, "{}")
    assert list(real.iterdir()) == []


def test_a_committed_symlink_in_the_checkout_is_never_followed(cfg, tmp_path):
    """The refs and the report live outside the PR's checkout, so a symlink the PR commits there is inert."""
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / RUN_REFS_FILE).symlink_to(victim)
    (checkout / REPORT_FILE).symlink_to(victim)
    s = driver_setup(cfg, tmp_path, lambda r: [ledger_row(r, 6)], lambda r: [event(r)])
    assert s.run().green
    assert victim.read_text() == "keep me"
    assert s.ex.workspace not in checkout.parents and s.ex.workspace != checkout


def test_a_report_that_is_a_symlink_is_refused(cfg, tmp_path):
    victim = tmp_path / "victim.json"
    victim.write_text(json.dumps({"journeys": {"sign": {"started_at": NOW, "finished_at": NOW}}}))

    s = driver_setup(cfg, tmp_path, lambda r: [], lambda r: [])

    def verify(sha, run_id, timeout):
        s.dep.calls.append("driver")
        s.dep.refs = json.loads((s.ex.workspace / RUN_REFS_FILE).read_text())
        (s.ex.workspace / REPORT_FILE).symlink_to(victim)  # what a hostile driver could leave
        return JobResult(True, "driver ok")

    s.dep.wave_verify = verify
    out = s.run()
    assert not out.green and "not a regular file" in out.lines[0]


def test_a_report_folder_that_resolves_elsewhere_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / REPORT_FILE).write_text(json.dumps({"journeys": {"x": {}}}))
    link = tmp_path / "link"
    link.symlink_to(real)
    assert "not a plain path" in read_report(link, REPORT_FILE, {"x": "r"})[1]
    assert read_report(real, REPORT_FILE, {"x": "r"}) == ({"x": {}}, "")
