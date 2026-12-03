"""The deployer's wave jobs: named jobs only, config for everything else, no PR input, no write rights."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import config_path

from mandate_runner.deployer import (
    DEPLOY,
    WAVE_BASELINE,
    WAVE_CLEAN,
    WAVE_COLLECT,
    WAVE_DEPLOY,
    WAVE_HEALTH,
    WAVE_JOBS,
    WAVE_VERIFY,
    Deployer,
    DeployerClient,
    deploy_tar,
)

SHA = "4" * 40
RUN = "drivestream-lab__mandate-" + SHA[:12] + "-20261202T120000000000Z"
COLLECTOR_FILE = Path(__file__).parents[1] / "collector" / "config.yaml"


class Docker:
    """Answers each docker call by a substring of its arguments; records every call."""

    def __init__(self, answers=None, fail=()):
        self.calls: list[list[str]] = []
        self.answers = answers or {}
        self.fail = fail

    def __call__(self, args, timeout):
        args = list(args)
        self.calls.append(args)
        text = " ".join(args)
        for needle in self.fail:
            if needle in text:
                return 1, "boom"
        for needle, answer in self.answers.items():
            if needle in text:
                return 0, answer if isinstance(answer, str) else json.dumps(answer)
        if args[:2] == ["docker", "load"]:
            return 0, f"Loaded image: mandate-deploy:{SHA}\n"
        return 0, ""

    def joined(self):
        return [" ".join(c) for c in self.calls]


@pytest.fixture
def lab(cfg, tmp_path):
    env = tmp_path / "wave-mandate.env"
    env.write_text(
        "POSTGRES_HOST=lab-postgres\nPOSTGRES_DB=mandate_wave\nPOSTGRES_USER=wave_app_user\n"
        "POSTGRES_MIGRATION_USER=mandate_owner\n"
    )
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for name in ("app-password", "owner-password", "harness-token"):
        (secrets / name).write_text(f"throwaway-{name}-value")
    wave = replace(
        cfg.wave_run,
        deploy=replace(cfg.wave_run.deploy, env_file=str(env)),
        stack=replace(cfg.wave_run.stack, secrets_health_company_id="co1", paperclip_token_file="harness-token"),
    )
    cfg = replace(cfg, wave_run=wave)
    jobs = tmp_path / "jobs"
    tar = deploy_tar(jobs, SHA, wave=True)
    tar.parent.mkdir(parents=True)
    tar.write_bytes(b"image")
    return cfg, jobs, env, tar


def make(cfg, jobs, run):
    return Deployer(
        cfg,
        jobs,
        reset_command=["true"],
        run=run,
        sleep=lambda s: None,
        lab_host_dir="/host/.mandate/lab",
        collector_config=str(COLLECTOR_FILE),
    )


OK_PROVIDERS = {"providers": [{"provider": "local_encrypted", "status": "ok"}, {"provider": "aws", "status": "warn"}]}


def healthy_docker(answers=None, fail=()):
    return Docker(
        answers={"/api/health": {"status": "ok"}, "SELECT 1": "1", "secret-providers/health": OK_PROVIDERS, **(answers or {})},
        fail=fail,
    )  # fmt: skip


def test_every_wave_job_is_a_named_job_with_a_run(lab):
    cfg, jobs, _, _ = lab
    docker = Docker()
    d = make(cfg, jobs, docker)
    assert len(WAVE_JOBS) == 6
    for job in WAVE_JOBS:
        assert not d.handle({"job": job}).ok  # a run id is required
        assert not d.handle({"job": job, "run_id": "../x", "sha": SHA}).ok
    for job in (WAVE_DEPLOY, WAVE_VERIFY):
        assert not d.handle({"job": job, "run_id": RUN, "sha": "../../etc"}).ok
    assert docker.calls == []


def test_wave_jobs_are_refused_without_wave_config(lab):
    cfg, jobs, _, _ = lab
    assert not make(replace(cfg, wave_run=None), jobs, Docker()).handle({"job": WAVE_HEALTH, "run_id": RUN}).ok


def test_the_client_sends_only_a_job_a_sha_and_a_run(lab):
    cfg, jobs, _, _ = lab
    sent = []

    def serve(_):
        for path in (jobs / "requests").glob("*.json"):
            sent.append(json.loads(path.read_text()))
        make(cfg, jobs, Docker()).process_pending()

    client = DeployerClient(jobs, poll=0.0, sleep=serve)
    client.wave_verify(SHA, RUN, timeout=5)
    client.wave_collect(RUN)
    assert [set(r) for r in sent] == [{"job", "sha", "run_id"}, {"job", "sha", "run_id"}]


# --- health -------------------------------------------------------------------------------------


def test_health_checks_postgres_temporal_paperclip_and_its_secrets_provider(lab):
    cfg, jobs, _, _ = lab
    docker = healthy_docker()
    result = make(cfg, jobs, docker).handle({"job": WAVE_HEALTH, "run_id": RUN})
    assert result.ok, result.message
    seen = docker.joined()
    assert any('-U "$POSTGRES_USER"' in c and "SELECT 1" in c and "app-password" in c for c in seen)
    assert any("--entrypoint temporal" in c and "-n mandate-wave" in c and "lab-temporal:7233" in c for c in seen)
    assert any("http://lab-paperclip:3100/api/health" in c for c in seen)
    assert any("/api/companies/co1/secret-providers/health" in c for c in seen)
    assert not any("owner-password" in c or "mandate_reader" in c for c in seen)  # the app user, never the owner


@pytest.mark.parametrize(
    ("fail", "answers", "why"),
    [
        ((" SELECT 1",), {}, "Postgres database mandate_wave"),
        (("namespace describe",), {}, "Temporal namespace mandate-wave"),
        ((), {"/api/health": {"status": "starting"}}, "Paperclip does not answer"),
        (
            (),
            {"secret-providers/health": {"providers": [{"provider": "local_encrypted", "status": "error"}]}},
            "local_encrypted reports an error",
        ),
        (
            (),
            {"secret-providers/health": {"providers": [{"provider": "aws", "status": "ok"}]}},
            "local_encrypted is not ok",
        ),
        ((), {"secret-providers/health": {"providers": []}}, "lists no providers"),
    ],
)
def test_anything_unhealthy_is_a_failure(lab, fail, answers, why):
    cfg, jobs, _, _ = lab
    result = make(cfg, jobs, healthy_docker(answers, fail)).handle({"job": WAVE_HEALTH, "run_id": RUN})
    assert not result.ok and why in result.message and result.message.startswith("unhealthy")


def test_an_unset_secrets_health_check_fails_closed(lab):
    cfg, jobs, _, _ = lab
    stack = replace(cfg.wave_run.stack, secrets_health_company_id="", paperclip_token_file="")
    unset = replace(cfg, wave_run=replace(cfg.wave_run, stack=stack))
    result = make(unset, jobs, healthy_docker()).handle({"job": WAVE_HEALTH, "run_id": RUN})
    assert not result.ok and "not set up" in result.message


# --- deploy and baseline ---------------------------------------------------------------------------


def test_wave_deploy_runs_wave_mandate_with_its_own_database_namespace_and_paperclip_url(lab):
    cfg, jobs, _, tar = lab
    docker = Docker()
    result = make(cfg, jobs, docker).handle({"job": WAVE_DEPLOY, "sha": SHA, "run_id": RUN})
    assert result.ok, result.message
    run = next(c for c in docker.calls if c[:3] == ["docker", "run", "-d"] and "wave-mandate" in c)
    assert run[run.index("--name") + 1] == "wave-mandate"
    for expected in (
        "POSTGRES_DB=mandate_wave",
        "RUNNER_TEMPORAL_NAMESPACE=mandate-wave",
        "RUNNER_TEMPORAL_ADDRESS=lab-temporal:7233",
        "PAPERCLIP_BASE_URL=http://lab-paperclip:3100",
    ):
        assert expected in run
    assert run.index("POSTGRES_DB=mandate_wave") > run.index("--env-file")  # the config wins over the env file
    assert f"drivestream-lab/mandate:wave-{SHA[:12]}" in run  # never the lab's image tag
    assert f"drivestream-lab/mandate:{SHA[:12]}" not in run
    assert "lab-mandate" not in " ".join(run)
    assert not tar.exists()
    assert ["docker", "network", "connect", "mandate_wave_driver", "wave-mandate"] in docker.calls
    assert not any(c[:3] == ["docker", "rm", "-f"] and "lab-mandate" in c[3:] for c in docker.calls)


def test_wave_deploy_makes_no_grants_and_no_extra_role(lab):
    cfg, jobs, _, _ = lab
    docker = Docker()
    assert make(cfg, jobs, docker).handle({"job": WAVE_DEPLOY, "sha": SHA, "run_id": RUN}).ok
    text = "\n".join(docker.joined())
    assert "GRANT" not in text.upper() and "mandate_reader" not in text and "reader-password" not in text
    assert "psql" not in text  # the deploy runs the service; its entrypoint runs the migrations


def test_the_wave_env_file_must_point_at_the_wave_database(lab):
    cfg, jobs, env, _ = lab
    env.write_text("POSTGRES_DB=mandate\n")
    docker = Docker()
    result = make(cfg, jobs, docker).handle({"job": WAVE_DEPLOY, "sha": SHA, "run_id": RUN})
    assert not result.ok and "POSTGRES_DB=mandate_wave" in result.message
    assert docker.calls == []


def test_the_lab_deploy_keeps_its_own_container_database_and_tar(lab):
    cfg, jobs, _, _ = lab
    assert cfg.develop_run.deploy.container == "lab-mandate" and cfg.develop_run.deploy.database == "mandate"
    assert deploy_tar(jobs, SHA) != deploy_tar(jobs, SHA, wave=True)
    assert WAVE_DEPLOY != DEPLOY


def test_baseline_purges_non_ledger_data_then_records_the_ledger_sequence(lab):
    cfg, jobs, _, _ = lab
    docker = Docker(answers={"max(sequence)": "42\n"})
    result = make(cfg, jobs, docker).handle({"job": WAVE_BASELINE, "run_id": RUN})
    assert result.ok and result.data["baseline_sequence"] == 42
    purge, read = docker.joined()[0], docker.joined()[1]
    assert "TRUNCATE" in purge and "'ledger'" in purge and "alembic_version" in purge and "owner-password" in purge
    assert "app-password" in read and '-U "$POSTGRES_USER"' in read and "owner-password" not in read
    assert "default_transaction_read_only=on" in read
    assert json.loads((jobs / "wave" / RUN / "baseline.json").read_text())["baseline_sequence"] == 42


def test_baseline_fails_when_the_purge_fails_and_records_nothing(lab):
    cfg, jobs, _, _ = lab
    result = make(cfg, jobs, Docker(fail=("TRUNCATE",))).handle({"job": WAVE_BASELINE, "run_id": RUN})
    assert not result.ok and not (jobs / "wave" / RUN).exists()


# --- driver ------------------------------------------------------------------------------------------


def test_the_driver_gets_the_url_and_its_own_network_only(lab):
    cfg, jobs, _, _ = lab
    docker = Docker()
    result = make(cfg, jobs, docker).handle({"job": WAVE_VERIFY, "sha": SHA, "run_id": RUN})
    assert result.ok, result.message
    create = next(c for c in docker.calls if c[:2] == ["docker", "create"])
    assert create[create.index("--network") + 1] == "mandate_wave_driver"
    assert "--env-file" not in create  # no lab env, so no DB env
    text = " ".join(create)
    assert "MANDATE_SERVICE_URL=http://wave-mandate:8000" in text and "POSTGRES" not in text
    assert "/var/run/docker.sock" not in text and "lab_local" not in text
    assert [c[-1] for c in docker.calls if c[:2] == ["docker", "exec"]] == ["make setup", "make wave-verify"]
    assert docker.calls[-1][:3] == ["docker", "rm", "-f"]


def test_a_driver_credentials_file_is_passed_when_configured(lab, tmp_path):
    cfg, jobs, _, _ = lab
    creds = tmp_path / "wave-driver.env"
    creds.write_text("SANDBOX_TOKEN=x\n")
    wired = replace(cfg, wave_run=replace(cfg.wave_run, driver=replace(cfg.wave_run.driver, env_file=str(creds))))
    docker = Docker()
    assert make(wired, jobs, docker).handle({"job": WAVE_VERIFY, "sha": SHA, "run_id": RUN}).ok
    create = next(c for c in docker.calls if c[:2] == ["docker", "create"])
    assert ["--env-file", str(creds)] == create[create.index("--env-file") : create.index("--env-file") + 2]


def test_a_failing_driver_command_is_named_and_the_container_removed(lab):
    cfg, jobs, _, _ = lab
    docker = Docker(fail=("make wave-verify",))
    result = make(cfg, jobs, docker).handle({"job": WAVE_VERIFY, "sha": SHA, "run_id": RUN})
    assert not result.ok and result.failed_command == "make wave-verify"
    assert docker.calls[-1][:3] == ["docker", "rm", "-f"]


# --- collect ---------------------------------------------------------------------------------------------


def collect_docker(**kw):
    answers = {
        "FROM pg_tables": [
            {"schema": "ledger", "table": "entries"},
            {"schema": "inbound", "table": "events"},
            {"schema": "public", "table": "alembic_version"},
        ],
        '"public"."alembic_version"': ["3c7e91a5d2b8"],
        "FROM ledger.entries WHERE sequence >": [{"sequence": 6, "entry_type": "t", "run_ref": "r"}],
        "WITH RECURSIVE": {"total": 6, "reached": 6, "unhashed": 0},
        '"inbound"."events"': [{"payload": {"a": 1}}],
        "docker logs": "line one\n",
        **kw,
    }
    return Docker(answers=answers)


def seed_baseline(jobs, since=1_000_000.0):
    path = jobs / "wave" / RUN
    path.mkdir(parents=True)
    (path / "baseline.json").write_text(json.dumps({"baseline_sequence": 5, "started_at": since}))


def test_collect_reads_logs_and_read_only_sql_after_the_baseline(lab):
    cfg, jobs, _, _ = lab
    seed_baseline(jobs)
    docker = collect_docker()
    result = make(cfg, jobs, docker).handle({"job": WAVE_COLLECT, "run_id": RUN})
    assert result.ok, result.message
    data = result.data
    assert data["baseline_sequence"] == 5 and data["alembic_version"] == ["3c7e91a5d2b8"]
    assert "ledger.entries" in data["tables"] and data["chain"]["reached"] == 6
    assert data["ledger"][0]["run_ref"] == "r" and data["rows"]["inbound.events"] == [{"payload": {"a": 1}}]
    assert data["logs"]["wave-mandate"].startswith("line one")
    sql = [c for c in docker.joined() if "psql" in c]
    assert sql and all('-U "$POSTGRES_USER"' in c and "app-password" in c and "owner-password" not in c for c in sql)
    assert all("default_transaction_read_only=on" in c for c in sql)  # the session cannot write
    assert any("sequence > 5" in c for c in sql)  # only what came after the baseline
    assert any(c[:4] == ["docker", "logs", "--since", "999999"] for c in docker.calls)


def test_collect_needs_a_baseline(lab):
    cfg, jobs, _, _ = lab
    result = make(cfg, jobs, collect_docker()).handle({"job": WAVE_COLLECT, "run_id": RUN})
    assert not result.ok and "no baseline" in result.message


def test_collect_redacts_every_secret_the_deployer_knows_before_the_data_leaves(lab):
    cfg, jobs, env, _ = lab
    seed_baseline(jobs)
    env.write_text(env.read_text() + "PAPERCLIP_API_KEY=live-key-123456\n")
    secret = "throwaway-app-password-value"
    (env.parent / "secrets" / "app-password").write_text(secret)  # the DB credential collect reads with
    leaked = f"connect postgresql://u:{secret}@h/db key live-key-123456 pcp_board_abcdef123456\n"
    result = make(cfg, jobs, collect_docker(**{"docker logs": leaked})).handle({"job": WAVE_COLLECT, "run_id": RUN})
    assert result.ok
    text = json.dumps(result.data)
    for planted in (secret, "live-key-123456", "pcp_board_abcdef123456"):
        assert planted not in text


def test_collect_keeps_its_size_cap_and_fails_when_nothing_more_can_go(lab):
    cfg, jobs, _, _ = lab
    seed_baseline(jobs)
    tiny = replace(cfg, wave_run=replace(cfg.wave_run, collect=replace(cfg.wave_run.collect, max_bytes=300)))
    result = make(tiny, jobs, collect_docker(**{"docker logs": "x" * 5000})).handle(
        {"job": WAVE_COLLECT, "run_id": RUN}
    )
    assert not result.ok and "byte cap" in result.message


def test_collect_marks_a_table_cut_at_the_row_cap(lab):
    cfg, jobs, _, _ = lab
    seed_baseline(jobs)
    capped = replace(cfg, wave_run=replace(cfg.wave_run, collect=replace(cfg.wave_run.collect, max_rows_per_table=1)))
    result = make(capped, jobs, collect_docker()).handle({"job": WAVE_COLLECT, "run_id": RUN})
    assert "ledger.entries" in result.data["truncated"]


# --- clean ---------------------------------------------------------------------------------------------------


def test_clean_with_no_wave_company_is_a_reported_no_op(lab):
    cfg, jobs, _, _ = lab
    seed_baseline(jobs)
    docker = Docker()
    result = make(cfg, jobs, docker).handle({"job": WAVE_CLEAN, "run_id": RUN})
    assert result.ok and "no wave company was created" in result.log
    assert ["docker", "stop", "wave-mandate"] in docker.calls
    assert not (jobs / "wave" / RUN).exists()
    assert ["docker", "stop", "lab-mandate"] not in docker.calls


def test_clean_deletes_the_wave_company_and_is_red_when_it_cannot(lab):
    cfg, jobs, _, _ = lab
    seed_baseline(jobs)
    company = jobs / "wave" / RUN / "company-id"
    company.write_text("co-77\n")
    docker = Docker()
    assert make(cfg, jobs, docker).handle({"job": WAVE_CLEAN, "run_id": RUN}).ok
    delete = next(c for c in docker.joined() if "-X DELETE" in c)
    assert "http://lab-paperclip:3100/api/companies/co-77" in delete and "harness-token" in delete

    company.parent.mkdir(parents=True, exist_ok=True)
    company.write_text("co-77")
    docker = Docker(fail=("-X DELETE",))
    result = make(cfg, jobs, docker).handle({"job": WAVE_CLEAN, "run_id": RUN})
    assert not result.ok and "failed after 3 tries" in result.message
    assert sum("-X DELETE" in c for c in docker.joined()) == 3  # retried
    assert company.exists()  # kept, so the next clean can try again


def test_clean_tolerates_a_wave_mandate_that_never_started(lab):
    cfg, jobs, _, _ = lab

    def run(args, timeout):
        if list(args)[:2] == ["docker", "stop"]:
            return 1, "Error response from daemon: No such container: wave-mandate"
        return 0, ""

    assert make(cfg, jobs, run).handle({"job": WAVE_CLEAN, "run_id": RUN}).ok


def test_a_wave_run_end_to_end_through_the_job_files_is_health_verified_and_wave_green(lab, tmp_path):
    """The judge and the real deployer code, joined only by the jobs volume; docker answers are scripted."""
    from test_wave import Clock, FakeExecutor
    from test_wave_service import wave_pr

    from mandate_runner import roster as roster_mod
    from mandate_runner.secrets import Redactor
    from mandate_runner.store import Store
    from mandate_runner.wave import WaveJudge

    cfg, jobs, _, _ = lab
    docker = healthy_docker(
        answers={
            "coalesce(max(sequence), 0)": "0\n",
            "FROM pg_tables": [{"schema": "ledger", "table": "entries"}, {"schema": "public", "table": "alembic_version"}],
            '"public"."alembic_version"': ["3c7e91a5d2b8"],
            "FROM ledger.entries WHERE sequence >": [],
            "WITH RECURSIVE": {"total": 0, "reached": 0, "unhashed": 0},
            "docker logs": "wave-mandate up\n",
        }
    )  # fmt: skip
    deployer = make(cfg, jobs, docker)
    client = DeployerClient(jobs, poll=0.0, sleep=lambda _: deployer.process_pending())
    ex = FakeExecutor(tmp_path / "ws")
    store = Store(tmp_path / "data")
    judge = WaveJudge(
        cfg,
        client,
        ex,
        store,
        lambda: Redactor(["not-present"]),
        roster_loader=lambda _p: roster_mod.load(config_path().parent / "roster.toml"),
        probe=lambda url, ref, timeout: 200,
        clock=Clock(),
    )
    tar = deploy_tar(jobs, SHA, wave=True)
    tar.write_bytes(b"image")
    pr = wave_pr(sha=SHA)
    out = judge.run(pr, RUN, store.open_log(RUN), lambda: None, lambda: True)
    assert out.lines == ("health: verified", "wave: green"), out.lines
    assert (store.logs_dir / f"{out.bundle_name}.log").is_file()
    assert not (jobs / "wave" / RUN).exists()  # cleaned
    assert any(c[:2] == ["docker", "stop"] for c in docker.calls)  # wave-mandate stopped by the clean


def test_health_and_collect_need_the_app_password_file_the_deploy_uses(lab):
    cfg, jobs, env, _ = lab
    (env.parent / "secrets" / "app-password").unlink()
    result = make(cfg, jobs, healthy_docker()).handle({"job": WAVE_HEALTH, "run_id": RUN})
    assert not result.ok and "app-password" in result.message


# --- nothing leaves the deployer with the DB credentials in it ---------------------------------------------

APP_PASSWORD_VALUE = "throwaway-app-password-value"  # what the fixture writes to secrets/app-password
APP_USER_VALUE = "wave_app_user"


class LeakyDocker(Docker):
    """A failing step whose output carries the app password and the DB user, like a psql error or container logs."""

    def __call__(self, args, timeout):
        text = " ".join(map(str, args))
        for needle in self.fail:
            if needle in text:
                self.calls.append(list(args))
                leak = (
                    f'FATAL: password authentication failed for user "{APP_USER_VALUE}"\n'
                    f"connecting with {APP_USER_VALUE}:{APP_PASSWORD_VALUE}@lab-postgres and PGPASSWORD={APP_PASSWORD_VALUE}"
                )
                return 1, leak
        return super().__call__(args, timeout)


LEAKS = [
    pytest.param((" SELECT 1",), id="health: psql error"),
    pytest.param(("-d --name wave-mandate --network",), id="deploy: docker run output"),
]


@pytest.mark.parametrize("fail", LEAKS)
def test_a_failing_wave_job_result_never_carries_the_db_user_or_password(lab, fail):
    cfg, jobs, _, _ = lab
    docker = LeakyDocker(answers=healthy_docker().answers, fail=fail)
    d = make(cfg, jobs, docker)
    results = [
        d.handle({"job": WAVE_HEALTH, "run_id": RUN}),
        d.handle({"job": WAVE_DEPLOY, "sha": SHA, "run_id": RUN}),
    ]
    failed = [r for r in results if not r.ok]
    assert failed, "a step was meant to fail"
    for r in failed:
        text = f"{r.message}\n{r.log}\n{r.failed_command}"
        assert APP_PASSWORD_VALUE not in text and APP_USER_VALUE not in text
        assert "FATAL" in r.log or "unhealthy" in r.message or "failed" in r.message  # still readable


@pytest.mark.parametrize("fail", LEAKS)
def test_the_db_credentials_reach_neither_the_run_log_nor_the_lines_nor_the_bundle(lab, tmp_path, fail):
    """The runner's own redactor does not know them (only the deployer reads ~/.mandate/lab): the deployer's must."""
    from conftest import config_path
    from test_wave import Clock, FakeExecutor
    from test_wave_service import wave_pr

    from mandate_runner import roster as roster_mod
    from mandate_runner.secrets import Redactor
    from mandate_runner.store import Store
    from mandate_runner.wave import WaveJudge

    cfg, jobs, _, _ = lab
    docker = LeakyDocker(answers=healthy_docker().answers, fail=fail)
    deployer = make(cfg, jobs, docker)
    client = DeployerClient(jobs, poll=0.0, sleep=lambda _: deployer.process_pending())
    store = Store(tmp_path / "data")
    judge = WaveJudge(
        cfg,
        client,
        FakeExecutor(tmp_path / "ws"),
        store,
        lambda: Redactor(["not-the-db-password"]),
        roster_loader=lambda _p: roster_mod.load(config_path().parent / "roster.toml"),
        probe=lambda url, ref, timeout: 200,
        clock=Clock(),
    )
    deploy_tar(jobs, SHA, wave=True).write_bytes(b"image")
    out = judge.run(wave_pr(sha=SHA), RUN, store.open_log(RUN), lambda: None, lambda: True)
    assert not out.green
    everything = [
        (store.logs_dir / f"{RUN}.log").read_text(),
        "\n".join(out.lines),
        out.reason,
        (store.logs_dir / f"{out.bundle_name}.log").read_text(),
    ]
    for text in everything:
        assert APP_PASSWORD_VALUE not in text and APP_USER_VALUE not in text
