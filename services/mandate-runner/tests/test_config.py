import pytest

from mandate_runner import config as config_mod


def test_real_config_pins_pl16_identities_and_commands(cfg):
    assert cfg.poll_interval_seconds == 30
    assert cfg.status_context == "mandate/build-verified"
    assert cfg.identities.runner_app_id == 5860839
    assert cfg.identities.challenger_app_id == 5860827
    assert cfg.identities.signer_login == "mandate-challenger[bot]"
    assert cfg.markers.signoff == "Signoff: wave"
    assert {r.name for r in cfg.repos} == {"drivestream-lab/mandate", "drivestream-lab/mandate-control-tower"}
    for base in ("develop", "main"):
        assert cfg.bases[base].commands == ("make setup", "make check", "make test", "make deploy", "make verify")


def test_real_config_needs_one_challenger_on_every_task_pr(real_cfg):
    """KD, 2 Dec 2026: no path needs a second challenger; the lists are empty."""
    for repo in real_cfg.repos:
        assert repo.protected_paths == ()
        assert repo.trust_critical_paths == ()
        assert not repo.pyproject_tool_settings_protected


def test_control_tower_has_no_trust_critical_paths(real_cfg):
    assert real_cfg.repo("drivestream-lab/mandate-control-tower").trust_critical_paths == ()


def _minimal() -> dict:
    return {
        "poll_interval_seconds": 30, "status_context": "x", "log_base_url": "http://l", "data_dir": "/d",
        "work_dir": "/w", "job_image_tag": "j", "job_image_context": "/c", "command_timeout_seconds": 60,
        "identities": {"runner_app_id": 1, "challenger_app_slug": "c", "challenger_app_id": 2,
                       "challenger_login": "c[bot]", "signer_login": "c[bot]", "runner_login": "r[bot]"},
        "markers": {"first": "Challenger: first", "second": "Challenger: second", "signoff": "Signoff: wave"},
        "wave": {"base_branch": "main", "head_branch": "develop", "label": "wave-accepted", "initiative": "I"},
        "bases": {"main": {"commands": ["make test"]}},
        "repos": [{"name": "o/r", "protected_paths": [], "pyproject_tool_settings_protected": True,
                   "trust_critical_paths": []}],
        "sandbox": {"rebuild_interval_hours": 24, "rebuild_after_failure": True},
    }  # fmt: skip


def _develop_run() -> dict:
    return {
        "repo": "o/r", "branch": "develop", "task_base": "main", "commands": ["make journeys"],
        "freeze_label": "develop-red",
        "deploy": {"enabled": True, "container": "lab-mandate", "network": "lab_local", "image_repo": "o/r",
                   "env_file": "/config/mandate.env", "database": "mandate", "health_url": "http://l/health",
                   "service_url": "http://lab-mandate:8000/"},
    }  # fmt: skip


def test_real_config_runs_develop_on_mandate_and_deploys_it(cfg):
    dr = cfg.develop_run
    assert dr is not None
    assert (dr.repo, dr.branch, dr.task_base) == ("drivestream-lab/mandate", "develop", "develop")
    assert dr.commands == ("make setup", "make verify")
    assert dr.freeze_label == "develop-red"
    assert dr.deploy.enabled and dr.deploy.container == "lab-mandate" and dr.deploy.network == "lab_local"
    assert dr.deploy.database == "mandate"
    assert dr.deploy.service_url == "http://lab-mandate:8000"
    assert cfg.identities.runner_login == "mandate-runner[bot]"


def test_real_config_rebuilds_the_sandbox_daily_and_after_failure(cfg):
    assert cfg.sandbox.rebuild_interval_hours == 24
    assert cfg.sandbox.rebuild_after_failure


def test_develop_run_is_optional():
    assert config_mod.parse(_minimal()).develop_run is None


def test_develop_run_task_base_must_have_a_command_set():
    raw = _minimal()
    raw["develop_run"] = {**_develop_run(), "task_base": "develop"}
    with pytest.raises(config_mod.ConfigError, match="task_base"):
        config_mod.parse(raw)


def test_develop_run_needs_commands():
    raw = _minimal()
    raw["develop_run"] = {**_develop_run(), "commands": []}
    with pytest.raises(config_mod.ConfigError, match="commands"):
        config_mod.parse(raw)


def test_sandbox_rebuild_interval_must_be_at_least_an_hour():
    raw = _minimal()
    raw["sandbox"]["rebuild_interval_hours"] = 0
    with pytest.raises(config_mod.ConfigError, match="rebuild_interval_hours"):
        config_mod.parse(raw)


def test_config_without_a_wave_command_set_is_refused():
    raw = _minimal()
    raw["bases"] = {"develop": {"commands": ["make test"]}}
    with pytest.raises(config_mod.ConfigError, match="wave base"):
        config_mod.parse(raw)


@pytest.mark.parametrize(
    ("key", "value"),
    [("second", "Challenger: first"), ("signoff", "Challenger: first"), ("signoff", " Challenger: second ")],
)
def test_config_with_identical_markers_is_refused(key, value):
    raw = _minimal()
    raw["markers"][key] = value
    with pytest.raises(config_mod.ConfigError, match="markers"):
        config_mod.parse(raw)


