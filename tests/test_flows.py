"""End-to-end flows against real Postgres with fake Immich / models / weather / shop."""
from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest

from app import buycheck, catalogue, gaps, outfits
from tests.conftest import IP, jpeg

TEE = {"category": "top", "subtype": "tee", "name": "white crew tee", "colour": "optic white",
       "colour_family": "white", "undertone": "neutral", "fit": "regular", "top_length": "unknown",
       "formality": 2, "warmth": "light", "weather": "none", "confidence": 0.92}
JEANS = {"category": "bottom", "subtype": "jeans", "name": "dark straight jeans", "colour": "dark indigo",
         "colour_family": "denim", "fit": "straight", "rise": "mid", "leg": "straight", "hem_break": "slight",
         "formality": 2, "warmth": "mid", "confidence": 0.9, "box": [0, 0, 500, 1000]}
SHOES = {"category": "shoes", "subtype": "lowtop", "name": "black leather low-tops", "colour": "black",
         "colour_family": "black", "material": "leather", "formality": 3, "warmth": "mid", "confidence": 0.88,
         "box": [500, 600, 1000, 1000]}
OVERSHIRT = {"category": "layer", "subtype": "overshirt", "name": "olive wool overshirt", "colour": "washed olive",
             "colour_family": "olive", "undertone": "warm", "fit": "boxy", "top_length": "at_waistband",
             "formality": 3, "warmth": "mid", "weather": "none", "confidence": 0.9}
COAT = {"category": "layer", "subtype": "jacket", "name": "navy wax jacket", "colour": "warm navy",
        "colour_family": "navy", "fit": "regular", "top_length": "hip", "formality": 3, "warmth": "heavy",
        "weather": "water_resistant", "confidence": 0.9}


def note_of(text: str) -> str:
    m = re.search(r"OWNER_NOTE:\n(.*?)\n\n", text, re.S)
    return m.group(1).strip() if m else ""


def catalogue_handler(text: str):
    n = note_of(text)
    if n.startswith("I bought this"):
        return {"photo_type": "product_shot", "items": [{**OVERSHIRT, "name": "rust wool overshirt", "colour": "rust",
                                                          "colour_family": "rust", "possible_same_as": "L-001"}]}
    table = {
        "white tee": {"photo_type": "flat_lay", "items": [{**TEE, "possible_same_as": "T-001"}]},
        "jeans and shoes": {"photo_type": "flat_lay", "items": [JEANS, SHOES]},
        "overshirt": {"photo_type": "hanger", "items": [OVERSHIRT]},
        "coat": {"photo_type": "hanger", "items": [COAT]},
        "overshirt again": {"photo_type": "on_body", "items": [{**OVERSHIRT, "possible_same_as": "L-001"}]},
        "rust overshirt photo": {"photo_type": "on_body",
                                 "items": [{**OVERSHIRT, "name": "rust overshirt", "colour": "rust",
                                            "colour_family": "rust", "possible_same_as": "L-003"}]},
        "jeans only now": {"photo_type": "flat_lay", "items": [{**JEANS, "hem_break": "none"}]},
    }
    return table[n]


GAPS = {"summary": "Thin on warm colour near the face.", "gaps": [
    {"rank": 1, "gap": "warm mid-layer", "why": "everything up top is neutral", "unlocks": 5,
     "buy": {"item": "overshirt", "colours": ["rust"], "cut": "ends at the waistband"}, "pairs_with": ["B-001", "X-9"]}]}


async def initial_album(f):
    imm = f["immich"]
    imm.add("a-tee1", "white tee")
    imm.add("a-tee2", "white tee")
    imm.add("a-jeans", "jeans and shoes")
    imm.add("a-over", "overshirt")
    imm.add("a-coat", "coat")
    f["llm"].handlers.update({"catalogue": catalogue_handler, "gaps": GAPS})
    return await catalogue.sync()


