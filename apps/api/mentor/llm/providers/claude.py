"""Adapter for Anthropic's Claude models, through the official SDK. Vendor types stop here."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import anthropic
from anthropic import Anthropic

from ..base import (
    LLMOutputError,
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


@contextmanager
def _mapped(provider: str):
    """Turn the SDK's exceptions into the layer's own. Bodies are dropped: they may echo input."""
    try:
        yield
    except anthropic.APITimeoutError:
        raise LLMUnavailable(provider, "the request timed out", retryable=True) from None
    except anthropic.APIConnectionError:
        raise LLMUnavailable(provider, "could not reach the provider", retryable=True) from None
    except anthropic.APIStatusError as exc:
        request_id = getattr(exc, "request_id", None)
        raise error_for_status(provider, exc.status_code, request_id) from None


def _usage(raw: Any) -> Usage:
    """Anthropic reports uncached input apart from cache reads and writes; the layer wants all of
    it as `input_tokens` and the cache-served part as `cached_tokens`."""
    read = getattr(raw, "cache_read_input_tokens", 0) or 0
    written = getattr(raw, "cache_creation_input_tokens", 0) or 0
    return Usage((raw.input_tokens or 0) + read + written, raw.output_tokens or 0, read)


def _check_stop(stop_reason: str | None) -> None:
    if stop_reason == "refusal":
        raise LLMRefused("The provider declined to answer.")
    if stop_reason in ("max_tokens", "model_context_window_exceeded"):
        raise LLMOutputError(
            "The answer hit the output limit. Raise the task budget or "
            "LLM_OUTPUT_HEADROOM_TOKENS."
        )


class ClaudeClient:
    provider = "anthropic"

    def __init__(self, *, config: LLMConfig, sdk: Anthropic) -> None:
        self.config = config
        self.sdk = sdk

    def _request(
        self, *, tier: str, system: str, payload: dict[str, Any], max_output_tokens: int
    ) -> dict[str, Any]:
        # No sampling parameters (current models reject them) and no prefill: JSON comes from the
        # instruction in the system prompt. Thinking is left at the model's default.
        request: dict[str, Any] = {
            "model": self.config.model_for(tier),
            "max_tokens": max_output_tokens + self.config.output_headroom_tokens,
            # The system prompt is the stable prefix of every request for a task: let it cache.
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": payload_text(payload)}],
        }
        if self.config.reasoning_effort:
            request["output_config"] = {"effort": self.config.reasoning_effort}
        return request

    def complete_json(
        self, *, task: str, tier: str, prompt_version: str, system: str,
        payload: dict[str, Any], max_output_tokens: int,
    ) -> LLMResult:
        request = self._request(
            tier=tier, system=system_with_json_rule(system), payload=payload,
            max_output_tokens=max_output_tokens,
        )
        with _mapped(self.provider):
            response = self.sdk.messages.create(**request)
        _check_stop(response.stop_reason)
        text = "".join(block.text for block in response.content if block.type == "text")
        data = extract_json(text)
        usage = _usage(response.usage)
        return LLMResult(
            data=data,
            model=(response.model or request["model"])[:_MODEL_ID_MAX],
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens,
        )

    def stream_text(
        self, *, task: str, tier: str, prompt_version: str, system: str,
        payload: dict[str, Any], max_output_tokens: int,
    ) -> Iterator[str]:
        request = self._request(
            tier=tier, system=system, payload=payload, max_output_tokens=max_output_tokens
        )
        stream = TextStream(request["model"][:_MODEL_ID_MAX])

        def chunks() -> Iterator[str]:
            with _mapped(self.provider):
                with self.sdk.messages.stream(**request) as events:
                    yield from events.text_stream
                    final = events.get_final_message()
            stream.usage = _usage(final.usage)
            if final.stop_reason == "refusal":
                raise LLMRefused("The provider declined to answer.")

        return stream.bind(chunks())


def create(config: LLMConfig, spec: ProviderSpec) -> ClaudeClient:
    sdk = Anthropic(
        api_key=config.api_key,
        base_url=config.base_url or spec.default_base_url or None,
        timeout=config.timeout_seconds,
        max_retries=config.max_retries,
    )
    return ClaudeClient(config=config, sdk=sdk)
