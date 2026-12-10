"""Request and response shapes for the Seed, cards and plan (ADR 0010). Mirrored in zod."""

from typing import Any

from rest_framework import serializers

from core import clock
from daily_os.models import Task, TaskSource

from . import engine, services
from .models import Card, CardTurn, Goal
from .schema import PATHS
from .slots import CARDS, CARD_KEYS, SLOTS_BY_KEY

PATH_CHOICES = list(PATHS)
HORIZON_CHOICES = ["3m", "6m", "1y", "2y", "date"]
FEELING_CHOICES = ["drifting", "bored", "capable_of_more", "wrong_place", "just_finished"]
WHEN_CHOICES = ["now", "evening", "before_bed", "tomorrow_morning"]
STATE_CHOICES = ["locked", "needs_input", "calibrating", "active", "needs_review"]


class SeedRequestSerializer(serializers.Serializer):
    path = serializers.ChoiceField(choices=PATH_CHOICES)
    statement = serializers.CharField(max_length=200, required=False, allow_blank=True)
    direction = serializers.CharField(max_length=200, required=False, allow_blank=True)
    feeling = serializers.ChoiceField(choices=FEELING_CHOICES, required=False, allow_null=True)
    horizon = serializers.ChoiceField(choices=HORIZON_CHOICES)
    target_date = serializers.DateField(required=False, allow_null=True)
    weekday_minutes = serializers.IntegerField(min_value=5, max_value=720)
    weekend_minutes = serializers.IntegerField(min_value=0, max_value=720)
    first_task_when = serializers.ChoiceField(choices=WHEN_CHOICES)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["horizon"] == "date" and not attrs.get("target_date"):
            raise serializers.ValidationError({"target_date": "Pick a target date."})
        if attrs["path"] == "architect" and not (attrs.get("statement") or "").strip():
            raise serializers.ValidationError({"statement": "Write your goal in one sentence."})
        return attrs


class OptionSerializer(serializers.Serializer):
    value = serializers.CharField()
    label = serializers.CharField()
    # Structured payload for a choice: a goal option's statement and metric, an if-then plan,
    # or a tradeoff option's numbers (with `disabled` when it cannot be picked).
    data = serializers.JSONField(allow_null=True, required=False)


class CardQuestionSerializer(serializers.Serializer):
    idx = serializers.IntegerField()
    slot = serializers.CharField()
    question = serializers.CharField()
    input = serializers.ChoiceField(choices=["text", "chips", "multi_chips", "options"])
    options = OptionSerializer(many=True)
    allow_custom = serializers.BooleanField()
    skippable = serializers.BooleanField()
    placeholder = serializers.CharField(allow_blank=True)
    is_followup = serializers.BooleanField()

    @staticmethod
    def build(turn: CardTurn) -> dict[str, Any]:
        spec = SLOTS_BY_KEY[turn.slot]
        return {
            "idx": turn.idx, "slot": turn.slot, "question": turn.question, "input": spec.input,
            "options": turn.options or [], "allow_custom": spec.allow_custom,
            "skippable": not spec.required, "placeholder": spec.placeholder,
            "is_followup": turn.is_followup,
        }


class CardSerializer(serializers.Serializer):
    key = serializers.ChoiceField(choices=list(CARD_KEYS))
    title = serializers.CharField()
    kind = serializers.ChoiceField(choices=["questions", "plan", "draft"])
    state = serializers.ChoiceField(choices=STATE_CHOICES)
    # Why the card is in its state, as a token: after_goal, after_reality, not_needed, tradeoffs,
    # after_plan, day:<n>, tier, opt_in, plan_failed, window_ending, draft_failed.
    reason = serializers.CharField(allow_blank=True)
    unlocks_in_days = serializers.IntegerField(allow_null=True)
    est_minutes = serializers.IntegerField()
    progress = serializers.FloatField()
    sections = serializers.ListField(child=serializers.CharField())
    question = CardQuestionSerializer(allow_null=True)

    @staticmethod
    def build(goal: Goal, card: Card, status: engine.CardStatus,
              turn: CardTurn | None = None) -> dict[str, Any]:
        spec = CARDS[card.key]
        path = services.current_version(goal).data["path"]
        progress = (engine.progress(card.key, path, card.slots) if spec.kind == "questions"
                    else (1.0 if card.state == "active" else 0.0))
        return {
            "key": card.key, "title": spec.title, "kind": spec.kind, "state": card.state,
            "reason": card.reason, "unlocks_in_days": status.unlocks_in_days,
            "est_minutes": spec.est_minutes, "progress": round(progress, 2),
            "sections": list(spec.sections),
            "question": CardQuestionSerializer.build(turn) if turn else None,
        }


class FirstTaskSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    title = serializers.CharField()
    detail = serializers.CharField()
    minutes = serializers.IntegerField()
    due_date = serializers.DateField()
    done = serializers.BooleanField()
    fallback = serializers.CharField(allow_null=True)
    fallback_minutes = serializers.IntegerField(allow_null=True)


class FeasibilitySerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["feasible", "stretch", "tradeoff"])
    effort_low_h = serializers.FloatField()
    effort_likely_h = serializers.FloatField()
    effort_high_h = serializers.FloatField()
    weekly_h = serializers.FloatField()
    weeks_left = serializers.FloatField()
    adherence = serializers.FloatField()
    coverage = serializers.FloatField()
    weeks_needed = serializers.FloatField(allow_null=True)
    weekly_h_needed = serializers.FloatField(allow_null=True)


class GoalSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    protocol_id = serializers.UUIDField()
    path = serializers.ChoiceField(choices=PATH_CHOICES)
    statement = serializers.CharField(allow_null=True)
    horizon = serializers.ChoiceField(choices=HORIZON_CHOICES)
    target_date = serializers.DateField()
    is_hypothesis = serializers.BooleanField()
    weekday_minutes = serializers.IntegerField()
    weekend_minutes = serializers.IntegerField()
    day = serializers.IntegerField(help_text="Days since the Seed; the Seed day is 0.")
    feasibility = FeasibilitySerializer(allow_null=True)
    first_task = FirstTaskSerializer(allow_null=True)
    cards = CardSerializer(many=True)

    @staticmethod
    def build(goal: Goal) -> dict[str, Any]:
        data = services.current_version(goal).data
        statuses = services.card_status(goal)
        cards = sorted(goal.cards.all(), key=lambda c: CARD_KEYS.index(c.key))
        calibration = services._latest_calibration(goal)
        feas = None
        if calibration is not None:
            f = calibration.feasibility
            feas = {"status": calibration.status, "effort_low_h": calibration.effort_low_h,
                    "effort_likely_h": calibration.effort_likely_h,
                    "effort_high_h": calibration.effort_high_h,
                    **{k: f.get(k) for k in ("weekly_h", "weeks_left", "adherence", "coverage",
                                             "weeks_needed", "weekly_h_needed")}}
        first = Task.objects.filter(protocol=goal.protocol, source=TaskSource.SEED).first()
        return {
            "id": goal.id, "protocol_id": goal.protocol_id, "path": data["path"],
            "statement": data.get("statement"), "horizon": data["horizon"],
            "target_date": data["target_date"], "is_hypothesis": data.get("is_hypothesis", False),
            "weekday_minutes": data["weekday_minutes"], "weekend_minutes": data["weekend_minutes"],
            "day": services.day_of(goal, clock.local_today(goal.user)),
            "feasibility": feas,
            "first_task": None if first is None else {
                "id": first.id, "title": first.title, "detail": first.detail,
                "minutes": first.minutes, "due_date": first.due_date,
                "done": first.done_at is not None, "fallback": first.fallback,
                "fallback_minutes": first.fallback_minutes,
            },
            "cards": [CardSerializer.build(goal, c, statuses[c.key], services.pending_turn(c))
                      for c in cards],
        }


class CardAnswerRequestSerializer(serializers.Serializer):
    turn_idx = serializers.IntegerField(
        min_value=0, help_text="The idx of the question being answered, so a stale screen "
                               "cannot answer a newer question.")
    text = serializers.CharField(max_length=1200, required=False, allow_blank=True)
    choices = serializers.ListField(child=serializers.CharField(max_length=200),
                                    required=False, max_length=12)
    skip = serializers.BooleanField(required=False, default=False)


class PresenceOptInSerializer(serializers.Serializer):
    opt_in = serializers.BooleanField()


class PlanMilestoneSerializer(serializers.Serializer):
    id = serializers.CharField()
    title = serializers.CharField()
    due_day = serializers.IntegerField()
    evidence = serializers.CharField()
    lead_measures = serializers.ListField(child=serializers.CharField())


class PlanSerializer(serializers.Serializer):
    version = serializers.IntegerField()
    window_start_day = serializers.IntegerField()
    window_end_day = serializers.IntegerField()
    target_day = serializers.IntegerField()
    milestones = PlanMilestoneSerializer(many=True)
    strategy = serializers.CharField()
    assumptions = serializers.ListField(child=serializers.CharField())
    created_at = serializers.DateTimeField()
