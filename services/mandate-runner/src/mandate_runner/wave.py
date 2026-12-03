"""The wave run's judge (TASK-W2-23 slice 1): deploy wave-mandate, run the roster, match the evidence.

Fixed steps from runner.toml, none of them chosen by the PR:

1. guard the roster (a loosening needs approval) and check the PR body's journeys are on it
2. health of Postgres, Temporal and Paperclip (incl. its secrets provider)
3. build the head, deploy wave-mandate, baseline (purge non-ledger data, note the ledger sequence)
4. mint a run_ref per journey; run probe journeys here, driver journeys through the deployer
5. collect (logs, read-only SQL, alembic version, table list), then match and judge
6. write one evidence bundle, then clean, always

Red is the default. A missing or empty roster, a timeout, an infrastructure error, a failed clean
and a head that moved are all red; nothing is ever reported as "not run".
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from . import roster as roster_mod
from .config import Config, WaveRun
from .deployer import REPORT_FILE, RUN_REFS_FILE, DeployerClient, DeployerError, JobResult
from .executor import Executor, InfraError
from .models import PullRequest
from .roster import Journey, Roster
from .secrets import Redactor
from .store import RunLog, Store

log = logging.getLogger(__name__)

# The database and the runner may disagree on the time by a little (Docker Desktop clocks drift);
# the run_ref, not the clock, is what ties a row to a journey.
WINDOW_SLACK = 30.0
MAX_REPORT_BYTES = 1_000_000
BUNDLE_SUFFIX = "-wave-evidence"


@dataclass(frozen=True)
class JourneyVerdict:
    id: str
    ok: bool
    reason: str
    run_ref: str

    @property
    def line(self) -> str:
        return f"{self.id}: verified" if self.ok else f"{self.id}: failed: {self.reason}"


@dataclass(frozen=True)
class WaveOutcome:
    green: bool
    reason: str  # why red; "" when green
    lines: tuple[str, ...]  # one per journey, then the wave line
    bundle_name: str  # the evidence file on the log server, "" if none was written

    @property
    def summary(self) -> str:
        return "; ".join(self.lines)


Probe = Callable[[str, str, float], int]  # url, run_ref, timeout -> http status


def http_probe(url: str, run_ref: str, timeout: float) -> int:
    return httpx.get(url, headers={"X-Mandate-Run-Ref": run_ref}, timeout=timeout).status_code


def mint_run_refs(run_id: str, journey_ids: list[str], token: Callable[[], str] = lambda: secrets.token_hex(6)) -> dict:
    """One fresh, unguessable run_ref per journey. The driver is told it and cannot choose it."""
    stem = "wv" + run_id.rsplit("-", 1)[-1][-10:].lower().replace("z", "")
    return {jid: f"{stem}-{jid}-{token()}" for jid in journey_ids}


def parse_timestamp(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def log_events(logs: dict[str, str]) -> list[dict[str, Any]]:
    """JSON event lines from the collected logs. Anything that is not a JSON object is not an event."""
    events: list[dict[str, Any]] = []
    for container, text in logs.items():
        for line in text.splitlines():
            line = line.strip()
            start = line.find("{")
            if start < 0:
                continue
            try:
                event = json.loads(line[start:])
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(event.get("event"), str):
                events.append({**event, "_container": container})
    return events


@dataclass(frozen=True)
class Window:
    start: float
    end: float

    def holds(self, t: float | None) -> bool:
        return t is not None and self.start - WINDOW_SLACK <= t <= self.end + WINDOW_SLACK


def stack_problems(journey: Journey, data: dict[str, Any]) -> list[str]:
    """The checks a journey asks for on the wave's own database."""
    out: list[str] = []
    if "alembic_version" in journey.checks:
        versions = data.get("alembic_version")
        if not isinstance(versions, list) or len(versions) != 1:
            out.append("the alembic version is not exactly one revision")
    if "tables" in journey.checks:
        tables = data.get("tables") or []
        if "ledger.entries" not in tables:
            out.append("ledger.entries is not in the table list")
    if "ledger_chain" in journey.checks:
        chain = data.get("chain") or {}
        total, reached = chain.get("total"), chain.get("reached")
        if not isinstance(total, int) or total != reached or chain.get("unhashed") != 0:
            out.append(f"the ledger hash chain does not hold from genesis (entries {total}, reached {reached})")
    return out


