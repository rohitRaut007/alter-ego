"""Goal engine services end to end on the fake provider (ADR 0010, items C and G)."""

from datetime import timedelta

import pytest

from core import clock
from daily_os.models import Task, TaskSource
from daily_os.services import build_brief, get_sprint
from goals import services
from goals.engine import Answer
from goals.models import Calibration, Card, CardState, GoalVersion, PlanVersion
from goals.slots import SLOTS_BY_KEY
from mentor.llm.base import LLMOutputError, LLMResult
from mentor.llm.fake import FakeLLM
from mentor.llm.service import LLMService
from protocol.models import ProtocolStatus
from protocol.services import assemble_document, current_sections

pytestmark = pytest.mark.django_db

TEXT = "I would be shipping code to real paying users every single week."


@pytest.fixture
def user(register):
    from accounts.models import User

    assert register().status_code == 201
    return User.objects.get(email="ada@example.com")


def seed(user, **over):
    args = dict(path="architect", statement="Ship a deployment dashboard for small teams",
                direction=None, feeling=None, horizon="3m", target_date=None,
                weekday_minutes=60, weekend_minutes=120, first_task_when="evening")
    args.update(over)
    return services.create_goal_from_seed(user, **args)


def answer_for(turn) -> Answer:
    spec = SLOTS_BY_KEY[turn.slot]
    options = [o for o in turn.options or [] if not (o.get("data") or {}).get("disabled")]
    if spec.input == "text":
        return Answer(text=TEXT)
    if not options:
        return Answer(text="Ship a small tool that people use")
    if spec.input == "multi_chips":
        return Answer(choices=(options[0]["value"],))
    return Answer(choices=(options[0]["value"],))


def finish(goal, key, limit=20):
    for _ in range(limit):
        card = Card.objects.get(goal=goal, key=key)
        turn = services.open_question(goal, card)
        if turn is None:
            return card
        services.answer_card(goal, key, answer_for(turn), turn_idx=turn.idx)
    raise AssertionError(f"{key} never finished")


def test_seed_creates_goal_protocol_sprint_first_task_and_cards(user):
    goal = seed(user)
    today = clock.local_today(user)
    assert goal.protocol.status == ProtocolStatus.BUILDING
    assert GoalVersion.objects.get(goal=goal).reason == "seed"
    sprint = goal.protocol.sprint
    assert sprint.starts_on == today and sprint.ends_on == today + timedelta(days=90)
    first = Task.objects.get(protocol=goal.protocol, source=TaskSource.SEED)
    assert first.minutes <= 10 and first.due_date == today and first.fallback_minutes <= 10
    states = {c.key: (c.state, c.reason) for c in goal.cards.all()}
    assert states["goal"] == ("needs_input", "")
    assert states["reality"] == ("locked", "after_goal")
    assert states["character"] == ("locked", "day:3")
    assert states["legacy"] == ("locked", "tier")  # Full tier only


def test_building_protocol_serves_today_before_any_plan(user):
    """Item F: the app runs on a protocol with no sections at all."""
    seed(user)
    sprint = get_sprint(user)
    brief = build_brief(user, sprint, clock.local_today(user))
    assert [t.source for t in brief["focus"]] == [TaskSource.SEED]
    assert brief["schedule"] == [] and brief["alter_ego_name"] is None


def test_second_seed_is_rejected(user):
    seed(user)
    with pytest.raises(services.GoalError):
        seed(user)


def test_seed_rejects_bad_dates_and_promises(user):
    with pytest.raises(services.GoalError):
        seed(user, horizon="date", target_date=clock.local_today(user) + timedelta(days=3))
    with pytest.raises(services.GoalError):
        seed(user, statement="A plan that will make you rich")


def test_explorer_gets_a_90_day_hypothesis(user):
    goal = seed(user, path="explorer", statement=None, direction="something with design")
    data = services.current_version(goal).data
    assert data["is_hypothesis"] is True and data["horizon"] == "3m"
    assert data["quotes"]["direction"] == "something with design"


