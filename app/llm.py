"""The one model client. Every call goes to LiteLLM (LLM_BASE_URL) with the wardrobe key.

Stage -> LiteLLM model name:
    catalogue, buy_or_skip  -> VISION_MODEL  (wardrobe-vision: Qwen4 + vision on the AI box)
    gaps, outfits           -> TEXT_MODEL    (wardrobe-text:   Qwen4 on the AI box)
    buy_review              -> REVIEW_MODEL  (wardrobe-review: the cloud reviewer)

Only message.content is read (llama.cpp puts reasoning in reasoning_content, which is ignored).
Each stage's schema goes out as response_format json_schema (llama.cpp turns it into a grammar),
falling back to json_object if the route rejects it. Output is validated with Pydantic and
retried once with the error attached.
"""
from __future__ import annotations

import base64
import copy
import json
import logging
import re
from typing import Literal, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from .config import get_settings
from .imaging import to_jpeg
from .prompts import system_prompt

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

Role = Literal["vision", "text", "review"]

IMAGE_MAX_SIDE = 1280   # Qwen4 caps an image at ~2,100 tokens; 6 of these fit well inside a 32K slot
IMAGE_QUALITY = 85

TRANSPORT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout,
                    httpx.PoolTimeout, httpx.RemoteProtocolError, httpx.ReadError)


class LLMError(RuntimeError):
    pass


class RouteError(LLMError):
    """The model route itself failed (unreachable, timed out, 5xx). Eligible for FALLBACK_MODEL."""


_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.M)


def extract_json(text: str) -> dict:
    """Pull the first JSON object out of a reply (safety net for <think> blocks, fences, chatter)."""
    text = _FENCE.sub("", _THINK.sub("", text or "")).strip()
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in reply")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(obj, dict):
        raise ValueError("reply JSON is not an object")
    return obj


# ---------- schemas llama.cpp's grammar converter fully honours ----------

# Keywords kept in the schema sent to the model. llama.cpp's json-schema-to-grammar silently
# ignores what it doesn't support, so anything outside this set would be a constraint that
# quietly isn't enforced. Pydantic still validates everything afterwards.
GRAMMAR_KEYWORDS = {"type", "properties", "required", "additionalProperties", "items", "enum", "const",
                    "anyOf", "minItems", "maxItems", "minimum", "maximum", "description"}


def grammar_schema(model: type[BaseModel]) -> dict:
    """Pydantic JSON schema with every $ref inlined (no $defs, so no cycles), objects closed with
    additionalProperties: false, and only keywords the llama.cpp converter supports."""
    raw = model.model_json_schema()
    defs = raw.get("$defs", {})

    def walk(node, stack: tuple[str, ...] = ()):
        if isinstance(node, list):
            return [walk(n, stack) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            name = node["$ref"].rsplit("/", 1)[-1]
            if name in stack:
                raise ValueError(f"cyclic schema reference through {name}")
            return walk(copy.deepcopy(defs[name]), stack + (name,))
        if "allOf" in node and len(node["allOf"]) == 1:  # Pydantic wraps a single $ref in allOf
            merged = {**walk(node["allOf"][0], stack), **{k: v for k, v in node.items() if k != "allOf"}}
            return walk(merged, stack)
        out = {}
        for k, v in node.items():
            if k not in GRAMMAR_KEYWORDS:
                continue
            if k == "properties":
                out[k] = {name: walk(sub, stack) for name, sub in v.items()}
            elif k in ("minimum", "maximum") and node.get("type") != "integer":
                continue  # the converter only bounds integers; floats are checked by Pydantic
            else:
                out[k] = walk(v, stack)
        if out.get("type") == "object" and "properties" in out:
            out["additionalProperties"] = False
        return out

    return walk({k: v for k, v in raw.items() if k != "$defs"})


# ---------- transport ----------

def _model_for(role: Role) -> str:
    s = get_settings()
    return {"vision": s.vision_model, "text": s.text_model, "review": s.review_model}[role]


def prepare_images(images: list[bytes]) -> list[bytes]:
    s = get_settings()
    if len(images) > s.max_images_per_call:
        raise LLMError(f"{len(images)} images in one call; the limit is {s.max_images_per_call}")
    return [to_jpeg(img, max_side=IMAGE_MAX_SIDE, quality=IMAGE_QUALITY) for img in images]


def _user_content(text: str, images: list[bytes]) -> str | list[dict]:
    if not images:
        return text
    parts: list[dict] = [{"type": "text", "text": text}]
    for img in images:
        b64 = base64.b64encode(img).decode()
        parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    return parts


async def _send(client: httpx.AsyncClient, payload: dict) -> httpx.Response:
    """POST once, retrying a single time on connection-level errors."""
    s = get_settings()
    url = f"{s.llm_base_url.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {s.llm_api_key}"} if s.llm_api_key else {}
    for attempt in (1, 2):
        try:
            return await client.post(url, json=payload, headers=headers)
        except TRANSPORT_ERRORS as e:
            if attempt == 2:
                raise RouteError(f"LiteLLM unreachable for {payload['model']}: {type(e).__name__}: {e}") from e
            log.warning("model %s: %s, retrying once", payload["model"], type(e).__name__)
    raise AssertionError("unreachable")


