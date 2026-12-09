"""Which providers exist and how to build a client for one.

Adding a provider that speaks the OpenAI chat-completions protocol is one entry in `PROVIDERS`.
Adding a provider with its own protocol is one adapter module in `providers/` that exposes
`create(config, spec)`, plus one entry in `FAMILIES` and one in `PROVIDERS`. Nothing else changes.

This module imports no Django and no vendor SDK, so `config/env.py` can use it to validate settings
at startup. An adapter, and so its SDK, is imported only when that provider is selected.
"""

import importlib
from dataclasses import dataclass, field
from typing import Any

from .base import LLMClient, LLMConfigError
from .config import LLMConfig


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    family: str
    # Used when LLM_BASE_URL is empty. Always set for a named provider, so a stray vendor variable
    # in the environment (OPENAI_BASE_URL and the like) cannot redirect traffic.
    default_base_url: str = ""
    requires_base_url: bool = False
    # Quirks of this provider within its family, read by the family's adapter.
    options: dict[str, Any] = field(default_factory=dict)


# family -> (adapter module, pip package that module needs)
FAMILIES: dict[str, tuple[str, str]] = {
    "openai_compat": ("mentor.llm.providers.openai_compat", "openai"),
    "anthropic": ("mentor.llm.providers.claude", "anthropic"),
    "gemini": ("mentor.llm.providers.gemini", "google-genai"),
}

PROVIDERS: dict[str, ProviderSpec] = {
    "openai": ProviderSpec(
        "openai", "openai_compat", default_base_url="https://api.openai.com/v1",
        options={"token_param": "max_completion_tokens", "stream_usage": True},
    ),
    # Groq documents max_completion_tokens and JSON mode. Whether it accepts
    # stream_options.include_usage is unconfirmed, so streamed usage is estimated for it.
    "groq": ProviderSpec(
        "groq", "openai_compat", default_base_url="https://api.groq.com/openai/v1",
        options={"token_param": "max_completion_tokens", "stream_usage": False},
    ),
    # Any other server that speaks the OpenAI chat-completions protocol, selected with
    # LLM_BASE_URL. max_tokens is the spelling every such server understands.
    "openai_compatible": ProviderSpec(
        "openai_compatible", "openai_compat", requires_base_url=True,
        options={"token_param": "max_tokens", "stream_usage": False},
    ),
    "anthropic": ProviderSpec(
        "anthropic", "anthropic", default_base_url="https://api.anthropic.com"
    ),
    "gemini": ProviderSpec(
        "gemini", "gemini", default_base_url="https://generativelanguage.googleapis.com/"
    ),
}

# "fake" is the deterministic stand-in for tests, local development and CI.
PROVIDER_NAMES: tuple[str, ...] = ("fake", *PROVIDERS)


def build_client(config: LLMConfig) -> LLMClient:
    """A client for the configured provider. Imports that provider's SDK, and only that one."""
    spec = PROVIDERS.get(config.provider)
    if spec is None:
        raise LLMConfigError(
            f"LLM_PROVIDER={config.provider!r} is not one of {', '.join(PROVIDER_NAMES)}."
        )
    if spec.requires_base_url and not config.base_url:
        raise LLMConfigError(f"LLM_PROVIDER={spec.name!r} needs LLM_BASE_URL.")
    module_path, package = FAMILIES[spec.family]
    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        raise LLMConfigError(
            f"LLM_PROVIDER={spec.name!r} needs the {package!r} package: pip install {package}"
        ) from exc
    return module.create(config, spec)