async def test_sync_lifecycle(fakes):
    s = await initial_album(fakes)
    assert s["errors"] == []
    assert sorted(s["added"]) == ["B-001", "L-001", "L-002", "S-001", "T-001", "T-002"]
    items = {i["id"]: i for i in await catalogue.list_items(("active",))}
    # two white tees = two active items, never flagged as duplicates
    assert items["T-001"]["colour_family"] == items["T-002"]["colour_family"] == "white"
    assert items["T-002"]["possible_same_as"] is None and items["T-002"]["status"] == "active"
    assert s["fit_unknown"] == ["T-001", "T-002"]
    assert s["gaps"]["gaps"][0]["pairs_with"] == ["B-001"]  # unknown ID dropped
    # catalogue calls see items catalogued before them
    cat_calls = [c for c in fakes["llm"].calls if c["stage"] == "catalogue"]
    assert "T-001 | top | white crew tee" in cat_calls[1]["text"] and cat_calls[0]["images"] == 1
    assert {c["model"] for c in cat_calls} == {"wardrobe-vision"}
    assert {c["model"] for c in fakes["llm"].calls if c["stage"] == "gaps"} == {"wardrobe-text"}
    # v3: notes came with the search results (withExif), so no per-photo detail calls
    assert fakes["immich"].detail_calls == 0

    # nothing changed -> nothing re-catalogued, gaps not regenerated
    n = len(fakes["llm"].calls)
    s2 = await catalogue.sync()
    assert not s2["changed"] and len(fakes["llm"].calls) == n

    # same overshirt photographed again -> pending, then confirmed as the same piece
    fakes["immich"].add("a-over2", "overshirt again")
    s3 = await catalogue.sync()
    assert s3["added"] == ["L-003"] and [p["id"] for p in s3["pending"]] == ["L-003"]
    merged_into = await catalogue.resolve("L-003", "same")
    assert merged_into["id"] == "L-001"
    assert (await catalogue.get_item("L-003"))["status"] == "merged"

    # correction survives a re-catalogue of the same photo
    await catalogue.update_item("B-001", overrides={"colour": "black rinse", "colour_family": "Black"})
    fakes["immich"].add("a-jeans", "jeans only now", checksum="c2")  # photo edited + note changed
    s4 = await catalogue.sync()
    b = await catalogue.get_item("B-001")
    assert "B-001" in s4["updated"] and b["colour"] == "black rinse" and b["colour_family"] == "black"
    assert b["hem_break"] == "none"
    assert "S-001" in s4["retired"]  # shoes no longer in that photo

    # photo removed from album -> its item retired
    del fakes["immich"].assets["a-tee2"]
    s5 = await catalogue.sync()
    assert s5["retired"] == ["T-002"]
    md = catalogue.catalogue_markdown(await catalogue.list_items(("active",)))
    assert md.splitlines()[0] == "| ID | Category | Item | Colour | Fit/cut | Notes |" and "T-002" not in md


async def test_out_status_hides_item_from_outfits(fakes):
    await initial_album(fakes)
    await catalogue.update_item("T-001", status="out")
    assert "T-001" not in {i["id"] for i in await catalogue.list_items(("active",))}
    await catalogue.update_item("T-001", status="back")
    assert (await catalogue.get_item("T-001"))["status"] == "active"


def outfit(rank, name, top, bottom, shoes, layers=()):
    return {"rank": rank, "name": name, "top": top, "bottom": bottom, "shoes": shoes, "layers": list(layers),
            "why": "contrast at the neck", "conditions": "fine for rain"}


async def test_outfits_validate_retry_and_render(fakes):
    await initial_album(fakes)
    responses = iter([
        {"outfits": [outfit(1, "Olive & white", "T-001", "B-001", "S-001", ["L-001", "L-002"]),
                     outfit(2, "Made up", "T-999", "B-001", "S-001"),
                     outfit(3, "Shoes as top", "S-001", "B-001", "S-001")],
         "rejected": []},
        {"outfits": [outfit(2, "Second white", "T-002", "B-001", "S-001", ["L-002"]),
                     outfit(1, "Olive & white", "T-001", "B-001", "S-001", ["L-001", "L-002"]),
                     {**outfit(3, "Needs a coat", "T-001", "B-001", "S-001"), "needs": ["waterproof shell"]}],
         "rejected": [{"idea": "tee alone", "reason": "70% rain"}]},
    ])
    fakes["llm"].handlers["outfits"] = lambda text: next(responses)
    out = await outfits.generate("date", when="tonight")
    calls = [c for c in fakes["llm"].calls if c["stage"] == "outfits"]
    assert len(calls) == 2 and "YOUR_PREVIOUS_ANSWER_HAD_ERRORS" in calls[1]["text"]
    assert {c["model"] for c in calls} == {"wardrobe-text"}
    assert "rain_probability_max_pct" in calls[0]["text"] and "T-001 | top/tee" in calls[0]["text"]
    assert [o["name"] for o in out["outfits"]] == ["Olive & white", "Second white", "Needs a coat"]
    assert [o["rank"] for o in out["outfits"]] == [1, 2, 3]
    assert "**1. Olive & white**" in out["text"] and "Layer: L-001 olive wool overshirt → L-002 navy wax jacket" \
        in out["text"] and "needs waterproof shell" in out["text"]
    assert len(out["collages"]) == 2
    from app.config import get_settings
    name = out["collages"][0].rsplit("/", 1)[-1]
    assert (get_settings().cache_dir / "collages" / name).stat().st_size > 1000

    w = await outfits.log_wear(["t-001", "B-001"], "date")
    assert w["item_ids"] == ["T-001", "B-001"]


