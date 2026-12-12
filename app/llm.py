"""OpenAI-compatible chat client used for every stage.

Works with Ollama / llama.cpp on the AI box and with OpenRouter / OmniRoute.
Each call sends the stage's JSON schema as response_format (constrained decoding
where the server supports it), then parses defensively and validates with
Pydantic, retrying once with the validation error if the output is off.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from typing import Literal, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from .config import get_settings
from .prompts import system_prompt

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

Target = Literal["local", "cloud"]
Kind = Literal["vision", "text", "review"]


class LLMError(RuntimeError):
    pass


_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.M)


def extract_json(text: str) -> dict:
    """Pull the first JSON object out of a model reply (handles <think> blocks, fences, chatter)."""
    text = _FENCE.sub("", _THINK.sub("", text or "")).strip()
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in reply")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(obj, dict):
        raise ValueError("reply JSON is not an object")
    return obj


def _endpoint(target: Target, kind: Kind) -> tuple[str, str, str, dict]:
    s = get_settings()
    if target == "cloud":
        if not (s.cloud_api_key and s.cloud_review_model):
            raise LLMError("cloud model not configured (CLOUD_API_KEY / CLOUD_REVIEW_MODEL)")
        return s.cloud_base_url, s.cloud_api_key, s.cloud_review_model, s.cloud_extra_body
    model = s.local_vision_model if kind == "vision" else s.local_text_model
    return s.local_base_url, s.local_api_key, model, s.local_extra_body


def _user_content(text: str, images: list[bytes]) -> str | list[dict]:
    if not images:
        return text
    parts: list[dict] = [{"type": "text", "text": text}]
    for img in images:
        b64 = base64.b64encode(img).decode()
        parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    return parts


async def _post(base: str, key: str, payload: dict) -> str:
    s = get_settings()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(timeout=s.llm_timeout_s) as client:
        r = await client.post(f"{base.rstrip('/')}/chat/completions", json=payload, headers=headers)
        if r.status_code == 400 and payload.get("response_format", {}).get("type") == "json_schema":
            # Some servers/models don't take json_schema; fall back to plain JSON mode.
            log.warning("json_schema rejected by %s, retrying with json_object", base)
            payload = {**payload, "response_format": {"type": "json_object"}}
            r = await client.post(f"{base.rstrip('/')}/chat/completions", json=payload, headers=headers)
        if r.status_code >= 400:
            raise LLMError(f"{base} returned {r.status_code}: {r.text[:300]}")
        data = r.json()
    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError) as e:
        raise LLMError(f"unexpected response shape from {base}: {str(data)[:300]}") from e


async def call_stage(
    stage: str,
    user_text: str,
    schema: type[T],
    *,
    images: list[bytes] | None = None,
    target: Target = "local",
    kind: Kind = "text",
    temperature: float = 0.3,
) -> T:
    """Run one stage prompt and return validated output."""
    images = images or []
    s = get_settings()
    messages: list[dict] = [
        {"role": "system", "content": system_prompt(stage)},
        {"role": "user", "content": _user_content(user_text, images)},
    ]

    async def attempt(tgt: Target) -> T:
        base, key, model, extra = _endpoint(tgt, kind)
        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": stage, "schema": schema.model_json_schema(), "strict": False},
            },
            **extra,
        }
        content = await _post(base, key, payload)
        try:
            return schema.model_validate(extract_json(content))
        except (ValueError, ValidationError) as err:
            log.warning("stage %s: invalid output (%s), retrying once", stage, str(err)[:200])
            retry = {**payload, "messages": messages + [
                {"role": "assistant", "content": content[:4000]},
                {"role": "user", "content": f"That output was invalid: {str(err)[:800]}\n"
                                            "Reply again with JSON only, matching the schema exactly."},
            ]}
            content = await _post(base, key, retry)
            try:
                return schema.model_validate(extract_json(content))
            except (ValueError, ValidationError) as err2:
                raise LLMError(f"stage {stage}: model output still invalid: {str(err2)[:300]}") from err2

    try:
        return await attempt(target)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as e:
        if target == "local" and s.fallback_to_cloud:
            log.warning("local model unreachable (%s); falling back to cloud for %s", e, stage)
            return await attempt("cloud")
        raise LLMError(f"local model unreachable at {s.local_base_url}: {e}") from e
