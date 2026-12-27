"""The routes YETI needs: second opinions, history, photos, collages, outfit sets."""
from __future__ import annotations

import io

import httpx
import pytest
from PIL import Image, ImageChops, ImageDraw

from app import catalogue, cutout, db
from app.imaging import flatlay
from tests.conftest import IP, jpeg, shape
from tests.test_flows import COAT, GAPS, SHOP, initial_album, outfit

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


# ---------- cut-outs ----------

async def full_sync():
    summary = await catalogue.sync()
    await catalogue.make_cutouts()
    return summary


def one_photo(fakes, photo_type="hanger", image=None, **item):
    """An album with one photo, catalogued as `photo_type`. Returns the FakeImmich."""
    imm = fakes["immich"]
    imm.add("a-coat", "coat", image=image or shape())
    fakes["llm"].handlers.update({"catalogue": {"photo_type": photo_type, "items": [{**COAT, **item}]}, "gaps": GAPS})
    return imm


def picture(response) -> Image.Image:
    assert response.status_code == 200, response.text
    return Image.open(io.BytesIO(response.content))


async def test_cutout_has_transparent_corners(client, fakes):
    one_photo(fakes, image=shape(size=(1200, 1600), texture=False))
    await full_sync()
    assert (await client.get("/items/L-001")).json()["cutout"] == "ok"
    r = await client.get("/items/L-001/photo")
    img = picture(r)
    assert r.headers["content-type"] == "image/png" and img.mode == "RGBA" and max(img.size) <= 1280
    w, h = img.size
    assert {img.getpixel(p)[3] for p in [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]} == {0}
    assert img.getpixel((w // 2, h // 2))[3] == 255
    crop = await client.get("/items/L-001/photo", params={"kind": "crop"})
    assert crop.headers["content-type"] == "image/jpeg" and max(picture(crop).size) <= 1280


async def test_cutout_cached_by_checksum_and_recut_after_an_edit(client, fakes, segmenter):
    imm = one_photo(fakes)
    await full_sync()
    first = (await client.get("/items/L-001/photo")).content
    imm.assets["a-coat"]["note"] = "overshirt"  # re-catalogued, but the same pixels and box
    await full_sync()
    await client.get("/items/L-001/photo")
    assert len(segmenter) == 1 and (await client.get("/items/L-001/photo")).content == first

    imm.assets["a-coat"].update(checksum="c2", image=shape(rect=(0.3, 0.2, 0.7, 0.8)))
    await full_sync()
    second = (await client.get("/items/L-001/photo")).content
    assert len(segmenter) == 2 and second != first and second.startswith(b"\x89PNG")


async def test_failed_cutout_never_fails_the_sync_and_is_retried(client, fakes, monkeypatch):
    one_photo(fakes)
    real = cutout.segment

    def boom(img):
        raise MemoryError("model fell over")

    monkeypatch.setattr(cutout, "segment", boom)
    s = await full_sync()
    assert s["added"] == ["L-001"] and s["errors"] == []
    assert (await client.get("/items/L-001")).json()["cutout"] == "none"
    assert picture(await client.get("/items/L-001/photo")).format == "JPEG"
    monkeypatch.setattr(cutout, "segment", real)
    await full_sync()
    assert picture(await client.get("/items/L-001/photo")).format == "PNG"


@pytest.mark.parametrize("rect", [(0.5, 0.5, 0.52, 0.52), (-0.1, -0.1, 1.1, 1.1), (-0.1, -0.1, 0.8, 1.1)])
async def test_suspicious_mask_falls_back_to_the_crop(client, fakes, monkeypatch, rect):
    one_photo(fakes)

    def mask(img):  # too small; everything; touching three edges
        m = Image.new("L", img.size, 0)
        w, h = img.size
        ImageDraw.Draw(m).rectangle([rect[0] * w, rect[1] * h, rect[2] * w, rect[3] * h], fill=255)
        return m

    monkeypatch.setattr(cutout, "segment", mask)
    await full_sync()
    assert (await client.get("/items/L-001")).json()["cutout"] == "use_crop"
    assert picture(await client.get("/items/L-001/photo")).format == "JPEG"


@pytest.mark.parametrize("photo_type", ["on_body", "mirror_selfie", "mixed", "something new"])
async def test_photos_of_a_person_are_never_cut_out(client, fakes, segmenter, photo_type):
    one_photo(fakes, photo_type=photo_type)
    await full_sync()
    assert (await client.get("/items/L-001")).json()["cutout"] == "use_crop"
    await client.patch("/items/L-001", json={"cutout": "redo"})
    assert (await client.get("/items/L-001")).json()["cutout"] == "use_crop" and not segmenter
    assert picture(await client.get("/items/L-001/photo")).format == "JPEG"


async def test_patch_forces_the_crop_until_redo(client, fakes, segmenter):
    imm = one_photo(fakes)
    await full_sync()
    r = await client.patch("/items/L-001", json={"cutout": "use_crop"})
    assert r.json()["cutout"] == "use_crop"
    imm.assets["a-coat"].update(checksum="c2")  # an edit doesn't undo your choice
    await full_sync()
    assert picture(await client.get("/items/L-001/photo")).format == "JPEG" and len(segmenter) == 1
    r = await client.patch("/items/L-001", json={"cutout": "redo"})
    assert r.json()["cutout"] == "none"  # made after the reply
    assert (await client.get("/items/L-001")).json()["cutout"] == "ok"
    assert picture(await client.get("/items/L-001/photo")).format == "PNG" and len(segmenter) == 2

    r = await client.patch("/items/L-001", json={"cutout": "nope", "status": "out"})
    assert r.status_code == 400 and (await client.get("/items/L-001")).json()["status"] == "active"


async def test_photo_route_404_and_401(client, fakes):
    assert (await client.get("/items/T-404/photo")).status_code == 404
    await db.pool().execute("INSERT INTO items (id, attrs, status, source) VALUES ('T-009', $1, 'active', 'purchase')",
                            {"category": "top"})
    r = await client.get("/items/T-009/photo")
    assert r.status_code == 404 and r.json()["error"]
    assert (await client.get("/items/T-009/photo", headers={"Authorization": ""})).status_code == 401


async def test_purchase_returns_its_product_image_cut_out(client, fakes):
    await initial_album(fakes)
    shop(fakes)
    fakes["router"].get(f"https://{IP['shop.test']}/img/rust.jpg").mock(
        return_value=httpx.Response(200, content=shape(fg=(180, 80, 40))))

    def catalogue_shop_shot(text):
        return {"photo_type": "product_shot", "items": [{**COAT, "name": "rust jacket"}]}

    check_id = (await buy(client))["id"]
    fakes["llm"].handlers["catalogue"] = catalogue_shop_shot
    item = (await client.post(f"/buy-check/{check_id}/decision", json={"decision": "bought"})).json()["item"]
    assert item["cutout"] == "none"  # made after the reply
    assert (await client.get(f"/items/{item['id']}")).json()["cutout"] == "ok"
    assert picture(await client.get(f"/items/{item['id']}/photo")).mode == "RGBA"


def test_model_weights_are_never_downloaded_at_run_time(env, tmp_path, monkeypatch):
    monkeypatch.setenv("U2NET_HOME", str(tmp_path / "no-weights"))
    with pytest.raises(RuntimeError, match="nothing is downloaded"):
        cutout._model()


async def test_sync_replies_before_cutting_out(client, fakes, segmenter):
    one_photo(fakes)
    await catalogue.sync()
    assert not segmenter  # the sync itself never waits on the model
    r = await client.post("/sync")  # the route queues the cut-outs behind its reply
    assert r.status_code == 200 and (await client.get("/items/L-001")).json()["cutout"] == "ok"


async def test_scheduled_sync_cuts_out_even_with_nothing_to_report(client, fakes, segmenter):
    from app.main import scheduled_sync
    one_photo(fakes)
    await catalogue.sync()
    await scheduled_sync()  # nothing changed, so nothing is posted
    assert len(segmenter) == 1


@pytest.mark.parametrize(("changed", "posts"), [(False, 0), (True, 1)])
async def test_scheduled_sync_does_not_repost_old_pending_items(client, monkeypatch, changed, posts):
    from app import main
    sent = []

    async def summary():
        return {"changed": changed, "errors": [], "pending": [{"id": "T-001"}]}

    async def post(text):
        sent.append(text)

    monkeypatch.setattr(catalogue, "sync", summary)
    monkeypatch.setattr(main.notify, "post", post)
    monkeypatch.setattr(main.notify, "render_sync", lambda s: "report")
    await main.scheduled_sync()
    assert len(sent) == posts


@pytest.mark.parametrize("seen_as", ["on_body", "product_shot"])
async def test_a_shop_photo_with_a_model_in_it_is_not_cut_out(client, fakes, segmenter, seen_as):
    await initial_album(fakes)
    await catalogue.make_cutouts()  # so the only one left to make is the bought item's
    segmenter.clear()
    shop(fakes)
    check_id = (await buy(client))["id"]
    fakes["llm"].handlers["catalogue"] = {"photo_type": seen_as, "items": [COAT]}
    item = (await client.post(f"/buy-check/{check_id}/decision", json={"decision": "bought"})).json()["item"]
    assert "If a person is wearing it, photo_type is on_body" in stages(fakes, "catalogue")[-1]["text"]
    status = (await client.get(f"/items/{item['id']}")).json()["cutout"]
    if seen_as == "on_body":
        assert status == "use_crop" and not segmenter


# ---------- collages ----------

def solid(colour, size=(300, 300), alpha=True) -> Image.Image:
    return Image.new("RGBA" if alpha else "RGB", size, colour)


def box_of(img, colour):
    """Bounding box of the pixels that are exactly `colour`."""
    diff = ImageChops.difference(img.convert("RGB"), Image.new("RGB", img.size, colour)).convert("L")
    return diff.point(lambda v: 255 if v == 0 else 0).getbbox()


RED, GREEN, BLUE, PINK, GOLD = (200, 0, 0), (0, 150, 0), (0, 0, 200), (230, 0, 230), (200, 160, 0)


def render_flatlay(pieces, **kw) -> Image.Image:
    return Image.open(io.BytesIO(flatlay(pieces, **{"background": "#F4F0E8", **kw})))


def test_flatlay_is_1080x1350_arranged_by_slot_and_never_stretched():
    img = render_flatlay([("shoes", solid(RED, (400, 200)), True), ("top", solid(GREEN, (300, 360)), True),
                          ("bottom", solid(BLUE, (300, 700)), True), ("layer", solid(PINK), True),
                          ("accessory", solid(GOLD), True)])
    assert img.size == (1080, 1350) and img.convert("RGB").getpixel((0, 0)) == (244, 240, 232)
    top, bottom, shoes = (box_of(img, c) for c in (GREEN, BLUE, RED))
    middle = lambda b, axis: (b[axis] + b[axis + 2]) / 2
    assert middle(top, 1) < middle(bottom, 1) < middle(shoes, 1)
    assert middle(box_of(img, PINK), 0) < middle(top, 0) < middle(box_of(img, GOLD), 0)
    for b, ratio in ((shoes, 2.0), (bottom, 300 / 700), (box_of(img, GOLD), 1.0)):
        assert abs((b[2] - b[0]) / (b[3] - b[1]) - ratio) < 0.03


def test_flatlay_frames_a_crop_and_labels_only_when_asked():
    img = render_flatlay([("top", solid(GREEN, alpha=False), False)])
    x1, y1, x2, y2 = box_of(img, GREEN)
    assert img.convert("RGB").getpixel((x1 - 4, (y1 + y2) // 2)) == (255, 255, 255)  # the frame
    assert img.convert("RGB").getpixel((x1 - 13, y1 - 13)) != (255, 255, 255)        # rounded corner
    plain = [("top", solid(GREEN), True)]
    assert flatlay(plain, "#F4F0E8") != flatlay(plain, "#F4F0E8", label="Olive and white")


async def test_outfit_collage_uses_cutouts_and_is_served_only_with_the_token(client, fakes, monkeypatch):
    await initial_album(fakes)
    await client.patch("/items/T-001", json={"cutout": "use_crop"})  # no cut-out: the crop goes in
    fakes["llm"].handlers["outfits"] = {"outfits": [outfit(1, "Plain", "T-001", "B-001", "S-001")]}
    [url] = (await client.post("/outfits", json={"occasion": "date", "collages": 1})).json()["collages"]
    path = url.removeprefix("http://wardrobe.test")
    r = await client.get(path)
    assert r.headers["content-type"] == "image/png" and picture(r).size == (1080, 1350)
    assert (await client.get(path, headers={"Authorization": ""})).status_code == 401


@pytest.mark.parametrize("name", ["%2e%2e%2fsecret.png", "..%2fsecret.png", "%2e%2e/%2e%2e/etc/passwd",
                                  "%2Fetc%2Fpasswd", "/etc/passwd", "0123456789ab.png%00", "nothere.png"])
async def test_collage_route_cannot_leave_its_folder(client, name):
    from app.config import get_settings
    d = get_settings().cache_dir
    (d / "collages").mkdir(parents=True, exist_ok=True)
    (d / "secret.png").write_bytes(b"secret")
    r = await client.get(f"/files/collages/{name}")
    assert r.status_code == 404 and b"secret" not in r.content and b"root:" not in r.content


def test_collage_background_must_be_a_colour(env, monkeypatch):
    from app.config import get_settings
    monkeypatch.setenv("COLLAGE_BACKGROUND", "warmish")
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="warmish"):
        get_settings()


# ---------- outfit sets ----------

A = outfit(1, "A", "T-001", "B-001", "S-001")
B = outfit(2, "B", "T-002", "B-001", "S-001")
C = outfit(3, "C", "T-001", "B-001", "S-001", ["L-001"])
D = outfit(4, "D", "T-001", "B-001", "S-001", ["L-002"])


def stylist(fakes, *answers):
    """Each model call returns the next list of outfits; the last one repeats."""
    queue = list(answers)
    fakes["llm"].handlers["outfits"] = lambda text: {"outfits": queue.pop(0) if len(queue) > 1 else queue[0]}


async def ask(client, **body):
    r = await client.post("/outfits", json={"occasion": "date", "when": "tonight", "collages": 1, **body})
    assert r.status_code == 200, r.text
    return r.json()


async def test_outfit_set_and_suggestions_are_stored(client, fakes):
    await initial_album(fakes)
    stylist(fakes, [A, B])
    out = await ask(client, source="brief")
    [row] = await db.pool().fetch("SELECT * FROM outfit_sets")
    assert row["id"] == out["set_id"] and row["source"] == "brief" and row["previous_set_id"] is None
    assert row["request"]["occasion"] == "date" and row["request"]["when"] == "tonight"
    assert row["request"]["location"] == "Dublin" and "18:00" in row["request"]["window"]
    assert row["weather"]["rain_probability_max_pct"] == 70
    sug = await db.pool().fetch("SELECT * FROM outfit_suggestions ORDER BY rank")
    assert [s["id"] for s in sug] == [o["suggestion_id"] for o in out["outfits"]]
    assert sug[0]["item_ids"] == ["T-001", "B-001", "S-001"] and sug[0]["outfit"]["name"] == "A"
    assert out["collages"][0].endswith(sug[0]["collage"]) and sug[1]["collage"] is None
    assert sug[0]["chosen_at"] is None
    assert (await client.post("/outfits", json={"occasion": "x", "source": "carrier pigeon"})).status_code == 422


async def test_another_never_repeats_a_combination_across_the_chain(client, fakes, monkeypatch):
    await initial_album(fakes)
    stylist(fakes, [A], [A, B], [A, B], [B, C], [B, C], [A, C, D, D])  # the model keeps repeating itself
    first = await ask(client)
    weather_calls = len([c for c in fakes["router"].calls if "/v1/forecast" in str(c.request.url)])

    second = (await client.post(f"/outfits/{first['set_id']}/another")).json()
    third = (await client.post(f"/outfits/{second['set_id']}/another", json={"source": "discord"})).json()
    again_from_first = (await client.post(f"/outfits/{first['set_id']}/another")).json()

    names = [[o["name"] for o in s["outfits"]] for s in (first, second, third)]
    assert names == [["A"], ["B"], ["C"]]
    assert [o["name"] for o in again_from_first["outfits"]] == ["D"]  # a sibling branch counts too, once
    assert len([c for c in fakes["router"].calls if "/v1/forecast" in str(c.request.url)]) == weather_calls
    calls = stages(fakes, "outfits")
    assert "ALREADY_SHOWN_DO_NOT_REPEAT" in calls[1]["text"] and "B-001 + S-001 + T-001" in calls[1]["text"]
    assert second["request"] == first["request"] and second["weather"] == first["weather"]
    rows = await db.pool().fetch("SELECT previous_set_id, source FROM outfit_sets ORDER BY id")
    assert [tuple(r) for r in rows][1:3] == [(first["set_id"], "chat"), (second["set_id"], "discord")]


async def test_another_says_so_when_there_is_nothing_new(client, fakes):
    await initial_album(fakes)
    stylist(fakes, [A])
    first = await ask(client)
    r = await client.post(f"/outfits/{first['set_id']}/another")
    out = r.json()
    assert r.status_code == 200 and out["outfits"] == [] and "Nothing new" in out["text"] and out["set_id"]
    assert await db.pool().fetchval("SELECT previous_set_id FROM outfit_sets WHERE id=$1",
                                    out["set_id"]) == first["set_id"]
    assert (await client.post("/outfits/999/another")).status_code == 404


async def test_wear_by_suggestion(client, fakes):
    await initial_album(fakes)
    stylist(fakes, [A, B])
    a, b = (await ask(client))["outfits"]
    w = (await client.post("/wears", json={"suggestion_id": b["suggestion_id"]})).json()
    assert w["item_ids"] == ["T-002", "B-001", "S-001"]
    chosen = dict(await db.pool().fetch("SELECT id, chosen_at IS NOT NULL FROM outfit_suggestions"))
    assert chosen == {a["suggestion_id"]: False, b["suggestion_id"]: True}
    w = (await client.post("/wears", json={"suggestion_id": a["suggestion_id"], "item_ids": ["t-001"]})).json()
    assert w["item_ids"] == ["T-001"]  # what you actually wore wins
    assert (await client.post("/wears", json={"suggestion_id": 999})).status_code == 404
    assert (await client.post("/wears", json={})).status_code == 400
    assert await db.pool().fetchval("SELECT count(*) FROM wear_log") == 2


async def test_outfit_set_history_order_limits_and_auth(client, fakes):
    await initial_album(fakes)
    stylist(fakes, [A], [B])
    first = await ask(client)
    second = (await client.post(f"/outfits/{first['set_id']}/another")).json()
    sets = (await client.get("/outfit-sets")).json()["sets"]
    assert [s["id"] for s in sets] == [second["set_id"], first["set_id"]]
    assert sets[0]["previous_set_id"] == first["set_id"] and sets[0]["source"] == "chat"
    assert sets[1]["request"]["occasion"] == "date" and sets[1]["created_at"]
    assert sets[1]["suggestions"] == [{"id": first["outfits"][0]["suggestion_id"], "rank": 1, "name": "A",
                                       "item_ids": ["T-001", "B-001", "S-001"], "has_collage": True,
                                       "chosen_at": None}]
    assert len((await client.get("/outfit-sets", params={"limit": 1})).json()["sets"]) == 1
    for bad in (0, 101):
        assert (await client.get("/outfit-sets", params={"limit": bad})).status_code == 422
    assert (await client.get("/outfit-sets", headers={"Authorization": ""})).status_code == 401
    assert (await client.post("/outfits/1/another", headers={"Authorization": ""})).status_code == 401


# ---------- buy-check history ----------

async def test_buy_check_history(client, fakes):
    await initial_album(fakes)
    shop(fakes)
    old = (await buy(client))["id"]
    new = (await buy(client))["id"]
    await client.post(f"/buy-check/{old}/second-opinion")
    await client.post(f"/buy-check/{old}/second-opinion", params={"again": "true"})
    await client.post(f"/buy-check/{old}/decision", json={"decision": "skipped"})
    checks = (await client.get("/buy-checks")).json()["checks"]
    assert [c["id"] for c in checks] == [new, old]
    assert set(checks[0]) == {"id", "created_at", "url", "note", "product_name", "first_verdict", "second_opinions",
                              "decision", "item_id"}
    assert checks[0]["second_opinions"] == [] and checks[0]["decision"] is None
    c = checks[1]
    assert c["url"] == "https://shop.test/p/1" and c["note"] == "EUR 79" and c["product_name"] == "Wool Overshirt"
    assert c["first_verdict"] == "BUY" and c["decision"] == "skipped"
    assert [(o["verdict"], o["agree"]) for o in c["second_opinions"]] == [("SKIP", False)] * 2
    assert c["second_opinions"][0]["requested_at"] <= c["second_opinions"][1]["requested_at"]
    assert len((await client.get("/buy-checks", params={"limit": 1})).json()["checks"]) == 1
    for bad in (0, 101):
        assert (await client.get("/buy-checks", params={"limit": bad})).status_code == 422
    assert (await client.get("/buy-checks", headers={"Authorization": ""})).status_code == 401
