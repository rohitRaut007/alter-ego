"""Persistence for the goal engine: invariants the database enforces, encryption at rest, cascades
and the user data export. The engine's logic is covered in test_goals_*.py."""

from contextlib import contextmanager
from datetime import date
from typing import get_args

import pytest
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils.timezone import now

from accounts.models import User
from accounts.portability import export_user_data, reset_protocol
from goals import engine, feasibility
from goals.models import (
    Calibration,
    Card,
    CardState,
    CardTurn,
    FeasibilityStatus,
    Goal,
    GoalVersion,
    PlanVersion,
)
from goals.schema import GoalModelV1
from protocol.models import Protocol

pytestmark = pytest.mark.django_db

STATEMENT = "Ship a calendar app to ten paying customers"


def goal_model(**over) -> dict:
    model = GoalModelV1(
        path="architect", statement=STATEMENT, horizon="3m", target_date=date(2027, 3, 1),
        weekday_minutes=60, weekend_minutes=120, first_task_when="now", **over,
    )
    return model.model_dump(mode="json", exclude_none=True)


def raw(table: str, column: str) -> list[str]:
    with connection.cursor() as cur:
        cur.execute(f"SELECT {column} FROM {table}")  # noqa: S608 - test-only constant names
        return [r[0] for r in cur.fetchall()]


@pytest.fixture
def user() -> User:
    return User.objects.create_user("ada@example.com", "a-long-enough-passphrase-9")


@pytest.fixture
def goal(user) -> Goal:
    protocol = Protocol.objects.create(user=user, schema_version="2.0.0")
    return Goal.objects.create(user=user, protocol=protocol)


@pytest.fixture
def version(goal) -> GoalVersion:
    return GoalVersion.objects.create(goal=goal, version=1, data=goal_model(), reason="seed")


@contextmanager
def rejected():
    """A write the database must refuse. The savepoint lets the test carry on afterwards."""
    with pytest.raises(IntegrityError), transaction.atomic():
        yield


# --- the database enums cannot drift from the engine ----------------------------------------


def test_card_states_match_the_engine():
    assert {s.value for s in CardState} == set(get_args(engine.CardState))


def test_feasibility_statuses_match_the_engine():
    assert {s.value for s in FeasibilityStatus} == set(get_args(feasibility.Status))


# --- goal and its versions ------------------------------------------------------------------


def test_a_protocol_has_at_most_one_goal(goal, user):
    with rejected():
        Goal.objects.create(user=user, protocol=goal.protocol)


def test_goal_versions_are_append_only_and_the_highest_is_current(goal):
    GoalVersion.objects.create(goal=goal, version=1, data=goal_model(), reason="seed")
    GoalVersion.objects.create(goal=goal, version=2, data=goal_model(obstacle="Mornings"),
                               reason="card:goal")
    assert [v.version for v in goal.versions.all()] == [1, 2]
    current = goal.versions.last()
    assert current.version == 2 and current.data["obstacle"] == "Mornings"


def test_a_goal_version_number_is_not_reused_or_zero(goal, version):
    with rejected():
        GoalVersion.objects.create(goal=goal, version=1, data=goal_model())
    with rejected():
        GoalVersion.objects.create(goal=goal, version=0, data=goal_model())


def test_goal_model_round_trips_through_the_encrypted_column(version):
    stored = GoalVersion.objects.get(pk=version.pk)
    assert GoalModelV1.model_validate(stored.data).target_date == date(2027, 3, 1)
    assert stored.schema_version == 1


def test_goal_content_is_encrypted_at_rest(version):
    values = raw("goals_goalversion", "data")
    assert values and all(v.startswith("v1:") and "calendar" not in v for v in values)


# --- cards and turns ------------------------------------------------------------------------


def test_a_goal_has_one_card_per_key_and_cards_start_locked(goal):
    card = Card.objects.create(goal=goal, key="goal")
    assert card.state == CardState.LOCKED and card.slots == {}
    with rejected():
        Card.objects.create(goal=goal, key="goal")
    assert Card.objects.create(goal=goal, key="reality").pk != card.pk


