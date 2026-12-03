"""The wave roster: which journeys a wave must verify, and the least evidence each one needs.

The file is in runner.toml `wave_run.protected_paths`. A loosening is accepted only with KD's
approval: an Approve from a `wave_run.roster_approvers` login on the changing PR's final head. The runner also keeps the last roster it ran with
(the approved snapshot) and refuses a roster that drops a journey or an expectation, or
loosens one, unless that approval is present (see `loosened` and WaveJudge).

Format (TOML):

    [[journey]]
    id = "health"                    # [a-z][a-z0-9_]*, goes into the run_ref
    kind = "probe"                   # probe: the runner calls the service itself
                                     # driver: `make wave-verify` from the head runs it
    probe_path = "/health"           # probe only
    probe_status = 200               # probe only
    ledger_entry_types = []          # entry_type values the journey must have written
    log_events = []                  # event names the service must have logged for the run_ref
    checks = ["alembic_version", "tables", "ledger_chain"]
    negative_controls = [{ ledger_entry_type = "x" }, { log_event = "y" }]   # must be absent
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

JOURNEY_ID = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
KINDS = ("probe", "driver")
CHECKS = ("alembic_version", "tables", "ledger_chain")
CONTROL_KINDS = ("ledger_entry_type", "log_event")
_LISTED = re.compile(r"^\s*(?:[-*]\s*)?Journeys?:\s*(.+?)\s*$", re.IGNORECASE)


class RosterError(ValueError):
    pass


@dataclass(frozen=True)
class Control:
    kind: str  # ledger_entry_type | log_event
    name: str  # must be absent from the journey's own evidence


@dataclass(frozen=True)
class Journey:
    id: str
    kind: str
    probe_path: str
    probe_status: int
    ledger_entry_types: tuple[str, ...]
    log_events: tuple[str, ...]
    checks: tuple[str, ...]
    negative_controls: tuple[Control, ...]


@dataclass(frozen=True)
class Roster:
    journeys: tuple[Journey, ...]

    def get(self, journey_id: str) -> Journey | None:
        return next((j for j in self.journeys if j.id == journey_id), None)

    def ids(self) -> tuple[str, ...]:
        return tuple(j.id for j in self.journeys)


def _strings(table: dict[str, Any], key: str, where: str) -> tuple[str, ...]:
    values = table.get(key, [])
    if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
        raise RosterError(f"{where}: '{key}' must be a list of non-empty strings")
    return tuple(values)


def parse(raw: dict[str, Any]) -> Roster:
    journeys: list[Journey] = []
    for i, table in enumerate(raw.get("journey", [])):
        where = f"journey[{i}]"
        jid = table.get("id")
        if not isinstance(jid, str) or not JOURNEY_ID.match(jid):
            raise RosterError(f"{where}: 'id' must match {JOURNEY_ID.pattern}")
        if jid in {j.id for j in journeys}:
            raise RosterError(f"{where}: journey '{jid}' is listed twice")
        kind = table.get("kind")
        if kind not in KINDS:
            raise RosterError(f"{where}: 'kind' must be one of {', '.join(KINDS)}")
        path, status = str(table.get("probe_path", "")), table.get("probe_status", 0)
        if kind == "probe" and (not path.startswith("/") or not isinstance(status, int) or isinstance(status, bool)):
            raise RosterError(f"{where}: a probe needs probe_path (starting with /) and probe_status")
        checks = _strings(table, "checks", where)
        if not set(checks) <= set(CHECKS):
            raise RosterError(f"{where}: 'checks' must be among {', '.join(CHECKS)}")
        controls: list[Control] = []
        for c in table.get("negative_controls", []):
            if not isinstance(c, dict) or len(c) != 1 or next(iter(c)) not in CONTROL_KINDS:
                raise RosterError(f"{where}: a negative control is one of {', '.join(CONTROL_KINDS)} = name")
            ((ckind, cname),) = c.items()
            if not isinstance(cname, str) or not cname:
                raise RosterError(f"{where}: a negative control needs a name")
            controls.append(Control(ckind, cname))
        journeys.append(
            Journey(
                id=jid,
                kind=kind,
                probe_path=path,
                probe_status=status if kind == "probe" else 0,
                ledger_entry_types=_strings(table, "ledger_entry_types", where),
                log_events=_strings(table, "log_events", where),
                checks=checks,
                negative_controls=tuple(controls),
            )
        )
    return Roster(journeys=tuple(journeys))


def load(path: Path) -> Roster:
    with path.open("rb") as f:
        return parse(tomllib.load(f))


def to_dict(roster: Roster) -> dict[str, Any]:
    return {
        "journey": [
            {
                "id": j.id,
                "kind": j.kind,
                "probe_path": j.probe_path,
                "probe_status": j.probe_status,
                "ledger_entry_types": list(j.ledger_entry_types),
                "log_events": list(j.log_events),
                "checks": list(j.checks),
                "negative_controls": [{c.kind: c.name} for c in j.negative_controls],
            }
            for j in roster.journeys
        ]
    }


def loosened(approved: Roster, current: Roster) -> list[str]:
    """What `current` drops or weakens against the approved roster. Additions are not listed."""
    out: list[str] = []
    for old in approved.journeys:
        new = current.get(old.id)
        if new is None:
            out.append(f"journey {old.id} dropped")
            continue
        if (new.kind, new.probe_path, new.probe_status) != (old.kind, old.probe_path, old.probe_status):
            out.append(f"journey {old.id}: kind or probe changed")
        for label, was, now in (
            ("ledger entry type", old.ledger_entry_types, new.ledger_entry_types),
            ("log event", old.log_events, new.log_events),
            ("check", old.checks, new.checks),
            ("negative control", old.negative_controls, new.negative_controls),
        ):
            for item in set(was) - set(now):
                name = item.name if isinstance(item, Control) else item
                out.append(f"journey {old.id}: {label} {name} dropped")
    return out


def listed_journeys(body: str) -> list[str]:
    """The journey ids a wave PR body lists: `Journey: id` lines, or `Journeys: a, b, c`."""
    found: list[str] = []
    for line in (body or "").splitlines():
        m = _LISTED.match(line)
        if m:
            found.extend(part.strip().strip("`") for part in re.split(r"[,\s]+", m.group(1)) if part.strip())
    return found