@pytest.mark.parametrize("key", ["first", "second", "signoff"])
@pytest.mark.parametrize("value", ["", "   "])
def test_config_with_an_empty_marker_is_refused(key, value):
    raw = _minimal()
    raw["markers"][key] = value
    with pytest.raises(config_mod.ConfigError, match="empty"):
        config_mod.parse(raw)


@pytest.mark.parametrize("signer", ["nikd10x", "0xbeefdead", "mandate-builder[bot]", "r[bot]"])
def test_config_with_a_signer_other_than_the_challenger_app_is_refused(signer):
    raw = _minimal()
    raw["identities"]["signer_login"] = signer
    with pytest.raises(config_mod.ConfigError, match="signer_login"):
        config_mod.parse(raw)


def test_config_with_empty_command_set_is_refused():
    raw = _minimal()
    raw["bases"]["main"]["commands"] = []
    with pytest.raises(config_mod.ConfigError):
        config_mod.parse(raw)


# --- the wave run (TASK-W2-23) -------------------------------------------------------------------


def test_real_config_has_a_wave_run_apart_from_the_lab(real_cfg):
    w = real_cfg.wave_run
    assert w is not None
    assert (w.repo, w.label, w.status_context) == ("drivestream-lab/mandate", "verify-wave", "mandate/wave-verified")
    assert w.status_context != real_cfg.status_context and w.label != real_cfg.wave.label
    assert w.deploy.container == "wave-mandate" and w.deploy.database == "mandate_wave"
    assert w.stack.temporal_namespace == "mandate-wave"
    assert real_cfg.develop_run.deploy.container == "lab-mandate" and real_cfg.develop_run.deploy.database == "mandate"
    assert w.collect.reader_role == "mandate_reader"
    assert w.driver.network not in (w.deploy.network, "bridge", "host")
    assert w.roster_repo_path in w.protected_paths  # a roster change needs a separate Approve


def _wave() -> dict:
    return {
        "repo": "o/r", "label": "verify-wave", "allowed_label_logins": ["kd"], "status_context": "mandate/wave-verified",
        "timeout_seconds": 600, "roster": "/r.toml", "roster_repo": "o/v", "roster_repo_path": "config/roster.toml",
        "roster_branch": "develop", "roster_approvers": ["kd"], "protected_paths": ["config/roster.toml"],
        "deploy": {"enabled": True, "container": "wave-mandate", "network": "lab_local", "image_repo": "o/r",
                   "env_file": "/config/w.env", "database": "mandate_wave", "health_url": "http://l/health",
                   "service_url": "http://wave-mandate:8000"},
        "stack": {"temporal_address": "t:7233", "temporal_namespace": "mandate-wave", "temporal_image": "t:1",
                  "paperclip_url": "http://p:3100", "paperclip_health_path": "/api/health",
                  "secrets_health_path": "/c/{company_id}/h", "secrets_health_company_id": "",
                  "required_secrets_provider": "local_encrypted", "paperclip_token_file": "",
                  "curl_image": "c:1", "company_delete_path": "/c/{company_id}"},
        "collect": {"reader_role": "mandate_reader", "reader_password_file": "reader-password",
                    "schemas": ["ledger"], "exclude_tables": [], "log_containers": ["wave-mandate"],
                    "max_rows_per_table": 10, "max_log_lines": 10, "max_bytes": 1000,
                    "ledger_genesis_hash": "0" * 64},
        "driver": {"network": "wave_driver", "env_file": "", "commands": ["make wave-verify"]},
    }  # fmt: skip


def _with(**changes) -> dict:
    raw = _minimal()
    raw["develop_run"] = _develop_run()
    raw["wave_run"] = {**_wave(), **changes}
    return raw


def test_a_wave_run_config_parses_and_is_optional():
    assert config_mod.parse(_minimal()).wave_run is None
    assert config_mod.parse(_with()).wave_run.stack.temporal_namespace == "mandate-wave"


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"status_context": "x"}, "must differ"),
        ({"protected_paths": []}, "roster must be in protected_paths"),
        ({"timeout_seconds": 5}, "timeout_seconds"),
        ({"roster_approvers": []}, "roster_approvers"),
        ({"deploy": {**_wave()["deploy"], "database": "mandate"}}, "its own container, database and env file"),
        ({"deploy": {**_wave()["deploy"], "container": "lab-mandate"}}, "its own container, database and env file"),
        (
            {"deploy": {**_wave()["deploy"], "env_file": "/config/mandate.env"}},
            "its own container, database and env file",
        ),
        ({"stack": {**_wave()["stack"], "temporal_namespace": "default"}}, "own Temporal namespace"),
        ({"driver": {**_wave()["driver"], "network": "lab_local"}}, "its own network"),
        ({"collect": {**_wave()["collect"], "schemas": ["a;drop"]}}, "plain names"),
        ({"collect": {**_wave()["collect"], "ledger_genesis_hash": "zz"}}, "64 hex"),
        ({"collect": {**_wave()["collect"], "max_bytes": 0}}, "size caps"),
    ],
)
def test_a_wave_run_config_that_weakens_the_rules_is_refused(changes, why):
    with pytest.raises(config_mod.ConfigError, match=why):
        config_mod.parse(_with(**changes))
