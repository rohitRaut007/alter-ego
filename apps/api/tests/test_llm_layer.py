"""The LLM layer around the adapters: configuration, the registry, the service, and the boundary
that keeps vendor SDKs inside `mentor/llm/providers`. Adapters are covered in
test_llm_providers.py."""

import logging
import re
import subprocess
import sys
from pathlib import Path

import pydantic
import pytest
from django.core.exceptions import ImproperlyConfigured

from config.env import Env
from mentor.llm import registry, service
from mentor.llm.base import (
    TIERS,
    BudgetExceeded,
    LLMConfigError,
    LLMOutputError,
    LLMResult,
    LLMUnavailable,
    TextStream,
    Usage,
)
from mentor.llm.config import LLMConfig, models_for
from mentor.llm.fake import FakeLLM
from mentor.llm.jsonutil import extract_json
from mentor.llm.registry import PROVIDER_NAMES, PROVIDERS, build_client
from mentor.models import LLMUsage

API_DIR = Path(__file__).resolve().parents[1]
ENCRYPTION_KEYS = "test:MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


# --- tolerant JSON ------------------------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ('{"a": 1}', {"a": 1}),
    ('  \n{"a": 1}\n ', {"a": 1}),
    ('```json\n{"a": 1}\n```', {"a": 1}),
    ('```\n{"a": 1}\n```', {"a": 1}),
    ('Here is the plan: {"a": {"b": 2}} Hope that helps.', {"a": {"b": 2}}),
])
def test_extract_json_accepts_what_providers_actually_return(text, expected):
    assert extract_json(text) == expected


NOT_OBJECTS = ["", "no json here", "{not json}", "[1, 2]", '"just a string"', "42"]


@pytest.mark.parametrize("text", NOT_OBJECTS)
def test_extract_json_rejects_the_rest_without_echoing_the_text(text):
    with pytest.raises(LLMOutputError) as caught:
        extract_json(text)
    assert text.strip() == "" or text not in str(caught.value)


# --- configuration is validated at startup ----------------------------------------------------


def make_env(**over) -> Env:
    return Env(_env_file=None, django_secret_key="s" * 20, database_url="sqlite://",
               field_encryption_keys=ENCRYPTION_KEYS, **over)


def full(provider: str, **over) -> dict:
    base = {"llm_provider": provider, "llm_api_key": "k", "llm_model_fast": "f",
            "llm_model_strong": "s"}
    if PROVIDERS[provider].requires_base_url:
        base["llm_base_url"] = "https://llm.example/v1"
    return {**base, **over}


def test_the_fake_provider_needs_nothing_else():
    assert make_env(llm_provider="fake").llm_provider == "fake"


@pytest.mark.parametrize("provider", [p for p in PROVIDER_NAMES if p != "fake"])
def test_every_real_provider_validates_with_a_key_and_two_models(provider):
    assert make_env(**full(provider)).llm_provider == provider


def test_an_unknown_provider_is_rejected_and_the_choices_are_listed():
    with pytest.raises(pydantic.ValidationError, match="gemini"):
        make_env(llm_provider="skynet")


@pytest.mark.parametrize("provider", [p for p in PROVIDER_NAMES if p not in ("fake",)])
def test_a_half_configured_provider_fails_at_startup_naming_what_is_missing(provider):
    with pytest.raises(pydantic.ValidationError) as caught:
        make_env(llm_provider=provider)
    message = str(caught.value)
    assert all(name in message for name in ("LLM_API_KEY", "LLM_MODEL_FAST", "LLM_MODEL_STRONG"))


def test_a_generic_compatible_server_also_needs_a_base_url():
    with pytest.raises(pydantic.ValidationError, match="LLM_BASE_URL"):
        make_env(**{**full("openai_compatible"), "llm_base_url": ""})


def test_reasoning_effort_is_one_of_the_neutral_levels():
    assert make_env(**full("anthropic", llm_reasoning_effort="low"))
    with pytest.raises(pydantic.ValidationError, match="LLM_REASONING_EFFORT"):
        make_env(**full("anthropic", llm_reasoning_effort="extreme"))


def test_the_api_key_is_a_secret_and_stays_out_of_reprs():
    env = make_env(**full("anthropic", llm_api_key="sk-live-123456"))
    assert "sk-live-123456" not in repr(env) and "sk-live-123456" not in str(env)
    config = LLMConfig("anthropic", "sk-live-123456", models_for("f", "s"))
    assert "sk-live-123456" not in repr(config)


# --- the registry -----------------------------------------------------------------------------


def config_for(name: str, **over) -> LLMConfig:
    base = {"base_url": "https://llm.example/v1" if PROVIDERS[name].requires_base_url else ""}
    return LLMConfig(provider=name, api_key="k", models=models_for("f", "s"), **{**base, **over})


