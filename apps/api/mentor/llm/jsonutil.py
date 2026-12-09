"""Helpers shared by every provider adapter, so no adapter re-implements them differently."""

import json
import re
from typing import Any

from .base import LLMOutputError

_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)

# Added to the system prompt of every JSON task. Some providers need the word "JSON" in the
# request before they allow JSON mode; others have no JSON mode at all and rely on this alone.
JSON_RULE = (
    "\n\nRespond with a single JSON object and nothing else: no prose before or after it and "
    "no code fences."
)


def system_with_json_rule(system: str) -> str:
    return system + JSON_RULE


def payload_text(payload: dict[str, Any]) -> str:
    """The user message. Keys keep the order the caller built them in, because that order puts
    the stable parts first and lets a provider's prompt cache reuse the prefix (ADR 0010)."""
    return json.dumps(payload, ensure_ascii=False)


def extract_json(text: str) -> dict[str, Any]:
    """The JSON object in a model's reply.

    Strict JSON is the norm; a code fence or a sentence of preamble is tolerated because providers
    differ and it costs nothing. Errors say what was wrong, never what the text was.
    """
    body = text.strip()
    fenced = _FENCE.match(body)
    if fenced:
        body = fenced.group(1)
    try:
        value = json.loads(body)
    except ValueError:
        start, end = body.find("{"), body.rfind("}")
        if start == -1 or end <= start:
            raise LLMOutputError("The model returned no JSON object.") from None
        try:
            value = json.loads(body[start : end + 1])
        except ValueError:
            raise LLMOutputError("The model returned malformed JSON.") from None
    if not isinstance(value, dict):
        raise LLMOutputError("The model returned JSON that is not an object.")
    return value
