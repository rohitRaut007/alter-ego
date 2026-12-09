"""Test rigs: each runs a provider's real SDK against an in-process mock server that speaks that
provider's wire format. Requests are recorded so tests can check what would go over the network.

This proves our adapters use the SDKs correctly (a wrong parameter name raises in the SDK) and read
real response shapes. It does not prove a live provider accepts the request: that needs a key.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx2
from anthropic import Anthropic
from google import genai
from google.genai import types
from openai import OpenAI

from mentor.llm.config import LLMConfig, models_for
from mentor.llm.providers.claude import ClaudeClient
from mentor.llm.providers.gemini import GeminiClient
from mentor.llm.providers.openai_compat import OpenAICompatClient
from mentor.llm.registry import PROVIDERS

KEY = "test-key-9f3a1c"
FAST, STRONG = "fast-model-id", "strong-model-id"
# Planted in every error body: a provider's error text can echo input, and must never be surfaced.
ECHO = "SECRET-ECHO-DO-NOT-LEAK"

Handler = Callable[[httpx2.Request], httpx2.Response]


def sse(*events: tuple[str | None, dict | str]) -> httpx2.Response:
    lines = []
    for name, data in events:
        if name:
            lines.append(f"event: {name}")
        lines.append(f"data: {data if isinstance(data, str) else json.dumps(data)}")
        lines.append("")
    body = "\n".join(lines) + "\n"
    headers = {"content-type": "text/event-stream"}
    return httpx2.Response(200, content=body.encode(), headers=headers)


def jsonr(body: dict, status: int = 200) -> httpx2.Response:
    return httpx2.Response(status, json=body)


def body_of(request: httpx2.Request) -> dict:
    return json.loads(request.content)


@dataclass
class Rig:
    """One provider under test. Subclasses supply the wire format."""

    name: str
    model_in: str  # where the model id appears in a request: "body" or "path"
    stream_reports_usage: bool = True

    def config(self, **over: Any) -> LLMConfig:
        return LLMConfig(
            provider=self.name, api_key=KEY, models=models_for(FAST, STRONG), max_retries=0, **over
        )

    def build(self, handler: Handler, **over: Any):  # -> LLMClient
        raise NotImplementedError

    # --- what a server would send ---
    def ok(self, text: str, *, usage=(11, 5, 0), model="resolved-model") -> httpx2.Response:
        raise NotImplementedError

    def truncated(self) -> httpx2.Response:
        raise NotImplementedError

    def refused(self) -> httpx2.Response:
        raise NotImplementedError

    def failed(self, status: int) -> httpx2.Response:
        raise NotImplementedError

    def stream(self, chunks: list[str], *, usage=(11, 5, 0)) -> httpx2.Response:
        raise NotImplementedError

    # --- reading what we sent ---
    def model_sent(self, request: httpx2.Request) -> str:
        raise NotImplementedError

    def system_sent(self, request: httpx2.Request) -> str:
        raise NotImplementedError

    def user_sent(self, request: httpx2.Request) -> str:
        raise NotImplementedError

    def limit_sent(self, request: httpx2.Request) -> int:
        raise NotImplementedError

    def effort_sent(self, request: httpx2.Request) -> str | None:
        raise NotImplementedError


def _transport(handler: Handler) -> httpx2.Client:
    return httpx2.Client(transport=httpx2.MockTransport(handler))


# --- OpenAI protocol: openai, groq, any compatible server --------------------------------------


@dataclass
class OpenAIRig(Rig):
    base_url: str = ""

    def build(self, handler, **over):
        spec = PROVIDERS[self.name]
        sdk = OpenAI(
            api_key=KEY, base_url=self.base_url or spec.default_base_url, max_retries=0,
            http_client=_transport(handler),
        )
        return OpenAICompatClient(config=self.config(**over), spec=spec, sdk=sdk)

    def _completion(self, content, finish="stop", refusal=None, usage=(11, 5, 0), model="resolved"):
        return jsonr({
            "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "finish_reason": finish,
                         "message": {"role": "assistant", "content": content, "refusal": refusal}}],
            "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1],
                      "total_tokens": usage[0] + usage[1],
                      "prompt_tokens_details": {"cached_tokens": usage[2]}},
        })

    def ok(self, text, *, usage=(11, 5, 0), model="resolved-model"):
        return self._completion(text, usage=usage, model=model)

    def truncated(self):
        return self._completion('{"a":', finish="length")

    def refused(self):
        return self._completion(None, refusal="I can't help with that.")

    def failed(self, status):
        return jsonr({"error": {"message": ECHO, "type": "x", "code": "x"}}, status)

    def stream(self, chunks, *, usage=(11, 5, 0)):
        def chunk(delta, finish=None, with_usage=None):
            return (None, {
                "id": "c", "object": "chat.completion.chunk", "created": 1, "model": "resolved",
                "choices": ([{"index": 0, "delta": delta, "finish_reason": finish}]
                            if delta is not None else []),
                **({"usage": with_usage} if with_usage else {}),
            })
        events = [chunk({"role": "assistant", "content": c}) for c in chunks]
        events.append(chunk({}, finish="stop"))
        if self.stream_reports_usage:
            events.append(chunk(None, with_usage={
                "prompt_tokens": usage[0], "completion_tokens": usage[1],
                "total_tokens": usage[0] + usage[1],
                "prompt_tokens_details": {"cached_tokens": usage[2]}}))
        events.append((None, "[DONE]"))
        return sse(*events)

    def model_sent(self, request):
        return body_of(request)["model"]

    def system_sent(self, request):
        return body_of(request)["messages"][0]["content"]

    def user_sent(self, request):
        return body_of(request)["messages"][1]["content"]

    def limit_sent(self, request):
        body = body_of(request)
        return body.get("max_completion_tokens", body.get("max_tokens"))

    def effort_sent(self, request):
        return body_of(request).get("reasoning_effort")


# --- Anthropic ---------------------------------------------------------------------------------


class ClaudeRig(Rig):
    def build(self, handler, **over):
        sdk = Anthropic(api_key=KEY, max_retries=0, http_client=_transport(handler))
        return ClaudeClient(config=self.config(**over), sdk=sdk)

    def _message(self, text, stop="end_turn", usage=(11, 5, 0), model="resolved"):
        return jsonr({
            "id": "msg_1", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop, "stop_sequence": None,
            # Anthropic reports uncached input apart from cache reads: 11 total = 7 new + 4 read.
            "usage": {"input_tokens": usage[0] - usage[2], "output_tokens": usage[1],
                      "cache_read_input_tokens": usage[2], "cache_creation_input_tokens": 0},
        })

    def ok(self, text, *, usage=(11, 5, 0), model="resolved-model"):
        return self._message(text, usage=usage, model=model)

    def truncated(self):
        return self._message('{"a":', stop="max_tokens")

    def refused(self):
        return self._message("", stop="refusal")

    def failed(self, status):
        return jsonr({"type": "error", "error": {"type": "api_error", "message": ECHO}}, status)

    def stream(self, chunks, *, usage=(11, 5, 0)):
        start_usage = {"input_tokens": usage[0] - usage[2], "output_tokens": 1,
                       "cache_read_input_tokens": usage[2], "cache_creation_input_tokens": 0}
        events: list[tuple[str | None, dict | str]] = [
            ("message_start", {"type": "message_start", "message": {
                "id": "msg_1", "type": "message", "role": "assistant", "model": "resolved",
                "content": [], "stop_reason": None, "stop_sequence": None, "usage": start_usage}}),
            ("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}}),
        ]
        for c in chunks:
            events.append(("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                   "delta": {"type": "text_delta", "text": c}}))
        events += [
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta",
                               "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                               "usage": {"output_tokens": usage[1]}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        return sse(*events)

    def model_sent(self, request):
        return body_of(request)["model"]

    def system_sent(self, request):
        return body_of(request)["system"][0]["text"]

    def user_sent(self, request):
        return body_of(request)["messages"][0]["content"]

    def limit_sent(self, request):
        return body_of(request)["max_tokens"]

    def effort_sent(self, request):
        return body_of(request).get("output_config", {}).get("effort")


# --- Gemini ------------------------------------------------------------------------------------


class GeminiRig(Rig):
    def build(self, handler, **over):
        sdk = genai.Client(api_key=KEY, http_options=types.HttpOptions(
            httpx_client=_transport(handler),
            retry_options=types.HttpRetryOptions(attempts=1),
        ))
        return GeminiClient(config=self.config(**over), sdk=sdk)

    def _response(self, text, finish="STOP", usage=(11, 5, 0), model="resolved"):
        candidate = {"index": 0, "finishReason": finish}
        if text is not None:
            candidate["content"] = {"role": "model", "parts": [{"text": text}]}
        return {
            "candidates": [candidate],
            "usageMetadata": {"promptTokenCount": usage[0], "candidatesTokenCount": usage[1],
                              "totalTokenCount": usage[0] + usage[1],
                              "cachedContentTokenCount": usage[2]},
            "modelVersion": model,
        }

    def ok(self, text, *, usage=(11, 5, 0), model="resolved-model"):
        return jsonr(self._response(text, usage=usage, model=model))

    def truncated(self):
        return jsonr(self._response('{"a":', finish="MAX_TOKENS"))

    def refused(self):
        return jsonr({"promptFeedback": {"blockReason": "SAFETY"},
                      "usageMetadata": {"promptTokenCount": 3, "totalTokenCount": 3}})

    def failed(self, status):
        return jsonr({"error": {"code": status, "message": ECHO, "status": "X"}}, status)

    def stream(self, chunks, *, usage=(11, 5, 0)):
        events = []
        for i, c in enumerate(chunks):
            last = i == len(chunks) - 1
            body = self._response(c, finish="STOP" if last else None, usage=usage)
            if not last:
                body["usageMetadata"] = {"promptTokenCount": usage[0]}
            events.append((None, body))
        return sse(*events)

    def model_sent(self, request):
        path = request.url.path
        return path.split("/models/")[1].split(":")[0]

    def system_sent(self, request):
        return body_of(request)["systemInstruction"]["parts"][0]["text"]

    def user_sent(self, request):
        return body_of(request)["contents"][0]["parts"][0]["text"]

    def limit_sent(self, request):
        return body_of(request)["generationConfig"]["maxOutputTokens"]

    def effort_sent(self, request):
        thinking = body_of(request)["generationConfig"].get("thinkingConfig", {})
        # The SDK writes the field in snake_case; the API accepts either spelling.
        level = thinking.get("thinking_level") or thinking.get("thinkingLevel")
        return level.lower() if level else None


RIGS: dict[str, Rig] = {
    "openai": OpenAIRig("openai", "body"),
    "groq": OpenAIRig("groq", "body", stream_reports_usage=False),
    "openai_compatible": OpenAIRig(
        "openai_compatible", "body", stream_reports_usage=False,
        base_url="https://llm.internal.example/v1",
    ),
    "anthropic": ClaudeRig("anthropic", "body"),
    "gemini": GeminiRig("gemini", "path"),
}