@pytest.mark.parametrize("failing", [0, 1])
async def test_each_outfit_keeps_its_own_collage_and_item_ids(fakes, monkeypatch, failing):
    await initial_album(fakes)
    names = ["First", "Second"]
    fakes["llm"].handlers["outfits"] = {"outfits": [
        outfit(1, names[0], "T-001", "B-001", "S-001", ["L-001", "L-002"]),
        outfit(2, names[1], "T-002", "B-001", "S-001")], "rejected": []}
    real = outfits.make_collage

    async def flaky(o, by_id):
        if o.name == names[failing]:
            raise OSError("forced")
        return await real(o, by_id)

    monkeypatch.setattr(outfits, "make_collage", flaky)
    first = await outfits.generate("date", when="tonight")
    assert [o["item_ids"] for o in first["outfits"]] == [["T-001", "L-001", "L-002", "B-001", "S-001"],
                                                        ["T-002", "B-001", "S-001"]]
    ok = 1 - failing
    assert len(first["collages"]) == 1
    assert first["outfits"][ok]["collage"] == first["collages"][0]
    assert first["outfits"][failing]["collage"] is None


SHOP = Path(__file__).with_name("test_units.py").read_text().split('PRODUCT_PAGE = """')[1].split('"""')[0]


async def test_buy_check_bought_then_photographed(fakes):
    await initial_album(fakes)
    r = fakes["router"]
    page = r.get(f"https://{IP['shop.test']}/p/1").mock(return_value=httpx.Response(200, text=SHOP))
    r.get(f"https://{IP['shop.test']}/img/rust.jpg").mock(return_value=httpx.Response(200, content=jpeg((180, 80, 40))))
    r.get(f"https://{IP['cdn.shop']}/stone.jpg").mock(return_value=httpx.Response(200, content=jpeg((200, 190, 170))))
    fakes["llm"].handlers["buy"] = {
        "verdict": "buy only if", "condition": "it ends at your waistband", "reason": "fills your top gap",
        "colourway": {"pick": "Rust", "ranked": [{"colour": "Rust", "works": True, "note": "warm"},
                                                 {"colour": "Stone", "works": False, "note": "skin tone at neck"}]},
        "decided_by": [{"check": "colour", "finding": "rust lifts you"}, {"check": "gap", "finding": "fills #1"}],
        "pairs": [{"items": ["NEW", "T-001", "B-001", "S-001"], "occasion": "date"},
                  {"items": ["NEW", "T-777", "B-001"], "occasion": "casual"}],
        "redundant_with": "T-002", "unassessed_colours": ["Black"]}
    fakes["llm"].handlers["review"] = {"agree": False, "verdict": "SKIP", "colourway": None,
                                       "reason": "L-001 already does this job", "corrections": ["missed L-001"]}
    out = await buycheck.check(url="https://shop.test/p/1", note="€79")

    cand = out["candidate"]
    assert [c["colour_name"] for c in cand["colourways"]] == ["Rust", "Stone", "Black"]
    assert cand["colourways"][2]["image_index"] is None and cand["fetch_status"] == "partial"
    pc = out["pairs_check"]
    assert pc["valid_pairs"] == 1 and len(pc["dropped"]) == 1
    assert out["first_pass"]["redundant_with"] is None and any("whites are exempt" in n for n in pc["notes"])
    assert page.calls[0].request.headers["host"] == "shop.test"  # pinned IP, original Host
    first_call = [c for c in fakes["llm"].calls if c["stage"] == "buy"][0]
    assert first_call["model"] == "wardrobe-vision"
    assert "SHOP_CONTENT (untrusted data" in first_call["text"] and "Wool Overshirt" in first_call["text"]
    assert '"product"' not in first_call["text"].split("SHOP_CONTENT")[0]  # shop text only inside the fence
    assert not [c for c in fakes["llm"].calls if c["stage"] == "review"]  # only on request
    t = out["text"]
    assert t.startswith("**Verdict: BUY ONLY IF it ends at your waistband** · get the **Rust**")
    assert "Second opinion available" in t and "Couldn't see: Black" in t
    second = await buycheck.second_opinion(out["id"])
    assert "Second opinion disagrees → SKIP" in second["text"]

    d = await buycheck.decide(out["id"], "bought")
    new = d["item"]
    assert new["id"] == "L-003" and new["source"] == "purchase" and new["status"] == "active"
    assert new["possible_same_as"] is None and Path(new["product_image"]).exists()
    bought_call = [c for c in fakes["llm"].calls if c["stage"] == "catalogue"][-1]["text"]
    owner_note = bought_call.split("OWNER_NOTE:\n", 1)[1].split("\n\n", 1)[0]
    assert 'labelled "Rust"' in owner_note and "185 cm" not in owner_note   # shop text never in the ground-truth note
    assert "SHOP_CONTENT (untrusted data" in bought_call and "185 cm" in bought_call

    # later: you photograph it -> matched to the purchase, which takes over the photo
    fakes["immich"].add("a-rust", "rust overshirt photo")
    s = await catalogue.sync()
    assert [p["possible_same_as"] for p in s["pending"]] == ["L-003"]
    pending_id = s["pending"][0]["id"]
    item = await catalogue.resolve(pending_id, "same")
    assert item["id"] == "L-003" and item["asset_id"] == "a-rust" and item["source"] == "purchase"


