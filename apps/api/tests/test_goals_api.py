"""Seed, cards and plan endpoints (ADR 0010, item D)."""

from datetime import timedelta

import pytest

from core import clock
from tests.conftest import PASSWORD, consents

pytestmark = pytest.mark.django_db

SEED = {"path": "architect", "statement": "Ship a deployment dashboard for small teams",
        "horizon": "3m", "weekday_minutes": 240, "weekend_minutes": 480,
        "first_task_when": "evening"}
TEXT = "I would be shipping code to real paying users every single week."


def seed(client, **over):
    return client.post("/api/v1/onboarding/seed", {**SEED, **over}, format="json")


def answer(client, key, card):
    q = card["question"]
    options = [o for o in q["options"] if not (o.get("data") or {}).get("disabled")]
    if q["input"] == "text" or not options:
        body = {"turn_idx": q["idx"], "text": TEXT}
    else:
        body = {"turn_idx": q["idx"], "choices": [options[0]["value"]]}
    return client.post(f"/api/v1/goals/current/cards/{key}/answer", body, format="json")


def finish(client, key):
    card = client.get(f"/api/v1/goals/current/cards/{key}").data
    for _ in range(20):
        if card["question"] is None:
            return card
        res = answer(client, key, card)
        assert res.status_code == 200, res.data
        card = res.data
    raise AssertionError(f"{key} never finished")


def test_endpoints_need_auth(client):
    for path in ("/api/v1/goals/current", "/api/v1/goals/current/cards/goal",
                 "/api/v1/goals/current/plan"):
        assert client.get(path).status_code == 401
    assert client.post("/api/v1/onboarding/seed", SEED, format="json").status_code == 401


def test_before_the_seed_goal_is_404_with_a_code(auth_client):
    res = auth_client.get("/api/v1/goals/current")
    assert res.status_code == 404 and res.data["detail"].code == "no_goal"


def test_seed_returns_goal_cards_and_first_task(auth_client):
    res = seed(auth_client)
    assert res.status_code == 201, res.data
    body = res.data
    assert body["path"] == "architect" and body["day"] == 0 and body["feasibility"] is None
    assert body["first_task"]["minutes"] <= 10
    cards = {c["key"]: c for c in body["cards"]}
    assert list(cards) == ["goal", "reality", "tradeoffs", "plan", "daily_os", "knowledge",
                           "character", "identity", "legacy", "presence"]
    assert cards["goal"]["state"] == "needs_input"
    assert cards["character"]["reason"] == "day:3" and cards["character"]["unlocks_in_days"] == 3
    # Today works straight away: the first task is due, no 404.
    brief = auth_client.get("/api/v1/daily/brief")
    assert brief.status_code == 200
    assert [t["title"] for t in brief.data["focus"]] == [body["first_task"]["title"]]


def test_seed_validation(auth_client):
    assert seed(auth_client, statement="").status_code == 400  # architect needs a goal
    assert seed(auth_client, horizon="date").status_code == 400  # date needs target_date
    assert seed(auth_client, weekday_minutes=2).status_code == 400
    soon = (clock.local_today(type("U", (), {"timezone": "UTC"})()) + timedelta(days=3))
    assert seed(auth_client, horizon="date", target_date=soon.isoformat()).status_code == 409
    assert seed(auth_client).status_code == 201
    assert seed(auth_client).status_code == 409  # one goal


def test_answer_rules(auth_client):
    seed(auth_client)
    card = auth_client.get("/api/v1/goals/current/cards/goal").data
    q = card["question"]
    assert q["slot"] == "outcome_image" and q["input"] == "text"
    url = "/api/v1/goals/current/cards/goal/answer"
    assert auth_client.post(url, {"turn_idx": q["idx"], "text": ""},
                            format="json").status_code == 400
    assert auth_client.post(url, {"turn_idx": q["idx"] + 5, "text": TEXT},
                            format="json").status_code == 409  # stale screen
    assert auth_client.post(url, {"turn_idx": q["idx"], "skip": True},
                            format="json").status_code == 400  # required question
    assert auth_client.post("/api/v1/goals/current/cards/reality/answer",
                            {"turn_idx": 0, "text": TEXT}, format="json").status_code == 409
    assert auth_client.get("/api/v1/goals/current/cards/nope").status_code == 404


def test_full_flow_over_http_reaches_a_plan(auth_client):
    seed(auth_client)
    assert auth_client.get("/api/v1/goals/current/plan").status_code == 404
    assert finish(auth_client, "goal")["state"] == "active"
    assert finish(auth_client, "reality")["state"] == "active"
    goal = auth_client.get("/api/v1/goals/current").data
    assert goal["feasibility"]["status"] in ("feasible", "stretch", "tradeoff")
    if goal["feasibility"]["status"] != "feasible":
        finish(auth_client, "tradeoffs")
        goal = auth_client.get("/api/v1/goals/current").data
    cards = {c["key"]: c for c in goal["cards"]}
    assert cards["plan"]["state"] == "active"
    plan = auth_client.get("/api/v1/goals/current/plan")
    assert plan.status_code == 200
    assert 3 <= len(plan.data["milestones"]) <= 6
    assert plan.data["milestones"][-1]["due_day"] == plan.data["target_day"]
    tasks = auth_client.get("/api/v1/tasks").data
    planned = [t for t in tasks if t["source"] == "sprint90"]
    assert planned and all(t["fallback"] and t["milestone_id"] for t in planned)
    # The protocol document is valid with only the sections written so far.
    latest = auth_client.get("/api/v1/protocols/latest")
    assert latest.status_code == 200
    assert latest.data["document"].get("character") is None


def test_retry_only_when_needed(auth_client):
    seed(auth_client)
    assert auth_client.post("/api/v1/goals/current/cards/plan/retry").status_code == 409


def test_presence_opt_in_needs_the_full_tier(auth_client):
    seed(auth_client)
    res = auth_client.post("/api/v1/goals/current/presence", {"opt_in": True}, format="json")
    assert res.status_code == 200 and res.data["reason"] == "tier"


def test_another_users_goal_is_invisible(auth_client, client, register):
    seed(auth_client)
    from rest_framework.test import APIClient

    other = APIClient()
    res = other.post("/api/v1/auth/register", {"email": "bo@example.com", "password": PASSWORD,
                                               "consents": consents()}, format="json")
    other.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}")
    assert other.get("/api/v1/goals/current").status_code == 404
    assert other.get("/api/v1/goals/current/cards/goal").status_code == 404
