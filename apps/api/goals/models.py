"""Persistence for the goal engine (ADR 0010, "Storage").

The engine in this package is pure: it works on plain dicts. These tables are where its inputs
and outputs live between requests.

Encryption follows ADR 0005. Anything a user wrote, or that the model wrote about them, is
encrypted (`EncryptedTextField`, `EncryptedJSONField`). Ids, numbers, states and timestamps stay
plain so they can be queried, constrained and counted.

`Goal` hangs off the `Protocol` with a cascading one-to-one, so resetting the protocol or deleting
the account removes the goal and everything below it, with no extra cleanup code.
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils.timezone import now

from core.crypto import EncryptedJSONField, EncryptedTextField

from .schema import GOAL_MODEL_VERSION

USER = settings.AUTH_USER_MODEL

PLAN_SCHEMA_VERSION = 1


class Goal(models.Model):
    """One goal. It owns no content: the Goal Model lives in its append-only versions."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(USER, on_delete=models.CASCADE, related_name="goals")
    protocol = models.OneToOneField(
        "protocol.Protocol", on_delete=models.CASCADE, related_name="goal"
    )
    created_at = models.DateTimeField(default=now, editable=False)

    class Meta:
        indexes = [models.Index(fields=["user", "-created_at"])]


class GoalVersion(models.Model):
    """Append-only revisions of the Goal Model. The highest version per goal is current.

    `data` is a `GoalModelV1` dumped with `mode="json"` (dates as ISO strings).
    """

    goal = models.ForeignKey(Goal, on_delete=models.CASCADE, related_name="versions")
    version = models.PositiveIntegerField(default=1)
    schema_version = models.PositiveSmallIntegerField(default=GOAL_MODEL_VERSION)
    data = EncryptedJSONField()
    # What wrote this version, as a token: "seed", "card:goal", "tradeoff". Never user content.
    reason = models.CharField(max_length=32, blank=True)
    created_at = models.DateTimeField(default=now, editable=False)

    class Meta:
        ordering = ["version"]
        constraints = [
            models.UniqueConstraint(fields=["goal", "version"], name="uniq_goal_version"),
            models.CheckConstraint(condition=Q(version__gte=1), name="goal_version_positive"),
        ]


class CardState(models.TextChoices):
    """Kept in step with `goals.engine.CardState` by a test."""

    LOCKED = "locked"
    NEEDS_INPUT = "needs_input"
    CALIBRATING = "calibrating"
    ACTIVE = "active"
    NEEDS_REVIEW = "needs_review"