def test_full_flow_builds_a_valid_plan_and_materialises_tasks(user):
    goal = seed(user, weekday_minutes=240, weekend_minutes=480)  # enough time: feasible
    assert finish(goal, "goal").state == CardState.ACTIVE
    assert finish(goal, "reality").state == CardState.ACTIVE
    calibration = Calibration.objects.get(goal_version__goal=goal)
    assert calibration.effort_low_h <= calibration.effort_likely_h <= calibration.effort_high_h

    goal.protocol.refresh_from_db()
    cards = {c.key: c for c in goal.cards.all()}
    if calibration.status == "feasible":
        assert cards["tradeoffs"].reason == "not_needed"
    else:
        finish(goal, "tradeoffs")
        goal.protocol.refresh_from_db()
        cards = {c.key: c for c in goal.cards.all()}
    plan = PlanVersion.objects.get(goal=goal)
    assert plan.attempts == 1 and cards["plan"].state == CardState.ACTIVE
    assert goal.protocol.status == ProtocolStatus.READY
    sections = current_sections(goal.protocol)
    assert {"sprint_90", "mission", "daily_os", "knowledge"} <= set(sections)
    assert "character" not in sections  # day 3
    assemble_document(goal.protocol)
    tasks = Task.objects.filter(protocol=goal.protocol, source=TaskSource.SPRINT_90)
    assert tasks.exists()
    assert all(t.fallback and t.fallback_minutes and t.milestone_id for t in tasks)
    assert Task.objects.filter(protocol=goal.protocol, source=TaskSource.SEED).exists()


def test_tradeoff_card_opens_when_time_is_short_and_move_date_moves_the_target(user):
    goal = seed(user, weekday_minutes=60, weekend_minutes=120)
    finish(goal, "goal")
    finish(goal, "reality")
    cards = {c.key: c for c in goal.cards.all()}
    assert Calibration.objects.get(goal_version__goal=goal).status == "tradeoff"
    assert cards["tradeoffs"].state == CardState.NEEDS_INPUT
    assert cards["plan"].reason == "tradeoffs"
    before = services.current_version(goal).data["target_date"]

    # Answer cuts and non-negotiables, then pick the first available option.
    for _ in range(6):
        card = Card.objects.get(goal=goal, key="tradeoffs")
        turn = services.open_question(goal, card)
        if turn is None:
            break
        if turn.slot == "tradeoff_choice":
            keys = [o["value"] for o in turn.options]
            assert keys == ["move_date", "add_time", "narrow_scope"]
            move = next(o for o in turn.options if o["value"] == "move_date")
            assert move["data"]["target_date"] and move["label"]
            services.answer_card(goal, "tradeoffs", Answer(choices=("move_date",)))
        else:
            services.answer_card(goal, "tradeoffs", answer_for(turn))
    data = services.current_version(goal).data
    assert data["tradeoff_choice"] == "move_date" and data["target_date"] > before
    assert PlanVersion.objects.filter(goal=goal).exists()


def test_disabled_tradeoff_option_is_refused(user):
    goal = seed(user, weekday_minutes=10, weekend_minutes=0)
    finish(goal, "goal")
    finish(goal, "reality")
    for _ in range(4):
        card = Card.objects.get(goal=goal, key="tradeoffs")
        turn = services.open_question(goal, card)
        if turn.slot == "tradeoff_choice":
            break
        services.answer_card(goal, "tradeoffs", Answer(choices=()))
    disabled = [o["value"] for o in turn.options if o["data"]["disabled"]]
    if disabled:
        from goals.engine import AnswerError

        with pytest.raises(AnswerError):
            services.answer_card(goal, "tradeoffs", Answer(choices=(disabled[0],)))


def test_draft_cards_unlock_on_their_day(user):
    """Item G: character on day 3, identity on day 14; legacy stays locked on the Core tier."""
    goal = seed(user, weekday_minutes=240, weekend_minutes=480)
    finish(goal, "goal")
    finish(goal, "reality")
    today = clock.local_today(user)
    services.advance(goal, on=today + timedelta(days=2))
    assert "character" not in current_sections(goal.protocol)
    services.advance(goal, on=today + timedelta(days=3))
    assert "character" in current_sections(goal.protocol)
    assert Card.objects.get(goal=goal, key="character").state == CardState.ACTIVE
    services.advance(goal, on=today + timedelta(days=14))
    sections = current_sections(goal.protocol)
    assert "identity" in sections and "legacy" not in sections
    assert Card.objects.get(goal=goal, key="legacy").reason == "tier"
    assemble_document(goal.protocol)


