"""The only interface the rest of the codebase uses to talk to a model provider.

Callers see `LLMService`; the service sees an `LLMClient`; a client is one adapter per provider
family (see `registry.py`). Nothing a vendor SDK defines (types, exceptions, parameters) crosses
this boundary, which is what keeps a provider switch down to configuration.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal, Protocol

# A task asks for a tier, never for a model. Configuration maps a tier to a model id.
Tier = Literal["fast", "strong"]
TIERS: tuple[Tier, ...] = ("fast", "strong")


class LLMError(Exception):
    """Base class for everything the LLM layer raises.

    Messages never carry prompt or response content, or credentials.
    """


class LLMConfigError(LLMError):
    """The provider is not configured, or its SDK is not installed."""


class BudgetExceeded(LLMError):
    """The assembled request is larger than the task's token budget."""


class LLMOutputError(LLMError):
    """The provider returned something that is not usable: not JSON, or cut off at the limit."""


class LLMRefused(LLMError):
    """The provider declined to answer (a safety stop). Retrying the same request will not help."""


class LLMProviderError(LLMError):
    """The provider call failed. `status` is the HTTP status when there was one."""

    def __init__(
        self, provider: str, message: str, *, status: int | None = None, retryable: bool = False
    ) -> None:
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.status = status
        self.retryable = retryable


class LLMAuthError(LLMProviderError):
    """Credentials, permission or billing: needs a person, so it is never retried."""


class LLMRateLimited(LLMProviderError):
    """Still rate limited after the SDK's own retries."""


class LLMUnavailable(LLMProviderError):
    """The provider is down, overloaded or unreachable, or the call timed out."""


def error_for_status(provider: str, status: int, request_id: str | None = None) -> LLMProviderError:
    """The same failure means the same thing whichever provider raised it."""
    tail = f" (request {request_id})" if request_id else ""
    message = f"HTTP {status}{tail}"
    if status in (401, 402, 403):
        return LLMAuthError(provider, message, status=status)
    if status == 429:
        return LLMRateLimited(provider, message, status=status, retryable=True)
    if status in (408, 409) or status >= 500:
        return LLMUnavailable(provider, message, status=status, retryable=True)
    return LLMProviderError(provider, message, status=status)


@dataclass(frozen=True)
class Usage:
    """Token counts. `input_tokens` is every prompt token; `cached_tokens` is the part of it that
    the provider served from its prompt cache."""

    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0


@dataclass(frozen=True)
class LLMResult:
    data: dict[str, Any]
    model: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0


class TextStream:
    """Text chunks from a provider. Once exhausted, `usage` holds the provider's own token counts
    when it reports them, so the service can log what was billed rather than an estimate."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.usage: Usage | None = None
        self._source: Iterator[str] | None = None

    def bind(self, source: Iterator[str]) -> "TextStream":
        self._source = source
        return self

    def __iter__(self) -> "TextStream":
        return self

    def __next__(self) -> str:
        if self._source is None:
            raise StopIteration
        return next(self._source)


class LLMClient(Protocol):
    """A provider adapter. Anthropic, Gemini, an OpenAI-compatible endpoint, the fake, or any
    future backend. `tier` selects the model; the adapter owns every provider-specific detail."""

    def complete_json(
        self,
        *,
        task: str,
        tier: str,
        prompt_version: str,
        system: str,
        payload: dict[str, Any],
        max_output_tokens: int,
    ) -> LLMResult: ...

    def stream_text(
        self,
        *,
        task: str,
        tier: str,
        prompt_version: str,
        system: str,
        payload: dict[str, Any],
        max_output_tokens: int,
    ) -> "Iterator[str]": ...