class Card(models.Model):
    """A server-side state machine. State is stored because cards never go back to locked once
    opened (`engine.next_state`), which cannot be derived from the facts alone.

    `key` is one of `goals.slots.CARD_KEYS`. It is validated in code, like `ProtocolSection.key`,
    so adding a card does not need a migration.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    goal = models.ForeignKey(Goal, on_delete=models.CASCADE, related_name="cards")
    key = models.CharField(max_length=16)
    state = models.CharField(max_length=16, choices=CardState.choices, default=CardState.LOCKED)
    # Why the card is in this state, as a token: after_goal, day:14, tier, plan_failed.
    reason = models.CharField(max_length=32, blank=True)
    # Engine slot state: {slot_key: {value, confidence, quote, source, followups, skipped}}.
    slots = EncryptedJSONField(default=dict)
    created_at = models.DateTimeField(default=now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["goal", "key"], name="uniq_card_key")]


class CardTurn(models.Model):
    """One question and, once given, the user's answer. The transcript the card replays."""

    card = models.ForeignKey(Card, on_delete=models.CASCADE, related_name="turns")
    idx = models.PositiveIntegerField()
    slot = models.CharField(max_length=32)
    is_followup = models.BooleanField(default=False)
    # Encrypted because the model may weave the user's own words into a question or its options.
    question = EncryptedTextField()
    options = EncryptedJSONField(null=True, blank=True)
    # An `engine.Answer` as JSON: {"text", "choices", "skip"}. Null until answered.
    answer = EncryptedJSONField(null=True, blank=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    # Blank when the question is static copy rather than model-phrased.
    prompt_version = models.CharField(max_length=16, blank=True)
    model = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(default=now, editable=False)

    class Meta:
        ordering = ["idx"]
        constraints = [
            models.UniqueConstraint(fields=["card", "idx"], name="uniq_card_turn_idx"),
            # At most one open question per card, even with two requests in flight.
            models.UniqueConstraint(
                fields=["card"], condition=Q(answered_at__isnull=True), name="uniq_pending_turn"
            ),
            # A turn is answered when it has both an answer and a time, and not otherwise.
            models.CheckConstraint(
                condition=Q(answer__isnull=True, answered_at__isnull=True)
                | Q(answer__isnull=False, answered_at__isnull=False),
                name="card_turn_answer_consistent",
            ),
        ]


class FeasibilityStatus(models.TextChoices):
    """Kept in step with `goals.feasibility.Status` by a test."""

    FEASIBLE = "feasible"
    STRETCH = "stretch"
    TRADEOFF = "tradeoff"


class Calibration(models.Model):
    """The effort estimate for one goal version, and the feasibility it gave at the time.

    Only the estimate costs a model call, so it is stored once per goal version. Feasibility is
    pure arithmetic and is recomputed as adherence moves; `feasibility` is the snapshot taken
    when the estimate was made (`Feasibility.as_dict()`, numbers only).
    """

    goal_version = models.OneToOneField(
        GoalVersion, on_delete=models.CASCADE, related_name="calibration"
    )
    effort_low_h = models.FloatField()
    effort_likely_h = models.FloatField()
    effort_high_h = models.FloatField()
    status = models.CharField(max_length=12, choices=FeasibilityStatus.choices)
    feasibility = models.JSONField(default=dict)
    prompt_version = models.CharField(max_length=16, blank=True)
    model = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(default=now, editable=False)

    class Meta:
        constraints = [
            # The service normalises a model's estimate before saving; this is the last guard.
            models.CheckConstraint(
                condition=Q(effort_low_h__gt=0)
                & Q(effort_likely_h__gte=F("effort_low_h"))
                & Q(effort_high_h__gte=F("effort_likely_h")),
                name="calibration_effort_ordered",
            )
        ]


class PlanVersion(models.Model):
    """Append-only, valid plans. The highest version per goal is current.

    Only plans that passed validation are stored. A build that fails twice is recorded on the
    plan `Card` (state `needs_review`, reason `plan_failed`), so no row ever holds a rejected
    plan or the content its errors quote.
    """

    goal = models.ForeignKey(Goal, on_delete=models.CASCADE, related_name="plans")
    version = models.PositiveIntegerField(default=1)
    schema_version = models.PositiveSmallIntegerField(default=PLAN_SCHEMA_VERSION)
    # The Goal Model this plan was built from.
    goal_version = models.ForeignKey(
        GoalVersion, on_delete=models.CASCADE, related_name="plans"
    )
    # First day of the two-week task window. 1 for the first plan; later rebuilds move it on.
    window_start_day = models.PositiveSmallIntegerField(default=1)
    # A `PlanV1` dumped with `mode="json"`.
    plan = EncryptedJSONField()
    # Model calls it took: 1, or 2 when the first answer needed the structured retry.
    attempts = models.PositiveSmallIntegerField(default=1)
    prompt_version = models.CharField(max_length=16, blank=True)
    model = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(default=now, editable=False)

    class Meta:
        ordering = ["version"]
        constraints = [
            models.UniqueConstraint(fields=["goal", "version"], name="uniq_plan_version"),
            models.CheckConstraint(condition=Q(version__gte=1), name="plan_version_positive"),
            models.CheckConstraint(
                condition=Q(window_start_day__gte=1), name="plan_window_start_positive"
            ),
            models.CheckConstraint(condition=Q(attempts__gte=1), name="plan_attempts_positive"),
        ]