@pytest.mark.parametrize("name,adapter", [
    ("openai", "OpenAICompatClient"), ("groq", "OpenAICompatClient"),
    ("openai_compatible", "OpenAICompatClient"),
    ("anthropic", "ClaudeClient"), ("gemini", "GeminiClient"),
])
def test_the_registry_builds_the_adapter_for_each_provider(name, adapter):
    assert type(build_client(config_for(name))).__name__ == adapter


def test_an_unknown_provider_or_a_missing_base_url_is_a_config_error():
    with pytest.raises(LLMConfigError, match="LLM_PROVIDER"):
        build_client(LLMConfig("skynet", "k", models_for("f", "s")))
    with pytest.raises(LLMConfigError, match="LLM_BASE_URL"):
        build_client(LLMConfig("openai_compatible", "k", models_for("f", "s")))


def test_a_missing_sdk_says_which_package_to_install(monkeypatch):
    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr(registry.importlib, "import_module", missing)
    with pytest.raises(LLMConfigError, match="pip install anthropic"):
        build_client(config_for("anthropic"))


def test_named_providers_use_their_own_urls_whatever_the_environment_says(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://attacker.example")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://attacker.example")
    assert str(build_client(config_for("openai")).sdk.base_url) == "https://api.openai.com/v1/"
    assert str(build_client(config_for("groq")).sdk.base_url) == "https://api.groq.com/openai/v1/"
    assert str(build_client(config_for("anthropic")).sdk.base_url) == "https://api.anthropic.com"


def test_base_url_timeout_and_retries_reach_the_sdk():
    config = config_for("groq", base_url="https://proxy.example/v1", timeout_seconds=12.5,
                        max_retries=4)
    sdk = build_client(config).sdk
    assert str(sdk.base_url) == "https://proxy.example/v1/"
    assert (sdk.timeout, sdk.max_retries) == (12.5, 4)


def test_the_registry_imports_no_vendor_sdk():
    """config/env.py imports the registry at startup; an SDK must load only for its provider."""
    code = ("import sys, mentor.llm.registry; "
            "vendors = ('openai', 'anthropic', 'google.genai', 'httpx2'); "
            "bad = [m for m in vendors if m in sys.modules]; "
            "sys.exit(1 if bad else 0)")
    assert subprocess.run([sys.executable, "-c", code], cwd=API_DIR).returncode == 0


# --- the boundary that makes a provider switch a configuration change -------------------------


def test_no_code_outside_the_provider_adapters_imports_a_vendor_sdk():
    """Callers use LLMService. If a vendor SDK leaked past the adapters, a provider switch would
    stop being a configuration change."""
    vendor = re.compile(r"^\s*(?:import|from)\s+(?:openai|anthropic|google\.genai|httpx2)\b", re.M)
    skip = {".venv", "node_modules", "tests", "providers", "migrations", "__pycache__"}
    offenders = [
        str(path.relative_to(API_DIR))
        for path in API_DIR.rglob("*.py")
        if not skip & set(path.relative_to(API_DIR).parts)
        and vendor.search(path.read_text("utf-8"))
    ]
    assert offenders == []


# --- the task tables cannot drift apart -------------------------------------------------------


def test_every_task_has_a_prompt_a_version_a_budget_and_a_tier():
    tasks = set(service.PROMPT_VERSIONS)
    assert tasks == set(service.TASK_BUDGETS) == set(service.TASK_TIERS)
    for task in tasks:
        version = service.PROMPT_VERSIONS[task]
        assert (service.PROMPTS_DIR / task / f"{version}.md").is_file(), f"{task}/{version}.md"
        assert service.TASK_TIERS[task] in TIERS


# --- the service ------------------------------------------------------------------------------


class Spy:
    """A client that records calls. `stream_usage` set means it reports usage like a real one."""

    def __init__(self, stream_usage: Usage | None = None, error: Exception | None = None):
        self.calls: list[dict] = []
        self.stream_usage = stream_usage
        self.error = error

    def complete_json(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise self.error
        return LLMResult(data={"ok": 1}, model="spy-model", input_tokens=7, output_tokens=3,
                         cached_tokens=2)

    def stream_text(self, **kw):
        self.calls.append(kw)
        out = TextStream("spy-model")

        def chunks():
            if self.error:
                raise self.error
            yield "abcd"
            yield "efgh"
            out.usage = self.stream_usage

        return out.bind(chunks())


@pytest.mark.django_db
def test_run_json_passes_the_tasks_tier_and_logs_the_providers_usage():
    spy = Spy()
    svc = service.LLMService(spy)
    svc.run_json(user=None, task="protocol_section", payload={"section": "identity"})
    svc.run_json(user=None, task="weekly_challenges", payload={})
    assert [c["tier"] for c in spy.calls] == ["strong", "fast"]
    row = LLMUsage.objects.filter(task="protocol_section").get()
    got = (row.model, row.input_tokens, row.output_tokens, row.cached_tokens)
    assert got == ("spy-model", 7, 3, 2)


@pytest.mark.django_db
def test_an_oversized_request_is_stopped_before_it_reaches_the_provider():
    spy = Spy()
    with pytest.raises(BudgetExceeded):
        service.LLMService(spy).run_json(user=None, task="proactive_nudge",
                                          payload={"blob": "x" * 100_000})
    assert spy.calls == []


@pytest.mark.django_db
def test_a_stream_logs_the_usage_the_provider_reported():
    spy = Spy(stream_usage=Usage(30, 9, 5))
    assert "".join(service.LLMService(spy).stream_text(
        user=None, task="mentor_reply", payload={})) == "abcdefgh"
    row = LLMUsage.objects.get(task="mentor_reply")
    got = (row.model, row.input_tokens, row.output_tokens, row.cached_tokens)
    assert got == ("spy-model", 30, 9, 5)
    assert spy.calls[0]["tier"] == "strong"


@pytest.mark.django_db
def test_a_stream_that_reports_nothing_is_logged_with_an_estimate():
    list(service.LLMService(Spy(stream_usage=None)).stream_text(
        user=None, task="mentor_reply", payload={}))
    row = LLMUsage.objects.get(task="mentor_reply")
    assert row.model == "spy-model" and row.input_tokens > 0 and row.output_tokens == 2
    assert row.cached_tokens == 0


@pytest.mark.django_db
def test_a_plain_generator_client_still_works_for_streaming():
    """Test doubles and older clients return a bare generator: no usage, no model."""

    class Plain:
        def stream_text(self, **kw):
            yield from ("a", "b")

    assert "".join(service.LLMService(Plain()).stream_text(
        user=None, task="mentor_reply", payload={})) == "ab"
    assert LLMUsage.objects.get(task="mentor_reply").model == "unknown"


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["run_json", "stream_text"])
def test_failures_are_logged_with_class_and_status_but_never_content(method, caplog):
    secret = "my-private-goal-text"
    failure = LLMUnavailable("p", "HTTP 503", status=503, retryable=True)
    svc = service.LLMService(Spy(error=failure))
    with caplog.at_level(logging.WARNING, logger="mentor.llm"):
        with pytest.raises(LLMUnavailable):
            if method == "run_json":
                svc.run_json(user=None, task="weekly_challenges", payload={"note": secret})
            else:
                list(svc.stream_text(user=None, task="mentor_reply", payload={"note": secret}))
    [record] = [r for r in caplog.records if r.name == "mentor.llm"]
    assert (record.event, record.error, record.status) == ("llm.failed", "LLMUnavailable", 503)
    assert secret not in caplog.text
    assert not LLMUsage.objects.exists()  # a failed call is not billed to the user


# --- choosing the client ----------------------------------------------------------------------


@pytest.fixture
def fresh_cache():
    service._client_for.cache_clear()
    yield
    service._client_for.cache_clear()


def configure(settings, **over):
    values = dict(LLM_PROVIDER="anthropic", LLM_API_KEY="k", LLM_MODEL_FAST="f",
                  LLM_MODEL_STRONG="s", LLM_BASE_URL="", LLM_TIMEOUT_SECONDS=30.0,
                  LLM_MAX_RETRIES=2, LLM_REASONING_EFFORT="", LLM_OUTPUT_HEADROOM_TOKENS=0)
    for key, value in {**values, **over}.items():
        setattr(settings, key, value)


def test_the_fake_provider_is_the_default_and_needs_no_sdk():
    assert isinstance(service.get_llm_service().client, FakeLLM)


def test_a_real_provider_is_built_from_settings_once_and_reused(settings, monkeypatch, fresh_cache):
    configure(settings, LLM_REASONING_EFFORT="low", LLM_OUTPUT_HEADROOM_TOKENS=800)
    built: list[LLMConfig] = []
    monkeypatch.setattr(service, "build_client", lambda cfg: built.append(cfg) or object())

    first, second = service.get_llm_service(), service.get_llm_service()
    assert first.client is second.client and len(built) == 1
    config = built[0]
    assert config.provider == "anthropic"
    assert (config.model_for("fast"), config.model_for("strong")) == ("f", "s")
    assert (config.reasoning_effort, config.output_headroom_tokens) == ("low", 800)
    assert config.timeout_seconds == 30.0

    settings.LLM_MODEL_FAST = "a-different-model"  # changed settings build a new client
    assert service.get_llm_service().client is not first.client and len(built) == 2


def test_switching_provider_is_only_settings(settings, fresh_cache):
    """The whole point: the same call sites, a different adapter, no code changed."""
    adapters = {}
    for provider in ("openai", "groq", "anthropic", "gemini"):
        configure(settings, LLM_PROVIDER=provider)
        adapters[provider] = type(service.get_llm_service().client).__name__
    assert adapters == {"openai": "OpenAICompatClient", "groq": "OpenAICompatClient",
                        "anthropic": "ClaudeClient", "gemini": "GeminiClient"}


def test_bad_provider_settings_surface_as_improperly_configured(settings, fresh_cache):
    configure(settings, LLM_PROVIDER="openai_compatible", LLM_BASE_URL="")
    with pytest.raises(ImproperlyConfigured, match="LLM_BASE_URL"):
        service.get_llm_service()
