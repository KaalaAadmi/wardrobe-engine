"""Part D: the Immich client against v3's API (shape taken from the v3.4.2 OpenAPI spec)."""
from __future__ import annotations

import httpx
import pytest

from app import catalogue, immich
from tests.conftest import ALBUM, IMMICH
from tests.test_flows import GAPS, OVERSHIRT, TEE


async def test_v3_search_with_filter_and_cursor(fakes):
    imm = fakes["immich"]
    for n in range(7):
        imm.add(f"a{n}", f"note {n}")
    imm.add("vid", "", type="VIDEO")
    imm.add("bin", "", isTrashed=True)
    assets = await immich.list_album()
    assert [a.id for a in assets] == [f"a{n}" for n in range(7)]          # video and trashed skipped
    assert [a.description for a in assets][:2] == ["note 0", "note 1"]
    assert all(a.has_exif for a in assets)
    bodies = imm.search_bodies
    assert len(bodies) == 3 and "cursor" not in bodies[0] and bodies[1]["cursor"] == "3"
    assert bodies[0]["filter"] == {"albumIds": {"any": [ALBUM]}, "type": {"eq": "IMAGE"}}
    assert bodies[0]["size"] == 1000 and "albumIds" not in bodies[0] and "page" not in bodies[0]
    assert imm.detail_calls == 0


async def test_falls_back_to_pre_3_2_search(fakes):
    imm = fakes["immich"]
    imm.legacy = True
    for n in range(5):
        imm.add(f"a{n}", "")
    assets = await immich.list_album()
    assert len(assets) == 5
    assert "filter" in imm.search_bodies[0] and imm.search_bodies[1]["albumIds"] == [ALBUM]
    assert [b.get("page") for b in imm.search_bodies[1:]] == [1, 2]


async def test_empty_album_skips_search(fakes):
    assert await immich.list_album() == []
    assert fakes["immich"].search_bodies == []


async def test_album_errors(fakes):
    r = fakes["router"]
    r.get(f"{IMMICH}/albums/{ALBUM}").mock(return_value=httpx.Response(404))
    with pytest.raises(immich.ImmichError, match="not found"):
        await immich.list_album()
    r.get(f"{IMMICH}/albums/{ALBUM}").mock(return_value=httpx.Response(403, json={"message": "Missing permission"}))
    with pytest.raises(immich.ImmichError, match="album.read, asset.read, asset.view"):
        await immich.list_album()


async def test_thumbnail_is_the_edited_preview(fakes):
    fakes["immich"].add("a1", "")
    await immich.preview("a1", "c1|th1")
    assert fakes["immich"].thumb_params == [{"size": "preview", "edited": "true"}]
    await immich.preview("a1", "c1|th1")  # cached
    assert len(fakes["immich"].thumb_params) == 1


async def test_edit_in_immich_triggers_recatalogue(fakes):
    imm, llm = fakes["immich"], fakes["llm"]
    imm.add("a1", "white tee")
    llm.handlers.update({"catalogue": {"photo_type": "flat_lay", "items": [TEE]}, "gaps": GAPS})
    s1 = await catalogue.sync()
    assert s1["added"] == ["T-001"]
    n = len([c for c in llm.calls if c["stage"] == "catalogue"])
    await catalogue.sync()
    assert len([c for c in llm.calls if c["stage"] == "catalogue"]) == n  # nothing changed
    imm.assets["a1"]["thumbhash"] = "th2"  # cropped in Immich: same original checksum, new thumbhash
    s3 = await catalogue.sync()
    assert s3["updated"] == ["T-001"]


async def test_note_change_triggers_recatalogue(fakes):
    imm, llm = fakes["immich"], fakes["llm"]
    imm.add("a1", "overshirt")
    llm.handlers.update({"catalogue": {"photo_type": "hanger", "items": [OVERSHIRT]}, "gaps": GAPS})
    await catalogue.sync()
    imm.assets["a1"]["note"] = "overshirt, this is olive not khaki"
    s = await catalogue.sync()
    assert s["updated"] == ["L-001"]
    assert "this is olive not khaki" in [c for c in llm.calls if c["stage"] == "catalogue"][-1]["text"]
