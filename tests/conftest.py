"""Test fixtures: real Postgres, fake Immich, fake models, fake weather (all via respx)."""
from __future__ import annotations

import io
import json
import os
import re

import httpx
import pytest
import respx
from PIL import Image

TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres@localhost:54329/wardrobe_test")


def jpeg(colour=(200, 200, 200), size=(400, 600)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    monkeypatch.setenv("IMMICH_URL", "http://immich.test")
    monkeypatch.setenv("IMMICH_API_KEY", "k")
    monkeypatch.setenv("WARDROBE_ALBUM_ID", "album-1")
    monkeypatch.setenv("LOCAL_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("CLOUD_BASE_URL", "http://cloud.test/v1")
    monkeypatch.setenv("CLOUD_API_KEY", "c")
    monkeypatch.setenv("CLOUD_REVIEW_MODEL", "reviewer")
    monkeypatch.setenv("CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://wardrobe.test")
    monkeypatch.setenv("SYNC_CRON", "")
    from app.config import get_settings
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
async def pool(env):
    from app import db
    p = await db.connect(TEST_DB)
    await p.execute("TRUNCATE items, album_assets, wear_log, buy_checks, gap_reports RESTART IDENTITY")
    yield p
    await db.close()


class FakeImmich:
    """album: asset_id -> {checksum, note, colour}"""

    def __init__(self):
        self.assets: dict[str, dict] = {}

    def add(self, aid, note, checksum="c1", colour=(200, 200, 200)):
        self.assets[aid] = {"checksum": checksum, "note": note, "colour": colour}

    def album(self, request):
        return httpx.Response(200, json={
            "id": "album-1", "assetCount": len(self.assets),
            "assets": [{"id": a, "checksum": v["checksum"], "type": "IMAGE"} for a, v in self.assets.items()]})

    def asset(self, request, aid):
        return httpx.Response(200, json={"id": aid, "exifInfo": {"description": self.assets[aid]["note"]}})

    def thumb(self, request, aid):
        return httpx.Response(200, content=jpeg(self.assets[aid]["colour"]), headers={"content-type": "image/jpeg"})


class FakeLLM:
    """Routes by stage heading in the system prompt; handlers return dicts (or str for raw replies)."""

    def __init__(self):
        self.handlers: dict[str, object] = {}
        self.calls: list[dict] = []

    def __call__(self, request):
        body = json.loads(request.content)
        system = body["messages"][0]["content"]
        m = re.search(r"# Stage: (.+)", system)
        stage = {"catalogue one photo": "catalogue", "gap analysis": "gaps", "outfit generator": "outfits",
                 "buy or skip (first pass)": "buy", "buy or skip (second opinion)": "review"}[m.group(1).strip()]
        user = body["messages"][1]["content"]
        text = user if isinstance(user, str) else user[0]["text"]
        if len(body["messages"]) > 2:
            text += "\n" + str(body["messages"][-1]["content"])
        self.calls.append({"stage": stage, "model": body["model"], "text": text, "host": request.url.host,
                           "images": 0 if isinstance(user, str) else len(user) - 1})
        h = self.handlers[stage]
        out = h(text) if callable(h) else h
        content = out if isinstance(out, str) else json.dumps(out)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def hourly_weather():
    hours = [f"2026-12-12T{h:02d}:00" for h in range(24)]
    return {"hourly": {"time": hours, "temperature_2m": [6.0] * 24, "apparent_temperature": [3.0] * 24,
                       "precipitation_probability": [70] * 24, "precipitation": [0.4] * 24,
                       "wind_speed_10m": [25.0] * 24}}


@pytest.fixture
def fakes(pool):
    imm, llm = FakeImmich(), FakeLLM()
    with respx.mock(assert_all_called=False) as router:
        router.get("http://immich.test/api/albums/album-1").mock(side_effect=imm.album)
        router.get(url__regex=r"http://immich.test/api/assets/(?P<aid>[^/]+)/thumbnail").mock(side_effect=imm.thumb)
        router.get(url__regex=r"http://immich.test/api/assets/(?P<aid>[^/]+)$").mock(side_effect=imm.asset)
        router.post("http://llm.test/v1/chat/completions").mock(side_effect=llm)
        router.post("http://cloud.test/v1/chat/completions").mock(side_effect=llm)
        router.get(url__startswith="https://api.open-meteo.com/").mock(
            return_value=httpx.Response(200, json=hourly_weather()))
        yield {"immich": imm, "llm": llm, "router": router}