class BrokenPlans(FakeLLM):
    """Writes plans that break the rules, to test the retry and `needs_review`."""

    def __init__(self, fix_on_retry: bool):
        super().__init__()
        self.fix_on_retry = fix_on_retry
        self.plan_calls = 0

    def complete_json(self, *, task, payload, **kw):
        if task != "plan_build":
            return super().complete_json(task=task, payload=payload, **kw)
        self.plan_calls += 1
        res = super().complete_json(task=task, payload=payload, **kw)
        if self.fix_on_retry and payload["errors"]:
            return res
        bad = dict(res.data)
        bad["milestones"] = bad["milestones"][:1]  # milestone_count
        return LLMResult(data=bad, model=res.model, input_tokens=1, output_tokens=1)


def test_plan_retry_fixes_a_bad_plan_with_structured_errors(user):
    llm = LLMService(BrokenPlans(fix_on_retry=True))
    goal = seed(user, weekday_minutes=240, weekend_minutes=480)
    for key in ("goal", "reality"):
        for _ in range(20):
            card = Card.objects.get(goal=goal, key=key)
            turn = services.open_question(goal, card, llm)
            if turn is None:
                break
            services.answer_card(goal, key, answer_for(turn), llm=llm)
    plan = PlanVersion.objects.get(goal=goal)
    assert plan.attempts == 2 and llm.client.plan_calls == 2


def test_two_bad_plans_put_the_card_in_review_and_retry_recovers(user):
    llm = LLMService(BrokenPlans(fix_on_retry=False))
    goal = seed(user, weekday_minutes=240, weekend_minutes=480)
    for key in ("goal", "reality"):
        for _ in range(20):
            card = Card.objects.get(goal=goal, key=key)
            turn = services.open_question(goal, card, llm)
            if turn is None:
                break
            services.answer_card(goal, key, answer_for(turn), llm=llm)
    plan_card = Card.objects.get(goal=goal, key="plan")
    assert (plan_card.state, plan_card.reason) == (CardState.NEEDS_REVIEW, "plan_failed")
    assert not PlanVersion.objects.filter(goal=goal).exists()
    services.retry(goal, "plan")  # default fake writes a valid plan
    plan_card.refresh_from_db()
    assert plan_card.state == CardState.ACTIVE
    assert PlanVersion.objects.filter(goal=goal).exists()


class Silent(FakeLLM):
    def complete_json(self, *, task, payload, **kw):
        if task in ("first_task", "card_turn", "goal_options"):
            raise LLMOutputError("down")
        return super().complete_json(task=task, payload=payload, **kw)


def test_model_failures_never_block_the_user(user):
    llm = LLMService(Silent())
    goal = seed(user, path="navigator", statement=None, direction="product design", llm=llm)
    first = Task.objects.get(protocol=goal.protocol, source=TaskSource.SEED)
    assert first.minutes <= 10  # static fallback task
    card = Card.objects.get(goal=goal, key="goal")
    turn = services.open_question(goal, card, llm)
    assert turn.slot == "statement" and turn.options is None  # user writes their own
    services.answer_card(goal, "goal", Answer(text="Design and ship one app"), llm=llm)
    turn = services.open_question(goal, Card.objects.get(goal=goal, key="goal"), llm)
    assert turn.slot == "outcome_image"
    services.answer_card(goal, "goal", Answer(text=TEXT), llm=llm)
    slot = Card.objects.get(goal=goal, key="goal").slots["outcome_image"]
    assert slot["value"] == TEXT and slot["source"] == "user"  # raw text kept


def test_card_answer_text_is_encrypted_at_rest(user):
    from django.db import connection

    goal = seed(user)
    card = Card.objects.get(goal=goal, key="goal")
    turn = services.open_question(goal, card)
    services.answer_card(goal, "goal", Answer(text=TEXT))
    with connection.cursor() as cur:
        cur.execute("SELECT slots FROM goals_card WHERE id = %s", [card.id.hex])
        raw = cur.fetchone()
        cur.execute("SELECT answer FROM goals_cardturn WHERE card_id = %s", [card.id.hex])
        raw_turn = cur.fetchone()
    assert turn is not None
    assert "paying users" not in str(raw) and "paying users" not in str(raw_turn)
