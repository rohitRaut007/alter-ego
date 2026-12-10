"""Seed, cards and plan endpoints (ADR 0010). Thin: all logic lives in `goals.services`."""

from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from billing.permissions import HasFeature

from . import services
from .engine import Answer, AnswerError
from .models import Card
from .plan_validation import PlanContext
from .serializers import (
    CardAnswerRequestSerializer,
    CardSerializer,
    GoalSerializer,
    PlanSerializer,
    PresenceOptInSerializer,
    SeedRequestSerializer,
)
from .slots import CARD_KEYS

PERMISSIONS = [IsAuthenticated, HasFeature("protocol")]


def _goal(request):
    try:
        return services.current_goal(request.user)
    except services.NoGoal:
        raise NotFound("Set your goal first.", code="no_goal") from None


def _card(goal, key: str) -> Card:
    if key not in CARD_KEYS:
        raise NotFound("Unknown card.")
    return Card.objects.get(goal=goal, key=key)


def _card_body(goal, key: str, open_question: bool = True) -> dict:
    card = _card(goal, key)
    turn = services.open_question(goal, card) if open_question else services.pending_turn(card)
    card.refresh_from_db()
    return CardSerializer(CardSerializer.build(goal, card, services.card_status(goal)[key],
                                               turn)).data


def _conflict(message: str) -> Response:
    return Response({"detail": message}, status=status.HTTP_409_CONFLICT)


class SeedView(APIView):
    permission_classes = PERMISSIONS

    @extend_schema(request=SeedRequestSerializer, responses={201: GoalSerializer})
    def post(self, request):
        """The four Seed answers: creates the goal, a building protocol, the sprint, a first task
        of ten minutes or less, and every card."""
        ser = SeedRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        v = ser.validated_data
        try:
            goal = services.create_goal_from_seed(
                request.user, path=v["path"], statement=v.get("statement") or None,
                direction=v.get("direction") or None, feeling=v.get("feeling"),
                horizon=v["horizon"], target_date=v.get("target_date"),
                weekday_minutes=v["weekday_minutes"], weekend_minutes=v["weekend_minutes"],
                first_task_when=v["first_task_when"],
            )
        except services.GoalError as exc:
            return _conflict(str(exc))
        return Response(GoalSerializer(GoalSerializer.build(goal)).data,
                        status=status.HTTP_201_CREATED)


class GoalCurrentView(APIView):
    permission_classes = PERMISSIONS

    @extend_schema(responses={200: GoalSerializer})
    def get(self, request):
        """The goal and every card. Runs any work the cards are waiting on (drafts due today)."""
        goal = _goal(request)
        services.advance(goal)
        return Response(GoalSerializer(GoalSerializer.build(goal)).data)


class CardView(APIView):
    permission_classes = PERMISSIONS

    @extend_schema(responses={200: CardSerializer})
    def get(self, request, key: str):
        """One card, with its open question (asked now if none is open)."""
        goal = _goal(request)
        try:
            return Response(_card_body(goal, key))
        except services.GoalError as exc:
            return _conflict(str(exc))


class CardAnswerView(APIView):
    permission_classes = PERMISSIONS

    @extend_schema(request=CardAnswerRequestSerializer, responses={200: CardSerializer})
    def post(self, request, key: str):
        """Answer the card's open question. Returns the card with its next question, if any."""
        goal = _goal(request)
        _card(goal, key)
        ser = CardAnswerRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        v = ser.validated_data
        answer = Answer(text=v.get("text") or None, choices=tuple(v.get("choices") or ()),
                        skip=v.get("skip", False))
        try:
            services.answer_card(goal, key, answer, turn_idx=v["turn_idx"])
            return Response(_card_body(goal, key))
        except AnswerError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except services.GoalError as exc:
            return _conflict(str(exc))


class CardRetryView(APIView):
    permission_classes = PERMISSIONS

    @extend_schema(request=None, responses={200: CardSerializer})
    def post(self, request, key: str):
        """Retry a card in `needs_review`: rebuild a failed plan or draft, or plan the next two
        weeks when the window is ending."""
        goal = _goal(request)
        _card(goal, key)
        try:
            services.retry(goal, key)
        except services.GoalError as exc:
            return _conflict(str(exc))
        return Response(_card_body(goal, key, open_question=False))


class PresenceOptInView(APIView):
    permission_classes = PERMISSIONS

    @extend_schema(request=PresenceOptInSerializer, responses={200: CardSerializer})
    def post(self, request):
        """Opt in to (or out of) the Presence card before its day-30 unlock (Full tier)."""
        goal = _goal(request)
        ser = PresenceOptInSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        services.set_presence_opt_in(goal, ser.validated_data["opt_in"])
        services.advance(goal)
        return Response(_card_body(goal, "presence", open_question=False))


class PlanView(APIView):
    permission_classes = PERMISSIONS

    @extend_schema(responses={200: PlanSerializer})
    def get(self, request):
        """The current plan: milestones to the target date and the two-week task window."""
        goal = _goal(request)
        plan = services._latest_plan(goal)
        if plan is None:
            raise NotFound("The plan has not been built yet.", code="no_plan")
        data = plan.goal_version.data
        ctx: PlanContext = services.plan_context(goal, data, plan.window_start_day)
        body = plan.plan
        return Response(PlanSerializer({
            "version": plan.version, "window_start_day": plan.window_start_day,
            "window_end_day": ctx.window_end_day, "target_day": ctx.target_day,
            "milestones": body["milestones"], "strategy": body["strategy"],
            "assumptions": body.get("assumptions", []), "created_at": plan.created_at,
        }).data)
