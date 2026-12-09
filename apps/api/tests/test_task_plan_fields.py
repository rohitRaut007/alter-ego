"""Plan fields from protocol schema 2.0.0 (fallback, milestone, if-then) on daily tasks: they reach
the database through `sync_protocol`, are encrypted where they hold user content, are bounded by
the database, and come back through the API and the data export."""

import copy
import json

import pytest
from django.db import IntegrityError, connection, transaction
from django.utils.timezone import now

from daily_os.models import Task
from daily_os.services import add_user_task, sync_protocol
from protocol.models import Protocol, ProtocolSection
from protocol.schema.v2 import FALLBACK_MAX_MINUTES, Sprint
from protocol.services import current_sections
from tests.test_protocol_flow import generate_protocol

pytestmark = pytest.mark.django_db

IF_THEN = {"if_cue": "I finish my breakfast", "then_action": "Open the draft for fifteen minutes"}
FALLBACK = "Write just the opening sentence"
LONGEST_ID = "m" + "a" * 31  # the longest id the schema allows (`Id`: up to 32 characters)


@pytest.fixture
def ready(auth_client):
    pid = generate_protocol(auth_client)
    return auth_client, Protocol.objects.get(pk=pid)


def first_task_id(protocol: Protocol) -> str:
    return current_sections(protocol)["sprint_90"].content["weeks"][0]["tasks"][0]["id"]


def revise_sprint(protocol: Protocol, mutate) -> None:
    """Write a new sprint_90 revision and sync it, as a plan rebuild does."""
    current = current_sections(protocol)["sprint_90"]
    content = copy.deepcopy(current.content)
    mutate(content)
    Sprint.model_validate(content)  # the fixture itself must be a valid 2.0.0 sprint
    ProtocolSection.objects.create(
        protocol=protocol, key="sprint_90", revision=current.revision + 1, content=content,
        prompt_version="test", model="test",
    )
    sync_protocol(protocol)


def add_plan_fields(content: dict, milestone_id: str = "m1") -> None:
    content["milestones"] = [{
        "id": milestone_id, "title": "First paying customer", "due_day": 60,
        "evidence": "An invoice paid by someone outside my circle.",
        "lead_measures": ["Conversations held per week"],
    }]
    task = content["weeks"][0]["tasks"][0]
    task.update(milestone_id=milestone_id, fallback=FALLBACK, fallback_minutes=10, if_then=IF_THEN)


def planned(protocol: Protocol, milestone_id: str = "m1") -> Task:
    revise_sprint(protocol, lambda c: add_plan_fields(c, milestone_id))
    return Task.objects.get(protocol=protocol, source_id=first_task_id(protocol))


def plan_fields(task: Task) -> tuple:
    return (task.milestone_id, task.fallback, task.fallback_minutes, task.if_then)


EMPTY = ("", None, None, None)


def raw(column: str) -> list[str]:
    with connection.cursor() as cur:
        cur.execute(f"SELECT {column} FROM daily_os_task WHERE {column} IS NOT NULL")  # noqa: S608
        return [r[0] for r in cur.fetchall()]


# --- sync_protocol ----------------------------------------------------------------------------


def test_sync_carries_the_plan_fields_onto_the_task(ready):
    _, protocol = ready
    task = planned(protocol)
    assert task.milestone_id == "m1"
    assert task.fallback == FALLBACK and task.fallback_minutes == 10
    assert task.if_then == IF_THEN


def test_a_milestone_id_of_the_longest_allowed_length_fits(ready):
    _, protocol = ready
    assert planned(protocol, LONGEST_ID).milestone_id == LONGEST_ID


def test_plan_fields_that_hold_user_content_are_encrypted_at_rest(ready):
    _, protocol = ready
    planned(protocol)
    fallbacks, if_thens = raw("fallback"), raw("if_then")
    assert fallbacks and all(v.startswith("v1:") and "opening sentence" not in v for v in fallbacks)
    assert if_thens and all(v.startswith("v1:") and "breakfast" not in v for v in if_thens)


def test_a_rebuild_that_drops_the_plan_fields_clears_them_and_keeps_progress(ready):
    _, protocol = ready
    task = planned(protocol)
    task.done_at = now()
    task.save(update_fields=["done_at"])

    def strip(content):
        for key in ("milestone_id", "fallback", "fallback_minutes", "if_then"):
            content["weeks"][0]["tasks"][0].pop(key, None)

    revise_sprint(protocol, strip)
    task.refresh_from_db()
    assert plan_fields(task) == EMPTY
    assert task.done_at is not None  # completion is never touched by a sync


def test_tasks_that_did_not_come_from_a_plan_have_no_plan_fields(ready):
    _, protocol = ready
    user_task = add_user_task(protocol.user, title="Call a customer", detail="", minutes=20,
                              block="deep_work", layer="mission")
    plain = Task.objects.filter(protocol=protocol, source="sprint90").exclude(
        source_id=first_task_id(protocol)
    ).first()
    for task in (user_task, plain):
        assert plan_fields(task) == EMPTY


# --- database bounds --------------------------------------------------------------------------


@pytest.mark.parametrize("minutes", [0, FALLBACK_MAX_MINUTES + 1, 240])
def test_database_rejects_a_fallback_outside_one_to_fifteen_minutes(ready, minutes):
    _, protocol = ready
    task = planned(protocol)
    with pytest.raises(IntegrityError), transaction.atomic():
        Task.objects.filter(pk=task.pk).update(fallback_minutes=minutes)


@pytest.mark.parametrize("minutes", [1, FALLBACK_MAX_MINUTES, None])
def test_database_accepts_the_edges_of_the_fallback_range(ready, minutes):
    _, protocol = ready
    task = planned(protocol)
    Task.objects.filter(pk=task.pk).update(fallback_minutes=minutes)
    task.refresh_from_db()
    assert task.fallback_minutes == minutes


# --- API and export ---------------------------------------------------------------------------


def test_tasks_endpoint_returns_the_plan_fields(ready):
    client, protocol = ready
    task = planned(protocol)
    by_id = {t["id"]: t for t in client.get("/api/v1/tasks").data}

    got = by_id[str(task.id)]
    assert got["milestone_id"] == "m1"
    assert got["fallback"] == FALLBACK and got["fallback_minutes"] == 10
    assert got["if_then"] == IF_THEN
    # A task without a plan still returns the keys, empty, so clients need no special case.
    plain = next(t for t in by_id.values() if t["id"] != str(task.id))
    keys = ("milestone_id", "fallback", "fallback_minutes", "if_then")
    assert tuple(plain[k] for k in keys) == EMPTY


def test_export_includes_the_plan_fields(ready):
    client, protocol = ready
    planned(protocol)
    data = json.loads(client.get("/api/v1/me/export").content)
    with_plan = [t for t in data["tasks"] if t["fallback"]]
    assert len(with_plan) == 1
    assert with_plan[0]["if_then"] == IF_THEN and with_plan[0]["milestone_id"] == "m1"
    assert with_plan[0]["fallback_minutes"] == 10