def check_journey(
    journey: Journey,
    run_ref: str,
    window: Window | None,
    data: dict[str, Any],
    events: list[dict[str, Any]],
    crossed: set[str],
    probe_status: int | None,
    probe_error: str,
) -> tuple[list[str], dict[str, Any]]:
    """Why the journey is not verified (empty when it is), and the evidence that was matched."""
    problems: list[str] = []
    if journey.kind == "probe":
        if probe_error:
            problems.append(f"probe {journey.probe_path}: {probe_error}")
        elif probe_status != journey.probe_status:
            problems.append(f"probe {journey.probe_path} answered {probe_status}, expected {journey.probe_status}")
    if window is None:
        problems.append("the journey has no time window (the driver reported nothing for it)")
    baseline = data.get("baseline_sequence")
    if isinstance(baseline, bool) or not isinstance(baseline, int):
        problems.append("the collected data has no baseline sequence")
        baseline = None
    rows = (
        []
        if baseline is None
        else [
            r
            for r in data.get("ledger") or []
            if isinstance(r, dict)
            and r.get("run_ref") == run_ref
            and isinstance(r.get("sequence"), int)
            and r["sequence"] > baseline
            and window is not None
            and window.holds(parse_timestamp(r.get("recorded_at")))
        ]
    )
    mine = [e for e in events if e.get("run_ref") == run_ref]
    have_types = {r.get("entry_type") for r in rows}
    have_events = {e["event"] for e in mine}
    for entry_type in journey.ledger_entry_types:
        if entry_type not in have_types:
            problems.append(f"ledger entry {entry_type} missing")
    for name in journey.log_events:
        if name not in have_events:
            problems.append(f"log event {name} missing")
    for control in journey.negative_controls:
        found = control.name in (have_types if control.kind == "ledger_entry_type" else have_events)
        if found:
            problems.append(f"negative control failed: {control.kind} {control.name} is present")
    entry_ids = {str(r.get("entry_id")) for r in data.get("ledger") or [] if isinstance(r, dict)}
    for e in mine:
        if "entry_id" in e and str(e["entry_id"]) not in entry_ids:
            problems.append(f"log event {e['event']} names ledger entry {e['entry_id']}, which has no row")
    if crossed:
        problems.append("a run_ref was seen in two journeys")
    problems += stack_problems(journey, data)
    evidence = {
        "run_ref": run_ref,
        "window": None if window is None else [window.start, window.end],
        "ledger_rows": rows,
        "log_events": mine,
    }
    return problems, evidence


def _plain_path(path: Path) -> bool:
    """No symlink anywhere in the path: its real path is its own absolute path."""
    return os.path.realpath(path) == os.path.abspath(path)


def write_private(directory: Path, name: str, text: str) -> None:
    """Writes a file the runner owns in a runner-made folder. Never through a symlink.

    The folder must be a plain path. A file already there (a driver of an earlier run could have left a
    symlink) is unlinked first, and the new one is created exclusively without following links.
    """
    if not _plain_path(directory) or not directory.is_dir():
        raise InfraError(f"{directory} is not a plain folder")
    path = directory / name
    try:
        os.lstat(path)
        path.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def verdicts_lines(verdicts: list[JourneyVerdict], green: bool, reason: str) -> list[str]:
    return [v.line for v in verdicts] + ["wave: green" if green else f"wave: red: {reason}"]


def read_report(directory: Path, name: str, run_refs: dict[str, str]) -> tuple[dict[str, dict[str, Any]], str]:
    """What the driver says it did. Untrusted: only its shape is read, and every ref is checked later.

    The file must be a regular file inside a plain folder: a symlink, or a folder that resolves
    elsewhere, is refused (the driver runs PR code and can leave anything in the shared volume).
    """
    path = directory / name
    if not _plain_path(directory):
        return {}, "the driver's report folder is not a plain path (a symlink?)"
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return {}, "the driver's report is not a regular file (a symlink?)"
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            raw_bytes = f.read(MAX_REPORT_BYTES + 1)
        if len(raw_bytes) > MAX_REPORT_BYTES:
            return {}, "the driver's report is over the size cap"
        raw = json.loads(raw_bytes)
    except (OSError, ValueError):
        return {}, "the driver wrote no readable report"
    journeys = raw.get("journeys") if isinstance(raw, dict) else None
    if not isinstance(journeys, dict):
        return {}, "the driver's report has no journeys"
    return {k: v for k, v in journeys.items() if k in run_refs and isinstance(v, dict)}, ""