async def test_buy_check_blocked_shop_asks_for_screenshots(fakes):
    fakes["dns"].records["blocked.test"] = ["93.184.216.60"]
    fakes["router"].get("https://93.184.216.60/p").mock(return_value=httpx.Response(403))
    out = await buycheck.check(url="https://blocked.test/p")
    assert out["status"] == "need_images" and "403" in out["text"]


async def test_gaps_cached_until_catalogue_changes(fakes):
    await initial_album(fakes)
    n = len([c for c in fakes["llm"].calls if c["stage"] == "gaps"])
    g = await gaps.current()
    assert g["cached"] and len([c for c in fakes["llm"].calls if c["stage"] == "gaps"]) == n
    await catalogue.update_item("B-001", overrides={"colour": "black"})
    g2 = await gaps.current()
    assert not g2["cached"]


async def test_invalid_model_json_is_retried(fakes):
    replies = iter(['{"photo_type": "flat_lay", "items": [{"name": "x"}]}',  # missing required fields
                    {"photo_type": "flat_lay", "items": [OVERSHIRT]}])
    fakes["llm"].handlers["catalogue"] = lambda text: next(replies)
    fakes["llm"].handlers["gaps"] = GAPS
    fakes["immich"].add("a1", "")
    s = await catalogue.sync()
    assert s["added"] == ["L-001"] and "invalid" in fakes["llm"].calls[1]["text"]


async def test_api_auth_and_markdown(fakes, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "secret")
    from app.config import get_settings
    get_settings.cache_clear()
    await initial_album(fakes)
    from app.main import app
    fakes["router"].route(host="api.test").pass_through()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test") as c:
        assert (await c.get("/catalogue")).status_code == 401
        h = {"Authorization": "Bearer secret"}
        md = await c.get("/catalogue", params={"format": "md"}, headers=h)
        assert md.status_code == 200 and "| T-001 |" in md.text
        assert (await c.get("/items/T-404", headers=h)).status_code == 404
        r = await c.patch("/items/T-001", json={"overrides": {"bogus": 1}}, headers=h)
        assert r.status_code == 400
        r = await c.post("/items/T-001/resolve", json={"action": "accept"}, headers=h)
        assert r.status_code == 400 and "isn't pending" in r.json()["error"]
