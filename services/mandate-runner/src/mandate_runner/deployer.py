"""The deployer: the only container with the host's Docker engine (B0-02).

It holds no GitHub key and never runs PR code. The runner asks it for one of four
named jobs by dropping a JSON file into the jobs volume, and waits for the result:

- reset-sandbox: rebuild the sandbox from scratch with the existing
  `make runner-reset-sandbox` (drops the sandbox's images and state).
- deploy: load the merged head's image (built and saved by the runner inside the
  sandbox) and run it on the lab stack as the Mandate service with the lab .env
  (its entrypoint runs the migrations), then wait for health.
- verify: from the merged head's checkout, run the develop run's commands
  (`make setup`, `make verify`) in a job container on the lab network, with the same
  .env and the service's URL, so every journey runs against the deployed service.
  The container gets no Docker engine and no secrets beyond that .env.
- purge: delete every row in the lab database and keep the schema (and the
  migration history), for when waves are not compatible. Only on request.

The wave run (TASK-W2-23) adds six jobs for `wave-mandate`, a second deployment on the same
lab Postgres (database mandate_wave) and Temporal (its own namespace):

- wave-health: Postgres (as the read-only role), the Temporal namespace, Paperclip and its
  secrets provider answer. Anything unhealthy is a failure, never "not run".
- wave-deploy: like deploy, for wave-mandate, with the wave's database, namespace and
  Paperclip URL from the config; then the read-only grants for mandate_reader.
- wave-baseline: purge the wave database (never the ledger), record the ledger's sequence.
- wave-verify: the driver's commands from the head, on the driver network only.
- wave-collect: logs, the read-only SQL, the alembic version and the table list, redacted.
- wave-clean: always; stops wave-mandate and deletes the wave's Paperclip company if one exists.

Nothing in a request names a command, a container or a path: those come from the
runner's config. A request only says which job, which head sha and which run.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config, DeployRules, WaveRun
from .secrets import Redactor

log = logging.getLogger(__name__)

RESET = "reset-sandbox"
DEPLOY = "deploy"
VERIFY = "verify"
PURGE = "purge"
WAVE_HEALTH = "wave-health"
WAVE_DEPLOY = "wave-deploy"
WAVE_BASELINE = "wave-baseline"
WAVE_VERIFY = "wave-verify"
WAVE_COLLECT = "wave-collect"
WAVE_CLEAN = "wave-clean"
WAVE_JOBS = (WAVE_HEALTH, WAVE_DEPLOY, WAVE_BASELINE, WAVE_VERIFY, WAVE_COLLECT, WAVE_CLEAN)
JOBS = (RESET, DEPLOY, VERIFY, PURGE, *WAVE_JOBS)
_SHA = re.compile(r"^[0-9a-f]{40}$")
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
HOST_JOB_IMAGE = "drivestream-lab/mandate-runner-job:host"
PURGE_IMAGE = "postgres:16-alpine"
# The lab database password files (ADR-019), in ~/.mandate/lab/secrets/, mounted read-only.
SECRETS_DIR = "secrets"
SECRET_FILES = ("app-password", "owner-password")
SECRETS_MOUNT = "/run/mandate"
# Every table except the migration history and the decision ledger: the schema stays, the
# data goes. The ledger is append-only even in the lab (ADR-020): it is never purged, and its
# trigger would refuse the TRUNCATE anyway. If a purged table is ever referenced by the
# ledger, CASCADE reaches the ledger, the trigger refuses and the whole purge rolls back.
PURGE_SQL = (
    "DO $$ DECLARE r record; BEGIN "
    "FOR r IN SELECT schemaname, tablename FROM pg_tables "
    "WHERE schemaname NOT IN ('pg_catalog', 'information_schema', 'ledger') AND tablename <> 'alembic_version' LOOP "
    "EXECUTE format('TRUNCATE TABLE %I.%I RESTART IDENTITY CASCADE', r.schemaname, r.tablename); "
    "END LOOP; END $$;"
)
# The lab's OpenTelemetry collector, beside the service (the pin matches Mandate's own deploy
# compose). Its config ships in this repo, next to the runner, and is mounted read-only.
COLLECTOR_IMAGE = "otel/opentelemetry-collector:0.116.1"
COLLECTOR_CONFIG = "services/mandate-runner/collector/config.yaml"
COLLECTOR_MOUNT = "/etc/otelcol/config.yaml"
COLLECTOR_PORT = 4318
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_SQL_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")
WAVE_STATE = "wave"  # <jobs>/wave/<run id>/baseline.json and company-id
BIG_OUTPUT = 20_000_000
_LOADED = re.compile(r"^Loaded image(?: ID)?: (\S+)$", re.MULTILINE)


# Outside the PR's checkout, in a runner-made folder of the work volume: <work>/.wave/<run id>/.
WAVE_WORK_DIR = ".wave"
RUN_REFS_FILE = "wave-run-refs.json"  # the run_refs the runner minted (the runner writes, the driver reads)
REPORT_FILE = "wave-report.json"  # what the driver says it did (untrusted: the driver writes)


def _json(text: str) -> Any:
    """The JSON a command printed, or None. Docker may add a line before it."""
    for candidate in (text.strip(), *reversed(text.strip().splitlines())):
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    return None


def _provider_problem(body: Any, required: str) -> str | None:
    """Paperclip's secret-providers/health is {providers: [{provider, status: ok|warn|error, message}]}."""
    providers = body.get("providers") if isinstance(body, dict) else None
    if not isinstance(providers, list) or not providers:
        return "the answer lists no providers"
    by_name = {p.get("provider"): p for p in providers if isinstance(p, dict)}
    if any(p.get("status") == "error" for p in by_name.values()):
        bad = sorted(str(k) for k, p in by_name.items() if p.get("status") == "error")
        return f"{', '.join(bad)} reports an error"
    if by_name.get(required, {}).get("status") != "ok":
        return f"{required} is not ok"
    return None


