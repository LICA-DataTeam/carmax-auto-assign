"""SE-page leads are nudged, never moved.

An SE-page lead is a ticket in a `direct` / `team_pool` department that is
still with one of that department's own agents. After se_first_nudge_minutes
(30) still in status N, the same agent is nudged: unassign, assign back
(status N) with the reminder tag added to the existing tags. Then every
se_nudge_interval_minutes (10), up to se_max_nudges (3). Everything else keeps
the normal reassign behavior (after_minutes, then move)."""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from src.api.app import app
from src.api.routes import admin_agents
from src.api.routes import assign as assign_route
from src.api.services import agent_config_admin, auto_assign, auto_reassign, reassign_settings, reassign_sweep
from src.api.services.auto_assign_store import get_store, reset_store_cache
from src.api.services.reassign_settings import ReassignSettings


T0 = datetime(2026, 12, 1, 10, 0, tzinfo=ZoneInfo("Asia/Manila"))
DAY = "2026-12-01"
TAG = "7xd8"
SETTINGS = ReassignSettings(
    enabled=True, after_minutes=10, max_attempts=2, eligible_statuses=("N",),
    max_age_minutes=120, max_per_run=50, reminder_tag_id=TAG,
)
DEPARTMENTS = {
    # SE pages
    "2vhsyd6w": {"label": "Shaira & Win", "mode": "team_pool", "agent_keys": ["shaira", "win"], "active": True},
    "mqemg9w7": {"label": "Angelo & Luke", "mode": "direct", "agent_keys": ["angelo"], "active": True},
    # main pages
    "o6woli37": {"label": "CarMax AutoCenter", "mode": "full_pool", "agent_keys": [], "active": True},
}
ROSTER = ["shaira", "win", "angelo", "other", "p1"]


@pytest.fixture(autouse=True)
def _clean():
    reassign_settings.reset_cache()
    reassign_sweep.reset_local_state()
    yield
    reassign_settings.reset_cache()
    reassign_sweep.reset_local_state()


