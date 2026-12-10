import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from .base import BudgetExceeded, LLMClient, LLMConfigError, LLMError, LLMResult, Tier
from .config import LLMConfig, models_for
from .registry import build_client

log = logging.getLogger("mentor.llm")

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

# (max input tokens, max output tokens). Estimated, not billed, so keep generous.
TASK_BUDGETS: dict[str, tuple[int, int]] = {
    "interview_turn": (12_000, 700),
    "protocol_section": (16_000, 4_000),
    "protocol_section_revise": (16_000, 4_000),
    "mentor_reply": (16_000, 1_200),
    "memory_extract": (6_000, 600),
    "thread_summary": (8_000, 500),
    "proactive_nudge": (4_000, 300),
    "weekly_challenges": (6_000, 900),
    "knowledge_advisor": (12_000, 1_200),
    # Goal engine (ADR 0010)
    "card_turn": (6_000, 800),
    "first_task": (4_000, 400),
    "goal_options": (4_000, 700),
    "effort_estimate": (6_000, 600),
    "tradeoff_options": (5_000, 700),
    "plan_build": (16_000, 6_000),
    "section_draft": (16_000, 4_000),
}

# Current prompt version per task. Stored with every protocol and mentor message.
PROMPT_VERSIONS: dict[str, str] = {
    "interview_turn": "v1",
    "protocol_section": "v1",
    "protocol_section_revise": "v1",
    "mentor_reply": "v1",
    "memory_extract": "v1",
    "thread_summary": "v1",
    "proactive_nudge": "v1",
    "weekly_challenges": "v1",
    "knowledge_advisor": "v1",
    "card_turn": "v1",
    "first_task": "v1",
    "goal_options": "v1",
    "effort_estimate": "v1",
    "tradeoff_options": "v1",
    "plan_build": "v1",
    "section_draft": "v1",
}


# Which model class a task needs. Configuration maps a tier to a model id (LLM_MODEL_FAST,
# LLM_MODEL_STRONG), so a task never names a model and a provider switch never edits this table.
# Starting assumptions: strong where the answer is long, structured or the product itself;
# fast where it is short, per-turn or latency sensitive. Tune against real output.
TASK_TIERS: dict[str, Tier] = {
    "interview_turn": "fast",
    "protocol_section": "strong",
    "protocol_section_revise": "strong",
    "mentor_reply": "strong",
    "memory_extract": "fast",
    "thread_summary": "fast",
    "proactive_nudge": "fast",
    "weekly_challenges": "fast",
    "knowledge_advisor": "fast",
    "card_turn": "fast",
    "first_task": "fast",
    "goal_options": "fast",
    "effort_estimate": "strong",
    "tradeoff_options": "fast",
    "plan_build": "strong",
    "section_draft": "strong",
}


@lru_cache(maxsize=None)
def load_prompt(task: str, version: str) -> str:
    path = PROMPTS_DIR / task / f"{version}.md"
    return path.read_text(encoding="utf-8")


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


@dataclass(frozen=True)
class RunResult:
    data: dict[str, Any]
    model: str
    prompt_version: str


class LLMService:
    """Versioned prompts, budgets, tiers and per-user cost logging around a provider client."""

    def __init__(self, client: LLMClient) -> None:
        self.client = client

    def _prepare(self, task: str, payload: dict[str, Any]) -> tuple[str, str, int, int]:
        """The prompt, its version, the output budget and the estimated input size. Enforces the
        input budget before any call, so an oversized request never reaches the provider."""
        version = PROMPT_VERSIONS[task]
        system = load_prompt(task, version)
        max_in, max_out = TASK_BUDGETS[task]
        estimated = estimate_tokens(system) + estimate_tokens(json.dumps(payload))
        if estimated > max_in:
            raise BudgetExceeded(f"{task}: ~{estimated} input tokens exceeds budget {max_in}")
        return system, version, max_out, estimated

    @staticmethod
    def _log_failure(task: str, tier: str, exc: LLMError) -> None:
        # Class and status only. Neither the prompt nor the provider's reply is ever logged.
        log.warning(
            "llm call failed",
            extra={"event": "llm.failed", "task": task, "tier": tier,
                   "error": type(exc).__name__, "status": getattr(exc, "status", None)},
        )

    def run_json(self, *, user, task: str, payload: dict[str, Any]) -> RunResult:
        from mentor.models import LLMUsage

        tier = TASK_TIERS[task]
        system, version, max_out, _ = self._prepare(task, payload)
        try:
            result: LLMResult = self.client.complete_json(
                task=task,
                tier=tier,
                prompt_version=version,
                system=system,
                payload=payload,
                max_output_tokens=max_out,
            )
        except LLMError as exc:
            self._log_failure(task, tier, exc)
            raise
        LLMUsage.objects.create(
            user=user,
            task=task,
            model=result.model,
            prompt_version=version,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cached_tokens=result.cached_tokens,
        )
        return RunResult(data=result.data, model=result.model, prompt_version=version)

    def stream_text(self, *, user, task: str, payload: dict[str, Any]):
        """Yield text chunks for a task, then log usage. Budget is enforced before the call.

        Usage is what the provider reported when the stream carries it, else an estimate.
        """
        from mentor.models import LLMUsage

        tier = TASK_TIERS[task]
        system, version, max_out, estimated = self._prepare(task, payload)
        stream = self.client.stream_text(
            task=task, tier=tier, prompt_version=version, system=system, payload=payload,
            max_output_tokens=max_out,
        )
        produced = 0
        try:
            for chunk in stream:
                produced += len(chunk)
                yield chunk
        except LLMError as exc:
            self._log_failure(task, tier, exc)
            raise
        reported = getattr(stream, "usage", None)
        LLMUsage.objects.create(
            user=user,
            task=task,
            model=getattr(stream, "model", None) or getattr(self.client, "model_name", "unknown"),
            prompt_version=version,
            input_tokens=reported.input_tokens if reported else estimated,
            output_tokens=reported.output_tokens if reported else max(1, produced // 4),
            cached_tokens=reported.cached_tokens if reported else 0,
        )


def _config_from_settings() -> LLMConfig:
    return LLMConfig(
        provider=settings.LLM_PROVIDER,
        api_key=settings.LLM_API_KEY,
        models=models_for(settings.LLM_MODEL_FAST, settings.LLM_MODEL_STRONG),
        base_url=settings.LLM_BASE_URL,
        timeout_seconds=settings.LLM_TIMEOUT_SECONDS,
        max_retries=settings.LLM_MAX_RETRIES,
        reasoning_effort=settings.LLM_REASONING_EFFORT,
        output_headroom_tokens=settings.LLM_OUTPUT_HEADROOM_TOKENS,
    )


@lru_cache(maxsize=4)
def _client_for(config: LLMConfig) -> LLMClient:
    """One SDK client per configuration, so requests share a connection pool instead of opening
    a new one each time. Keyed by the config, so changed settings build a new client."""
    return build_client(config)


def get_llm_service() -> LLMService:
    if settings.LLM_PROVIDER == "fake":
        from .fake import FakeLLM

        return LLMService(FakeLLM(delay_ms=settings.FAKE_LLM_DELAY_MS))
    try:
        return LLMService(_client_for(_config_from_settings()))
    except LLMConfigError as exc:
        raise ImproperlyConfigured(str(exc)) from exc
