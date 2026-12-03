"""The wave roster file: its format, and what counts as dropping or loosening an entry."""

from __future__ import annotations

import pytest

from mandate_runner import roster as r

BASE = {
    "id": "sign", "kind": "driver", "ledger_entry_types": ["gate_signed", "gate_closed"], "log_events": ["signed"],
    "checks": ["ledger_chain"], "negative_controls": [{"ledger_entry_type": "gate_voided"}],
}  # fmt: skip


def roster(*journeys):
    return r.parse({"journey": list(journeys)})


def test_a_roster_parses_with_its_expectations():
    j = roster(BASE).get("sign")
    assert j.ledger_entry_types == ("gate_signed", "gate_closed") and j.negative_controls[0].name == "gate_voided"


@pytest.mark.parametrize(
    "bad",
    [
        {**BASE, "id": "Bad Id"},
        {**BASE, "kind": "magic"},
        {**BASE, "checks": ["nothing"]},
        {**BASE, "negative_controls": [{"colour": "x"}]},
        {**BASE, "kind": "probe"},  # a probe needs a path and a status
        {**BASE, "log_events": [""]},
    ],
)
def test_a_bad_roster_is_refused(bad):
    with pytest.raises(r.RosterError):
        roster(bad)


def test_a_journey_listed_twice_is_refused():
    with pytest.raises(r.RosterError, match="twice"):
        roster(BASE, BASE)


def test_additions_are_not_a_loosening():
    assert r.loosened(roster(BASE), roster({**BASE, "log_events": ["signed", "more"]}, {**BASE, "id": "new"})) == []


@pytest.mark.parametrize(
    ("change", "text"),
    [
        ({"ledger_entry_types": ["gate_signed"]}, "ledger entry type gate_closed dropped"),
        ({"log_events": []}, "log event signed dropped"),
        ({"checks": []}, "check ledger_chain dropped"),
        ({"negative_controls": []}, "negative control gate_voided dropped"),
        ({"kind": "probe", "probe_path": "/x", "probe_status": 200}, "kind or probe changed"),
    ],
)
def test_dropping_or_changing_an_expectation_is_a_loosening(change, text):
    assert f"journey sign: {text}" in r.loosened(roster(BASE), roster({**BASE, **change}))


def test_dropping_a_journey_is_a_loosening():
    assert r.loosened(roster(BASE), roster()) == ["journey sign dropped"]


def test_a_snapshot_round_trips():
    assert r.parse(r.to_dict(roster(BASE))) == roster(BASE)


def test_the_pr_body_lists_journeys_by_line():
    body = "Wave notes\n- Journey: health\nJourneys: sign, `other`\njourney: lower\nnot a Journey: line"
    assert r.listed_journeys(body) == ["health", "sign", "other", "lower"]
    assert r.listed_journeys("") == []
