"""The runner's own config file. The only source of commands and review rules."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .paths import first_match


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Identities:
    runner_app_id: int
    challenger_app_slug: str
    challenger_app_id: int
    challenger_login: str
    # Signs wave PRs (develop into main). A GitHub App, never a person (KD, 27 Nov 2026).
    signer_login: str
    runner_login: str


@dataclass(frozen=True)
class Markers:
    first: str
    second: str
    signoff: str


@dataclass(frozen=True)
class WaveRules:
    base_branch: str
    head_branch: str
    label: str
    initiative: str


@dataclass(frozen=True)
class BaseRules:
    name: str
    commands: tuple[str, ...]


@dataclass(frozen=True)
class RepoRules:
    name: str
    protected_paths: tuple[str, ...]
    pyproject_tool_settings_protected: bool
    trust_critical_paths: tuple[str, ...]


@dataclass(frozen=True)
class DeployRules:
    """How the deployer runs the merged head on the lab stack (B0-02)."""

    enabled: bool
    container: str
    network: str
    image_repo: str
    env_file: str
    database: str
    health_url: str  # inside the service's container
    service_url: str  # how `make verify` reaches it on the network


@dataclass(frozen=True)
class DevelopRun:
    """After every merge into the branch: deploy the head, then run every journey (B0-02)."""

    repo: str
    branch: str
    task_base: str
    commands: tuple[str, ...]
    freeze_label: str
    deploy: DeployRules


@dataclass(frozen=True)
class WaveStack:
    """The shared lab pieces `wave-mandate` runs against. Only the runner's config names them."""

    temporal_address: str
    temporal_namespace: str
    temporal_image: str  # carries the `temporal` CLI, for the namespace check
    paperclip_url: str
    paperclip_health_path: str
    secrets_health_path: str  # with {company_id}
    secrets_health_company_id: str  # "" until KD sets it: the check then fails closed
    required_secrets_provider: str
    paperclip_token_file: str  # file name in ~/.mandate/lab/secrets/, "" when not set
    curl_image: str
    company_delete_path: str  # with {company_id}


@dataclass(frozen=True)
class WaveCollect:
    reader_role: str
    reader_password_file: str  # file name in ~/.mandate/lab/secrets/
    schemas: tuple[str, ...]
    exclude_tables: tuple[str, ...]
    log_containers: tuple[str, ...]
    max_rows_per_table: int
    max_log_lines: int
    max_bytes: int
    ledger_genesis_hash: str


@dataclass(frozen=True)
class WaveDriver:
    """The driver's container: Mandate's URL and the sandbox credentials only, on its own network."""

    network: str  # wave-mandate is also attached to it; Postgres is not
    env_file: str  # "" when there are no credentials
    commands: tuple[str, ...]


@dataclass(frozen=True)
class WaveRun:
    """A wave run: the `verify-wave` label on the develop into main PR deploys `wave-mandate` and judges it."""

    repo: str
    label: str
    allowed_label_logins: tuple[str, ...]
    status_context: str
    roster: Path
    roster_repo: str
    roster_repo_path: str
    roster_branch: str
    roster_approvers: tuple[str, ...]  # logins whose Approve on the roster PR's final head counts
    protected_paths: tuple[str, ...]
    timeout_seconds: int
    deploy: DeployRules
    stack: WaveStack
    collect: WaveCollect
    driver: WaveDriver


@dataclass(frozen=True)
class SandboxRules:
    rebuild_interval_hours: int
    rebuild_after_failure: bool


@dataclass(frozen=True)
class Config:
    poll_interval_seconds: int
    status_context: str
    log_base_url: str
    data_dir: Path
    work_dir: Path
    job_image_tag: str
    job_image_context: Path
    command_timeout_seconds: int
    identities: Identities
    markers: Markers
    wave: WaveRules
    bases: dict[str, BaseRules]
    repos: tuple[RepoRules, ...]
    develop_run: DevelopRun | None
    sandbox: SandboxRules
    wave_run: WaveRun | None = None

    def repo(self, name: str) -> RepoRules:
        for repo in self.repos:
            if repo.name == name:
                return repo
        raise KeyError(name)