class RedactedLog:
    """The run log as the wave sees it: every line passes the wave redactor before it is written."""

    def __init__(self, runlog: RunLog, redactor: Redactor):
        self._log = runlog
        self._redactor = redactor

    def write(self, text: str) -> None:
        self._log.write(self._redactor.text(text))


@dataclass
class _State:
    """What one run learns, for the bundle."""

    stages: list[dict[str, Any]] = field(default_factory=list)
    run_refs: dict[str, str] = field(default_factory=dict)
    windows: dict[str, Window] = field(default_factory=dict)
    probes: dict[str, tuple[int | None, str]] = field(default_factory=dict)
    artifacts: dict[str, list[Any]] = field(default_factory=dict)
    claims: dict[str, set[str]] = field(default_factory=dict)
    collected: dict[str, Any] = field(default_factory=dict)
    verdicts: list[JourneyVerdict] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    redactor: Redactor = field(default_factory=Redactor)

    def stage(self, name: str, ok: bool, message: str) -> None:
        self.stages.append({"stage": name, "ok": ok, "message": message})


class WaveJudge:
    def __init__(
        self,
        cfg: Config,
        deployer: DeployerClient,
        executor: Executor,
        store: Store,
        redactor: Callable[[], Redactor],
        *,
        roster_loader: Callable[[Path], Roster] = roster_mod.load,
        probe: Probe = http_probe,
        clock: Callable[[], float] = time.time,
        mint: Callable[[], str] = lambda: secrets.token_hex(6),
    ):
        assert cfg.wave_run is not None
        self._wave: WaveRun = cfg.wave_run
        self._deployer = deployer
        self._executor = executor
        self._store = store
        self._redactor = redactor
        self._load_roster = roster_loader
        self._probe = probe
        self._clock = clock
        self._mint = mint

    # --- one wave run -------------------------------------------------------------

    def run(
        self,
        pr: PullRequest,
        run_id: str,
        runlog: RunLog,
        still_valid: Callable[[], str | None],
        roster_approved: Callable[[], bool],
    ) -> WaveOutcome:
        started = self._clock()
        redactor = self._redactor()  # every secret the runner knows, taken once at the start
        state = _State(redactor=redactor)
        runlog = RedactedLog(runlog, redactor)  # type: ignore[assignment]
        roster: Roster | None = None
        failure: str | None = None
        try:
            roster, failure = self._guard(pr, state, runlog, roster_approved)
            if failure is None and roster is not None:
                failure = self._execute(pr, run_id, runlog, roster, state, started)
        except (DeployerError, InfraError) as exc:
            failure = f"infrastructure error: {exc}"
        except Exception as exc:  # the judge never dies green
            log.exception("wave run %s crashed", run_id)
            failure = f"infrastructure error: {type(exc).__name__}: {exc}"
        finally:
            cleaned = self._clean(run_id, runlog, state)
        if cleaned is not None:
            failure = failure or cleaned
        stale = still_valid()  # the label and the head are read again at verdict time
        if stale is not None:
            failure = failure or stale
            state.stage("verdict", False, stale)
        return self._verdict(pr, run_id, roster, state, failure, runlog)

    def _guard(
        self, pr: PullRequest, state: _State, runlog: RunLog, approved: Callable[[], bool]
    ) -> tuple[Roster | None, str | None]:
        try:
            roster = self._load_roster(self._wave.roster)
        except (OSError, roster_mod.RosterError) as exc:
            state.stage("roster", False, str(exc))
            return None, f"the roster cannot be read: {exc}"
        if not roster.journeys:
            state.stage("roster", False, "no journeys")
            return roster, "the roster lists no journeys"
        previous = self._store.load_roster()
        if not previous:
            # No approved roster on record: nothing to compare with, so the roster itself needs the approval.
            if not approved():
                state.stage("roster", False, "no approved roster on record and no approval found")
                return (
                    roster,
                    "no approved roster on record: the PR that added it needs an approval from a roster approver",
                )
        else:
            lost = roster_mod.loosened(roster_mod.parse(previous), roster)
            if lost and not approved():
                state.stage("roster", False, "; ".join(lost))
                return roster, f"the roster was loosened without approval: {'; '.join(lost)}"
        self._store.save_roster(roster_mod.to_dict(roster))
        unknown = [j for j in roster_mod.listed_journeys(pr.body) if roster.get(j) is None]
        if unknown:
            state.stage("roster", False, f"not on the roster: {', '.join(unknown)}")
            return roster, f"the PR lists journeys that are not on the roster: {', '.join(unknown)}"
        state.stage("roster", True, f"{len(roster.journeys)} journeys: {', '.join(roster.ids())}")
        runlog.write(f"roster: {', '.join(roster.ids())}")
        return roster, None

    def _step(self, state: _State, runlog: RunLog, name: str, result: JobResult) -> str | None:
        runlog.write(f"=== {name}: {result.message}")
        if result.log:
            runlog.write(result.log)
        state.stage(name, result.ok, result.message)
        return None if result.ok else f"{name}: {result.message}"

    def _late(self, started: float, name: str) -> str | None:
        if self._clock() - started > self._wave.timeout_seconds:
            return f"timed out after {self._wave.timeout_seconds}s before {name}"
        return None

    def _execute(
        self, pr: PullRequest, run_id: str, runlog: RunLog, roster: Roster, state: _State, started: float
    ) -> str | None:
        failure = self._step(state, runlog, "health", self._deployer.wave_health(run_id))
        if failure:
            return failure
        built = self._executor.prepare_wave(pr.repo, pr.head_sha, run_id, runlog)
        state.stage("build", built is None, built or "built and saved")
        if built:
            return f"build: {built}"
        failure = self._step(state, runlog, "deploy", self._deployer.wave_deploy(pr.head_sha, run_id))
        if failure:
            return failure
        failure = self._step(state, runlog, "baseline", self._deployer.wave_baseline(run_id))
        if failure:
            return failure
        state.run_refs = mint_run_refs(run_id, list(roster.ids()), self._mint)
        if len({*state.run_refs.values()}) != len(state.run_refs):
            return "two journeys were minted the same run_ref"
        for journey in roster.journeys:
            if journey.kind == "probe":
                late = self._late(started, f"probe {journey.id}")
                if late:
                    return late
                self._run_probe(journey, state, runlog)
        if any(j.kind == "driver" for j in roster.journeys):
            failure = self._run_driver(pr, run_id, runlog, roster, state, started)
            if failure:
                return failure
        late = self._late(started, "collect")
        if late:
            return late
        collected = self._deployer.wave_collect(run_id)
        failure = self._step(state, runlog, "collect", collected)
        if failure:
            return failure
        state.collected = collected.data or {}
        if not state.collected:
            return "collect: no data came back"
        return None

    def _run_probe(self, journey: Journey, state: _State, runlog: RunLog) -> None:
        ref = state.run_refs[journey.id]
        url = self._wave.deploy.service_url + journey.probe_path
        t0 = self._clock()
        try:
            status, error = self._probe(url, ref, 30.0), ""
        except httpx.HTTPError as exc:
            status, error = None, f"no answer ({type(exc).__name__})"
        state.windows[journey.id] = Window(t0, self._clock())
        state.probes[journey.id] = (status, error)
        runlog.write(f"probe {journey.id}: GET {url} -> {status if status is not None else error}")

    def _run_driver(
        self, pr: PullRequest, run_id: str, runlog: RunLog, roster: Roster, state: _State, started: float
    ) -> str | None:
        late = self._late(started, "the driver")
        if late:
            return late
        state_dir = self._executor.wave_state_dir(run_id)
        drivers = {j.id: state.run_refs[j.id] for j in roster.journeys if j.kind == "driver"}
        write_private(state_dir, RUN_REFS_FILE, json.dumps(drivers))
        d0 = self._clock()
        remaining = max(60.0, self._wave.timeout_seconds - (d0 - started))
        result = self._deployer.wave_verify(pr.head_sha, run_id, timeout=remaining)
        d1 = self._clock()
        failure = self._step(state, runlog, "driver", result)
        if failure:
            return failure
        reported, problem = read_report(state_dir, REPORT_FILE, drivers)
        if problem:
            return f"driver: {problem}"
        for jid, entry in reported.items():
            start, end = parse_timestamp(entry.get("started_at")), parse_timestamp(entry.get("finished_at"))
            if start is not None and end is not None and end >= start:
                # clamped into the runner's own driver window: the driver cannot widen it
                state.windows[jid] = Window(max(start, d0), min(end, d1))
            state.artifacts[jid] = [a for a in entry.get("artifacts", []) if isinstance(a, dict)][:100]
            state.claims[jid] = {str(a.get("run_ref")) for a in state.artifacts[jid] if a.get("run_ref")}
        return None

    # --- match and verdict ----------------------------------------------------------

    def _verdict(
        self,
        pr: PullRequest,
        run_id: str,
        roster: Roster | None,
        state: _State,
        failure: str | None,
        runlog: RunLog,
    ) -> WaveOutcome:
        verdicts: list[JourneyVerdict] = []
        journeys = roster.journeys if roster is not None else ()
        events = log_events(state.collected.get("logs") or {}) if state.collected else []
        for journey in journeys:
            ref = state.run_refs.get(journey.id, "")
            if failure is not None and not state.collected:
                verdicts.append(JourneyVerdict(journey.id, False, failure, ref))
                continue
            # a ref this journey claims that another journey owns, or that two journeys both claim
            others = {r for jid, r in state.run_refs.items() if jid != journey.id}
            claimed = state.claims.get(journey.id, set())
            shared = set().union(*(state.claims[j] for j in state.claims if j != journey.id)) & claimed
            crossed = (claimed & others) | shared
            status, error = state.probes.get(journey.id, (None, ""))
            problems, evidence = check_journey(
                journey,
                ref,
                state.windows.get(journey.id),
                state.collected,
                events,
                crossed,
                status,
                error,
            )
            if failure is not None:
                problems.insert(0, failure)
            state.evidence[journey.id] = evidence
            verdicts.append(JourneyVerdict(journey.id, not problems, "; ".join(problems), ref))
        green = bool(verdicts) and all(v.ok for v in verdicts) and failure is None
        reason = "" if green else (failure or next((v.reason for v in verdicts if not v.ok), "no journeys"))
        reason = state.redactor.text(reason)
        lines = [state.redactor.text(line) for line in verdicts_lines(verdicts, green, reason)]
        state.verdicts = verdicts
        name = self._write_bundle(pr, run_id, state, lines, green, reason)
        for line in lines:
            runlog.write(line)
        return WaveOutcome(green=green, reason=reason, lines=tuple(lines), bundle_name=name)

    def _clean(self, run_id: str, runlog: RunLog, state: _State) -> str | None:
        """Always. A clean that cannot complete is red, so no agent is left running."""
        problem: str | None = None
        try:
            result = self._deployer.wave_clean(run_id)
            runlog.write(f"=== clean: {result.message}")
            state.stage("clean", result.ok, result.message)
            if not result.ok:
                problem = f"clean: {result.message}"
        except DeployerError as exc:
            state.stage("clean", False, str(exc))
            problem = f"clean: {exc}"
        try:
            self._executor.cleanup_wave(run_id, runlog)
        except Exception as exc:
            log.warning("wave workspace cleanup for %s failed: %s", run_id, exc)
        return problem

    # --- the bundle ------------------------------------------------------------------

    def _write_bundle(
        self, pr: PullRequest, run_id: str, state: _State, lines: list[str], green: bool, reason: str
    ) -> str:
        """One redacted evidence file per wave, on the log server."""
        journeys = {}
        for v in state.verdicts:
            evidence = state.evidence.get(v.id, {})
            journeys[v.id] = {
                "verdict": v.line,
                "trigger": (
                    {"probe": state.probes.get(v.id)} if v.id in state.probes else {"driver": "make wave-verify"}
                ),
                "artifacts": state.artifacts.get(v.id, []),
                "final_state": {"ledger_rows": evidence.get("ledger_rows", [])},
                "matched_log_events": evidence.get("log_events", []),
                "run_ref": v.run_ref,
                "window": evidence.get("window"),
            }
        bundle: dict[str, Any] = {
            "wave_run": run_id,
            "repo": pr.repo,
            "pr": pr.number,
            "head_sha": pr.head_sha,
            "wave": "green" if green else f"red: {reason}",
            "lines": lines,
            "stages": state.stages,
            "journeys": journeys,
            "collected": state.collected,
        }
        redactor = state.redactor
        clean = redactor.scrub(bundle)
        cap = 2 * self._wave.collect.max_bytes
        while len(json.dumps(clean)) > cap:
            logs = clean["collected"].get("logs") if clean.get("collected") else None
            if logs and any(logs.values()):
                clean["collected"]["logs"] = {k: v[len(v) // 2 + 1 :] for k, v in logs.items()}
            elif clean.get("collected", {}).get("rows"):
                clean["collected"]["rows"] = {}
            else:
                clean["collected"] = {"dropped": "over the size cap"}
            clean["stages"].append({"stage": "bundle", "ok": False, "message": "trimmed to the size cap"})
        name = f"{run_id}{BUNDLE_SUFFIX}"
        self._store.write_bundle(name, redactor.text(json.dumps(clean, indent=2, sort_keys=True)) + "\n")
        return name
