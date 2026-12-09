"""Conformance suite for provider adapters.

Every behaviour is asserted for every provider with identical expectations, so a provider that
passes is a drop-in for another. Each adapter runs its real vendor SDK against a mock server
(see llm_rigs.py); nothing here touches the network.
"""

import json

import httpx2
import pytest

from mentor.llm.base import (
    LLMAuthError,
    LLMOutputError,
    LLMProviderError,
    LLMRateLimited,
    LLMRefused,
    LLMUnavailable,
    TextStream,
    Usage,
)
from tests.llm_rigs import ECHO, FAST, KEY, RIGS, STRONG, Rig

ALL = list(RIGS.values())
every_provider = pytest.mark.parametrize("rig", ALL, ids=lambda r: r.name)

SYSTEM = "You are a planner."
PAYLOAD = {"zeta": 1, "alpha": 2}  # deliberately not alphabetical: order must be preserved
CALL = dict(task="t", tier="fast", prompt_version="v1", system=SYSTEM, payload=PAYLOAD,
            max_output_tokens=500)


def run(rig: Rig, response, call=None, **config):
    """Build the adapter against a mock server that answers `response`; return (client, seen)."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if isinstance(response, Exception):
            raise response
        return response

    return rig.build(handler, **config), seen


def complete(rig: Rig, response, call=None, **config):
    client, seen = run(rig, response, **config)
    result = client.complete_json(**{**CALL, **(call or {})})
    return result, seen[0]


# --- what a successful call returns -------------------------------------------------------------


@every_provider
def test_returns_the_parsed_object_with_the_providers_own_usage(rig):
    result, _ = complete(rig, rig.ok('{"answer": 42}', usage=(11, 5, 4)))
    assert result.data == {"answer": 42}
    assert (result.input_tokens, result.output_tokens, result.cached_tokens) == (11, 5, 4)
    assert result.model == "resolved-model"


@every_provider
def test_the_tier_chooses_the_model(rig):
    _, fast = complete(rig, rig.ok("{}"), call={"tier": "fast"})
    _, strong = complete(rig, rig.ok("{}"), call={"tier": "strong"})
    assert (rig.model_sent(fast), rig.model_sent(strong)) == (FAST, STRONG)


@every_provider
def test_a_code_fence_around_the_json_is_tolerated(rig):
    result, _ = complete(rig, rig.ok('```json\n{"answer": 1}\n```'))
    assert result.data == {"answer": 1}


# --- what is sent -----------------------------------------------------------------------------


@every_provider
def test_the_prompt_is_sent_with_a_json_instruction_and_the_payload_in_caller_order(rig):
    _, request = complete(rig, rig.ok("{}"))
    system = rig.system_sent(request)
    assert system.startswith(SYSTEM) and "JSON" in system
    # Key order is kept, not sorted: stable parts come first so a provider can cache the prefix.
    assert rig.user_sent(request) == json.dumps(PAYLOAD)
    assert list(json.loads(rig.user_sent(request))) == ["zeta", "alpha"]


@every_provider
def test_no_sampling_parameters_are_sent(rig):
    """Current models reject temperature, top_p and top_k, so adapters never send them."""
    _, request = complete(rig, rig.ok("{}"))
    sent = request.content.decode()
    assert not any(k in sent for k in ("temperature", "top_p", "topP", "top_k", "topK"))


@every_provider
def test_the_api_key_goes_in_a_header_and_never_in_the_body_or_url(rig):
    _, request = complete(rig, rig.ok("{}"))
    assert any(KEY in value for value in request.headers.values())
    assert KEY not in request.content.decode() and KEY not in str(request.url)


@every_provider
def test_the_output_limit_gets_the_configured_headroom(rig):
    _, plain = complete(rig, rig.ok("{}"))
    _, roomy = complete(rig, rig.ok("{}"), output_headroom_tokens=1000)
    assert (rig.limit_sent(plain), rig.limit_sent(roomy)) == (500, 1500)


@every_provider
def test_reasoning_effort_is_sent_only_when_configured(rig):
    _, unset = complete(rig, rig.ok("{}"))
    _, low = complete(rig, rig.ok("{}"), reasoning_effort="low")
    assert (rig.effort_sent(unset), rig.effort_sent(low)) == (None, "low")


# --- what comes back wrong --------------------------------------------------------------------


@every_provider
def test_text_that_is_not_json_is_an_output_error(rig):
    with pytest.raises(LLMOutputError):
        complete(rig, rig.ok("I am sorry, here is a plan in prose."))


@every_provider
def test_json_that_is_not_an_object_is_an_output_error(rig):
    with pytest.raises(LLMOutputError):
        complete(rig, rig.ok("[1, 2, 3]"))


@every_provider
def test_an_answer_cut_off_at_the_limit_says_how_to_fix_it(rig):
    with pytest.raises(LLMOutputError, match="LLM_OUTPUT_HEADROOM_TOKENS"):
        complete(rig, rig.truncated())


@every_provider
def test_a_refusal_is_its_own_error_not_a_parse_failure(rig):
    with pytest.raises(LLMRefused):
        complete(rig, rig.refused())


# --- provider failures map to the same errors everywhere --------------------------------------


@every_provider
@pytest.mark.parametrize("status,expected,retryable", [
    (401, LLMAuthError, False),
    (403, LLMAuthError, False),
    (429, LLMRateLimited, True),
    (500, LLMUnavailable, True),
    (503, LLMUnavailable, True),
    (400, LLMProviderError, False),
    (404, LLMProviderError, False),
])
def test_http_failures_become_the_layers_own_errors(rig, status, expected, retryable):
    with pytest.raises(LLMProviderError) as caught:
        complete(rig, rig.failed(status))
    exc = caught.value
    assert type(exc) is expected
    assert (exc.status, exc.retryable, exc.provider) == (status, retryable, rig.name)


@every_provider
@pytest.mark.parametrize("status", [401, 429, 500, 400])
def test_a_failure_never_carries_the_provider_text_or_the_key(rig, status):
    with pytest.raises(LLMProviderError) as caught:
        complete(rig, rig.failed(status))
    text = f"{caught.value} {caught.value!r}"
    assert ECHO not in text and KEY not in text
    assert caught.value.__cause__ is None  # a chained SDK error would carry the response body


@every_provider
@pytest.mark.parametrize("failure", [httpx2.ConnectError("down"), httpx2.ReadTimeout("slow")],
                         ids=["connect", "timeout"])
def test_network_failures_are_retryable_unavailable(rig, failure):
    with pytest.raises(LLMUnavailable) as caught:
        complete(rig, failure)
    assert caught.value.retryable is True and caught.value.status is None


# --- streaming --------------------------------------------------------------------------------


def stream(rig: Rig, response, tier="fast", **config):
    client, seen = run(rig, response, **config)
    out = client.stream_text(**{**CALL, "tier": tier})
    return out, seen


@every_provider
def test_stream_yields_the_chunks_in_order(rig):
    out, _ = stream(rig, rig.stream(["Hel", "lo ", "there"]))
    assert isinstance(out, TextStream)
    assert "".join(out) == "Hello there"


@every_provider
def test_stream_reports_the_providers_usage_when_it_gives_one(rig):
    out, _ = stream(rig, rig.stream(["a", "b"], usage=(11, 5, 4)))
    list(out)
    expected = Usage(11, 5, 4) if rig.stream_reports_usage else None
    assert out.usage == expected


@every_provider
def test_stream_names_the_model_for_its_tier(rig):
    fast, _ = stream(rig, rig.stream(["a"]), tier="fast")
    strong, _ = stream(rig, rig.stream(["a"]), tier="strong")
    assert (fast.model, strong.model) == (FAST, STRONG)


@every_provider
def test_stream_is_plain_text_not_json_mode(rig):
    out, seen = stream(rig, rig.stream(["a"]))
    list(out)
    request = seen[0]
    assert rig.system_sent(request) == SYSTEM  # no JSON instruction on a prose reply
    sent = request.content.decode()
    assert not any(k in sent for k in ("response_format", "responseMimeType"))


@every_provider
def test_stream_failures_surface_while_iterating_and_are_mapped(rig):
    out, _ = stream(rig, rig.failed(500))
    with pytest.raises(LLMUnavailable):
        list(out)


# --- the requests each provider actually needs ------------------------------------------------


def test_openai_uses_chat_completions_json_mode_and_the_current_token_parameter():
    _, request = complete(RIGS["openai"], RIGS["openai"].ok("{}"))
    body = json.loads(request.content)
    assert request.url.path == "/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert body["response_format"] == {"type": "json_object"}
    assert "max_completion_tokens" in body and "max_tokens" not in body


def test_openai_asks_for_usage_on_streams_only_because_it_supports_it():
    out, seen = stream(RIGS["openai"], RIGS["openai"].stream(["a"]))
    list(out)
    body = json.loads(seen[0].content)
    assert body["stream"] is True and body["stream_options"] == {"include_usage": True}


def test_groq_is_the_openai_protocol_at_groqs_url_without_the_unconfirmed_stream_option():
    rig = RIGS["groq"]
    _, request = complete(rig, rig.ok("{}"))
    body = json.loads(request.content)
    assert (request.url.host, request.url.path) == ("api.groq.com", "/openai/v1/chat/completions")
    assert "max_completion_tokens" in body
    out, seen = stream(rig, rig.stream(["a"]))
    list(out)
    assert "stream_options" not in json.loads(seen[0].content)


def test_a_generic_compatible_server_gets_max_tokens_and_the_configured_url():
    rig = RIGS["openai_compatible"]
    _, request = complete(rig, rig.ok("{}"))
    body = json.loads(request.content)
    assert request.url.host == "llm.internal.example"
    assert "max_tokens" in body and "max_completion_tokens" not in body


def test_anthropic_uses_the_messages_api_with_a_cacheable_system_prompt():
    rig = RIGS["anthropic"]
    _, request = complete(rig, rig.ok("{}"))
    body = json.loads(request.content)
    assert request.url.path == "/v1/messages"
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["messages"][0]["role"] == "user"
    assert "output_config" not in body  # thinking effort is the model's default unless configured


def test_anthropic_counts_cache_reads_and_writes_as_input():
    rig = RIGS["anthropic"]
    response = rig.ok("{}", usage=(20, 5, 12))
    result, _ = complete(rig, response)
    assert (result.input_tokens, result.cached_tokens) == (20, 12)


def test_anthropic_stream_refusal_is_raised_after_the_text():
    rig = RIGS["anthropic"]
    events = rig.stream(["partial"])
    refused = events.content.decode().replace(
        '"stop_reason": "end_turn"', '"stop_reason": "refusal"')
    out, _ = stream(rig, httpx2.Response(200, content=refused.encode(),
                                         headers={"content-type": "text/event-stream"}))
    with pytest.raises(LLMRefused):
        list(out)


def test_gemini_puts_the_model_in_the_path_and_asks_for_json_mime_type():
    rig = RIGS["gemini"]
    _, request = complete(rig, rig.ok("{}"))
    body = json.loads(request.content)
    assert request.url.path.endswith(f"/models/{FAST}:generateContent")
    assert request.headers["x-goog-api-key"] == KEY
    assert body["generationConfig"]["responseMimeType"] == "application/json"


def test_gemini_bills_reasoning_tokens_as_output():
    rig = RIGS["gemini"]
    response = httpx2.Response(200, json={
        "candidates": [{"index": 0, "finishReason": "STOP",
                        "content": {"role": "model", "parts": [{"text": "{}"}]}}],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 4,
                          "thoughtsTokenCount": 30, "totalTokenCount": 44},
    })
    result, _ = complete(rig, response)
    assert result.output_tokens == 34


def test_gemini_streams_with_server_sent_events():
    rig = RIGS["gemini"]
    out, seen = stream(rig, rig.stream(["a", "b"]))
    list(out)
    assert seen[0].url.path.endswith(":streamGenerateContent")
    assert seen[0].url.params["alt"] == "sse"