def _get(table: dict[str, Any], key: str, kind: type, where: str) -> Any:
    if key not in table:
        raise ConfigError(f"{where}: missing '{key}'")
    value = table[key]
    if kind is int and isinstance(value, bool):
        raise ConfigError(f"{where}: '{key}' must be an integer")
    if not isinstance(value, kind):
        raise ConfigError(f"{where}: '{key}' must be {kind.__name__}")
    return value


def _strings(table: dict[str, Any], key: str, where: str) -> tuple[str, ...]:
    values = _get(table, key, list, where)
    if not all(isinstance(v, str) and v for v in values):
        raise ConfigError(f"{where}: '{key}' must be a list of non-empty strings")
    return tuple(values)


def parse(raw: dict[str, Any]) -> Config:
    ids = _get(raw, "identities", dict, "config")
    identities = Identities(
        runner_app_id=_get(ids, "runner_app_id", int, "identities"),
        challenger_app_slug=_get(ids, "challenger_app_slug", str, "identities"),
        challenger_app_id=_get(ids, "challenger_app_id", int, "identities"),
        challenger_login=_get(ids, "challenger_login", str, "identities"),
        signer_login=_get(ids, "signer_login", str, "identities"),
        runner_login=_get(ids, "runner_login", str, "identities"),
    )
    # PL-16 BP-10: the wave signer is the challenger App, never a person.
    if identities.signer_login != identities.challenger_login:
        raise ConfigError("identities: signer_login must be the challenger App (challenger_login), never a person")
    m = _get(raw, "markers", dict, "config")
    markers = Markers(
        first=_get(m, "first", str, "markers"),
        second=_get(m, "second", str, "markers"),
        signoff=_get(m, "signoff", str, "markers"),
    )
    if not all((markers.first.strip(), markers.second.strip(), markers.signoff.strip())):
        raise ConfigError("markers: first, second and signoff must not be empty")
    if len({markers.first.strip(), markers.second.strip(), markers.signoff.strip()}) != 3:
        raise ConfigError("markers: first, second and signoff must all differ")
    w = _get(raw, "wave", dict, "config")
    wave = WaveRules(
        base_branch=_get(w, "base_branch", str, "wave"),
        head_branch=_get(w, "head_branch", str, "wave"),
        label=_get(w, "label", str, "wave"),
        initiative=_get(w, "initiative", str, "wave"),
    )
    bases: dict[str, BaseRules] = {}
    for name, table in _get(raw, "bases", dict, "config").items():
        commands = _strings(table, "commands", f"bases.{name}")
        if not commands:
            raise ConfigError(f"bases.{name}: commands must not be empty")
        bases[name] = BaseRules(name=name, commands=commands)
    if wave.base_branch not in bases:
        raise ConfigError(f"bases: no command set for the wave base '{wave.base_branch}'")
    repos: list[RepoRules] = []
    for i, table in enumerate(_get(raw, "repos", list, "config")):
        where = f"repos[{i}]"
        repos.append(
            RepoRules(
                name=_get(table, "name", str, where),
                protected_paths=_strings(table, "protected_paths", where),
                pyproject_tool_settings_protected=_get(table, "pyproject_tool_settings_protected", bool, where),
                trust_critical_paths=_strings(table, "trust_critical_paths", where),
            )
        )
    if not repos:
        raise ConfigError("repos: at least one repo is required")
    develop_run = _develop_run(raw["develop_run"], bases) if "develop_run" in raw else None
    status_context = _get(raw, "status_context", str, "config")
    wave_run = (
        _wave_run(raw["wave_run"], status_context=status_context, develop=develop_run) if "wave_run" in raw else None
    )
    sb = _get(raw, "sandbox", dict, "config")
    sandbox = SandboxRules(
        rebuild_interval_hours=_get(sb, "rebuild_interval_hours", int, "sandbox"),
        rebuild_after_failure=_get(sb, "rebuild_after_failure", bool, "sandbox"),
    )
    if sandbox.rebuild_interval_hours < 1:
        raise ConfigError("sandbox: rebuild_interval_hours must be at least 1")
    interval = _get(raw, "poll_interval_seconds", int, "config")
    if interval < 5:
        raise ConfigError("poll_interval_seconds must be at least 5")
    return Config(
        poll_interval_seconds=interval,
        status_context=status_context,
        log_base_url=_get(raw, "log_base_url", str, "config").rstrip("/"),
        data_dir=Path(_get(raw, "data_dir", str, "config")),
        work_dir=Path(_get(raw, "work_dir", str, "config")),
        job_image_tag=_get(raw, "job_image_tag", str, "config"),
        job_image_context=Path(_get(raw, "job_image_context", str, "config")),
        command_timeout_seconds=_get(raw, "command_timeout_seconds", int, "config"),
        identities=identities,
        markers=markers,
        wave=wave,
        bases=bases,
        repos=tuple(repos),
        develop_run=develop_run,
        sandbox=sandbox,
        wave_run=wave_run,
    )