def test_card_slots_round_trip_and_are_encrypted_at_rest(goal):
    slots = {"obstacle": {"value": "Mornings", "confidence": 0.9, "quote": "I lose my mornings",
                          "source": "user", "followups": 0, "skipped": False}}
    card = Card.objects.create(goal=goal, key="goal", slots=slots)
    assert Card.objects.get(pk=card.pk).slots == slots
    assert all(v.startswith("v1:") and "mornings" not in v.lower()
               for v in raw("goals_card", "slots"))


def test_a_card_has_at_most_one_open_question(goal):
    card = Card.objects.create(goal=goal, key="goal")
    CardTurn.objects.create(card=card, idx=1, slot="obstacle", question="What gets in the way?")
    with rejected():
        CardTurn.objects.create(card=card, idx=2, slot="commitment", question="Anything else?")


def test_the_next_question_can_open_once_the_last_is_answered(goal):
    card = Card.objects.create(goal=goal, key="goal")
    first = CardTurn.objects.create(card=card, idx=1, slot="obstacle",
                                    question="What gets in the way?")
    first.answer, first.answered_at = {"text": "My mornings", "choices": [], "skip": False}, now()
    first.save()
    second = CardTurn.objects.create(card=card, idx=2, slot="commitment", question="And then?")
    assert [t.idx for t in card.turns.all()] == [1, 2] and second.answer is None


def test_turn_indexes_are_unique_per_card(goal):
    card = Card.objects.create(goal=goal, key="goal")
    other = Card.objects.create(goal=goal, key="reality")
    CardTurn.objects.create(card=card, idx=1, slot="obstacle", question="Q?",
                            answer={"text": "a"}, answered_at=now())
    with rejected():
        CardTurn.objects.create(card=card, idx=1, slot="obstacle", question="Q?")
    CardTurn.objects.create(card=other, idx=1, slot="stage", question="Q?")  # another card is fine


def test_a_turn_is_answered_only_with_both_an_answer_and_a_time(goal):
    card = Card.objects.create(goal=goal, key="goal")
    with rejected():
        CardTurn.objects.create(card=card, idx=1, slot="obstacle", question="Q?",
                                answer={"text": "a"})
    with rejected():
        CardTurn.objects.create(card=card, idx=2, slot="obstacle", question="Q?",
                                answered_at=now())


def test_turn_content_is_encrypted_at_rest(goal):
    card = Card.objects.create(goal=goal, key="goal")
    CardTurn.objects.create(
        card=card, idx=1, slot="obstacle", question="You said you lose your mornings. Why?",
        options={"choices": ["Phone"]}, answer={"text": "Because of my phone", "choices": []},
        answered_at=now(),
    )
    for column in ("question", "options", "answer"):
        assert all(v.startswith("v1:") for v in raw("goals_cardturn", column))
    assert not any("phone" in v.lower() for v in raw("goals_cardturn", "answer"))


# --- calibration and plans ------------------------------------------------------------------


def calibration(version, low=40.0, likely=60.0, high=90.0) -> Calibration:
    return Calibration.objects.create(
        goal_version=version, effort_low_h=low, effort_likely_h=likely, effort_high_h=high,
        status=FeasibilityStatus.STRETCH, feasibility={"coverage": 0.9},
    )


def test_calibration_stores_one_estimate_per_goal_version(version):
    cal = calibration(version)
    assert version.calibration == cal
    with rejected():
        calibration(version)


@pytest.mark.parametrize("low,likely,high", [
    (0, 10, 20),     # effort must be positive
    (-5, 10, 20),
    (30, 20, 40),    # low above likely
    (10, 30, 20),    # likely above high
])
def test_calibration_rejects_an_impossible_estimate(version, low, likely, high):
    with rejected():
        calibration(version, low, likely, high)