class DeployerError(RuntimeError):
    """The deployer did not answer, or could not do the job for a reason that is not the head's fault."""


@dataclass(frozen=True)
class JobResult:
    ok: bool
    message: str
    log: str = ""
    failed_command: str | None = None
    data: dict[str, Any] | None = None  # wave-baseline and wave-collect answer with data


def deploy_tar(jobs_dir: Path, sha: str, *, wave: bool = False) -> Path:
    """Where the runner saves the head's image for the deployer to load (the wave's has its own file)."""
    if not _SHA.match(sha):
        raise ValueError("bad sha")
    return jobs_dir / "deploy" / f"{'wave-' if wave else ''}{sha}.tar"


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


# --- runner side -------------------------------------------------------------


class DeployerClient:
    def __init__(self, jobs_dir: Path, *, poll: float = 1.0, sleep: Callable[[float], None] = time.sleep):
        self._dir = jobs_dir
        self._poll = poll
        self._sleep = sleep

    def request(
        self, job: str, *, sha: str | None = None, run_id: str | None = None, timeout: float = 900.0
    ) -> JobResult:
        if job not in JOBS:
            raise ValueError(f"unknown job {job}")
        name = f"{time.time_ns()}-{job}-{secrets.token_hex(4)}.json"
        _write_json(self._dir / "requests" / name, {"job": job, "sha": sha, "run_id": run_id})
        result_path = self._dir / "results" / name
        waited = 0.0
        while waited < timeout:
            if result_path.exists():
                data = json.loads(result_path.read_text())
                result_path.unlink(missing_ok=True)
                return JobResult(
                    ok=bool(data["ok"]),
                    message=str(data["message"]),
                    log=str(data.get("log", "")),
                    failed_command=data.get("failed_command"),
                    data=data.get("data"),
                )
            self._sleep(self._poll)
            waited += self._poll
        (self._dir / "requests" / name).unlink(missing_ok=True)
        raise DeployerError(f"the deployer did not finish {job} within {int(timeout)}s")

    def reset_sandbox(self) -> JobResult:
        return self.request(RESET, timeout=900.0)

    def deploy(self, sha: str) -> JobResult:
        return self.request(DEPLOY, sha=sha, timeout=900.0)

    def verify(self, sha: str, run_id: str, timeout: float) -> JobResult:
        return self.request(VERIFY, sha=sha, run_id=run_id, timeout=timeout)

    def purge(self) -> JobResult:
        return self.request(PURGE, timeout=300.0)

    # The wave run's jobs: each names only the job, the head and the run.

    def wave_health(self, run_id: str) -> JobResult:
        return self.request(WAVE_HEALTH, run_id=run_id, timeout=300.0)

    def wave_deploy(self, sha: str, run_id: str) -> JobResult:
        return self.request(WAVE_DEPLOY, sha=sha, run_id=run_id, timeout=900.0)

    def wave_baseline(self, run_id: str) -> JobResult:
        return self.request(WAVE_BASELINE, run_id=run_id, timeout=600.0)

    def wave_verify(self, sha: str, run_id: str, timeout: float) -> JobResult:
        return self.request(WAVE_VERIFY, sha=sha, run_id=run_id, timeout=timeout)

    def wave_collect(self, run_id: str) -> JobResult:
        return self.request(WAVE_COLLECT, run_id=run_id, timeout=600.0)

    def wave_clean(self, run_id: str) -> JobResult:
        return self.request(WAVE_CLEAN, run_id=run_id, timeout=600.0)


# --- deployer side -------------------------------------------------------------

Run = Callable[[Sequence[str], int], tuple[int, str]]


