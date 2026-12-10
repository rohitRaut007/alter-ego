"""Goal engine services (ADR 0010): the Seed, cards, calibration, tradeoffs, plans and drafts.

This module joins three things that stay separate elsewhere: the tables in `models`, the pure
engine (`engine`, `feasibility`, `tradeoffs`, `plan_validation`, `projection`), and the LLM layer.
The rule throughout is "the model proposes, code decides": every model output is validated here,
and a model failure never blocks the user (raw text is kept, a static fallback is used, or the
card waits in `needs_review` with a manual retry).

Model calls run synchronously inside the request for Phase 1, which is fine on the fake provider.
Moving `advance()` onto a Celery task is a follow-up once a real provider is chosen.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from django.db import IntegrityError, transaction
from django.utils.timezone import now
from pydantic import ValidationError

from billing.features import entitlements_for
from core import clock
from daily_os.models import Sprint, Task, TaskSource
from mentor.llm.base import LLMError
from mentor.llm.service import LLMService, get_llm_service
from protocol.models import Protocol, ProtocolSection, ProtocolStatus
from protocol.schema.v2 import (
    FALLBACK_MAX_MINUTES,
    SCHEMA_VERSION,
    SECTION_MODELS,
    IfThen,
    find_banned_phrases,
)
from protocol.services import assemble_document, current_sections

from . import engine
from .feasibility import (
    DEFAULT_ADHERENCE_BUCKET,
    adherence,
    adherence_prior,
    feasibility,
    weekly_hours,
)
from .horizon import (
    EXPLORER_TARGET_DAYS,
    HorizonError,
    sprint_end,
    target_from_horizon,
    validate_target,
    weeks_between,
)
from .models import Calibration, Card, CardState, CardTurn, Goal, GoalVersion, PlanVersion
from .plan_validation import PlanContext, normalise_plan, validate_plan
from .projection import carried_ids, project_mission, project_sprint, sprint_goal
from .schema import GoalModelV1, merge
from .slots import CARDS, CUT_HOURS, SLOTS_BY_KEY, Choice
from .tradeoffs import options as tradeoff_options, scaled_capacity

log = logging.getLogger("goals")

# Sent first in every payload so the stable prefix can be cached (ADR 0010, "LLM layer").
RULES = (
    "Alter Ego OS is a system for discipline, not a promise. Never promise or predict outcomes. "
    "Use the user's own words. Code checks every number; only write what the task asks for."
)
FIRST_TASK_MAX_MINUTES = 10
LAYERS = ("identity", "character", "knowledge", "mission", "daily_os", "presence", "legacy")
TRADEOFF_TEXT_MAX = (60, 240)


class GoalError(Exception):
    """A request that conflicts with the goal's current state (HTTP 409)."""


class NoGoal(Exception):
    """The user has not done the Seed yet (HTTP 404)."""


# --- reading ------------------------------------------------------------------------------


def current_goal(user) -> Goal:
    goal = (
        Goal.objects.filter(user=user)
        .select_related("protocol", "protocol__sprint")
        .order_by("-created_at")
        .first()
    )
    if goal is None:
        raise NoGoal()
    return goal


def current_version(goal: Goal) -> GoalVersion:
    return goal.versions.order_by("-version").first()  # type: ignore[return-value]


def goal_model(goal: Goal) -> GoalModelV1:
    return GoalModelV1.model_validate(current_version(goal).data)


def _append_version(goal: Goal, model: GoalModelV1, reason: str) -> GoalVersion:
    latest = current_version(goal)
    return GoalVersion.objects.create(
        goal=goal, version=(latest.version + 1) if latest else 1,
        data=model.model_dump(mode="json"), reason=reason,
    )


def _sprint(goal: Goal) -> Sprint:
    return goal.protocol.sprint


def day_of(goal: Goal, on: date) -> int:
    """Days since the Seed (the Seed day is 0), the engine's clock."""
    return max(0, (on - _sprint(goal).starts_on).days)


def _payload(goal_data: dict[str, Any], **task: Any) -> dict[str, Any]:
    """Rules, Goal Model, then the task input: the fixed order the prompts rely on."""
    return {"rules": RULES, "goal_model": goal_data, **task}


# --- Seed ---------------------------------------------------------------------------------