def test_calibration_accepts_equal_bounds(version):
    assert calibration(version, 20, 20, 20).pk


def plan(goal, goal_version, number=1, **over) -> PlanVersion:
    fields = {"goal": goal, "goal_version": goal_version, "version": number,
              "plan": {"strategy": "Build the smallest version first.", "weeks": []}, **over}
    return PlanVersion.objects.create(**fields)


def test_plans_are_append_only_and_the_highest_is_current(goal, version):
    plan(goal, version, 1)
    plan(goal, version, 2, window_start_day=15, attempts=2)
    current = goal.plans.last()
    assert (current.version, current.window_start_day, current.attempts) == (2, 15, 2)
    assert current.schema_version == 1


@pytest.mark.parametrize("over", [{"version": 0}, {"window_start_day": 0}, {"attempts": 0}])
def test_plan_rejects_out_of_range_numbers(goal, version, over):
    with rejected():
        plan(goal, version, **over)


def test_a_plan_version_number_is_not_reused(goal, version):
    plan(goal, version, 1)
    with rejected():
        plan(goal, version, 1)


def test_plan_content_is_encrypted_at_rest(goal, version):
    plan(goal, version)
    values = raw("goals_planversion", "plan")
    assert values and all(v.startswith("v1:") and "smallest" not in v for v in values)


# --- deleting -------------------------------------------------------------------------------


def everything(goal, version):
    card = Card.objects.create(goal=goal, key="goal")
    CardTurn.objects.create(card=card, idx=1, slot="obstacle", question="Q?")
    calibration(version)
    plan(goal, version)


def count_all() -> dict[str, int]:
    return {m.__name__: m.objects.count()
            for m in (Goal, GoalVersion, Card, CardTurn, Calibration, PlanVersion)}


def test_resetting_the_protocol_removes_the_goal_and_everything_under_it(user, goal, version):
    everything(goal, version)
    assert all(n > 0 for n in count_all().values())
    reset_protocol(user)
    assert count_all() == dict.fromkeys(count_all(), 0)


def test_deleting_the_account_removes_the_goal_and_everything_under_it(user, goal, version):
    everything(goal, version)
    user.delete()
    assert count_all() == dict.fromkeys(count_all(), 0)


# --- export ---------------------------------------------------------------------------------


def test_export_includes_goals_decrypted(user, goal, version):
    card = Card.objects.create(goal=goal, key="goal", slots={"obstacle": {"value": "Mornings"}})
    CardTurn.objects.create(card=card, idx=1, slot="obstacle", question="What gets in the way?",
                            answer={"text": "My mornings"}, answered_at=now())
    calibration(version)
    plan(goal, version)

    [g] = export_user_data(user)["goals"]
    assert g["versions"][0]["data"]["statement"] == STATEMENT
    assert g["cards"][0]["slots"]["obstacle"]["value"] == "Mornings"
    assert g["cards"][0]["turns"][0]["answer"]["text"] == "My mornings"
    assert g["calibrations"][0]["effort_likely_h"] == 60.0
    assert g["plans"][0]["plan"]["strategy"].startswith("Build the smallest")


def export_query_count(user) -> int:
    with CaptureQueriesContext(connection) as ctx:
        export_user_data(user)
    return len(ctx)


def test_export_does_not_query_per_card(user, goal, version):
    """Guards against an N+1 in the export as goals grow more cards and turns."""
    card = Card.objects.create(goal=goal, key="goal")
    CardTurn.objects.create(card=card, idx=1, slot="obstacle", question="Q?")
    calibration(version)
    plan(goal, version)
    export_query_count(user)  # warm-up: the first call pays one-off lookups
    before = export_query_count(user)

    for key in ("reality", "tradeoffs", "plan"):
        card = Card.objects.create(goal=goal, key=key)
        for idx in (1, 2):
            CardTurn.objects.create(card=card, idx=idx, slot="s", question="Q?",
                                    answer={"text": "a"}, answered_at=now())
    assert export_query_count(user) == before
