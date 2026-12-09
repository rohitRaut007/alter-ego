"""Adapter for Google's Gemini models, through the official `google-genai` SDK.

Vendor types stop here.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx2
from google import genai
from google.genai import errors, types

from ..base import (
    LLMOutputError,
    LLMProviderError,
    LLMRefused,
    LLMResult,
    LLMUnavailable,
    TextStream,
    Usage,
    error_for_status,
)
from ..config import LLMConfig
from ..jsonutil import extract_json, payload_text, system_with_json_rule
from ..registry import ProviderSpec

_MODEL_ID_MAX = 64  # the width of the usage log column
# Finish reasons where the provider withheld the answer rather than ran out of room.
_WITHHELD = {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "RECITATION", "IMAGE_SAFETY"}
_THINKING_LEVEL = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH"}


@contextmanager
def _mapped(provider: str):
    """Turn the SDK's exceptions into the layer's own. Bodies are dropped: they may echo input."""
    try:
        yield
    except errors.APIError as exc:
        if isinstance(exc.code, int):
            raise error_for_status(provider, exc.code) from None
        raise LLMProviderError(provider, "the request failed") from None
    except httpx2.TimeoutException:
        raise LLMUnavailable(provider, "the request timed out", retryable=True) from None
    except httpx2.TransportError:
        raise LLMUnavailable(provider, "could not reach the provider", retryable=True) from None


def _usage(raw: Any) -> Usage | None:
    """Gemini counts reasoning ("thoughts") apart from the answer; it is billed as output."""
    if raw is None:
        return None
    return Usage(
        raw.prompt_token_count or 0,
        (raw.candidates_token_count or 0) + (raw.thoughts_token_count or 0),
        raw.cached_content_token_count or 0,
    )


def _finish_name(response: Any) -> str:
    candidates = response.candidates or []
    reason = candidates[0].finish_reason if candidates else None
    return reason.name if reason is not None else "STOP"


def _check_withheld(response: Any) -> None:
    feedback = response.prompt_feedback
    if feedback is not None and feedback.block_reason is not None:
        raise LLMRefused("The provider declined to answer.")
    if _finish_name(response) in _WITHHELD:
        raise LLMRefused("The provider declined to answer.")


class GeminiClient:
    provider = "gemini"

    def __init__(self, *, config: LLMConfig, sdk: genai.Client) -> None:
        self.config = config
        self.sdk = sdk

    def _config(self, *, system: str, max_output_tokens: int, json_mode: bool):
        thinking = None
        if self.config.reasoning_effort:
            thinking = types.ThinkingConfig(
                thinking_level=_THINKING_LEVEL[self.config.reasoning_effort]
            )
        return types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=max_output_tokens + self.config.output_headroom_tokens,
            response_mime_type="application/json" if json_mode else None,
            thinking_config=thinking,
        )

    def complete_json(
        self, *, task: str, tier: str, prompt_version: str, system: str,
        payload: dict[str, Any], max_output_tokens: int,
    ) -> LLMResult:
        model = self.config.model_for(tier)
        config = self._config(
            system=system_with_json_rule(system), max_output_tokens=max_output_tokens,
            json_mode=True,
        )
        with _mapped(self.provider):
            response = self.sdk.models.generate_content(
                model=model, contents=payload_text(payload), config=config
            )
        _check_withheld(response)
        if _finish_name(response) == "MAX_TOKENS":
            raise LLMOutputError(
                "The answer hit the output limit. Raise the task budget or "
                "LLM_OUTPUT_HEADROOM_TOKENS."
            )
        data = extract_json(response.text or "")
        usage = _usage(response.usage_metadata) or Usage(0, 0)
        return LLMResult(
            data=data,
            model=(response.model_version or model)[:_MODEL_ID_MAX],
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens,
        )

    def stream_text(
        self, *, task: str, tier: str, prompt_version: str, system: str,
        payload: dict[str, Any], max_output_tokens: int,
    ) -> Iterator[str]:
        model = self.config.model_for(tier)
        config = self._config(system=system, max_output_tokens=max_output_tokens, json_mode=False)
        stream = TextStream(model[:_MODEL_ID_MAX])

        def chunks() -> Iterator[str]:
            last = None
            with _mapped(self.provider):
                for chunk in self.sdk.models.generate_content_stream(
                    model=model, contents=payload_text(payload), config=config
                ):
                    last = chunk
                    if chunk.usage_metadata is not None:
                        stream.usage = _usage(chunk.usage_metadata)
                    if chunk.text:
                        yield chunk.text
            if last is not None:
                _check_withheld(last)

        return stream.bind(chunks())


def create(config: LLMConfig, spec: ProviderSpec) -> GeminiClient:
    sdk = genai.Client(
        api_key=config.api_key,
        http_options=types.HttpOptions(
            base_url=config.base_url or spec.default_base_url or None,
            timeout=int(config.timeout_seconds * 1000),  # the SDK takes milliseconds
            retry_options=types.HttpRetryOptions(attempts=config.max_retries + 1),
        ),
    )
    return GeminiClient(config=config, sdk=sdk)