def _deploy_rules(d: dict[str, Any], where: str) -> DeployRules:
    return DeployRules(
        enabled=_get(d, "enabled", bool, where),
        container=_get(d, "container", str, where),
        network=_get(d, "network", str, where),
        image_repo=_get(d, "image_repo", str, where),
        env_file=_get(d, "env_file", str, where),
        database=_get(d, "database", str, where),
        health_url=_get(d, "health_url", str, where),
        service_url=_get(d, "service_url", str, where).rstrip("/"),
    )


_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SQL_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")


def _wave_run(table: Any, *, status_context: str, develop: DevelopRun | None) -> WaveRun:
    if not isinstance(table, dict):
        raise ConfigError("wave_run must be a table")
    where = "wave_run"
    context = _get(table, "status_context", str, where)
    if context == status_context:
        raise ConfigError("wave_run: status_context must differ from the build status context")
    deploy = _deploy_rules(_get(table, "deploy", dict, where), "wave_run.deploy")
    if develop is not None:
        # Compared with the lab's own config, not with fixed names: the wave never shares what the lab uses.
        lab = develop.deploy
        if deploy.database == lab.database or deploy.container == lab.container or deploy.env_file == lab.env_file:
            raise ConfigError("wave_run.deploy: the wave has its own container, database and env file, never the lab's")
    st = _get(table, "stack", dict, where)
    stack = WaveStack(
        temporal_address=_get(st, "temporal_address", str, "wave_run.stack"),
        temporal_namespace=_get(st, "temporal_namespace", str, "wave_run.stack"),
        temporal_image=_get(st, "temporal_image", str, "wave_run.stack"),
        paperclip_url=_get(st, "paperclip_url", str, "wave_run.stack").rstrip("/"),
        paperclip_health_path=_get(st, "paperclip_health_path", str, "wave_run.stack"),
        secrets_health_path=_get(st, "secrets_health_path", str, "wave_run.stack"),
        secrets_health_company_id=_get(st, "secrets_health_company_id", str, "wave_run.stack"),
        required_secrets_provider=_get(st, "required_secrets_provider", str, "wave_run.stack"),
        paperclip_token_file=_get(st, "paperclip_token_file", str, "wave_run.stack"),
        curl_image=_get(st, "curl_image", str, "wave_run.stack"),
        company_delete_path=_get(st, "company_delete_path", str, "wave_run.stack"),
    )
    if stack.temporal_namespace == "default":
        raise ConfigError("wave_run.stack: the wave has its own Temporal namespace, never 'default'")
    c = _get(table, "collect", dict, where)
    collect = WaveCollect(
        reader_role=_get(c, "reader_role", str, "wave_run.collect"),
        reader_password_file=_get(c, "reader_password_file", str, "wave_run.collect"),
        schemas=_strings(c, "schemas", "wave_run.collect"),
        exclude_tables=_strings(c, "exclude_tables", "wave_run.collect"),
        log_containers=_strings(c, "log_containers", "wave_run.collect"),
        max_rows_per_table=_get(c, "max_rows_per_table", int, "wave_run.collect"),
        max_log_lines=_get(c, "max_log_lines", int, "wave_run.collect"),
        max_bytes=_get(c, "max_bytes", int, "wave_run.collect"),
        ledger_genesis_hash=_get(c, "ledger_genesis_hash", str, "wave_run.collect"),
    )
    names = (collect.reader_role, *collect.schemas)
    if not all(_SQL_NAME.match(n) for n in names) or not all(_NAME.match(n) for n in collect.log_containers):
        raise ConfigError("wave_run.collect: role, schemas and containers must be plain names")
    if not all(re.fullmatch(r"[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*", t) for t in collect.exclude_tables):
        raise ConfigError("wave_run.collect: exclude_tables entries are schema.table")
    if not re.fullmatch(r"[0-9a-f]{64}", collect.ledger_genesis_hash):
        raise ConfigError("wave_run.collect: ledger_genesis_hash must be 64 hex characters")
    if min(collect.max_rows_per_table, collect.max_log_lines, collect.max_bytes) < 1:
        raise ConfigError("wave_run.collect: the size caps must be positive")
    d = _get(table, "driver", dict, where)
    driver = WaveDriver(
        network=_get(d, "network", str, "wave_run.driver"),
        env_file=_get(d, "env_file", str, "wave_run.driver"),
        commands=_strings(d, "commands", "wave_run.driver"),
    )
    if not driver.commands:
        raise ConfigError("wave_run.driver: commands must not be empty")
    lab_network = develop.deploy.network if develop is not None else deploy.network
    if driver.network in (deploy.network, lab_network, "bridge", "host"):
        raise ConfigError("wave_run.driver: the driver needs its own network, with no route to Postgres")
    approvers = _strings(table, "roster_approvers", where)
    if not approvers:
        raise ConfigError("wave_run: roster_approvers must name at least one login")
    protected = _strings(table, "protected_paths", where)
    roster_repo_path = _get(table, "roster_repo_path", str, where)
    if first_match([roster_repo_path], protected) is None:
        raise ConfigError("wave_run: the roster must be in protected_paths")
    timeout = _get(table, "timeout_seconds", int, where)
    if timeout < 60:
        raise ConfigError("wave_run: timeout_seconds must be at least 60")
    return WaveRun(
        repo=_get(table, "repo", str, where),
        label=_get(table, "label", str, where),
        allowed_label_logins=_strings(table, "allowed_label_logins", where),
        status_context=context,
        roster=Path(_get(table, "roster", str, where)),
        roster_repo=_get(table, "roster_repo", str, where),
        roster_repo_path=roster_repo_path,
        roster_branch=_get(table, "roster_branch", str, where),
        roster_approvers=approvers,
        protected_paths=protected,
        timeout_seconds=timeout,
        deploy=deploy,
        stack=stack,
        collect=collect,
        driver=driver,
    )


def _develop_run(table: Any, bases: dict[str, BaseRules]) -> DevelopRun:
    if not isinstance(table, dict):
        raise ConfigError("develop_run must be a table")
    commands = _strings(table, "commands", "develop_run")
    if not commands:
        raise ConfigError("develop_run: commands must not be empty")
    task_base = _get(table, "task_base", str, "develop_run")
    if task_base not in bases:
        raise ConfigError(f"develop_run: task_base '{task_base}' has no command set in bases")
    deploy = _deploy_rules(_get(table, "deploy", dict, "develop_run"), "develop_run.deploy")
    return DevelopRun(
        repo=_get(table, "repo", str, "develop_run"),
        branch=_get(table, "branch", str, "develop_run"),
        task_base=task_base,
        commands=commands,
        freeze_label=_get(table, "freeze_label", str, "develop_run"),
        deploy=deploy,
    )


def load(path: Path) -> Config:
    with path.open("rb") as f:
        return parse(tomllib.load(f))