def _run_limited(args: Sequence[str], timeout: int, limit: int) -> tuple[int, str]:
    try:
        proc = subprocess.run(list(args), capture_output=True, text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    return proc.returncode, (proc.stdout + proc.stderr)[-limit:]


def _run(args: Sequence[str], timeout: int) -> tuple[int, str]:
    return _run_limited(args, timeout, 8000)


def _run_big(args: Sequence[str], timeout: int) -> tuple[int, str]:
    """For the wave's logs and query results, which are data and not a message to read."""
    return _run_limited(args, timeout, BIG_OUTPUT)


def env_values(env_file: Path) -> dict[str, str]:
    """KEY=value lines of a docker --env-file, for redaction only. Never logged."""
    out: dict[str, str] = {}
    try:
        lines = env_file.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            out[key] = value.strip().strip('"').strip("'")
    return out


def env_database(env_file: Path) -> str | None:
    """POSTGRES_DB from a docker --env-file (KEY=value lines). Values are never logged."""
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if line.startswith("POSTGRES_DB="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


class Deployer:
    def __init__(
        self,
        cfg: Config,
        jobs_dir: Path,
        *,
        reset_command: Sequence[str],
        work_volume: str = "mandate_runner_work",
        job_image_context: str = "/app/job-image",
        run: Run = _run,
        run_big: Run | None = None,
        sleep: Callable[[float], None] = time.sleep,
        lab_host_dir: str | None = None,
        collector_config: str | None = None,
    ):
        self._cfg = cfg
        self._dir = jobs_dir
        # ~/.mandate/lab at its HOST path: docker run -v needs the host side, while the
        # deployer itself sees the same folder at the env file's directory (/config).
        self._lab_host_dir = lab_host_dir or os.path.join(os.environ.get("HOME", ""), ".mandate", "lab")
        # The mandate-verify checkout is mounted at its host path in this container, so the
        # same path serves for the check here and for docker run -v on the host engine.
        self._collector_config = collector_config or os.path.join(
            os.environ.get("MANDATE_VERIFY_DIR", ""), COLLECTOR_CONFIG
        )
        self._reset_command = tuple(reset_command)
        self._work_volume = work_volume
        self._job_image_context = job_image_context
        self._run = run
        # An injected `run` serves both; the real one reads big outputs through _run_big.
        self._run_big = run_big or (_run_big if run is _run else run)
        self._sleep = sleep

    def handle(self, request: dict) -> JobResult:
        job = request.get("job")
        if job == RESET:
            return self.reset_sandbox()
        if job == DEPLOY:
            sha = request.get("sha")
            if not isinstance(sha, str) or not _SHA.match(sha):
                return JobResult(False, "deploy needs a 40-character head sha")
            if self._cfg.develop_run is None or not self._cfg.develop_run.deploy.enabled:
                return JobResult(False, "deploy is not enabled in the runner config")
            return self.deploy(self._cfg.develop_run.deploy, sha)
        if job in (VERIFY, PURGE):
            if self._cfg.develop_run is None or not self._cfg.develop_run.deploy.enabled:
                return JobResult(False, "deploy is not enabled in the runner config")
            rules = self._cfg.develop_run.deploy
            if job == PURGE:
                return self.purge(rules)
            sha, run_id = request.get("sha"), request.get("run_id")
            if not isinstance(sha, str) or not _SHA.match(sha):
                return JobResult(False, "verify needs a 40-character head sha")
            if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
                return JobResult(False, "verify needs a run id")
            return self.verify(rules, sha, run_id)
        if job in WAVE_JOBS:
            return self.handle_wave(request)
        return JobResult(False, f"unknown job {job!r}")

    def _env_file(self, rules: DeployRules) -> tuple[Path | None, JobResult | None]:
        env_file = Path(rules.env_file)
        if not env_file.is_file():
            return None, JobResult(False, f"the lab env file {env_file.name} is missing (~/.mandate/lab/)")
        if env_database(env_file) != rules.database:
            return None, JobResult(False, f"the lab env file must set POSTGRES_DB={rules.database}")
        return env_file, None

    def reset_sandbox(self) -> JobResult:
        code, out = self._run(self._reset_command, 600)
        if code != 0:
            return JobResult(False, f"sandbox reset failed (exit {code})", out)
        return JobResult(True, "sandbox rebuilt", out)

    def _secrets(self, env_file: Path, names: Sequence[str] = SECRET_FILES) -> tuple[list[str], JobResult | None]:
        """The read-only mount of the lab's database password files (ADR-019), or why not."""
        here = env_file.parent / SECRETS_DIR
        missing = [name for name in names if not (here / name).is_file()]
        if missing:
            return [], JobResult(
                False, f"the lab password files are missing: {', '.join(missing)} (~/.mandate/lab/{SECRETS_DIR}/)"
            )
        host = os.path.join(self._lab_host_dir, SECRETS_DIR)
        return ["-v", f"{host}:{SECRETS_MOUNT}:ro"], None

    def deploy(
        self,
        rules: DeployRules,
        sha: str,
        *,
        wave: bool = False,
        env_overrides: Sequence[str] = (),
        extra_network: str | None = None,
        tag_prefix: str = "",
    ) -> JobResult:
        tar = deploy_tar(self._dir, sha, wave=wave)
        if not tar.is_file():
            return JobResult(False, f"no image saved for {sha[:12]}")
        env_file, refused = self._env_file(rules)
        if refused is not None or env_file is None:
            tar.unlink(missing_ok=True)
            return refused or JobResult(False, "no env file")
        mount, refused = self._secrets(env_file)
        if refused is not None:
            tar.unlink(missing_ok=True)
            return refused
        if not Path(self._collector_config).is_file():
            tar.unlink(missing_ok=True)
            return JobResult(False, f"the collector config is missing ({COLLECTOR_CONFIG})")
        try:
            code, out = self._run(["docker", "load", "-i", str(tar)], 600)
        finally:
            tar.unlink(missing_ok=True)
        loaded = _LOADED.findall(out)
        if code != 0 or not loaded:
            return JobResult(False, f"docker load failed (exit {code})", out)
        image = f"{rules.image_repo}:{tag_prefix}{sha[:12]}"
        volume = f"{rules.container}-secrets"
        collector = f"{rules.container}-otel-collector"
        steps: list[tuple[list[str], str]] = [
            (["docker", "tag", loaded[-1], image], "docker tag"),
            (["docker", "rm", "-f", rules.container], "remove the previous service"),
            (["docker", "rm", "-f", collector], "remove the previous collector"),
            # A bind mount does not keep file modes on Docker Desktop (any user can read
            # it), so the files are installed into a volume with enforced modes: the
            # owner's root-only 0600, the app's 0644. Reinstalled on every deploy.
            (["docker", "volume", "rm", "-f", volume], "remove the previous password volume"),
            (["docker", "volume", "create", volume], "create the password volume"),
            (
                [
                    "docker", "run", "--rm", *mount, "-v", f"{volume}:/dst", PURGE_IMAGE, "sh", "-c",
                    f"install -m 0644 -o 0 -g 0 {SECRETS_MOUNT}/app-password /dst/app-password && "
                    f"install -m 0600 -o 0 -g 0 {SECRETS_MOUNT}/owner-password /dst/owner-password",
                ],
                "install the password files",
            ),
            (
                [
                    "docker", "run", "-d", "--name", collector, "--network", rules.network,
                    "--restart", "unless-stopped", "-v", f"{self._collector_config}:{COLLECTOR_MOUNT}:ro",
                    COLLECTOR_IMAGE, f"--config={COLLECTOR_MOUNT}",
                ],
                "start the collector",
            ),
            (
                [
                    "docker", "run", "-d", "--name", rules.container, "--network", rules.network,
                    "--env-file", str(env_file), "--restart", "unless-stopped",
                    "-e", f"OTEL_EXPORTER_OTLP_ENDPOINT=http://{collector}:{COLLECTOR_PORT}",
                    *[arg for item in env_overrides for arg in ("-e", item)],
                    # Root only to read the owner's file for the migration; the entrypoint
                    # then drops to the app user, which cannot read it.
                    "--user", "0:0", "-v", f"{volume}:{SECRETS_MOUNT}:ro",
                    "--label", f"mandate.head={sha}", image,
                ],
                "docker run",
            ),
        ]  # fmt: skip
        if extra_network is not None:
            # The driver's network: the service is on it too, Postgres is not.
            code, _ = self._run(["docker", "network", "inspect", extra_network], 60)
            if code != 0:
                steps.append((["docker", "network", "create", extra_network], "create the driver network"))
            steps.append((["docker", "network", "connect", extra_network, rules.container], "join the driver network"))
        for args, what in steps:
            code, out = self._run(args, 300)
            if code != 0:
                return JobResult(False, f"{what} failed (exit {code})", out)
        return self._wait_healthy(rules, sha)

    def _wait_healthy(self, rules: DeployRules, sha: str, attempts: int = 24) -> JobResult:
        out = ""
        for _ in range(attempts):
            self._sleep(5)
            code, out = self._run(["docker", "exec", rules.container, "curl", "-fsS", rules.health_url], 30)
            if code == 0:
                return JobResult(True, f"{rules.container} runs {sha[:12]} and answers {rules.health_url}", out)
        _, logs = self._run(["docker", "logs", "--tail", "80", rules.container], 30)
        return JobResult(False, f"{rules.container} did not answer {rules.health_url}", out + "\n" + logs)

    def verify(self, rules: DeployRules, sha: str, run_id: str) -> JobResult:
        """The develop run's commands from the merged head, on the lab network, against the service."""
        env_file, refused = self._env_file(rules)
        if refused is not None or env_file is None:
            return refused or JobResult(False, "no env file")
        assert self._cfg.develop_run is not None
        commands = self._cfg.develop_run.commands
        code, out = self._run(["docker", "image", "inspect", HOST_JOB_IMAGE], 60)
        if code != 0:
            code, out = self._run(["docker", "build", "-t", HOST_JOB_IMAGE, self._job_image_context], 1800)
            if code != 0:
                return JobResult(False, f"job image build failed (exit {code})", out)
        container = f"mandate-verify-{run_id}"[:120]
        workspace = f"/work/{run_id}"
        log_parts: list[str] = []
        create = [
            "docker", "create", "--name", container, "--network", rules.network,
            "--env-file", str(env_file),
            # The merged head's code runs here: it gets the service's (app) keys only, never
            # the owner's migration keys, which are blanked over the env file.
            "-e", "POSTGRES_MIGRATION_USER=", "-e", "POSTGRES_MIGRATION_PASSWORD=",
            "-e", f"MANDATE_SERVICE_URL={rules.service_url}", "-e", f"MANDATE_RUNNER_HEAD_SHA={sha}", "-e", "CI=1",
            "-v", f"{self._work_volume}:/work", "-w", workspace,
            HOST_JOB_IMAGE, "sleep", "infinity",
        ]  # fmt: skip
        try:
            for args, what in ((create, "verify container create"), (["docker", "start", container], "start")):
                code, out = self._run(args, 120)
                if code != 0:
                    return JobResult(False, f"{what} failed (exit {code})", out)
            for command in commands:
                code, out = self._run(
                    ["docker", "exec", container, "bash", "-lc", command], self._cfg.command_timeout_seconds
                )
                log_parts.append(f"=== {command}: exit {code}\n{out}")
                if code != 0:
                    why = "timed out" if code == 124 else "failed"
                    return JobResult(
                        False, f"{command} {why} against {rules.service_url}", "\n".join(log_parts), command
                    )
            return JobResult(True, f"{', '.join(commands)} passed against {rules.service_url}", "\n".join(log_parts))
        finally:
            self._run(["docker", "rm", "-f", container], 60)

    def purge(self, rules: DeployRules) -> JobResult:
        """Delete the data, keep the schema and the migration history."""
        env_file, refused = self._env_file(rules)
        if refused is not None or env_file is None:
            return refused or JobResult(False, "no env file")
        mount, refused = self._secrets(env_file)
        if refused is not None:
            return refused
        # The purge truncates, which only the owner may do: it connects as the migration
        # (owner) user with the owner's password file, never the service's, and refuses
        # without them.
        script = (
            'test -n "$POSTGRES_MIGRATION_USER" && test -r ' + SECRETS_MOUNT + "/owner-password "
            '|| { echo "purge needs POSTGRES_MIGRATION_USER and the owner password file" >&2; exit 3; }; '
            'PGPASSWORD="$(cat ' + SECRETS_MOUNT + '/owner-password)" psql -h "$POSTGRES_HOST" '
            '-p "${POSTGRES_PORT:-5432}" -U "$POSTGRES_MIGRATION_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -c "$0"'
        )
        code, out = self._run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                rules.network,
                "--env-file",
                str(env_file),
                *mount,
                PURGE_IMAGE,
                "sh",
                "-c",
                script,
                PURGE_SQL,
            ],  # fmt: skip
            300,
        )
        if code != 0:
            return JobResult(False, f"purge of {rules.database} failed (exit {code})", out)
        return JobResult(True, f"purged {rules.database}: data deleted, schema, migrations and ledger kept", out)

    # --- the wave run (TASK-W2-23) ------------------------------------------------

    def _wave(self) -> tuple[WaveRun | None, JobResult | None]:
        wave = self._cfg.wave_run
        if wave is None or not wave.deploy.enabled:
            return None, JobResult(False, "the wave run is not enabled in the runner config")
        return wave, None

    def handle_wave(self, request: dict) -> JobResult:
        """One of the six wave jobs. A request holds a job, a sha and a run id, nothing else counts."""
        wave, refused = self._wave()
        if refused is not None or wave is None:
            return refused or JobResult(False, "no wave config")
        job, sha, run_id = request.get("job"), request.get("sha"), request.get("run_id")
        if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
            return JobResult(False, f"{job} needs a run id")
        if job in (WAVE_DEPLOY, WAVE_VERIFY) and (not isinstance(sha, str) or not _SHA.match(sha)):
            return JobResult(False, f"{job} needs a 40-character head sha")
        if job == WAVE_HEALTH:
            return self.wave_health(wave)
        if job == WAVE_DEPLOY:
            return self.wave_deploy(wave, str(sha))
        if job == WAVE_BASELINE:
            return self.wave_baseline(wave, run_id)
        if job == WAVE_VERIFY:
            return self.wave_verify(wave, str(sha), run_id)
        if job == WAVE_COLLECT:
            return self.wave_collect(wave, run_id)
        return self.wave_clean(wave, run_id)

    def _state_dir(self, run_id: str) -> Path:
        return self._dir / WAVE_STATE / run_id

    def _wave_inputs(self, wave: WaveRun, names: Sequence[str]) -> tuple[Path, list[str], JobResult | None]:
        env_file, refused = self._env_file(wave.deploy)
        if refused is not None or env_file is None:
            return Path(), [], refused or JobResult(False, "no env file")
        mount, refused = self._secrets(env_file, names)
        return env_file, mount, refused

    def _psql(
        self, wave: WaveRun, env_file: Path, mount: list[str], sql: str, *, as_owner: bool = False, timeout: int = 120
    ) -> tuple[int, str]:
        """One statement as the read-only role (default) or the owner, on the wave's database."""
        if as_owner:
            user, file = '"$POSTGRES_MIGRATION_USER"', "owner-password"
        else:
            user, file = wave.collect.reader_role, wave.collect.reader_password_file
        script = (
            f'test -r {SECRETS_MOUNT}/{file} || {{ echo "the password file {file} is missing" >&2; exit 3; }}; '
            f'PGPASSWORD="$(cat {SECRETS_MOUNT}/{file})" psql -h "$POSTGRES_HOST" -p "${{POSTGRES_PORT:-5432}}" '
            f'-U {user} -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -At -c "$0"'
        )
        args = [
            "docker", "run", "--rm", "--network", wave.deploy.network, "--env-file", str(env_file), *mount,
            PURGE_IMAGE, "sh", "-c", script, sql,
        ]  # fmt: skip
        return self._run_big(args, timeout)

    # health -------------------------------------------------------------------

    def wave_health(self, wave: WaveRun) -> JobResult:
        """Postgres, Temporal, Paperclip and its secrets provider. The first thing unhealthy ends it."""
        names = [wave.collect.reader_password_file]
        if wave.stack.paperclip_token_file:
            names.append(wave.stack.paperclip_token_file)
        env_file, mount, refused = self._wave_inputs(wave, names)
        if refused is not None:
            return refused
        net, st = wave.deploy.network, wave.stack
        report: list[str] = []

        code, out = self._psql(wave, env_file, mount, "SELECT 1", timeout=60)
        if code != 0:
            return JobResult(
                False,
                f"unhealthy: Postgres database {wave.deploy.database} does not answer as {wave.collect.reader_role}",
                out,
            )
        report.append(f"postgres: {wave.deploy.database} answers as {wave.collect.reader_role}")

        code, out = self._run(
            ["docker", "run", "--rm", "--network", net, "--entrypoint", "temporal", st.temporal_image, "operator",
             "namespace", "describe", "--address", st.temporal_address, "-n", st.temporal_namespace],
            90,
        )  # fmt: skip
        if code != 0:
            return JobResult(
                False, f"unhealthy: Temporal namespace {st.temporal_namespace} on {st.temporal_address}", out
            )
        report.append(f"temporal: namespace {st.temporal_namespace} on {st.temporal_address}")

        code, out = self._run(
            ["docker", "run", "--rm", "--network", net, PURGE_IMAGE, "wget", "-q", "-O", "-",
             st.paperclip_url + st.paperclip_health_path],
            60,
        )  # fmt: skip
        body = _json(out)
        if code != 0 or not isinstance(body, dict) or body.get("status") != "ok":
            return JobResult(False, f"unhealthy: Paperclip does not answer {st.paperclip_health_path} with ok", out)
        report.append("paperclip: ok")

        if not st.secrets_health_company_id or not st.paperclip_token_file:
            return JobResult(
                False,
                "unhealthy: the Paperclip secrets provider health is not set up "
                "(wave_run.stack secrets_health_company_id and paperclip_token_file)",
            )
        if not _ID.match(st.secrets_health_company_id):
            return JobResult(False, "unhealthy: secrets_health_company_id is not an id")
        url = st.paperclip_url + st.secrets_health_path.format(company_id=st.secrets_health_company_id)
        script = f'wget -q -O - --header "Authorization: Bearer $(cat {SECRETS_MOUNT}/{st.paperclip_token_file})" "$0"'
        code, out = self._run(
            ["docker", "run", "--rm", "--network", net, *self._token_mount(), PURGE_IMAGE, "sh", "-c", script, url],
            60,
        )  # fmt: skip
        problem = _provider_problem(_json(out), st.required_secrets_provider) if code == 0 else "no answer"
        if problem is not None:
            return JobResult(False, f"unhealthy: Paperclip secrets provider: {problem}")
        report.append(f"paperclip secrets provider {st.required_secrets_provider}: ok")
        return JobResult(True, "the wave stack is healthy", "\n".join(report))

    def _token_mount(self) -> list[str]:
        return ["-v", f"{os.path.join(self._lab_host_dir, SECRETS_DIR)}:{SECRETS_MOUNT}:ro"]

    # deploy -------------------------------------------------------------------

    def wave_deploy(self, wave: WaveRun, sha: str) -> JobResult:
        st = wave.stack
        overrides = [
            f"POSTGRES_DB={wave.deploy.database}",
            f"RUNNER_TEMPORAL_ADDRESS={st.temporal_address}",
            f"RUNNER_TEMPORAL_NAMESPACE={st.temporal_namespace}",
            f"PAPERCLIP_BASE_URL={st.paperclip_url}",
        ]
        result = self.deploy(
            wave.deploy, sha, wave=True, env_overrides=overrides, extra_network=wave.driver.network, tag_prefix="wave-"
        )
        if not result.ok:
            return result
        grants = self._wave_grants(wave)
        if not grants.ok:
            return JobResult(False, grants.message, result.log + "\n" + grants.log)
        return JobResult(True, f"{result.message}; {grants.message}", result.log)

    def _wave_grants(self, wave: WaveRun) -> JobResult:
        """Read-only rights for the reader role, after the migrations made the tables. Never write rights."""
        env_file, mount, refused = self._wave_inputs(wave, [*SECRET_FILES])
        if refused is not None:
            return refused
        role = wave.collect.reader_role
        statements = [
            "GRANT USAGE ON SCHEMA public TO " + role,
            "GRANT SELECT ON ALL TABLES IN SCHEMA public TO " + role,
        ]
        for schema in wave.collect.schemas:
            statements += [
                f"GRANT USAGE ON SCHEMA {schema} TO {role}",
                f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {role}",
                f"ALTER DEFAULT PRIVILEGES FOR ROLE CURRENT_USER IN SCHEMA {schema} GRANT SELECT ON TABLES TO {role}",
            ]
        code, out = self._psql(wave, env_file, mount, "; ".join(statements), as_owner=True)
        if code != 0:
            return JobResult(
                False,
                f"granting read-only rights to {role} failed (does the role exist? dev-infra-lab creates it)",
                out,
            )
        return JobResult(True, f"{role} has read-only rights on {', '.join(wave.collect.schemas)}")

    # baseline -----------------------------------------------------------------

    def wave_baseline(self, wave: WaveRun, run_id: str) -> JobResult:
        """Purge the wave database (never the ledger), then take the ledger's sequence as the baseline."""
        purged = self.purge(wave.deploy)
        if not purged.ok:
            return purged
        env_file, mount, refused = self._wave_inputs(wave, [wave.collect.reader_password_file])
        if refused is not None:
            return refused
        code, out = self._psql(wave, env_file, mount, "SELECT coalesce(max(sequence), 0) FROM ledger.entries")
        if code != 0 or not out.strip().isdigit():
            return JobResult(False, "reading the ledger's sequence failed", out)
        data = {"baseline_sequence": int(out.strip()), "started_at": time.time()}
        _write_json(self._state_dir(run_id) / "baseline.json", data)
        return JobResult(True, f"baseline: ledger sequence {data['baseline_sequence']}", purged.message, data=data)

    # driver -------------------------------------------------------------------

    def wave_verify(self, wave: WaveRun, sha: str, run_id: str) -> JobResult:
        """The driver's commands from the head, on the driver network. No DB env, no lab env, no engine."""
        drv = wave.driver
        env_args: list[str] = []
        if drv.env_file:
            path = Path(drv.env_file)
            if not path.is_file():
                return JobResult(False, f"the driver's credentials file {path.name} is missing (~/.mandate/lab/)")
            env_args = ["--env-file", str(path)]
        code, out = self._run(["docker", "image", "inspect", HOST_JOB_IMAGE], 60)
        if code != 0:
            code, out = self._run(["docker", "build", "-t", HOST_JOB_IMAGE, self._job_image_context], 1800)
            if code != 0:
                return JobResult(False, f"job image build failed (exit {code})", out)
        container = f"mandate-wave-driver-{run_id}"[:120]
        workspace = f"/work/{run_id}"
        create = [
            "docker", "create", "--name", container, "--network", drv.network, *env_args,
            "-e", f"MANDATE_SERVICE_URL={wave.deploy.service_url}", "-e", f"MANDATE_RUNNER_HEAD_SHA={sha}",
            "-e", f"MANDATE_WAVE_RUN_REFS_FILE=/work/{WAVE_WORK_DIR}/{run_id}/{RUN_REFS_FILE}",
            "-e", f"MANDATE_WAVE_REPORT_FILE=/work/{WAVE_WORK_DIR}/{run_id}/{REPORT_FILE}", "-e", "CI=1",
            "-v", f"{self._work_volume}:/work", "-w", workspace,
            HOST_JOB_IMAGE, "sleep", "infinity",
        ]  # fmt: skip
        log_parts: list[str] = []
        try:
            for args, what in ((create, "driver container create"), (["docker", "start", container], "start")):
                code, out = self._run(args, 120)
                if code != 0:
                    return JobResult(False, f"{what} failed (exit {code})", out)
            for command in drv.commands:
                code, out = self._run(
                    ["docker", "exec", container, "bash", "-lc", command], self._cfg.command_timeout_seconds
                )
                log_parts.append(f"=== {command}: exit {code}\n{out}")
                if code != 0:
                    why = "timed out" if code == 124 else "failed"
                    return JobResult(
                        False, f"{command} {why} against {wave.deploy.service_url}", "\n".join(log_parts), command
                    )
            return JobResult(
                True, f"{', '.join(drv.commands)} passed against {wave.deploy.service_url}", "\n".join(log_parts)
            )
        finally:
            self._run(["docker", "rm", "-f", container], 60)

    # collect ------------------------------------------------------------------

    def wave_collect(self, wave: WaveRun, run_id: str) -> JobResult:
        """Logs, read-only SQL, alembic version and table list, redacted. Fixed steps, no PR input."""
        col = wave.collect
        env_file, mount, refused = self._wave_inputs(wave, [col.reader_password_file])
        if refused is not None:
            return refused
        try:
            base = json.loads((self._state_dir(run_id) / "baseline.json").read_text())
            baseline, since = int(base["baseline_sequence"]), float(base["started_at"])
        except (OSError, ValueError, KeyError):
            return JobResult(False, "no baseline was recorded for this run")

        def query(sql: str) -> tuple[Any, str]:
            code, out = self._psql(wave, env_file, mount, sql, timeout=180)
            return (_json(out) if code == 0 else None), out

        listing, out = query(
            "SELECT coalesce(json_agg(json_build_object('schema', schemaname, 'table', tablename) "
            "ORDER BY schemaname, tablename), '[]') FROM pg_tables "
            "WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"
        )
        if not isinstance(listing, list):
            return JobResult(False, "listing the tables failed", out)
        excluded = set(col.exclude_tables)
        tables = [(t["schema"], t["table"]) for t in listing if isinstance(t, dict)]
        data: dict[str, Any] = {
            "baseline_sequence": baseline,
            "tables": [f"{s}.{t}" for s, t in tables],
            "alembic_version": None,
            "ledger": None,
            "chain": None,
            "rows": {},
            "truncated": [],
            "logs": {},
        }
        for schema, table in tables:
            if table == "alembic_version" and _SQL_NAME.match(schema):
                versions, out = query(
                    f'SELECT coalesce(json_agg(version_num), \'[]\') FROM "{schema}"."alembic_version"'
                )
                if not isinstance(versions, list):
                    return JobResult(False, "reading the alembic version failed", out)
                data["alembic_version"] = versions
        cap = col.max_rows_per_table
        ledger, out = query(
            "SELECT coalesce(json_agg(t), '[]') FROM (SELECT sequence, entry_id, entry_type, payload, "
            "previous_hash, entry_hash, recorded_at, payload->>'run_ref' AS run_ref FROM ledger.entries "
            f"WHERE sequence > {baseline} ORDER BY sequence LIMIT {cap}) t"
        )
        if not isinstance(ledger, list):
            return JobResult(False, "reading ledger.entries failed", out)
        data["ledger"] = ledger
        if len(ledger) >= cap:
            data["truncated"].append("ledger.entries")
        genesis = col.ledger_genesis_hash
        chain, out = query(
            f"WITH RECURSIVE walk(sequence, entry_hash, depth) AS (SELECT sequence, entry_hash, 1 FROM ledger.entries "
            f"WHERE previous_hash = '{genesis}' UNION ALL SELECT e.sequence, e.entry_hash, w.depth + 1 "
            f"FROM ledger.entries e JOIN walk w ON e.previous_hash = w.entry_hash WHERE e.sequence > w.sequence) "
            f"SELECT json_build_object('total', (SELECT count(*) FROM ledger.entries), "
            f"'reached', (SELECT count(*) FROM walk), "
            f"'unhashed', (SELECT count(*) FROM ledger.entries WHERE entry_hash IS NULL OR previous_hash IS NULL), "
            f"'head_sequence', (SELECT max(sequence) FROM ledger.entries), "
            f"'head_hash', (SELECT entry_hash FROM ledger.entries ORDER BY sequence DESC LIMIT 1))"
        )
        if not isinstance(chain, dict):
            return JobResult(False, "reading the ledger's hash chain failed", out)
        data["chain"] = chain
        for schema, table in tables:
            name = f"{schema}.{table}"
            if (
                schema not in col.schemas
                or name in excluded
                or name == "ledger.entries"
                or not _SQL_NAME.match(schema)
                or not _SQL_NAME.match(table)
            ):
                continue
            rows, out = query(
                f'SELECT coalesce(json_agg(t), \'[]\') FROM (SELECT * FROM "{schema}"."{table}" LIMIT {cap}) t'
            )
            if not isinstance(rows, list):
                return JobResult(False, f"reading {name} failed", out)
            data["rows"][name] = rows
            if len(rows) >= cap:
                data["truncated"].append(name)
        stamp = str(int(since) - 1)  # docker logs --since takes unix seconds
        for container in col.log_containers:
            code, out = self._run_big(
                ["docker", "logs", "--since", stamp, "--tail", str(col.max_log_lines), container], 120
            )
            if code != 0:
                return JobResult(False, f"reading the logs of {container} failed", out)
            data["logs"][container] = out
        clean = self._redactor(wave, env_file).scrub(data)
        while len(json.dumps(clean)) > col.max_bytes:
            # The size cap: the oldest log lines go first. Evidence that no longer fits shows as missing.
            if not any(clean["logs"].values()):
                return JobResult(False, f"the collected evidence is over the {col.max_bytes} byte cap")
            clean["logs"] = {k: v[len(v) // 2 + 1 :] for k, v in clean["logs"].items()}
            clean["truncated"] = sorted({*clean["truncated"], "logs"})
        return JobResult(True, f"collected {len(data['ledger'])} ledger entries after {baseline}", data=clean)

    def _redactor(self, wave: WaveRun, wave_env: Path) -> Redactor:
        extra = [*env_values(wave_env).values()]
        if wave.driver.env_file:
            extra += env_values(Path(wave.driver.env_file)).values()
        lab = wave_env.parent
        return Redactor.from_runner(os.environ, [lab / SECRETS_DIR], extra=[v for v in extra if v])

    # clean --------------------------------------------------------------------

    def wave_clean(self, wave: WaveRun, run_id: str) -> JobResult:
        """Always runs. Stops wave-mandate, removes the driver, deletes the wave's Paperclip company if one exists."""
        notes: list[str] = []
        failures: list[str] = []
        for args, what in (
            (["docker", "rm", "-f", f"mandate-wave-driver-{run_id}"[:120]], "remove the driver"),
            (["docker", "stop", wave.deploy.container], f"stop {wave.deploy.container}"),
        ):
            code, out = self._run(args, 120)
            if code != 0 and "No such container" not in out:
                failures.append(f"{what} failed (exit {code})")
        state = self._state_dir(run_id)
        company_file = state / "company-id"
        company = company_file.read_text().strip() if company_file.is_file() else ""
        if not company:
            notes.append("no wave company was created: nothing to delete in Paperclip")
        elif not _ID.match(company) or not wave.stack.paperclip_token_file:
            failures.append("the wave company cannot be deleted: its id or the harness token file is not set")
        else:
            url = wave.stack.paperclip_url + wave.stack.company_delete_path.format(company_id=company)
            token = f"{SECRETS_MOUNT}/{wave.stack.paperclip_token_file}"
            script = f'curl -fsS -X DELETE -H "Authorization: Bearer $(cat {token})" "$0"'
            for attempt in range(3):
                code, out = self._run(
                    ["docker", "run", "--rm", "--network", wave.deploy.network, "-v",
                     f"{os.path.join(self._lab_host_dir, SECRETS_DIR)}:{SECRETS_MOUNT}:ro", "--entrypoint", "sh",
                     wave.stack.curl_image, "-c", script, url],
                    120,
                )  # fmt: skip
                if code == 0:
                    notes.append(f"deleted the wave company {company}")
                    break
                if attempt < 2:
                    self._sleep(5)
            else:
                failures.append(f"deleting the wave company {company} failed after 3 tries: agents may still run")
        if not failures:
            shutil.rmtree(state, ignore_errors=True)
        if failures:
            return JobResult(False, "; ".join(failures), "\n".join(notes))
        return JobResult(True, "clean: " + "; ".join(notes) if notes else "clean", "\n".join(notes))

    # --- loop ----------------------------------------------------------------

    def process_pending(self) -> int:
        requests = sorted((self._dir / "requests").glob("*.json"))
        for path in requests:
            try:
                request = json.loads(path.read_text())
            except (OSError, ValueError):
                request = {}
            log.info("deployer job %s", request.get("job"))
            try:
                result = self.handle(request if isinstance(request, dict) else {})
            except Exception as exc:  # report, never die
                result = JobResult(False, f"deployer error: {exc}")
            _write_json(
                self._dir / "results" / path.name,
                {
                    "ok": result.ok,
                    "message": result.message,
                    "log": result.log,
                    "failed_command": result.failed_command,
                    "data": result.data,
                },
            )
            path.unlink(missing_ok=True)
            log.info("deployer job %s: %s", request.get("job"), result.message)
        return len(requests)


def main(cfg: Config) -> int:
    jobs_dir = Path(os.environ.get("MANDATE_RUNNER_JOBS_DIR", "/jobs"))
    project = os.environ["MANDATE_VERIFY_DIR"]  # the mandate-verify checkout, at its host path
    deployer = Deployer(cfg, jobs_dir, reset_command=["make", "-C", project, "runner-reset-sandbox"])
    (jobs_dir / "requests").mkdir(parents=True, exist_ok=True)
    (jobs_dir / "results").mkdir(parents=True, exist_ok=True)
    log.info("mandate-runner-deployer up: jobs %s", ", ".join(JOBS))
    while True:
        deployer.process_pending()
        Path("/tmp/deployer-heartbeat").write_text(str(int(time.time())))
        time.sleep(1)
