"""Test fixtures: real Postgres; fake LiteLLM, Immich v3, DNS and outside sites (respx).

Outside URLs go through the real fetch guard: FakeDNS answers lookups, and respx serves the
pinned IP the guard connects to.
"""
from __future__ import annotations

import io
import json
import os
import re
import socket
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import respx
from PIL import Image, ImageChops, ImageDraw

TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres@localhost:54329/wardrobe_test")
LLM = "http://litellm.test/v1/chat/completions"
IMMICH = "http://immich.test/api"
ALBUM = "0b0b0b0b-0000-4000-8000-000000000001"

# Public test addresses (TEST-NET ranges aren't global, so use real public space)
IP = {
    "shop.test": "93.184.216.34",
    "cdn.shop": "93.184.216.35",
    "api.open-meteo.com": "93.184.216.40",
    "geocoding-api.open-meteo.com": "93.184.216.41",
    "discord.test": "93.184.216.50",
}


# Stub prompts: the real prompts/ hold a private profile and are never read by tests. The app's
# default points at them, so point it nowhere for anything the `env` fixture doesn't cover.
os.environ["PROMPTS_DIR"] = NO_PROMPTS = "/nonexistent/prompts"
STAGES = {"catalogue": "catalogue one photo", "gaps": "gap analysis", "outfits": "outfit generator",
          "buy_or_skip": "buy or skip (first pass)", "buy_review": "buy or skip (second opinion)"}


def jpeg(colour=(200, 200, 200), size=(400, 600)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, "JPEG")
    return buf.getvalue()


def shape(bg=(235, 235, 235), fg=(40, 60, 140), size=(600, 800), rect=(0.2, 0.15, 0.8, 0.85),
          texture=False) -> bytes:
    """A generated "garment": a rounded shape on a plain or lightly textured background."""
    img = Image.new("RGB", size, bg)
    d = ImageDraw.Draw(img)
    if texture:
        for x in range(0, size[0], 12):
            d.line([(x, 0), (x, size[1])], fill=tuple(v - 12 for v in bg), width=4)
    w, h = size
    d.rounded_rectangle([rect[0] * w, rect[1] * h, rect[2] * w, rect[3] * h], radius=40, fill=fg)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=95)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def segmenter(monkeypatch):
    """Stands in for the rembg model: foreground is whatever differs from the top-left pixel."""
    from app import cutout
    calls: list[tuple[int, int]] = []

    def fake(img):
        calls.append(img.size)
        rgb = img.convert("RGB")
        diff = ImageChops.difference(rgb, Image.new("RGB", rgb.size, rgb.getpixel((0, 0)))).convert("L")
        return diff.point(lambda v: 255 if v > 30 else 0)

    monkeypatch.setattr(cutout, "segment", fake)
    monkeypatch.setattr(cutout, "_new_pool", lambda: ThreadPoolExecutor(1))  # in-process, so the fake applies
    return calls


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith(("LOCAL_", "CLOUD_")) or k in ("FALLBACK_TO_CLOUD",):
            monkeypatch.delenv(k)
    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    monkeypatch.setenv("IMMICH_URL", "http://immich.test")
    monkeypatch.setenv("IMMICH_API_KEY", "k")
    monkeypatch.setenv("WARDROBE_ALBUM_ID", ALBUM)
    monkeypatch.setenv("LLM_BASE_URL", "http://litellm.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "sk-wardrobe")
    monkeypatch.setenv("API_TOKEN", "test-token")
    monkeypatch.setenv("CACHE_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://wardrobe.test")
    monkeypatch.setenv("SYNC_CRON", "")
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "profile.md").write_text("STUB PROFILE")
    for stage, heading in STAGES.items():
        (prompts / f"{stage}.md").write_text(f"# Stage: {heading}\n")
    monkeypatch.setenv("PROMPTS_DIR", str(prompts))
    from app.config import get_settings
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
async def pool(env):
    from app import db
    p = await db.connect(TEST_DB)
    await p.execute("TRUNCATE items, album_assets, wear_log, buy_checks, second_opinions, gap_reports, outfit_sets, outfit_suggestions RESTART IDENTITY")
    yield p
    await db.close()


class FakeDNS:
    def __init__(self):
        self.records: dict[str, list[str] | object] = dict((k, [v]) for k, v in IP.items())
        self.lookups: list[str] = []

    async def __call__(self, host: str, port: int) -> list[str]:
        self.lookups.append(host)
        rec = self.records.get(host)
        if rec is None:
            raise socket.gaierror(f"no such host {host}")
        return rec(host) if callable(rec) else list(rec)


@pytest.fixture
def dns(monkeypatch):
    from app import safefetch
    d = FakeDNS()
    monkeypatch.setattr(safefetch, "resolver", d)
    return d


