"""Reassigned leads don't use up the receiving agent's daily cap.

`counts` (the cap) only counts new assignments; auto-reassigns go into a
separate per-day `reassigned_counts` map. Choosing a reassign target still
skips agents already at their cap of new leads."""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import pytest

from src.api.services import auto_assign, auto_reassign
from src.api.services.auto_assign_store import (
    COUNTS_FIELD,
    FULL_POOL_KEY,
    REASSIGNED_COUNTS_FIELD,
    _daily_updates,
    get_store,
    reset_store_cache,
)
from src.api.services.reassign_settings import ReassignSettings


T0 = datetime(2026, 12, 1, 10, 0, tzinfo=ZoneInfo("Asia/Manila"))
DAY = "2026-12-01"
CHESKA = "ba6qhkwv"
ON = ReassignSettings(
    enabled=True, after_minutes=5, max_attempts=2, eligible_statuses=("N",),
    max_age_minutes=120, max_per_run=50,
)


def _setup(tmp_path: Path, monkeypatch, agents: list[dict], departments: Optional[dict] = None) -> None:
    (tmp_path / "agents.json").write_text(
        json.dumps(
            {
                "teams": [
                    {
                        "team": "A",
                        "agents": [
                            {"agent_name": f"Agent {a['agent_key']}", "active": "true", "max": 300, **a}
                            for a in agents
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "routing.json").write_text(json.dumps({"departments": departments or {}}), encoding="utf-8")
    monkeypatch.setenv("AUTO_ASSIGN_STORE", "file")
    monkeypatch.setenv(auto_assign.AGENTS_SOURCE_ENV, "file")
    monkeypatch.setenv(auto_assign.CONFIG_ENV, str(tmp_path / "agents.json"))
    monkeypatch.setenv(auto_assign.DEPARTMENT_ROUTING_CONFIG_ENV, str(tmp_path / "routing.json"))
    monkeypatch.setenv("AUTO_ASSIGN_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("LIVEAGENT_REASSIGN_STATUS", "N")
    reset_store_cache()


def _day() -> dict:
    return get_store().get_daily_state(DAY)


def _new_leads(agent_id: str, n: int, prefix: str = "new") -> None:
    """n new (cap-counted) assignments to agent_id."""
    store = get_store()
    for i in range(n):
        result = store.commit_assignment(
            conv_code=f"{prefix}-{agent_id}-{i}", agent_id=agent_id, reason="round_robin",
            date_key=DAY, next_index=None, max_assignments=None, now=T0 - timedelta(hours=3),
        )
        assert result["status"] == "assigned"


def _direct_reassign(conv_code: str, to_agent: str) -> dict:
    """Seed a bot assignment to `donor`, then reassign it to `to_agent` via the store."""
    store = get_store()
    store.commit_assignment(
        conv_code=conv_code, agent_id="donor", reason="round_robin", date_key=DAY,
        next_index=None, max_assignments=None, now=T0 - timedelta(hours=3),
    )
    return store.commit_reassign(
        conv_code=conv_code, new_agent_id=to_agent, previous_agent_id="donor",
        reason="reassigned", date_key=DAY, next_index=None, max_reassign_count=2, now=T0,
    )


class _Ticket:
    def __init__(self, status, agent_id, department_id=None):
        self.status = status
        self.agent_id = agent_id
        self.department_id = department_id
        self.owner_name = None


class _FakeLiveAgent:
    tickets: dict = {}
    assigned: list = []

    async def get_ticket(self, conv_code):
        return type(self).tickets[conv_code]

    async def list_agents(self):
        return []

    async def assign_ticket(self, conv_code, payload):
        type(self).assigned.append((conv_code, payload.agent_id))
        type(self).tickets[conv_code].agent_id = payload.agent_id
        return type(self).tickets[conv_code]

    async def close(self):
        return None


@pytest.fixture
def liveagent(monkeypatch):
    _FakeLiveAgent.tickets, _FakeLiveAgent.assigned = {}, []
    monkeypatch.setattr(auto_reassign, "LiveAgentClient", _FakeLiveAgent)
    monkeypatch.setattr(auto_reassign, "_now", lambda: T0)
    return _FakeLiveAgent


def _stale_lead(conv_code: str, agent_id: str, liveagent) -> None:
    get_store().commit_assignment(
        conv_code=conv_code, agent_id=agent_id, reason="round_robin", date_key=DAY,
        next_index=None, max_assignments=None, now=T0 - timedelta(minutes=6),
    )
    liveagent.tickets[conv_code] = _Ticket("N", agent_id)


def _sweep() -> dict:
    return asyncio.run(auto_reassign.run_auto_reassign(settings=ON))


# --- counts vs reassigned_counts -------------------------------------------------


def test_reassign_does_not_change_receivers_counts(tmp_path, monkeypatch, liveagent) -> None:
    _setup(tmp_path, monkeypatch, [{"agent_key": "a1"}, {"agent_key": CHESKA, "max": 60}])
    _stale_lead("c1", "a1", liveagent)
    before = _day()["counts"]
    assert before == {"a1": 1}  # the original new lead

    assert _sweep()["reassigned"] == 1
    assert liveagent.assigned == [("c1", CHESKA)]
    after = _day()
    assert after["counts"] == before  # Cheska's cap counter untouched
    assert CHESKA not in after["counts"]
    assert after["reassigned_counts"] == {CHESKA: 1}


def test_reassigned_counts_increments_per_agent(tmp_path, monkeypatch) -> None:
    _setup(tmp_path, monkeypatch, [{"agent_key": CHESKA, "max": 60}, {"agent_key": "b2"}])
    for i in range(3):
        assert _direct_reassign(f"r{i}", CHESKA)["status"] == "reassigned"
    assert _direct_reassign("r9", "b2")["status"] == "reassigned"
    day = _day()
    assert day["reassigned_counts"] == {CHESKA: 3, "b2": 1}
    assert day["counts"] == {"donor": 4}  # only the new assignments


def test_reassign_is_not_blocked_by_receivers_cap(tmp_path, monkeypatch) -> None:
    _setup(tmp_path, monkeypatch, [{"agent_key": CHESKA, "max": 60}])
    _new_leads(CHESKA, 60)
    # The store no longer checks the cap on reassign (planning already skips
    # capped agents); a reassign committed to her still succeeds.
    assert _direct_reassign("r1", CHESKA)["status"] == "reassigned"
    assert _day()["counts"][CHESKA] == 60
    assert _day()["reassigned_counts"][CHESKA] == 1


def test_59_new_plus_10_reassigned_still_gets_60th_new_lead(tmp_path, monkeypatch) -> None:
    _setup(tmp_path, monkeypatch, [{"agent_key": CHESKA, "max": 60}])
    _new_leads(CHESKA, 59)
    for i in range(10):
        assert _direct_reassign(f"r{i}", CHESKA)["status"] == "reassigned"
    assert _day()["counts"][CHESKA] == 59
    assert _day()["reassigned_counts"][CHESKA] == 10

    sixtieth = auto_assign.assign_round_robin(conv_code="new-60", incoming_agent_id=None, now=T0)
    assert sixtieth["status"] == "assigned" and sixtieth["agent_id"] == CHESKA
    assert _day()["counts"][CHESKA] == 60

    sixty_first = auto_assign.assign_round_robin(conv_code="new-61", incoming_agent_id=None, now=T0)
    assert sixty_first["status"] == "no_eligible_agents"
    assert sixty_first["reason"] == "quota_reached"


# --- choosing the reassign target ------------------------------------------------


def test_agent_at_cap_of_new_leads_is_not_chosen_as_reassign_target(tmp_path, monkeypatch, liveagent) -> None:
    _setup(tmp_path, monkeypatch, [{"agent_key": "a1"}, {"agent_key": CHESKA, "max": 60}, {"agent_key": "b2"}])
    _new_leads(CHESKA, 60)
    _stale_lead("c1", "a1", liveagent)
    _sweep()
    # Rotation after a1 (excluded) would be Cheska, but she's at 60 new leads.
    assert liveagent.assigned == [("c1", "b2")]
    assert _day()["counts"][CHESKA] == 60
    assert CHESKA not in _day()["reassigned_counts"]


def test_agent_below_cap_is_still_a_reassign_target(tmp_path, monkeypatch, liveagent) -> None:
    _setup(tmp_path, monkeypatch, [{"agent_key": "a1"}, {"agent_key": CHESKA, "max": 60}, {"agent_key": "b2"}])
    _new_leads(CHESKA, 59)
    _stale_lead("c1", "a1", liveagent)
    _sweep()
    assert liveagent.assigned == [("c1", CHESKA)]
    assert _day()["counts"][CHESKA] == 59  # still 59: the reassign didn't use her cap


def test_overflow_still_applies_and_reassign_not_counted(tmp_path, monkeypatch, liveagent) -> None:
    _setup(
        tmp_path, monkeypatch,
        [{"agent_key": "a1"}, {"agent_key": CHESKA, "max": 60}, {"agent_key": "ov1", "overflow": True}],
    )
    _new_leads(CHESKA, 60)
    _stale_lead("c1", "a1", liveagent)
    _sweep()
    assert liveagent.assigned == [("c1", "ov1")]  # Cheska's capped turn overflowed
    day = _day()
    assert "ov1" not in day["counts"]
    assert day["reassigned_counts"] == {"ov1": 1}
    assert get_store().get_daily_state(DAY, pool_key="overflow")["last_index"] == 0  # cursor still moves


def test_new_assignments_still_count_toward_cap(tmp_path, monkeypatch) -> None:
    _setup(tmp_path, monkeypatch, [{"agent_key": "p1", "max": 2}])
    for i in range(2):
        assert auto_assign.assign_round_robin(conv_code=f"n{i}", incoming_agent_id=None, now=T0)["status"] == "assigned"
    assert _day()["counts"] == {"p1": 2}
    assert auto_assign.assign_round_robin(conv_code="n3", incoming_agent_id=None, now=T0)["reason"] == "quota_reached"


# --- Firestore write shape ----------------------------------------------------------


class _FakeFirestore:
    class Increment:
        def __init__(self, value: int) -> None:
            self.value = value


def test_firestore_reassign_update_uses_nested_reassigned_counts_only() -> None:
    updates = _daily_updates(
        _FakeFirestore, date_key=DAY, agent_id=CHESKA, next_index=2, pool_key=FULL_POOL_KEY,
        now=T0, count_field=REASSIGNED_COUNTS_FIELD,
    )
    assert COUNTS_FIELD not in updates
    assert isinstance(updates[REASSIGNED_COUNTS_FIELD][CHESKA], _FakeFirestore.Increment)
    assert not any("." in key for key in updates)


def test_firestore_new_assignment_update_still_uses_counts() -> None:
    updates = _daily_updates(
        _FakeFirestore, date_key=DAY, agent_id=CHESKA, next_index=2, pool_key=FULL_POOL_KEY, now=T0,
    )
    assert REASSIGNED_COUNTS_FIELD not in updates
    assert isinstance(updates[COUNTS_FIELD][CHESKA], _FakeFirestore.Increment)


def test_reassigned_counts_resolves_to_nested_firestore_path() -> None:
    firestore = pytest.importorskip("google.cloud.firestore")
    from google.cloud.firestore_v1._helpers import DocumentExtractorForMerge
    from google.cloud.firestore_v1.field_path import FieldPath

    updates = _daily_updates(
        firestore, date_key=DAY, agent_id=CHESKA, next_index=None, pool_key=FULL_POOL_KEY,
        now=T0, count_field=REASSIGNED_COUNTS_FIELD,
    )
    extractor = DocumentExtractorForMerge(updates)
    assert FieldPath(REASSIGNED_COUNTS_FIELD, CHESKA) in extractor.transform_paths
    assert FieldPath(COUNTS_FIELD, CHESKA) not in extractor.transform_paths
