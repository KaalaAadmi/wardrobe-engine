"""The routes YETI needs: second opinions, history, photos, collages, outfit sets."""
from __future__ import annotations

import httpx
import pytest

from app import db
from tests.conftest import IP, LLM, jpeg
from tests.test_flows import SHOP, initial_album

H = {"Authorization": "Bearer test-token"}

FIRST = {"verdict": "BUY", "reason": "fills your top gap", "colourway": {"pick": "Rust"},
         "pairs": [{"items": ["NEW", "T-001", "B-001", "S-001"], "occasion": "date"}]}
REVIEW = {"agree": False, "verdict": "SKIP", "reason": "L-001 already does this job", "corrections": []}


@pytest.fixture
async def client(fakes):
    from app.main import app
    fakes["router"].route(host="api.test").pass_through()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test",
                                 headers=H) as c:
        yield c


def shop(fakes):
    r = fakes["router"]
    r.get(f"https://{IP['shop.test']}/p/1").mock(return_value=httpx.Response(200, text=SHOP))
    r.get(f"https://{IP['shop.test']}/img/rust.jpg").mock(return_value=httpx.Response(200, content=jpeg((180, 80, 40))))
    r.get(f"https://{IP['cdn.shop']}/stone.jpg").mock(return_value=httpx.Response(200, content=jpeg((200, 190, 170))))
    fakes["llm"].handlers.update({"buy": FIRST, "review": REVIEW})


def stages(fakes, name):
    return [c for c in fakes["llm"].calls if c["stage"] == name]


async def buy(client):
    r = await client.post("/buy-check", json={"url": "https://shop.test/p/1", "note": "EUR 79"})
    assert r.status_code == 200
    return r.json()


# ---------- second opinion ----------

async def test_buy_check_never_calls_the_review_route(client, fakes):
    await initial_album(fakes)
    shop(fakes)
    out = await buy(client)
    assert out["review"] is None and out["second_opinion"] == "available"
    assert not stages(fakes, "review")
    models = [p["model"] for p in fakes["llm"].payloads]
    assert "wardrobe-review" not in models


async def test_second_opinion_on_request_is_stored_and_reused(client, fakes):
    await initial_album(fakes)
    shop(fakes)
    check_id = (await buy(client))["id"]
    url = f"/buy-check/{check_id}/second-opinion"

    first = (await client.post(url)).json()
    assert first["review"]["verdict"] == "SKIP" and first["requested_at"]
    assert "Second opinion disagrees" in first["text"]
    [call] = stages(fakes, "review")
    assert call["model"] == "wardrobe-review" and call["images"] == 2
    for expected in ("FIRST_PASS", "PAIRS_CHECK", "CATALOGUE", "SHOP_CONTENT", "EUR 79"):
        assert expected in call["text"]

    again = (await client.post(url)).json()
    assert again["requested_at"] == first["requested_at"] and len(stages(fakes, "review")) == 1

    fakes["llm"].handlers["review"] = {**REVIEW, "agree": True, "verdict": "BUY", "reason": "on reflection, yes"}
    fresh = (await client.post(url, params={"again": "true"})).json()
    assert fresh["review"]["agree"] is True and len(stages(fakes, "review")) == 2
    assert await db.pool().fetchval("SELECT count(*) FROM second_opinions WHERE check_id=$1", check_id) == 2
    assert (await client.post(url)).json()["review"]["verdict"] == "BUY"  # latest one


@pytest.mark.parametrize("broken", ["route fails", "model unset"])
async def test_second_opinion_502_when_the_reviewer_is_unavailable(client, fakes, monkeypatch, broken):
    await initial_album(fakes)
    shop(fakes)
    check_id = (await buy(client))["id"]
    if broken == "model unset":
        from app.config import get_settings
        monkeypatch.setenv("REVIEW_MODEL", "")
        get_settings.cache_clear()
    else:
        fakes["llm"].handlers["review"] = httpx.Response(500, text="boom")
    r = await client.post(f"/buy-check/{check_id}/second-opinion")
    assert r.status_code == 502 and r.json()["error"]
    assert await db.pool().fetchval("SELECT count(*) FROM second_opinions") == 0


async def test_second_opinion_unknown_check_and_auth(client, fakes):
    assert (await client.post("/buy-check/999/second-opinion")).status_code == 404
    assert (await client.post("/buy-check/999/second-opinion", headers={"Authorization": ""})).status_code == 401