class FakeImmich:
    """Immich v3: the album endpoint has no assets; search/metadata pages with a cursor.
    legacy=True behaves like a server before v3.2 (rejects "filter", pages with "page")."""

    def __init__(self, page_size: int = 3):
        self.assets: dict[str, dict] = {}
        self.page_size = page_size
        self.legacy = False
        self.search_bodies: list[dict] = []
        self.detail_calls = 0
        self.thumb_params: list[dict] = []

    def add(self, aid, note, checksum="c1", colour=(200, 200, 200), thumbhash="th1", **extra):
        self.assets[aid] = {"checksum": checksum, "note": note, "colour": colour, "thumbhash": thumbhash, **extra}

    def _dto(self, aid):
        v = self.assets[aid]
        return {"id": aid, "checksum": v["checksum"], "thumbhash": v["thumbhash"], "type": v.get("type", "IMAGE"),
                "isTrashed": v.get("isTrashed", False), "isOffline": False,
                "exifInfo": {"description": v["note"] or None}}

    def album(self, request):
        return httpx.Response(200, json={"id": ALBUM, "albumName": "Wardrobe", "assetCount": len(self.assets)})

    def search(self, request):
        body = json.loads(request.content)
        self.search_bodies.append(body)
        ids = list(self.assets)
        if self.legacy:
            if "filter" in body:
                return httpx.Response(400, json={"message": ["property filter should not exist"]})
            assert body["albumIds"] == [ALBUM]
            page = body.get("page", 1)
            chunk = ids[(page - 1) * self.page_size: page * self.page_size]
            more = page * self.page_size < len(ids)
            return httpx.Response(200, json={"albums": {}, "assets": {
                "items": [self._dto(a) for a in chunk], "nextPage": str(page + 1) if more else None}})
        assert body["filter"]["albumIds"] == {"any": [ALBUM]} and body["withExif"] is True
        start = int(body.get("cursor") or 0)
        chunk = ids[start:start + self.page_size]
        nxt = start + self.page_size
        return httpx.Response(200, json={"albums": {}, "assets": {
            "items": [self._dto(a) for a in chunk], "count": len(chunk), "total": len(ids), "facets": [],
            "nextPage": None, "nextCursor": str(nxt) if nxt < len(ids) else None}})

    def asset(self, request, aid):
        self.detail_calls += 1
        return httpx.Response(200, json={"id": aid, "exifInfo": {"description": self.assets[aid]["note"]}})

    def thumb(self, request, aid):
        self.thumb_params.append(dict(request.url.params))
        return httpx.Response(200, content=self.assets[aid].get("image") or jpeg(self.assets[aid]["colour"]), headers={"content-type": "image/jpeg"})


class FakeLLM:
    """LiteLLM. Routes by the stage heading in the system prompt; handlers return dicts (or str)."""

    def __init__(self):
        self.handlers: dict[str, object] = {}
        self.calls: list[dict] = []
        self.payloads: list[dict] = []

    def __call__(self, request):
        assert request.headers["authorization"] == "Bearer sk-wardrobe"
        body = json.loads(request.content)
        self.payloads.append(body)
        system = body["messages"][0]["content"]
        m = re.search(r"# Stage: (.+)", system)
        stage = {"catalogue one photo": "catalogue", "gap analysis": "gaps", "outfit generator": "outfits",
                 "buy or skip (first pass)": "buy", "buy or skip (second opinion)": "review"}[m.group(1).strip()]
        user = body["messages"][1]["content"]
        text = user if isinstance(user, str) else user[0]["text"]
        if len(body["messages"]) > 2:
            text += "\n" + str(body["messages"][-1]["content"])
        self.calls.append({"stage": stage, "model": body["model"], "text": text,
                           "images": 0 if isinstance(user, str) else len(user) - 1})
        h = self.handlers[stage]
        out = h(text) if callable(h) else h
        if isinstance(out, httpx.Response):
            return out
        content = out if isinstance(out, str) else json.dumps(out)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def hourly_weather():
    hours = [f"2026-12-12T{h:02d}:00" for h in range(24)]
    return {"hourly": {"time": hours, "temperature_2m": [6.0] * 24, "apparent_temperature": [3.0] * 24,
                       "precipitation_probability": [70] * 24, "precipitation": [0.4] * 24,
                       "wind_speed_10m": [25.0] * 24}}


@pytest.fixture
def fakes(pool, dns):
    imm, llm = FakeImmich(), FakeLLM()
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{IMMICH}/albums/{ALBUM}").mock(side_effect=imm.album)
        router.post(f"{IMMICH}/search/metadata").mock(side_effect=imm.search)
        router.get(url__regex=rf"{IMMICH}/assets/(?P<aid>[^/]+)/thumbnail").mock(side_effect=imm.thumb)
        router.get(url__regex=rf"{IMMICH}/assets/(?P<aid>[^/?]+)$").mock(side_effect=imm.asset)
        router.post(LLM).mock(side_effect=llm)
        router.get(url__startswith=f"https://{IP['api.open-meteo.com']}/v1/forecast").mock(
            return_value=httpx.Response(200, json=hourly_weather()))
        yield {"immich": imm, "llm": llm, "router": router, "dns": dns}
