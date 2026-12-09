"""Adapter for every provider that speaks the OpenAI chat-completions protocol.

OpenAI, Groq and any other compatible server share this one class; they differ only by base URL
and the few quirks recorded in the registry's `options`. Vendor types and exceptions stop here.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import openai
from openai import OpenAI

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
    except openai.APITimeoutError:
        raise LLMUnavailable(provider, "the request timed out", retryable=True) from None
    except openai.APIConnectionError:
        raise LLMUnavailable(provider, "could not reach the provider", retryable=True) from None
    except openai.APIStatusError as exc:
        request_id = getattr(exc, "request_id", None)
        raise error_for_status(provider, exc.status_code, request_id) from None


def _usage(raw: Any) -> Usage | None:
    if raw is None:
        return None
    details = getattr(raw, "prompt_tokens_details", None)
    cached = (getattr(details, "cached_tokens", 0) or 0) if details is not None else 0
    return Usage(raw.prompt_tokens or 0, raw.completion_tokens or 0, cached)


class OpenAICompatClient:
    def __init__(self, *, config: LLMConfig, spec: ProviderSpec, sdk: OpenAI) -> None:
        self.provider = spec.name
        self.config = config
        self.sdk = sdk
        self.token_param: str = spec.options.get("token_param", "max_completion_tokens")
        self.stream_usage: bool = bool(spec.options.get("stream_usage", False))

    def _request(
        self, *, tier: str, system: str, payload: dict[str, Any], max_output_tokens: int
    ) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": self.config.model_for(tier),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": payload_text(payload)},
            ],
            self.token_param: max_output_tokens + self.config.output_headroom_tokens,
        }
        if self.config.reasoning_effort:
            request["reasoning_effort"] = self.config.reasoning_effort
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
            response = self.sdk.chat.completions.create(
                **request, response_format={"type": "json_object"}
            )
        if not response.choices:
            raise LLMOutputError("The provider returned no answer.")
        choice = response.choices[0]
        if getattr(choice.message, "refusal", None) or choice.finish_reason == "content_filter":
            raise LLMRefused("The provider declined to answer.")
        if choice.finish_reason == "length":
            raise LLMOutputError(
                "The answer hit the output limit. Raise the task budget or "
                "LLM_OUTPUT_HEADROOM_TOKENS."
            )
        data = extract_json(choice.message.content or "")
        usage = _usage(response.usage) or Usage(0, 0)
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
        extra: dict[str, Any] = {"stream": True}
        if self.stream_usage:
            extra["stream_options"] = {"include_usage": True}

        def chunks() -> Iterator[str]:
            with _mapped(self.provider):
                raw = self.sdk.chat.completions.create(**request, **extra)
                try:
                    for chunk in raw:
                        if chunk.usage is not None:
                            stream.usage = _usage(chunk.usage)
                        if chunk.choices and chunk.choices[0].delta.content:
                            yield chunk.choices[0].delta.content
                finally:
                    raw.close()

        return stream.bind(chunks())


def create(config: LLMConfig, spec: ProviderSpec) -> OpenAICompatClient:
    sdk = OpenAI(
        api_key=config.api_key,
        base_url=config.base_url or spec.default_base_url or None,
        timeout=config.timeout_seconds,
        max_retries=config.max_retries,
    )
    return OpenAICompatClient(config=config, spec=spec, sdk=sdk)