@transaction.atomic
def create_goal_from_seed(
    user,
    *,
    path: str,
    statement: str | None,
    direction: str | None,
    feeling: str | None,
    horizon: str,
    target_date: date | None,
    weekday_minutes: int,
    weekend_minutes: int,
    first_task_when: str,
    llm: LLMService | None = None,
) -> Goal:
    """The four Seed answers become a goal, a building protocol, its sprint and a first task."""
    if Goal.objects.filter(user=user).exists():
        raise GoalError("You have already set your goal.")
    if path == "architect" and not (statement or "").strip():
        raise GoalError("Write your goal in one sentence.")
    today = clock.local_today(user)
    try:
        if path == "explorer":
            target, horizon, hypothesis = today + timedelta(days=EXPLORER_TARGET_DAYS), "3m", True
        elif horizon == "date":
            if target_date is None:
                raise GoalError("Pick a target date.")
            target, hypothesis = validate_target(today, target_date), False
        else:
            target, hypothesis = target_from_horizon(today, horizon), False
    except HorizonError as exc:
        raise GoalError(str(exc)) from None

    quotes = {"direction": direction.strip()[:200]} if direction and direction.strip() else {}
    try:
        model = GoalModelV1.model_validate({
            "path": path,
            "statement": statement.strip() if statement and statement.strip() else None,
            "feeling": feeling,
            "horizon": horizon,
            "target_date": target,
            "is_hypothesis": hypothesis,
            "weekday_minutes": weekday_minutes,
            "weekend_minutes": weekend_minutes,
            "first_task_when": first_task_when,
            "quotes": quotes,
        })
    except ValidationError as exc:
        raise GoalError(f"Those answers do not fit the Seed: {exc.errors()[0]['msg']}") from None
    if find_banned_phrases(model.statement or ""):
        raise GoalError("Describe the goal without promising an outcome.")

    protocol = Protocol.objects.create(
        user=user, schema_version=SCHEMA_VERSION, status=ProtocolStatus.BUILDING,
    )
    goal = Goal.objects.create(user=user, protocol=protocol)
    version = GoalVersion.objects.create(
        goal=goal, version=1, data=model.model_dump(mode="json"), reason="seed"
    )
    sprint = Sprint.objects.create(
        protocol=protocol, user=user, starts_on=today, ends_on=sprint_end(today, target),
        goal=sprint_goal(model),
    )
    _create_first_task(goal, sprint, version.data, today, llm or get_llm_service())
    for key in CARDS:
        Card.objects.create(goal=goal, key=key)
    refresh_cards(goal)
    return goal


def _static_first_task(data: dict[str, Any]) -> dict[str, Any]:
    return {"title": "Write the first three steps",
            "detail": f"Ten minutes: write the first three concrete steps toward: "
                      f"{data.get('statement') or data.get('quotes', {}).get('direction') or 'your goal'}.",
            "minutes": FIRST_TASK_MAX_MINUTES, "layer": "mission",
            "fallback": "Write just the first step.", "fallback_minutes": 3}


