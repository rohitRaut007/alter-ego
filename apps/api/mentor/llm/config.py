"""Provider-neutral LLM configuration. Switching provider means changing these values, not code."""

from dataclasses import dataclass

from .base import TIERS, LLMConfigError

REASONING_EFFORTS = ("low", "medium", "high")


@dataclass(frozen=True)
class LLMConfig:
    """Everything an adapter needs. Frozen and hashable, so a built client can be cached by it.

    `models` is a tuple of (tier, model id) pairs so the whole object stays hashable.
    """

    provider: str
    api_key: str
    models: tuple[tuple[str, str], ...]
    base_url: str = ""
    timeout_seconds: float = 60.0
    max_retries: int = 2
    # "low", "medium" or "high" to bound how hard a reasoning model thinks; empty leaves the
    # provider's default. Only meaningful for models that reason.
    reasoning_effort: str = ""
    # Extra output tokens added to every request. Models that count their internal reasoning
    # against the output limit need room for it, or the answer is cut off.
    output_headroom_tokens: int = 0

    def model_for(self, tier: str) -> str:
        for name, model in self.models:
            if name == tier:
                return model
        raise LLMConfigError(f"No model is configured for the {tier!r} tier.")

    def __repr__(self) -> str:  # never print the key
        return (
            f"LLMConfig(provider={self.provider!r}, models={dict(self.models)!r}, "
            f"base_url={self.base_url!r})"
        )


def models_for(fast: str, strong: str) -> tuple[tuple[str, str], ...]:
    pairs = dict(fast=fast, strong=strong)
    return tuple((tier, pairs[tier]) for tier in TIERS)