def _setup(tmp_path: Path, monkeypatch, roster=ROSTER, departments=DEPARTMENTS) -> None:
    (tmp_path / "agents.json").write_text(
        json.dumps(
            {
                "teams": [
                    {
                        "team": "A",
                        "agents": [
                            {"agent_key": k, "agent_name": f"Agent {k}", "active": "true", "max": 60}
                            for k in roster
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "routing.json").write_text(json.dumps({"departments": departments}), encoding="utf-8")
    monkeypatch.setenv("AUTO_ASSIGN_STORE", "file")
    monkeypatch.setenv(auto_assign.AGENTS_SOURCE_ENV, "file")
    monkeypatch.setenv(auto_assign.CONFIG_ENV, str(tmp_path / "agents.json"))
    monkeypatch.setenv(auto_assign.DEPARTMENT_ROUTING_CONFIG_ENV, str(tmp_path / "routing.json"))
    monkeypatch.setenv("AUTO_ASSIGN_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("LIVEAGENT_REASSIGN_STATUS", "N")
    reset_store_cache()


class _Ticket:
    def __init__(self, status="N", agent_id=None, department_id=None, tags=None):
        self.status = status
        self.agent_id = agent_id
        self.department_id = department_id
        self.owner_name = None
        self.tags = tags


class _LiveAgent:
    tickets: dict = {}
    calls: list = []
    on_unassign = None
    fail_assign_back = False

    async def get_ticket(self, conv_code):
        type(self).calls.append(("get", conv_code))
        return type(self).tickets[conv_code]

    async def list_agents(self):
        return []

    async def unassign_ticket(self, conv_code):
        type(self).calls.append(("unassign", conv_code))
        type(self).tickets[conv_code].agent_id = None
        if type(self).on_unassign:
            await type(self).on_unassign(conv_code)
        return type(self).tickets[conv_code]

    async def assign_ticket(self, conv_code, payload):
        if type(self).fail_assign_back:
            raise RuntimeError("liveagent 500")
        type(self).calls.append(("assign", conv_code, payload.agent_id, payload.status, payload.tags))
        ticket = type(self).tickets[conv_code]
        ticket.agent_id = payload.agent_id
        if payload.tags is not None:
            ticket.tags = list(payload.tags)
        return ticket

    async def close(self):
        return None


@pytest.fixture
def la(monkeypatch):
    _LiveAgent.tickets, _LiveAgent.calls = {}, []
    _LiveAgent.on_unassign, _LiveAgent.fail_assign_back = None, False
    monkeypatch.setattr(auto_reassign, "LiveAgentClient", _LiveAgent)
    return _LiveAgent


@pytest.fixture
def bq(monkeypatch):
    events = []
    monkeypatch.setattr(auto_reassign, "log_bq_event", lambda event, **f: events.append((event, f)))
    return events


def _lead(la, conv_code, agent_id, department_id, tags=None, at=T0):
    get_store().commit_assignment(
        conv_code=conv_code, agent_id=agent_id, reason="direct_department", date_key=DAY,
        next_index=None, max_assignments=None, now=at,
    )
    la.tickets[conv_code] = _Ticket("N", agent_id, department_id, tags)


def _sweep_at(monkeypatch, minutes: float, settings: ReassignSettings = SETTINGS) -> dict:
    monkeypatch.setattr(auto_reassign, "_now", lambda: T0 + timedelta(minutes=minutes))
    return asyncio.run(auto_reassign.run_auto_reassign(settings=settings))


def _mutations(la):
    return [c for c in la.calls if c[0] in ("unassign", "assign")]


# --- first nudge -----------------------------------------------------------------


def test_se_lead_at_29_minutes_is_not_touched(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    for minute in (10, 20, 29):
        result = _sweep_at(monkeypatch, minute)
        assert result["nudged"] == 0 and result["reassigned"] == 0
    assert _mutations(la) == []


def test_se_lead_at_30_minutes_is_nudged_same_agent_tag_added_existing_kept(tmp_path, monkeypatch, la, bq) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w", tags=["abc1", "zz99"])
    result = _sweep_at(monkeypatch, 30)
    assert result["nudged"] == 1 and result["reassigned"] == 0
    assert _mutations(la) == [
        ("unassign", "c1"),
        ("assign", "c1", "shaira", "N", ["abc1", "zz99", TAG]),
    ]
    assert la.tickets["c1"].agent_id == "shaira"
    record = get_store().get_assignment("c1")
    assert record["agent_id"] == "shaira" and record["nudge_count"] == 1
    assert record["reassign_count"] == 0 and record["nudge_in_progress"] is False

    nudge = [f for e, f in bq if e == "auto_reassign_nudge"]
    assert len(nudge) == 1
    assert nudge[0]["agent_id"] == "shaira"
    assert nudge[0]["conv_code"] == "c1"
    assert nudge[0]["department_id"] == "2vhsyd6w"
    assert nudge[0]["attempt"] == 1  # nudge number


def test_tag_not_duplicated_and_direct_department_also_nudged(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "angelo", "mqemg9w7", tags=[TAG])
    _sweep_at(monkeypatch, 30)
    assert _mutations(la)[-1] == ("assign", "c1", "angelo", "N", [TAG])


def test_no_tag_configured_still_nudges_without_touching_tags(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w", tags=["abc1"])
    no_tag = ReassignSettings(**{**SETTINGS.to_dict(), "eligible_statuses": ("N",), "reminder_tag_id": None})
    _sweep_at(monkeypatch, 30, no_tag)
    assert _mutations(la) == [("unassign", "c1"), ("assign", "c1", "shaira", "N", None)]


# --- schedule ------------------------------------------------------------------------


def test_second_and_third_nudge_at_plus_10_and_20_then_no_fourth(tmp_path, monkeypatch, la, bq) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    nudged_at = []
    for minute in range(29, 121):  # sweep every minute for 1.5h
        if _sweep_at(monkeypatch, minute)["nudged"]:
            nudged_at.append(minute)
    assert nudged_at == [30, 40, 50]
    assert [f["attempt"] for e, f in bq if e == "auto_reassign_nudge"] == [1, 2, 3]
    record = get_store().get_assignment("c1")
    assert record["nudge_count"] == 3 and record["agent_id"] == "shaira"


def test_finished_nudges_cost_no_liveagent_calls(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    for minute in (30, 40, 50):
        _sweep_at(monkeypatch, minute)
    la.calls.clear()
    for minute in (60, 75, 100):
        _sweep_at(monkeypatch, minute)
    assert la.calls == []  # classified + done: skipped before any LiveAgent call


def test_se_lead_is_never_reassigned_to_another_agent(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    _lead(la, "c2", "angelo", "mqemg9w7")
    for minute in range(0, 121, 5):
        assert _sweep_at(monkeypatch, minute)["reassigned"] == 0
    assigned_to = {(c[1], c[2]) for c in _mutations(la) if c[0] == "assign"}
    assert assigned_to == {("c1", "shaira"), ("c2", "angelo")}
    assert get_store().get_assignment("c1")["agent_id"] == "shaira"
    assert get_store().get_assignment("c2")["agent_id"] == "angelo"


# --- skips ---------------------------------------------------------------------------


def test_answered_se_lead_is_skipped(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    la.tickets["c1"].status = "A"
    result = _sweep_at(monkeypatch, 30)
    assert result["results"][0]["reason"] == "status_not_eligible"
    assert _mutations(la) == []


def test_answered_after_first_nudge_gets_no_more(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    _sweep_at(monkeypatch, 30)
    la.tickets["c1"].status = "A"
    la.calls.clear()
    _sweep_at(monkeypatch, 40)
    assert _mutations(la) == []


def test_hand_moved_se_lead_is_skipped_for_good(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    la.tickets["c1"].agent_id = "win"  # supervisor moved it
    result = _sweep_at(monkeypatch, 30)
    assert result["results"][0]["reason"] == "agent_changed"
    assert _mutations(la) == []
    assert get_store().get_assignment("c1")["status"] == "released_from_reassign"


# --- main-page / non-owner leads keep reassign behavior ------------------------------


def test_main_page_lead_still_reassigns_at_10_minutes(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "p1", "o6woli37")  # CarMax AutoCenter (full_pool)
    assert _sweep_at(monkeypatch, 9)["reassigned"] == 0
    result = _sweep_at(monkeypatch, 10)
    assert result["reassigned"] == 1 and result["nudged"] == 0
    assert la.tickets["c1"].agent_id != "p1"
    assert not [c for c in la.calls if c[0] == "unassign"]


def test_se_lead_held_by_non_owner_reassigns_like_main(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "other", "2vhsyd6w")  # went to `other` via team_fallback_full_pool
    assert _sweep_at(monkeypatch, 9)["reassigned"] == 0
    result = _sweep_at(monkeypatch, 10)
    assert result["reassigned"] == 1 and result["nudged"] == 0
    assert la.tickets["c1"].agent_id in {"shaira", "win"}  # team routing applies


def test_se_nudges_disabled_never_moves_se_leads(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    off = ReassignSettings(**{**SETTINGS.to_dict(), "eligible_statuses": ("N",), "se_max_nudges": 0})
    for minute in (10, 30, 60):
        result = _sweep_at(monkeypatch, minute, off)
        assert result["reassigned"] == 0 and result["nudged"] == 0
    assert _mutations(la) == []


# --- counts / attempts -----------------------------------------------------------------


def test_nudges_do_not_change_counts_or_attempts(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    before = get_store().get_daily_state(DAY)
    for minute in (30, 40, 50):
        _sweep_at(monkeypatch, minute)
    after = get_store().get_daily_state(DAY)
    assert after["counts"] == before["counts"] == {"shaira": 1}
    assert after.get("reassigned_counts", {}) == before.get("reassigned_counts", {})
    assert get_store().get_assignment("c1")["reassign_count"] == 0


# --- unassign never lets /auto-assign pick it up ---------------------------------------


class _WebhookLiveAgent:
    assigned: list = []

    async def get_ticket(self, conv_code):
        return _Ticket("N", None)  # LiveAgent shows it unassigned mid-nudge

    async def list_agents(self):
        return []

    async def assign_ticket(self, conv_code, payload):
        type(self).assigned.append((conv_code, payload.agent_id))
        return _Ticket("N", payload.agent_id)

    async def close(self):
        return None


def test_webhook_during_nudge_hits_idempotent_already_assigned(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    monkeypatch.setenv("WEBHOOK_SECRET", "secret")
    _WebhookLiveAgent.assigned = []
    monkeypatch.setattr(assign_route, "LiveAgentClient", _WebhookLiveAgent)
    seen = {}

    async def _webhook_between_steps(conv_code):
        # Exactly between "unassign" and "assign back": LiveAgent fires /auto-assign.
        seen["response"] = await assign_route.assign(
            conv_code=conv_code, agent_id=None, x_cmx_auto_assign_secret="secret"
        )

    la.on_unassign = _webhook_between_steps
    _sweep_at(monkeypatch, 30)

    response = seen["response"]
    assert response.status == "already_assigned"
    assert response.reason == "idempotent_replay"
    assert response.agent_id == "shaira"
    assert _WebhookLiveAgent.assigned == []  # /auto-assign assigned nothing
    assert la.tickets["c1"].agent_id == "shaira"  # the nudge finished
    assert get_store().get_daily_state(DAY)["counts"] == {"shaira": 1}


# --- failed assign-back is repaired --------------------------------------------------------


def test_failed_assign_back_is_repaired_next_sweep_not_released(tmp_path, monkeypatch, la, bq) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w", tags=["abc1"])
    la.fail_assign_back = True
    result = _sweep_at(monkeypatch, 30)
    assert result["results"][0]["reason"] == "nudge_assign_failed"
    assert la.tickets["c1"].agent_id is None  # left unassigned in LiveAgent
    assert get_store().get_assignment("c1")["nudge_in_progress"] is True

    la.fail_assign_back = False
    result = _sweep_at(monkeypatch, 31)
    assert result["nudged"] == 1
    assert la.tickets["c1"].agent_id == "shaira"
    record = get_store().get_assignment("c1")
    assert record["status"] == "assigned"  # not mistaken for a hand move
    assert record["nudge_in_progress"] is False and record["nudge_count"] == 1
    assert [f["reason"] for e, f in bq if e == "auto_reassign_nudge"] == ["se_nudge_repaired"]


# --- office hours / enabled ------------------------------------------------------------------


@pytest.mark.parametrize(
    "window, expected_status, nudged",
    [({}, "ok", 1), ({"active_from": "09:00", "active_to": "18:00"}, "ok", 1),
     ({"active_from": "12:00", "active_to": "18:00"}, "outside_active_hours", 0)],
)
def test_office_hours_apply_to_nudges(tmp_path, monkeypatch, la, window, expected_status, nudged) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    settings = ReassignSettings(**{**SETTINGS.to_dict(), "eligible_statuses": ("N",), **window})
    monkeypatch.setattr(reassign_settings, "load_settings", lambda use_cache=True: settings)
    when = T0 + timedelta(minutes=30)  # 10:30 Manila
    monkeypatch.setattr(reassign_sweep, "_now", lambda: when)
    monkeypatch.setattr(auto_reassign, "_now", lambda: when)
    result = reassign_sweep.maybe_run_sweep()
    assert result["status"] == expected_status
    assert len([c for c in la.calls if c[0] == "unassign"]) == nudged


def test_disabled_means_no_nudges(tmp_path, monkeypatch, la) -> None:
    _setup(tmp_path, monkeypatch)
    _lead(la, "c1", "shaira", "2vhsyd6w")
    off = ReassignSettings(**{**SETTINGS.to_dict(), "eligible_statuses": ("N",), "enabled": False})
    monkeypatch.setattr(reassign_settings, "load_settings", lambda use_cache=True: off)
    monkeypatch.setattr(reassign_sweep, "_now", lambda: T0 + timedelta(minutes=30))
    assert reassign_sweep.maybe_run_sweep()["status"] == "disabled"
    assert la.calls == []


# --- settings ------------------------------------------------------------------------------------


def test_nudge_setting_defaults(monkeypatch) -> None:
    for name in ("REASSIGN_SE_FIRST_NUDGE_MINUTES", "REASSIGN_SE_NUDGE_INTERVAL_MINUTES",
                 "REASSIGN_SE_MAX_NUDGES", "REASSIGN_REMINDER_TAG_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(reassign_settings, "_load_doc", lambda: None)
    settings = reassign_settings.load_settings(use_cache=False)
    assert (settings.se_first_nudge_minutes, settings.se_nudge_interval_minutes, settings.se_max_nudges) == (30, 10, 3)
    assert settings.reminder_tag_id is None
    assert settings.after_minutes == 10  # main-page leads unchanged


class _Snap:
    def __init__(self, data):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return self._data


class _Doc:
    def __init__(self, db, key):
        self._db, self._key = db, key

    def get(self, transaction=None):
        return _Snap(self._db.docs.get(self._key))


class _Collection:
    def __init__(self, db, name):
        self._db, self._name = db, name

    def document(self, doc_id=None):
        return _Doc(self._db, (self._name, doc_id or f"auto-{len(self._db.docs)}"))


class _Txn:
    def __init__(self, db):
        self._db = db

    def set(self, ref, data, merge=False):
        self._db.docs[ref._key] = data


class _FakeDb:
    def __init__(self):
        self.docs = {}

    def collection(self, name):
        return _Collection(self, name)

    def transaction(self):
        return _Txn(self)


class _FakeFirestoreModule:
    @staticmethod
    def transactional(fn):
        return fn


KEY = ("app_config", "reassign_settings")
AUTH = {"Authorization": "Bearer token-123"}


@pytest.fixture
def admin(monkeypatch):
    db = _FakeDb()
    monkeypatch.setenv(auto_assign.AGENTS_SOURCE_ENV, "firestore")
    monkeypatch.setattr(agent_config_admin, "_get_firestore_client", lambda: (db, _FakeFirestoreModule))
    monkeypatch.setenv(admin_agents.ADMIN_TOKENS_ENV, "token-123")
    monkeypatch.delenv(admin_agents.ADMIN_TOKEN_MAP_ENV, raising=False)
    monkeypatch.delenv(admin_agents.ADMIN_ALLOWED_PRINCIPALS_ENV, raising=False)
    return TestClient(app), db


def _patch(client, version, **fields):
    return client.patch(
        "/admin/reassign", headers=AUTH,
        json={"expected_version": version, "change_reason": "se nudges", **fields},
    )


def test_admin_sets_and_shows_nudge_settings(admin) -> None:
    client, db = admin
    response = _patch(
        client, 0, enabled=True, se_first_nudge_minutes=30, se_nudge_interval_minutes=10,
        se_max_nudges=3, reminder_tag_id=TAG,
    )
    assert response.status_code == 200, response.text
    doc = db.docs[KEY]
    assert (doc["se_first_nudge_minutes"], doc["se_nudge_interval_minutes"], doc["se_max_nudges"]) == (30, 10, 3)
    assert doc["reminder_tag_id"] == TAG and doc["version"] == 1
    body = client.get("/admin/reassign", headers=AUTH).json()
    assert body["settings"]["reminder_tag_id"] == TAG
    assert body["sources"]["se_max_nudges"] == "firestore"

    assert _patch(client, 1, reminder_tag_id=None).status_code == 200  # null clears
    assert db.docs[KEY]["reminder_tag_id"] is None
    assert db.docs[KEY]["se_max_nudges"] == 3  # kept


@pytest.mark.parametrize(
    "fields",
    [
        {"reminder_tag_id": "bad tag!"},
        {"se_max_nudges": 11},
        {"se_first_nudge_minutes": 0},
        # 100 + 10 * (3 - 1) = 120 > max_age 60: last nudge would never happen
        {"se_first_nudge_minutes": 100, "max_age_minutes": 60, "after_minutes": 10},
    ],
)
def test_admin_rejects_bad_nudge_settings(admin, fields) -> None:
    client, db = admin
    assert _patch(client, 0, **fields).status_code in (400, 422)
    assert KEY not in db.docs