async def _complete(payload: dict) -> str:
    s = get_settings()
    async with httpx.AsyncClient(timeout=httpx.Timeout(s.llm_timeout_s, connect=10.0), trust_env=False) as client:
        r = await _send(client, payload)
        if r.status_code == 400 and payload.get("response_format", {}).get("type") == "json_schema":
            log.warning("model %s rejected json_schema, retrying with json_object", payload["model"])
            r = await _send(client, {**payload, "response_format": {"type": "json_object"}})
        if r.status_code >= 500 or r.status_code == 429:
            raise RouteError(f"model {payload['model']} returned {r.status_code}: {r.text[:300]}")
        if r.status_code >= 400:
            raise LLMError(f"model {payload['model']} returned {r.status_code}: {r.text[:300]}")
        data = r.json()
    try:
        # content only: llama.cpp returns reasoning separately in reasoning_content, which is ignored
        return data["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise LLMError(f"unexpected response shape from {payload['model']}: {str(data)[:300]}") from e


async def call_stage(
    stage: str,
    user_text: str,
    schema: type[T],
    *,
    role: Role,
    images: list[bytes] | None = None,
    temperature: float = 0.3,
) -> T:
    """Run one stage prompt through LiteLLM and return validated output."""
    s = get_settings()
    model = _model_for(role)
    if not model:
        raise LLMError(f"no model configured for {role} stages ({role.upper()}_MODEL is empty)")
    imgs = prepare_images(images or [])
    messages: list[dict] = [
        {"role": "system", "content": system_prompt(stage)},
        {"role": "user", "content": _user_content(user_text, imgs)},
    ]
    response_format = {"type": "json_schema",
                       "json_schema": {"name": stage, "schema": grammar_schema(schema), "strict": False}}

    async def attempt(model_name: str) -> T:
        payload = {"model": model_name, "messages": messages, "temperature": temperature,
                   "response_format": response_format}
        content = await _complete(payload)
        try:
            return schema.model_validate(extract_json(content))
        except (ValueError, ValidationError) as err:
            log.warning("stage %s: invalid output (%s), retrying once", stage, str(err)[:200])
            retry = {**payload, "messages": messages + [
                {"role": "assistant", "content": content[:4000]},
                {"role": "user", "content": f"That output was invalid: {str(err)[:800]}\n"
                                            "Reply again with JSON only, matching the schema exactly."},
            ]}
            content = await _complete(retry)
            try:
                return schema.model_validate(extract_json(content))
            except (ValueError, ValidationError) as err2:
                raise LLMError(f"stage {stage}: model output still invalid: {str(err2)[:300]}") from err2

    try:
        return await attempt(model)
    except RouteError as e:
        if role in ("vision", "text") and s.fallback_model:
            log.warning("route %s failed (%s); retrying %s on FALLBACK_MODEL %s", model, e, stage, s.fallback_model)
            return await attempt(s.fallback_model)
        raise
