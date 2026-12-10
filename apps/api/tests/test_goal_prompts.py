"""The seven goal-engine prompts (ADR 0010, item E part 2): registered, and the fake provider's
output for each passes the same validation code applies to a real model."""

from datetime import date

import pytest

from goals import serializers as goal_serializers
from goals.engine import validate_slot_value
from goals.models import CardState, FeasibilityStatus
from goals.plan_validation import PlanContext, normalise_plan, validate_plan
from goals.schema import GoalModelV1
from mentor.llm import fake_goals
from mentor.llm.service import PROMPT_VERSIONS, TASK_BUDGETS, TASK_TIERS, load_prompt
from protocol.schema.v2 import SECTION_MODELS, find_banned_phrases

GOAL_TASKS = ("card_turn", "first_task", "goal_options", "effort_estimate",
              "tradeoff_options", "plan_build", "section_draft")
GOAL = GoalModelV1.model_validate({
    "path": "architect", "statement": "Ship a deployment dashboard", "horizon": "3m",
    "target_date": "2027-03-10", "weekday_minutes": 60, "weekend_minutes": 120,
    "first_task_when": "evening", "obstacle": "My phone", "stage": "starting",
    "skills_have": ["Python"], "skills_missing": ["Sales"],
}).model_dump(mode="json")


@pytest.mark.parametrize("task", GOAL_TASKS)
def test_every_goal_task_has_a_prompt_budget_and_tier(task):
    text = load_prompt(task, PROMPT_VERSIONS[task])
    assert "Output JSON" in text or "Output: the section" in text or "JSON object" in text
    assert TASK_BUDGETS[task][0] > TASK_BUDGETS[task][1] > 0
    assert TASK_TIERS[task] in ("fast", "strong")
    assert set(fake_goals.GOAL_TASKS) == set(GOAL_TASKS)


def test_card_turn_extract_quotes_the_answer():
    answer = "I would get a job offer as a backend engineer. That is the proof."
    out = fake_goals.card_turn({"mode": "extract", "goal_model": GOAL, "answer": answer,
                                "slot": {"key": "success_metric"}})
    fill = out["fills"][0]
    assert fill["quote"] in answer
    assert validate_slot_value("success_metric", fill["value"])["kind"] == "role"


def test_card_turn_suggest_writes_valid_if_then_choices():
    out = fake_goals.card_turn({"mode": "suggest", "goal_model": GOAL,
                                "slot": {"key": "if_then"}})
    assert len(out["choices"]) == 3
    for c in out["choices"]:
        validate_slot_value("if_then", c["data"]["if_then"])


def test_first_task_fits_the_rules():
    t = fake_goals.first_task({"goal_model": GOAL})
    assert 1 <= t["minutes"] <= 10 and t["fallback_minutes"] <= t["minutes"]
    assert not find_banned_phrases(t)


def test_goal_options_are_three_valid_goals():
    out = fake_goals.goal_options({"goal_model": {**GOAL, "path": "explorer"},
                                   "direction": "product design"})
    assert len(out["options"]) == 3
    for o in out["options"]:
        validate_slot_value("statement", o["statement"])
        validate_slot_value("success_metric", o["success_metric"])


def test_effort_estimate_is_ordered_with_a_smaller_narrowed_goal():
    e = fake_goals.effort_estimate({"goal_model": GOAL})
    assert 0 < e["low_h"] <= e["likely_h"] <= e["high_h"]
    assert 0 < e["narrowed"]["likely_h"] < e["likely_h"]


@pytest.mark.parametrize("weekday,weekend,target", [(60, 120, 91), (5, 0, 40), (240, 480, 365),
                                                     (30, 0, 14)])
def test_plan_build_passes_validation_across_capacities(weekday, weekend, target):
    ctx = PlanContext(start=date(2026, 12, 14), sprint_days=min(90, target), target_day=target,
                      window_start_day=1, weekday_minutes=weekday, weekend_minutes=weekend)
    from goals.services import _window

    raw = fake_goals.plan_build({"goal_model": {**GOAL, "weekday_minutes": weekday,
                                                "weekend_minutes": weekend},
                                 "window": _window(ctx), "errors": []})
    plan, errors = validate_plan(normalise_plan(raw, ctx), ctx)
    assert errors == [] and plan is not None


@pytest.mark.parametrize("section", ["identity", "character", "knowledge", "daily_os",
                                     "presence", "legacy"])
def test_section_draft_matches_its_schema(section):
    out = fake_goals.section_draft({"goal_model": GOAL, "section": section})
    SECTION_MODELS[section].model_validate(out)
    assert not find_banned_phrases(out)


def test_serializer_enums_match_the_engine():
    assert goal_serializers.STATE_CHOICES == list(CardState.values)
    assert set(FeasibilityStatus.values) == {"feasible", "stretch", "tradeoff"}
