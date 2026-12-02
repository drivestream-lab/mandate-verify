from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from mandate_runner import config as config_mod
from mandate_runner.models import Diff, PullRequest, Review

HEAD = "a" * 40
OLD = "b" * 40
CHALLENGER = "mandate-challenger[bot]"
KD = "nikd10x"  # a person: no review of theirs counts for any rule


def config_path() -> Path:
    env = os.environ.get("MANDATE_RUNNER_CONFIG")
    candidates = [Path(env)] if env else []
    candidates += [p / "config" / "mandate-runner" / "runner.toml" for p in Path(__file__).resolve().parents]
    candidates.append(Path("/etc/mandate-runner/runner.toml"))
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError("runner.toml not found")


# The PL-16 second-review lists the real config carried until 2 Dec 2026, when KD set
# one challenger for every task PR. The rule engine still supports a second review, so
# its tests run against these lists; test_config pins what the real file says now.
PL16_PROTECTED_PATHS = (
    "CLAUDE.md", ".claude/agents/**", ".cursor/rules", ".cursor/rules/**", ".gitmodules",
    "docs/specification/adr/**", "docs/specification/product/**", "tests/journeys/**",
    "tests/verify/**", "Makefile", ".importlinter", ".pre-commit-config.yaml",
)  # fmt: skip
PL16_TRUST_CRITICAL_PATHS = (
    "src/**/ledger/**", "src/models/ledger_models.py", "tests/**/*ledger*",
    "src/business_services/gates/signoff*_service.py",
    "src/business_services/gates/gate_decision_check_service.py", "src/models/signoff_models.py",
    "src/infra_services/attestation_service.py",
    "src/business_services/release/evidence_verification_service.py",
    "src/models/evidence_models.py", "tests/journeys/**/*evidence*",
    "src/business_services/release/merge_service.py",
    "src/business_services/release/unguarded_merge_sweep_service.py",
    "src/infra_services/github_app_service.py", "tests/journeys/**/*merge*",
)  # fmt: skip


@pytest.fixture(scope="session")
def real_cfg() -> config_mod.Config:
    """The real config in this repo, exactly as the runner loads it."""
    return config_mod.load(config_path())


@pytest.fixture(scope="session")
def cfg(real_cfg: config_mod.Config) -> config_mod.Config:
    """The real config with the PL-16 second-review lists put back, so the rule engine's
    second-challenger behaviour stays tested while the real file requires only one."""
    repos = tuple(
        replace(
            repo,
            protected_paths=PL16_PROTECTED_PATHS,
            pyproject_tool_settings_protected=True,
            trust_critical_paths=PL16_TRUST_CRITICAL_PATHS if repo.name == "drivestream-lab/mandate" else (),
        )
        for repo in real_cfg.repos
    )
    return replace(real_cfg, repos=repos)


def pr(
    *,
    repo: str = "drivestream-lab/mandate",
    base: str = "develop",
    head_ref: str = "feature/INIT-MANDATE-001-w0-x",
    head_repo: str | None = None,
    sha: str = HEAD,
    draft: bool = False,
    labels: tuple[str, ...] = (),
    number: int = 7,
) -> PullRequest:
    return PullRequest(
        repo=repo,
        number=number,
        head_sha=sha,
        head_ref=head_ref,
        head_repo=head_repo or repo,
        base_ref=base,
        base_sha="c" * 40,
        draft=draft,
        labels=frozenset(labels),
    )


_ids = iter(range(1, 10_000_000))


def review(login: str, state: str = "APPROVED", body: str = "", commit: str = HEAD) -> Review:
    return Review(id=next(_ids), login=login, state=state, commit_id=commit, body=body)


def first(state: str = "APPROVED", commit: str = HEAD, extra: str = "") -> Review:
    return review(CHALLENGER, state, f"Looks right against the spec.\n\nChallenger: first\n{extra}", commit)


def second(state: str = "APPROVED", commit: str = HEAD) -> Review:
    return review(CHALLENGER, state, "Independent review.\nChallenger: second", commit)


def diff(*paths: str, tool_changed: bool = False) -> Diff:
    return Diff(paths=tuple(paths), pyproject_tool_changed=tool_changed)


def signoff(body: str = "", state: str = "APPROVED", commit: str = HEAD, login: str = CHALLENGER) -> Review:
    """The wave signer's review (the challenger App), with the signoff marker."""
    return review(login, state, f"Evidence checked on the deployed head.\nSignoff: wave\n{body}", commit)
