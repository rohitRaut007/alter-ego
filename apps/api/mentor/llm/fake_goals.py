"""Deterministic goal-engine task outputs for FakeLLM (ADR 0010).

Each function only uses words and numbers from its input payload, so replies are grounded the
way a real model's should be, and every output passes the validation code applies to a real
model's output. Prompt quality is measured with a real provider, not here.
"""

import math
import re
from typing import Any


def _snip(text: Any, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _goal(p: dict[str, Any]) -> dict[str, Any]:
    return p.get("goal_model") or {}


def _statement(g: dict[str, Any]) -> str:
    return _snip(g.get("statement") or g.get("commitment") or "your goal", 90)


# --- card_turn ----------------------------------------------------------------------------

_METRIC_KINDS: tuple[tuple[str, str], ...] = (
    (r"\b(offer|hired|job|role|position|promotion)\b", "role"),
    (r"(\$|€|£|₹|\bincome\b|\bsalary\b|\brevenue\b|\bearn|\bmrr\b|\bpaying\b)", "income"),
    (r"\b(ship|shipped|launch|launched|publish|published|users|customers|app)\b", "shipped"),
    (r"\b(score|exam|test|ielts|toefl|gre|gmat|grade|marks)\b", "score"),
    (r"\b(demo|show|perform|play|present|portfolio)\b", "skill_demo"),
)


def _metric_kind(text: str) -> str:
    low = text.lower()
    for pattern, kind in _METRIC_KINDS:
        if re.search(pattern, low):
            return kind
    return "custom"


def _first_sentence(text: str) -> str:
    text = text.strip()
    m = re.match(r"(.+?[.!?])(\s|$)", text)
    return (m.group(1) if m else text)[:200]


def _extract(p: dict[str, Any]) -> list[dict[str, Any]]:
    slot = (p.get("slot") or {}).get("key")
    answer = " ".join(str(p.get("answer") or "").split())
    if not answer:
        return []
    words = len(answer.split())
    confidence = 0.85 if words >= 6 else 0.45
    quote = _first_sentence(answer)
    if slot == "outcome_image":
        return [{"slot": slot, "value": answer[:1200], "confidence": confidence, "quote": quote}]
    if slot == "success_metric":
        value = {"kind": _metric_kind(answer), "target": answer[:200]}
        return [{"slot": slot, "value": value, "confidence": confidence, "quote": answer[:200]}]
    return []


def _suggest(p: dict[str, Any]) -> list[dict[str, Any]]:
    slot = (p.get("slot") or {}).get("key")
    g = _goal(p)
    if slot == "if_then":
        cue = _snip(g.get("obstacle") or "I want to skip today's work", 120).rstrip(".").lower()
        actions = (
            "do the 15-minute version of today's task",
            "put my phone in another room and start a 10-minute timer",
            "tell one person what I am working on today",
        )
        return [
            {"value": f"if_then_{i + 1}", "label": f"If {cue}, then I will {a}.",
             "data": {"if_then": {"if_cue": cue[:200], "then_action": f"I will {a}"[:200]}}}
            for i, a in enumerate(actions)
        ]
    if slot == "skills_have":
        topic = _snip(g.get("statement") or "this goal", 40).rstrip(".")
        labels = (
            f"Explain the basics of {topic}",
            "Plan my work week by week",
            "Practise for an hour without switching",
            "Ask someone for direct feedback",
            "Track progress in numbers",
        )
        return [{"value": _snip(label, 79), "label": _snip(label, 79), "data": None}
                for label in labels]
    return []


def card_turn(p: dict[str, Any]) -> dict[str, Any]:
    if p.get("mode") == "suggest":
        return {"fills": [], "choices": _suggest(p)}
    return {"fills": _extract(p), "choices": []}


# --- first_task ---------------------------------------------------------------------------

_WHEN = {"now": "right now", "evening": "this evening", "before_bed": "before bed",
         "tomorrow_morning": "first thing tomorrow"}


def first_task(p: dict[str, Any]) -> dict[str, Any]:
    g = _goal(p)
    when = _WHEN.get(g.get("first_task_when"), "today")
    statement = _statement(g)
    if g.get("path") == "explorer":
        title = "List three ways to test this direction"
        detail = f"Spend ten minutes {when} listing three small ways to test: {statement}."
    else:
        title = "Write the first three steps"
        detail = f"Spend ten minutes {when} writing the first three concrete steps toward: {statement}."
    return {"title": title, "detail": detail, "minutes": 10, "layer": "mission",
            "fallback": "Write just the first step.", "fallback_minutes": 3}


# --- goal_options -------------------------------------------------------------------------


def goal_options(p: dict[str, Any]) -> dict[str, Any]:
    g = _goal(p)
    direction = _snip(p.get("direction") or g.get("statement") or "the direction you named", 90)
    direction = direction.rstrip(".")
    test = g.get("path") == "explorer"
    prefix = "Over 90 days, test whether I want to" if test else "I will"
    options = [
        {"statement": _snip(f"{prefix} build one small, finished project in {direction}", 199),
         "success_metric": {"kind": "shipped", "target": "One finished project someone else has used"}},
        {"statement": _snip(f"{prefix} learn the core skill behind {direction} and show it", 199),
         "success_metric": {"kind": "skill_demo", "target": "A recorded demo of the skill"}},
        {"statement": _snip(f"{prefix} talk to five people already working in {direction}", 199),
         "success_metric": {"kind": "custom", "target": "Five conversations with written notes"}},
    ]
    return {"options": options}


# --- effort_estimate ----------------------------------------------------------------------

_STAGE_HOURS = {"starting": 180.0, "stuck": 150.0, "momentum": 120.0, "close": 50.0}


def effort_estimate(p: dict[str, Any]) -> dict[str, Any]:
    g = _goal(p)
    likely = _STAGE_HOURS.get(g.get("stage") or "starting", 180.0)
    likely += 10.0 * len(g.get("skills_missing") or [])
    likely -= 5.0 * len(g.get("skills_have") or [])
    likely = max(20.0, likely)
    return {
        "low_h": round(likely * 0.6, 1),
        "likely_h": round(likely, 1),
        "high_h": round(likely * 1.6, 1),
        "narrowed": {"statement": _snip(f"A first, smaller version of: {_statement(g)}", 199),
                     "likely_h": round(likely * 0.4, 1)},
        "assumptions": [f"Starting point: {g.get('stage') or 'starting'}.",
                        "Steady weekly work, including bad weeks."],
    }


# --- tradeoff_options ---------------------------------------------------------------------


def tradeoff_options(p: dict[str, Any]) -> dict[str, Any]:
    out = []
    for o in p.get("options") or []:
        key = o.get("key")
        if not o.get("available"):
            out.append({"key": key, "title": "Not open for this goal",
                        "body": f"This option is not available ({o.get('reason')})."})
        elif key == "move_date":
            out.append({"key": key, "title": "Move the date",
                        "body": f"Keep the goal and your current time; aim for {o.get('target_date')}."})
        elif key == "add_time":
            cuts = ", ".join(str(c).replace("_", " ") for c in o.get("cuts") or []) or "nothing"
            out.append({"key": key, "title": "Add time",
                        "body": f"Work {o.get('weekly_h')} hours a week by doing less of: {cuts}."})
        else:
            out.append({"key": key, "title": "Narrow the scope",
                        "body": f"Aim for a smaller first goal of about {o.get('effort_h')} hours by the same date."})
    return {"options": out}


# --- plan_build ---------------------------------------------------------------------------


def _milestone_days(target_day: int) -> list[int]:
    n = 3 if target_day < 60 else 4
    days = sorted({max(1, round(target_day * (i + 1) / n)) for i in range(n)})
    # Strictly increasing and ending on the target day, whatever the rounding did.
    out: list[int] = []
    for d in days:
        out.append(d if not out or d > out[-1] else out[-1] + 1)
    out[-1] = target_day
    return out


def plan_build(p: dict[str, Any]) -> dict[str, Any]:
    g = _goal(p)
    w = p.get("window") or {}
    start, end = int(w.get("start_day", 1)), int(w.get("end_day", 14))
    target = int(w.get("target_day", 90))
    week_count = int(w.get("week_count", 13))
    capacity = {int(k): int(v) for k, v in (w.get("capacity") or {}).items()}
    budget = {int(k): int(v) for k, v in (w.get("week_budget") or {}).items()}
    carried = set(w.get("carried_ids") or [])
    statement = _statement(g)
    if_then = g.get("if_then")

    days = _milestone_days(target)
    milestones = [
        {"id": f"m{i + 1}", "title": _snip(f"Checkpoint {i + 1}: {statement}", 199), "due_day": d,
         "evidence": f"Evidence of progress toward: {statement}",
         "lead_measures": ["Planned sessions done each week"]}
        for i, d in enumerate(days)
    ]
    first_ms = milestones[0]["id"]

    tasks_by_week: dict[int, list[dict[str, Any]]] = {}
    used: dict[int, int] = {}
    for day in range(start, end + 1):
        cap = capacity.get(day, 0)
        week = (day - 1) // 7 + 1
        if start == 1 and day == 1:
            minutes = min(10, cap) if cap else 0
        elif (day - start) % 2 == 1:
            continue  # every other day, so a missed day has room to recover
        else:
            minutes = min(45, math.floor(cap * 0.6))
        left = budget.get(week, 0) - used.get(week, 0)
        minutes = min(minutes, left)
        if minutes < 5:
            continue
        tid = f"g{start}_{day}"
        n = 2
        while tid in carried:
            tid, n = f"g{start}_{day}_{n}", n + 1
        task = {
            "id": tid,
            "title": "A small visible first step" if day == 1 else f"Focused session, day {day}",
            "detail": f"Work toward: {statement}",
            "layer": "mission", "due_day": day, "minutes": minutes, "priority": day == start,
            "milestone_id": first_ms,
            "fallback": "Do the first five minutes of it.",
            "fallback_minutes": min(5, minutes),
        }
        if if_then:
            task["if_then"] = if_then
        tasks_by_week.setdefault(week, []).append(task)
        used[week] = used.get(week, 0) + minutes

    weeks = []
    window_weeks = {(d - 1) // 7 + 1 for d in range(start, end + 1)}
    for index in range(1, week_count + 1):
        week: dict[str, Any] = {"index": index, "theme": f"Week {index}: keep the cadence",
                                "tasks": tasks_by_week.get(index, [])}
        if index not in window_weeks:
            week["outcome"] = f"Steady progress toward: {statement}"
        weeks.append(week)

    obstacle = g.get("obstacle") or "Losing momentum after the first weeks"
    return {
        "milestones": milestones,
        "weeks": weeks,
        "strategy": f"Short, regular sessions toward: {statement}. Plans leave slack for bad days.",
        "risks": [{"risk": _snip(obstacle, 199), "early_signal": "Two missed sessions in a row",
                   "response": "Do the fallback version the next day"}],
        "assumptions": ["Capacity as stated in the Seed."],
    }


# --- section_draft ------------------------------------------------------------------------


def _answers_from_goal(g: dict[str, Any]) -> list[dict[str, str]]:
    """The Goal Model in the shape the v1 section builders read: one answer per interview stage."""
    metric = (g.get("success_metric") or {}).get("target")
    minutes = f"{g.get('weekday_minutes', 30)} minutes on weekdays, {g.get('weekend_minutes', 0)} at weekends"
    texts = [
        g.get("statement") or "Make real progress on my goal",
        g.get("statement") or "My chosen goal",
        ", ".join(g.get("skills_have") or []) or g.get("stage") or "Just starting",
        ", ".join(g.get("fixed_commitments") or []) or "Short focused sessions",
        g.get("obstacle") or "I lose momentum",
        g.get("outcome_image") or "Staying where I am",
        metric or g.get("commitment") or "Visible progress I can point to",
        minutes,
    ]
    return [{"stage": "", "question": "", "answer": str(t)} for t in texts]


def section_draft(p: dict[str, Any]) -> dict[str, Any]:
    from .base import LLMOutputError
    from .fake import SECTION_BUILDERS  # local import: fake imports this module

    builder = SECTION_BUILDERS.get(p.get("section"))
    if builder is None:
        raise LLMOutputError(f"Unknown section {p.get('section')!r}")
    return builder(_answers_from_goal(_goal(p)), "")


GOAL_TASKS = {
    "card_turn": card_turn,
    "first_task": first_task,
    "goal_options": goal_options,
    "effort_estimate": effort_estimate,
    "tradeoff_options": tradeoff_options,
    "plan_build": plan_build,
    "section_draft": section_draft,
}