def _valid_first_task(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Accept the model's first task only if it fits every rule; otherwise None."""
    try:
        title = " ".join(str(raw["title"]).split())[:200]
        detail = " ".join(str(raw["detail"]).split())[:1200]
        minutes = int(raw["minutes"])
        fallback = " ".join(str(raw.get("fallback") or "").split())[:200] or None
        fb_min = int(raw["fallback_minutes"]) if raw.get("fallback_minutes") is not None else None
    except (KeyError, TypeError, ValueError):
        return None
    layer = raw.get("layer") if raw.get("layer") in LAYERS else "mission"
    if not title or not detail or not 1 <= minutes <= FIRST_TASK_MAX_MINUTES:
        return None
    if fallback and (fb_min is None or not 1 <= fb_min <= min(FALLBACK_MAX_MINUTES, minutes)):
        fallback, fb_min = None, None
    if find_banned_phrases(f"{title} {detail} {fallback or ''}"):
        return None
    return {"title": title, "detail": detail, "minutes": minutes, "layer": layer,
            "fallback": fallback, "fallback_minutes": fb_min if fallback else None}


def _create_first_task(goal: Goal, sprint: Sprint, data: dict[str, Any], today: date,
                       llm: LLMService) -> Task:
    task = None
    try:
        res = llm.run_json(user=goal.user, task="first_task", payload=_payload(data))
        task = _valid_first_task(res.data)
    except LLMError:
        task = None
    task = task or _static_first_task(data)
    due = today + timedelta(days=1) if data["first_task_when"] == "tomorrow_morning" else today
    return Task.objects.create(
        user=goal.user, protocol=goal.protocol, sprint=sprint, source=TaskSource.SEED,
        source_id="first_task", layer=task["layer"], block="morning", title=task["title"],
        detail=task["detail"], minutes=task["minutes"], priority=True,
        due_day=(due - sprint.starts_on).days, due_date=due, week_index=1,
        fallback=task["fallback"], fallback_minutes=task["fallback_minutes"],
    )


# --- card states --------------------------------------------------------------------------


def _latest_calibration(goal: Goal) -> Calibration | None:
    return (Calibration.objects.filter(goal_version__goal=goal)
            .order_by("-goal_version__version").first())


def _current_calibration(goal: Goal) -> Calibration | None:
    return Calibration.objects.filter(goal_version=current_version(goal)).first()


def _latest_plan(goal: Goal) -> PlanVersion | None:
    return goal.plans.order_by("-version").first()


def facts(goal: Goal, on: date | None = None) -> engine.GoalFacts:
    on = on or clock.local_today(goal.user)
    cards = {c.key: c for c in goal.cards.all()}
    completed = frozenset(
        k for k, c in cards.items()
        if CARDS[k].kind == "questions" and c.state == CardState.ACTIVE
    )
    calibration = _latest_calibration(goal)
    plan = _latest_plan(goal)
    plan_card = cards.get("plan")
    if plan is not None:
        plan_state = "ready"
    elif plan_card is not None and plan_card.reason == "plan_failed":
        plan_state = "failed"
    else:
        plan_state = "none"
    window_left = None
    if plan is not None:
        window_end = PlanContext(
            start=_sprint(goal).starts_on, sprint_days=_sprint_days(goal), target_day=1,
            window_start_day=plan.window_start_day, weekday_minutes=0, weekend_minutes=0,
        ).window_end_day
        window_left = window_end - day_of(goal, on)
    sections = set(current_sections(goal.protocol))
    drafted = frozenset(k for k in cards if CARDS[k].kind == "draft"
                        and set(CARDS[k].sections) <= sections)
    return engine.GoalFacts(
        days_since_start=day_of(goal, on),
        completed=completed,
        feasibility=calibration.status if calibration else None,
        plan=plan_state,  # type: ignore[arg-type]
        window_days_left=window_left,
        drafted=drafted,
        draft_failed=frozenset(k for k, c in cards.items() if c.reason == "draft_failed"),
        presence_opt_in=bool((cards.get("presence") and cards["presence"].slots or {})
                             .get("opt_in")),
        entitled=frozenset(entitlements_for(goal.user)),
    )


def refresh_cards(goal: Goal, on: date | None = None) -> dict[str, Card]:
    """Place every card from the facts. Cards never go back to locked once opened."""
    statuses = engine.card_states(facts(goal, on))
    cards = {c.key: c for c in goal.cards.all()}
    for key, card in cards.items():
        target = engine.next_state(card.state, statuses[key])  # type: ignore[arg-type]
        # A failure reason is sticky until a retry clears it; the engine re-derives the state.
        if (card.state, card.reason) != (target.state, target.reason):
            card.state, card.reason = target.state, target.reason
            card.save(update_fields=["state", "reason", "updated_at"])
    return cards


def card_status(goal: Goal, on: date | None = None) -> dict[str, engine.CardStatus]:
    return engine.card_states(facts(goal, on))


# --- questions ----------------------------------------------------------------------------


def pending_turn(card: Card) -> CardTurn | None:
    return card.turns.filter(answered_at__isnull=True).first()


def _choice_dicts(choices: list[Choice] | tuple[Choice, ...]) -> list[dict[str, Any]]:
    return [{"value": c.value, "label": c.label, "data": c.data} for c in choices]


def _choices_from(options: list[dict[str, Any]] | None) -> list[Choice]:
    return [Choice(o["value"], o["label"], data=o.get("data")) for o in options or []]


def _suggested(goal: Goal, spec, data: dict[str, Any], llm: LLMService) -> list[Choice]:
    """Model-written choices, validated; the spec's static choices when the model fails."""
    try:
        res = llm.run_json(user=goal.user, task="card_turn", payload=_payload(
            data, mode="suggest", slot={"key": spec.key, "question": spec.prompt},
            slots=[{"key": spec.key, "type": spec.input}], answer=None))
        raw = res.data.get("choices") or []
    except LLMError:
        raw = []
    out: list[Choice] = []
    for c in raw[:6]:
        label = " ".join(str(c.get("label") or "").split())
        value = " ".join(str(c.get("value") or label).split())
        if not label or len(label) > 200 or find_banned_phrases(label):
            continue
        cdata = c.get("data") if isinstance(c.get("data"), dict) else None
        if spec.key == "if_then":
            try:
                cdata = {"if_then": IfThen.model_validate((cdata or {}).get("if_then")).model_dump()}
            except ValidationError:
                cdata = {"if_then": engine.parse_if_then(label, data.get("obstacle"))}
        elif spec.key == "skills_have" and len(label) > 80:
            continue
        if spec.key == "skills_have":
            value = label
        if value not in {o.value for o in out}:
            out.append(Choice(value[:80], label, data=cdata))
    return out or list(spec.choices)


def _goal_options(goal: Goal, data: dict[str, Any], llm: LLMService) -> list[Choice]:
    direction = data.get("quotes", {}).get("direction") or data.get("statement")
    try:
        res = llm.run_json(user=goal.user, task="goal_options",
                           payload=_payload(data, direction=direction))
        raw = res.data.get("options") or []
    except LLMError:
        raw = []
    out: list[Choice] = []
    for i, o in enumerate(raw[:3]):
        try:
            statement = engine.validate_slot_value("statement", o.get("statement"))
            metric = engine.validate_slot_value("success_metric", o.get("success_metric"))
        except ValueError:
            continue
        if find_banned_phrases(statement):
            continue
        out.append(Choice(f"option_{i + 1}", statement,
                          data={"statement": statement, "success_metric": metric}))
    return out  # empty: the user writes their own goal (allow_custom)


def _tradeoff_choices(goal: Goal, data: dict[str, Any], llm: LLMService) -> list[Choice]:
    calibration = _current_calibration(goal) or _latest_calibration(goal)
    if calibration is None:
        raise GoalError("The goal has not been calibrated yet.")
    cards = {c.key: c for c in goal.cards.all()}
    tslots = engine.values(cards["tradeoffs"].slots)
    today = clock.local_today(goal.user)
    snap = calibration.feasibility
    opts = tradeoff_options(
        today=today,
        effort_h=calibration.effort_likely_h,
        weekly_h=weekly_hours(data["weekday_minutes"], data["weekend_minutes"]),
        weeks_left=weeks_between(today, date.fromisoformat(data["target_date"])),
        a=snap.get("adherence", adherence_prior(DEFAULT_ADHERENCE_BUCKET)),
        cuts={c: CUT_HOURS[c] for c in tslots.get("cuts") or [] if c in CUT_HOURS},
        non_negotiables=tslots.get("non_negotiables") or [],
        narrowed_effort_h=snap.get("narrowed_effort_h"),
    )
    numbers = [o.as_dict() for o in opts]
    words: dict[str, dict[str, str]] = {}
    try:
        res = llm.run_json(user=goal.user, task="tradeoff_options",
                           payload=_payload(data, options=numbers))
        for o in res.data.get("options") or []:
            title = " ".join(str(o.get("title") or "").split())
            body = " ".join(str(o.get("body") or "").split())
            if (o.get("key") in {n["key"] for n in numbers} and title and body
                    and len(title) <= TRADEOFF_TEXT_MAX[0] and len(body) <= TRADEOFF_TEXT_MAX[1]
                    and not find_banned_phrases(f"{title} {body}")):
                words[o["key"]] = {"title": title, "body": body}
    except LLMError:
        pass
    default_titles = {"move_date": "Move the date", "add_time": "Add time",
                      "narrow_scope": "Narrow the scope"}
    out = []
    for n in numbers:
        w = words.get(n["key"], {"title": default_titles[n["key"]], "body": ""})
        out.append(Choice(n["key"], w["title"],
                          data={**n, "body": w["body"], "disabled": not n["available"]}))
    return out


def _offered(goal: Goal, spec, data: dict[str, Any], llm: LLMService) -> list[Choice]:
    if spec.key == "tradeoff_choice":
        return _tradeoff_choices(goal, data, llm)
    if spec.llm == "goal_options":
        return _goal_options(goal, data, llm)
    if spec.llm == "suggest":
        return _suggested(goal, spec, data, llm)
    return list(spec.choices)


def open_question(goal: Goal, card: Card, llm: LLMService | None = None) -> CardTurn | None:
    """The card's open question, asking the next one when none is open. None when done."""
    turn = pending_turn(card)
    if turn is not None or card.state != CardState.NEEDS_INPUT:
        return turn
    data = current_version(goal).data
    nq = engine.next_question(card.key, data["path"], card.slots)
    if nq is None:
        return None
    spec = nq.slot
    offered = _offered(goal, spec, data, llm or get_llm_service())
    idx = card.turns.count()
    try:
        return CardTurn.objects.create(
            card=card, idx=idx, slot=spec.key, is_followup=nq.is_followup,
            question=spec.followup if nq.is_followup else spec.prompt_for(data["path"]),
            options=_choice_dicts(offered) or None,
        )
    except IntegrityError:  # another request opened it first
        return pending_turn(card)


def _model_fills(goal: Goal, spec, text: str, data: dict[str, Any],
                 llm: LLMService) -> list[engine.Fill]:
    """Values the model reads from free text, as LLM fills (code then caps and filters them)."""
    try:
        res = llm.run_json(user=goal.user, task="card_turn", payload=_payload(
            data, mode="extract", slot={"key": spec.key, "question": spec.prompt},
            slots=[{"key": s.key, "type": s.input} for s in SLOTS_BY_KEY.values()
                   if s.card == spec.card],
            answer=text))
    except LLMError:
        return []
    out = []
    for f in res.data.get("fills") or []:
        if not isinstance(f, dict) or "slot" not in f:
            continue
        try:
            conf = float(f.get("confidence", 0))
        except (TypeError, ValueError):
            conf = 0.0
        quote = str(f.get("quote") or "")[:200] or None
        out.append(engine.Fill(f["slot"], f.get("value"), conf, quote=quote, source="llm"))
    return out


@transaction.atomic
def answer_card(goal: Goal, key: str, answer: engine.Answer, *, turn_idx: int | None = None,
                llm: LLMService | None = None) -> Card:
    """Apply an answer to the card's open question, then move the goal forward."""
    llm = llm or get_llm_service()
    card = Card.objects.select_for_update().get(goal=goal, key=key)
    if card.state != CardState.NEEDS_INPUT:
        raise GoalError("This card is not asking anything right now.")
    turn = pending_turn(card)
    if turn is None:
        raise GoalError("There is no open question on this card.")
    if turn_idx is not None and turn_idx != turn.idx:
        raise GoalError("That question has already been answered.")
    data = current_version(goal).data
    path = data["path"]
    spec = SLOTS_BY_KEY[turn.slot]

    if answer.skip:
        slots = engine.skip(card.key, path, card.slots, spec.key)
    else:
        offered = _choices_from(turn.options) or list(spec.choices)
        fills = engine.deterministic_fills(spec, answer, offered, card.slots)
        text = (answer.text or "").strip()
        if spec.input == "text" and spec.llm == "extract":
            fills = _model_fills(goal, spec, text, data, llm)
        slots, _ = engine.apply_fills(card.key, path, card.slots, fills, target=spec.key,
                                      answer_text=text or None, is_followup=turn.is_followup)

    turn.answer = {"text": answer.text, "choices": list(answer.choices), "skip": answer.skip}
    turn.answered_at = now()
    turn.save(update_fields=["answer", "answered_at"])
    card.slots = slots
    card.save(update_fields=["slots", "updated_at"])

    if engine.is_complete(card.key, path, slots):
        _complete_card(goal, card, slots)
    advance(goal, llm=llm)
    card.refresh_from_db()
    return card


def _complete_card(goal: Goal, card: Card, slots: engine.Slots) -> None:
    data = current_version(goal).data
    vals = engine.values(slots)
    narrowed = None
    if card.key == "tradeoffs":
        vals, narrowed = _apply_tradeoff(goal, data, vals)
        reason = "tradeoff"
    else:
        reason = f"card:{card.key}"
    quotes = {**data.get("quotes", {}), **engine.quotes(slots)}
    model = merge(data, {**vals, "quotes": quotes})
    _append_version(goal, model, reason)
    if narrowed:
        # The narrowed goal's effort is the model's estimate from the last calibration.
        calibrate(goal, effort_override=narrowed)
    card.state = CardState.ACTIVE
    card.reason = ""
    card.save(update_fields=["state", "reason", "updated_at"])


def _apply_tradeoff(goal: Goal, data: dict[str, Any], vals: dict[str, Any]
                    ) -> tuple[dict[str, Any], float | None]:
    """The user's tradeoff choice as Goal Model changes, with the numbers from code.

    Returns the changes and, for a narrowed scope, the narrowed effort in hours."""
    choice = vals.get("tradeoff_choice")
    turn = (Card.objects.get(goal=goal, key="tradeoffs").turns
            .filter(slot="tradeoff_choice").order_by("-idx").first())
    option = next((o for o in (turn.options or []) if o["value"] == choice), None) if turn else None
    numbers = (option or {}).get("data") or {}
    out = dict(vals)
    narrowed = None
    if choice == "move_date" and numbers.get("target_date"):
        out["target_date"] = numbers["target_date"]
    elif choice == "add_time" and numbers.get("weekly_h"):
        wd, we = scaled_capacity(data["weekday_minutes"], data["weekend_minutes"],
                                 float(numbers["weekly_h"]))
        out["weekday_minutes"], out["weekend_minutes"] = min(wd, 720), min(we, 720)
    elif choice == "narrow_scope" and numbers.get("effort_h"):
        narrowed = float(numbers["effort_h"])
    return out, narrowed


# --- calibration --------------------------------------------------------------------------


def _measured_completion(goal: Goal, on: date) -> tuple[float | None, int]:
    """Share of due plan tasks done (counting fallbacks), and the days observed."""
    tasks = Task.objects.filter(protocol=goal.protocol, archived_at__isnull=True,
                                due_date__lt=on, source__in=(TaskSource.SPRINT_90, TaskSource.SEED))
    due = list(tasks)
    if not due:
        return None, 0
    days = len({t.due_date for t in due})
    return sum(1 for t in due if t.done_at is not None) / len(due), days


def _normalised_estimate(raw: dict[str, Any]) -> tuple[float, float, float, float | None]:
    try:
        nums = sorted(float(raw[k]) for k in ("low_h", "likely_h", "high_h"))
    except (KeyError, TypeError, ValueError):
        raise GoalError("The effort estimate was unusable.") from None
    if nums[0] <= 0 or nums[2] > 20_000:
        raise GoalError("The effort estimate was unusable.")
    narrowed = None
    n = raw.get("narrowed")
    if isinstance(n, dict):
        try:
            value = float(n.get("likely_h"))
            narrowed = value if 0 < value < nums[1] else None
        except (TypeError, ValueError):
            narrowed = None
    return nums[0], nums[1], nums[2], narrowed


def calibrate(goal: Goal, llm: LLMService | None = None, *,
              effort_override: float | None = None) -> Calibration:
    """Estimate effort for the current goal version (one model call) and snapshot feasibility."""
    version = current_version(goal)
    existing = Calibration.objects.filter(goal_version=version).first()
    if existing is not None:
        return existing
    data = version.data
    prompt_version, model_name = "", ""
    if effort_override:
        low = likely = high = effort_override
        narrowed = None
    else:
        llm = llm or get_llm_service()
        try:
            res = llm.run_json(user=goal.user, task="effort_estimate", payload=_payload(data))
        except LLMError as exc:
            raise GoalError("The estimate could not be made right now. Try again.") from exc
        low, likely, high, narrowed = _normalised_estimate(res.data)
        prompt_version, model_name = res.prompt_version, res.model
    today = clock.local_today(goal.user)
    prior = adherence_prior(data.get("adherence_bucket") or DEFAULT_ADHERENCE_BUCKET)
    measured, days = _measured_completion(goal, today)
    a = adherence(prior, measured, days)
    f = feasibility(likely, weekly_hours(data["weekday_minutes"], data["weekend_minutes"]),
                    weeks_between(today, date.fromisoformat(data["target_date"])), a)
    snap = f.as_dict()
    if narrowed:
        snap["narrowed_effort_h"] = round(narrowed, 1)
    return Calibration.objects.create(
        goal_version=version, effort_low_h=low, effort_likely_h=likely, effort_high_h=high,
        status=f.status, feasibility=snap, prompt_version=prompt_version, model=model_name,
    )


# --- plans --------------------------------------------------------------------------------


def _sprint_days(goal: Goal) -> int:
    s = _sprint(goal)
    return max(1, (s.ends_on - s.starts_on).days)


def plan_context(goal: Goal, data: dict[str, Any], window_start_day: int) -> PlanContext:
    s = _sprint(goal)
    previous = current_sections(goal.protocol).get("sprint_90")
    return PlanContext(
        start=s.starts_on,
        sprint_days=_sprint_days(goal),
        target_day=max(1, (date.fromisoformat(data["target_date"]) - s.starts_on).days),
        window_start_day=window_start_day,
        weekday_minutes=data["weekday_minutes"],
        weekend_minutes=data["weekend_minutes"],
        carried_ids=carried_ids(previous.content if previous else None, window_start_day),
    )


def _window(ctx: PlanContext) -> dict[str, Any]:
    days = range(ctx.window_start_day, ctx.window_end_day + 1)
    weeks = sorted({(d - 1) // 7 + 1 for d in days})
    return {
        "start_day": ctx.window_start_day, "end_day": ctx.window_end_day,
        "target_day": ctx.target_day, "week_count": ctx.week_count,
        "capacity": {str(d): ctx.capacity(d) for d in days},
        "week_budget": {str(w): ctx.week_budget(w) for w in weeks},
        "carried_ids": sorted(ctx.carried_ids),
    }


def build_plan(goal: Goal, llm: LLMService | None = None, *, next_window: bool = False
               ) -> PlanVersion | None:
    """Build (or roll forward) the plan: one structured retry, then `needs_review`.

    Returns the new plan, or None when both attempts failed validation.
    """
    llm = llm or get_llm_service()
    data = current_version(goal).data
    model = GoalModelV1.model_validate(data)
    previous = _latest_plan(goal)
    start_day = 1
    if next_window and previous is not None:
        today_day = day_of(goal, clock.local_today(goal.user))
        start_day = max(previous.window_start_day + 14, today_day + 1)
        if start_day > _sprint_days(goal):
            raise GoalError("This sprint has no days left to plan.")
    ctx = plan_context(goal, data, start_day)
    errors: list[dict[str, Any]] = []
    attempts = 0
    plan = None
    res = None
    for attempts in (1, 2):
        try:
            res = llm.run_json(user=goal.user, task="plan_build",
                               payload=_payload(data, window=_window(ctx), errors=errors))
        except LLMError:
            break
        raw = normalise_plan(res.data if isinstance(res.data, dict) else {}, ctx)
        plan, errs = validate_plan(raw, ctx)
        if plan is not None:
            break
        errors = [{k: e.as_dict()[k] for k in ("code", "path", "observed", "allowed")}
                  for e in errs]
    card = Card.objects.get(goal=goal, key="plan")
    if plan is None or res is None:
        card.state, card.reason = CardState.NEEDS_REVIEW, "plan_failed"
        card.save(update_fields=["state", "reason", "updated_at"])
        log.warning("plan build failed", extra={"event": "goals.plan_failed",
                                                "user_id": str(goal.user_id)})
        return None

    version = PlanVersion.objects.create(
        goal=goal, version=(previous.version + 1) if previous else 1,
        goal_version=current_version(goal), window_start_day=start_day,
        plan=plan.model_dump(mode="json"), attempts=attempts,
        prompt_version=res.prompt_version, model=res.model,
    )
    sections = current_sections(goal.protocol)
    prev_sprint = sections["sprint_90"].content if "sprint_90" in sections else None
    _write_section(goal.protocol, "sprint_90", project_sprint(plan, ctx, model, prev_sprint),
                   res.prompt_version, res.model)
    _write_section(goal.protocol, "mission", project_mission(plan, model),
                   res.prompt_version, res.model)
    _mark_usable(goal.protocol)
    card.reason = ""
    card.save(update_fields=["reason", "updated_at"])
    return version


def _write_section(protocol: Protocol, key: str, content: dict[str, Any], prompt_version: str,
                   model: str) -> ProtocolSection:
    current = current_sections(protocol).get(key)
    section = ProtocolSection.objects.create(
        protocol=protocol, key=key, revision=(current.revision + 1) if current else 1,
        content=content, prompt_version=prompt_version or "engine", model=model or "engine",
    )
    assemble_document(protocol)  # the whole document must stay valid
    return section


def _mark_usable(protocol: Protocol) -> None:
    """Materialise tasks and other trackables. The protocol is ready once it has a plan."""
    from protocol.services import _sync_trackables

    if protocol.status != ProtocolStatus.READY:
        protocol.status = ProtocolStatus.READY
        protocol.completed_at = protocol.completed_at or now()
        protocol.save(update_fields=["status", "completed_at"])
    _sync_trackables(protocol)


# --- drafts (cards without questions, ADR 0010 "drafted on their unlock day") ---------------


def draft_section(goal: Goal, key: str, llm: LLMService | None = None) -> bool:
    """Draft a card's section with one structured retry. False marks the card `needs_review`."""
    llm = llm or get_llm_service()
    section_key = CARDS[key].sections[0]
    data = current_version(goal).data
    plan = _latest_plan(goal)
    existing = {k: s.content for k, s in current_sections(goal.protocol).items()}
    error = None
    for _ in (1, 2):
        try:
            res = llm.run_json(user=goal.user, task="section_draft", payload=_payload(
                data, plan=plan.plan if plan else None, section=section_key,
                existing_sections=existing, validation_error=error))
        except LLMError:
            break
        try:
            content = SECTION_MODELS[section_key].model_validate(res.data).model_dump(
                mode="json", exclude_none=True)
            if find_banned_phrases(content):
                raise ValueError("Outcome-promising language is not allowed.")
            with transaction.atomic():
                _write_section(goal.protocol, section_key, content, res.prompt_version, res.model)
        except (ValidationError, ValueError) as exc:
            error = str(exc)[:600]
            continue
        from protocol.services import _sync_trackables

        _sync_trackables(goal.protocol)
        Card.objects.filter(goal=goal, key=key).update(reason="")
        return True
    Card.objects.filter(goal=goal, key=key).update(state=CardState.NEEDS_REVIEW,
                                                   reason="draft_failed")
    return False


# --- moving the goal forward --------------------------------------------------------------


def advance(goal: Goal, llm: LLMService | None = None, on: date | None = None) -> None:
    """Run whatever work the cards are waiting on: calibration, the plan, due drafts.

    Idempotent and lazy, like proactive nudges: called after every answer and when cards are read.
    """
    llm = llm or get_llm_service()
    # Calibrate before placing cards: a card never goes back to locked once opened, so the plan
    # card must not open before the estimate says whether a tradeoff comes first.
    reality = Card.objects.get(goal=goal, key="reality")
    if reality.state == CardState.ACTIVE and _current_calibration(goal) is None:
        calibrate(goal, llm)
    cards = refresh_cards(goal, on)
    if cards["plan"].state == CardState.CALIBRATING:
        build_plan(goal, llm)
        cards = refresh_cards(goal, on)
    for key, card in cards.items():
        if CARDS[key].kind == "draft" and card.state == CardState.CALIBRATING:
            draft_section(goal, key, llm)
    refresh_cards(goal, on)


def retry(goal: Goal, key: str, llm: LLMService | None = None) -> None:
    """The manual retry for a card in `needs_review`: a failed plan or draft, or a new window."""
    card = Card.objects.get(goal=goal, key=key)
    if card.state != CardState.NEEDS_REVIEW:
        raise GoalError("This card does not need a retry.")
    llm = llm or get_llm_service()
    if key == "plan":
        build_plan(goal, llm, next_window=card.reason == "window_ending")
    elif CARDS[key].kind == "draft":
        Card.objects.filter(pk=card.pk).update(reason="")
        draft_section(goal, key, llm)
    refresh_cards(goal)


def set_presence_opt_in(goal: Goal, opt_in: bool) -> None:
    card = Card.objects.get(goal=goal, key="presence")
    card.slots = {**(card.slots or {}), "opt_in": bool(opt_in)}
    card.save(update_fields=["slots", "updated_at"])
    refresh_cards(goal)
