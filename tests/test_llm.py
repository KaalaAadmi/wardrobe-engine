"""Part A: one client, through LiteLLM only."""
from __future__ import annotations

import io
import json

import httpx
import pytest
import respx
from PIL import Image

from app import llm
from app.config import ConfigError, Settings, get_settings
from app.models import GapsResult, ReviewResult
from tests.conftest import LLM, jpeg

GAPS = {"summary": "fine", "gaps": []}


def ok(content: str, **message) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content, **message}}]})


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as r:
        yield r


async def test_only_content_is_read_reasoning_ignored(router):
    router.post(LLM).mock(return_value=ok(
        '<think>{"summary": "from think"}</think>{"summary": "real", "gaps": []}',
        reasoning_content='{"summary": "from reasoning", "gaps": []}'))
    out = await llm.call_stage("gaps", "x", GapsResult, role="text")
    assert out.summary == "real"


async def test_stage_routing_and_payload(router):
    route = router.post(LLM).mock(return_value=ok(json.dumps(GAPS)))
    await llm.call_stage("gaps", "x", GapsResult, role="text")
    body = json.loads(route.calls[0].request.content)
    assert body["model"] == "wardrobe-text"
    assert body["response_format"]["type"] == "json_schema"
    assert "$defs" not in json.dumps(body["response_format"])
    # the app sends no thinking or provider settings: LiteLLM's routes own those
    assert set(body) == {"model", "messages", "temperature", "response_format"}
    assert route.calls[0].request.url == httpx.URL(LLM)


async def test_review_model_and_vision_model(router, monkeypatch):
    route = router.post(LLM).mock(return_value=ok(json.dumps(
        {"agree": True, "verdict": "BUY", "reason": "ok"})))
    await llm.call_stage("buy_review", "x", ReviewResult, role="review")
    assert json.loads(route.calls[0].request.content)["model"] == "wardrobe-review"
    monkeypatch.setenv("REVIEW_MODEL", "")
    get_settings.cache_clear()
    with pytest.raises(llm.LLMError, match="REVIEW_MODEL is empty"):
        await llm.call_stage("buy_review", "x", ReviewResult, role="review")


async def test_one_retry_on_connection_error_then_success(router):
    route = router.post(LLM).mock(side_effect=[httpx.ConnectError("refused"), ok(json.dumps(GAPS))])
    out = await llm.call_stage("gaps", "x", GapsResult, role="text")
    assert out.summary == "fine" and route.call_count == 2


async def test_two_connection_errors_is_a_route_error(router):
    route = router.post(LLM).mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(llm.RouteError):
        await llm.call_stage("gaps", "x", GapsResult, role="text")
    assert route.call_count == 2


async def test_fallback_model_for_local_stages_only(router, monkeypatch):
    monkeypatch.setenv("FALLBACK_MODEL", "wardrobe-cloud-fallback")
    get_settings.cache_clear()
    seen = []

    def handler(request):
        model = json.loads(request.content)["model"]
        seen.append(model)
        if model == "wardrobe-cloud-fallback":
            return ok(json.dumps(GAPS))
        return httpx.Response(503, text="llama-swap down")

    router.post(LLM).mock(side_effect=handler)
    out = await llm.call_stage("gaps", "x", GapsResult, role="text")
    assert out.summary == "fine" and seen == ["wardrobe-text", "wardrobe-cloud-fallback"]
    seen.clear()
    with pytest.raises(llm.RouteError):  # the reviewer never falls back
        await llm.call_stage("buy_review", "x", ReviewResult, role="review")
    assert seen == ["wardrobe-review"]


async def test_no_fallback_when_unset(router):
    router.post(LLM).mock(return_value=httpx.Response(503))
    with pytest.raises(llm.RouteError):
        await llm.call_stage("gaps", "x", GapsResult, role="text")


async def test_json_schema_rejected_falls_back_to_json_object(router):
    formats = []

    def handler(request):
        fmt = json.loads(request.content)["response_format"]["type"]
        formats.append(fmt)
        return httpx.Response(400, text="json_schema unsupported") if fmt == "json_schema" else ok(json.dumps(GAPS))

    router.post(LLM).mock(side_effect=handler)
    await llm.call_stage("gaps", "x", GapsResult, role="text")
    assert formats == ["json_schema", "json_object"]


async def test_client_error_is_not_retried_or_fallen_back(router, monkeypatch):
    monkeypatch.setenv("FALLBACK_MODEL", "other")
    get_settings.cache_clear()
    route = router.post(LLM).mock(return_value=httpx.Response(401, text="bad key"))
    with pytest.raises(llm.LLMError) as e:
        await llm.call_stage("gaps", "x", GapsResult, role="text")
    assert not isinstance(e.value, llm.RouteError) and route.call_count == 1


async def test_images_resized_and_capped(router):
    route = router.post(LLM).mock(return_value=ok(json.dumps(GAPS)))
    big = io.BytesIO()
    Image.new("RGBA", (4000, 3000), (10, 20, 30, 255)).save(big, "PNG")
    await llm.call_stage("gaps", "x", GapsResult, role="vision", images=[big.getvalue()])
    part = json.loads(route.calls[0].request.content)["messages"][1]["content"][1]
    import base64
    data = base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
    img = Image.open(io.BytesIO(data))
    assert img.format == "JPEG" and max(img.size) == 1280
    with pytest.raises(llm.LLMError, match="limit is 6"):
        await llm.call_stage("gaps", "x", GapsResult, role="vision", images=[jpeg()] * 7)


def test_removed_settings_refused(monkeypatch):
    for name in ("LOCAL_EXTRA_BODY", "FALLBACK_TO_CLOUD", "CLOUD_REVIEW_MODEL"):
        monkeypatch.setenv(name, "x")
        get_settings.cache_clear()
        with pytest.raises(ConfigError, match=name):
            get_settings()
        monkeypatch.delenv(name)
    get_settings.cache_clear()


def test_removed_settings_refused_from_env_file(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("LOCAL_VISION_MODEL=qwen3-vl\n")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="LOCAL_VISION_MODEL"):
        Settings().check_removed()


def test_api_token_and_llm_key_required_at_startup(monkeypatch):
    monkeypatch.setenv("API_TOKEN", "")
    get_settings.cache_clear()
    with pytest.raises(ConfigError, match="API_TOKEN"):
        get_settings().check_required()
    monkeypatch.setenv("API_TOKEN", "t")
    monkeypatch.setenv("LLM_API_KEY", "")
    get_settings.cache_clear()
    with pytest.raises(ConfigError, match="LLM_API_KEY"):
        get_settings().check_required()


async def test_unset_token_fails_closed(monkeypatch):
    monkeypatch.setenv("API_TOKEN", "")
    get_settings.cache_clear()
    from app.main import app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test") as c:
        assert (await c.get("/catalogue", headers={"Authorization": "Bearer "})).status_code == 503
