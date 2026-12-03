"""The real GitHubApp calls the wave run relies on, against a stubbed API: label events, the roster's merged PR, head moves."""

from __future__ import annotations

import time

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from mandate_runner.github import GitHubApp
from mandate_runner.secrets import AppCredentials

REPO = "drivestream-lab/mandate-verify"
COMMIT = "c" * 40
HEAD = "h" * 40


@pytest.fixture(scope="module")
def pem() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def app(pem: bytes, routes: dict[str, object]) -> GitHubApp:
    """routes maps a path to a JSON body, or to an int status for an error."""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/access_tokens"):
            expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
            return httpx.Response(201, json={"token": "ghs_stubbed", "expires_at": expires})
        answer = routes.get(req.url.path)
        if answer is None:
            return httpx.Response(404, json={})
        if isinstance(answer, int):
            return httpx.Response(answer, json={})
        return httpx.Response(200, json=answer)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    creds = AppCredentials(app_id=1, installation_id=7, private_key=pem)
    return GitHubApp(creds, "ctx", api="https://gh.test", client=client)


def pull(**over):
    base = {
        "number": 30, "merged_at": "2026-12-02T10:00:00Z", "merge_commit_sha": COMMIT, "labels": [], "body": "",
        "head": {"sha": HEAD, "ref": "feature/x", "repo": {"full_name": REPO}},
        "base": {"ref": "develop", "sha": "b" * 40},
    }  # fmt: skip
    return {**base, **over}


def roster_routes(pulls):
    return {f"/repos/{REPO}/commits": [{"sha": COMMIT}], f"/repos/{REPO}/commits/{COMMIT}/pulls": pulls}


def merged(pem, pulls):
    return app(pem, roster_routes(pulls)).merged_pr_touching(REPO, "develop", "config/mandate-runner/roster.toml")


def test_the_merged_pr_is_the_one_whose_merge_commit_is_the_commit_and_whose_base_is_the_branch(pem):
    found = merged(pem, [pull()])
    assert found is not None and found.number == 30 and found.head_sha == HEAD and found.base_ref == "develop"


@pytest.mark.parametrize(
    "pulls",
    [
        [pull(base={"ref": "main", "sha": "b" * 40})],  # merged, but into another branch
        [pull(merge_commit_sha="d" * 40)],  # the commit is only mentioned by this PR
        [pull(merge_commit_sha=None)],
        [pull(merged_at=None)],  # not merged
        [],  # no PR at all: a direct push
    ],
)
def test_a_pr_that_is_not_the_roster_change_is_not_found(pem, pulls):
    assert merged(pem, pulls) is None


def test_no_commit_touching_the_roster_is_no_pr(pem):
    routes = {f"/repos/{REPO}/commits": []}
    assert app(pem, routes).merged_pr_touching(REPO, "develop", "x") is None


@pytest.mark.parametrize("status", [500, 403])
def test_a_failed_lookup_raises_so_the_runner_fails_closed(pem, status):
    routes = {f"/repos/{REPO}/commits": status}
    with pytest.raises(httpx.HTTPStatusError):
        app(pem, routes).merged_pr_touching(REPO, "develop", "x")
    routes = roster_routes(status)
    with pytest.raises(httpx.HTTPStatusError):
        app(pem, routes).merged_pr_touching(REPO, "develop", "x")


def test_label_events_come_from_the_timeline_with_actor_and_time(pem):
    timeline = [
        {"id": 1, "event": "labeled", "actor": {"login": "someone"}, "label": {"name": "verify-wave"}, "created_at": "2026-12-02T09:00:00Z"},
        {"id": 2, "event": "labeled", "actor": {"login": "nikd10x"}, "label": {"name": "other"}, "created_at": "2026-12-02T09:01:00Z"},
        {"id": 3, "event": "unlabeled", "actor": {"login": "nikd10x"}, "label": {"name": "verify-wave"}, "created_at": "2026-12-02T09:02:00Z"},
        {"id": 4, "event": "labeled", "actor": {"login": "nikd10x"}, "label": {"name": "verify-wave"}, "created_at": "2026-12-02T09:03:00Z"},
        {"id": 5, "event": "commented", "actor": {"login": "x"}},
    ]  # fmt: skip
    events = app(pem, {"/repos/o/r/issues/9/timeline": timeline}).label_events("o/r", 9, "verify-wave")
    assert [(e.id, e.event, e.actor, e.created_at) for e in events] == [
        (1, "labeled", "someone", "2026-12-02T09:00:00Z"),
        (3, "unlabeled", "nikd10x", "2026-12-02T09:02:00Z"),
        (4, "labeled", "nikd10x", "2026-12-02T09:03:00Z"),
    ]


def test_label_events_lookup_error_raises(pem):
    with pytest.raises(httpx.HTTPStatusError):
        app(pem, {"/repos/o/r/issues/9/timeline": 500}).label_events("o/r", 9, "verify-wave")


def head_routes(committed, timeline):
    return {
        f"/repos/o/r/commits/{HEAD}": {"commit": {"committer": {"date": committed}}},
        "/repos/o/r/issues/9/timeline": timeline,
    }


def test_a_head_committed_after_the_label_has_moved(pem):
    routes = head_routes("2026-12-02T10:00:01Z", [])
    assert app(pem, routes).head_changed_since("o/r", 9, HEAD, "2026-12-02T10:00:00Z") is True


def test_a_force_push_after_the_label_is_a_move_even_with_an_old_commit_date(pem):
    routes = head_routes(
        "2026-12-01T10:00:00Z", [{"event": "head_ref_force_pushed", "created_at": "2026-12-02T10:05:00Z"}]
    )
    assert app(pem, routes).head_changed_since("o/r", 9, HEAD, "2026-12-02T10:00:00Z") is True


def test_a_head_older_than_the_label_with_no_later_force_push_has_not_moved(pem):
    routes = head_routes(
        "2026-12-01T10:00:00Z", [{"event": "head_ref_force_pushed", "created_at": "2026-12-01T11:00:00Z"}]
    )
    assert app(pem, routes).head_changed_since("o/r", 9, HEAD, "2026-12-02T10:00:00Z") is False


@pytest.mark.parametrize("since", ["", "not a time"])
def test_a_label_time_that_cannot_be_read_raises(pem, since):
    with pytest.raises(ValueError):
        app(pem, head_routes("2026-12-01T10:00:00Z", [])).head_changed_since("o/r", 9, HEAD, since)


def test_a_head_lookup_error_raises(pem):
    with pytest.raises(httpx.HTTPStatusError):
        app(pem, {f"/repos/o/r/commits/{HEAD}": 500}).head_changed_since("o/r", 9, HEAD, "2026-12-02T10:00:00Z")
