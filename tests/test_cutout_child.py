from __future__ import annotations

import pytest

from app import catalogue, cutout
from tests import child_fakes
from tests.test_flows import initial_album, outfit
from tests.test_routes import client, full_sync, one_photo, picture  # noqa: F401 - client is a fixture

REAL_POOL = cutout._new_pool  # taken at import, before the autouse fixture swaps it


@pytest.fixture
def real_child(monkeypatch):
    monkeypatch.setattr(cutout, "_new_pool", REAL_POOL)


async def status(client) -> str:
    return (await client.get("/items/L-001")).json()["cutout"]


async def test_a_cutout_works_through_the_child_which_then_exits(client, fakes, monkeypatch, real_child):
    monkeypatch.setattr(cutout, "_cut", child_fakes.works)
    one_photo(fakes)
    await full_sync()
    assert await status(client) == "ok" and picture(await client.get("/items/L-001/photo")).mode == "RGBA"
    assert cutout._pool is None


@pytest.mark.parametrize("failing", [child_fakes.dies, child_fakes.hogs])
async def test_a_child_that_dies_or_passes_the_cap_leaves_the_crop(client, fakes, monkeypatch, real_child, failing):
    from app.config import get_settings
    monkeypatch.setenv("CUTOUT_MAX_MEMORY_MB", "400")
    get_settings.cache_clear()
    monkeypatch.setattr(cutout, "_cut", failing)
    one_photo(fakes)
    await full_sync()
    assert await status(client) == "use_crop" and cutout._pool is None
    assert picture(await client.get("/items/L-001/photo")).format == "JPEG"
    assert (await client.get("/health")).status_code == 200

    monkeypatch.setattr(cutout, "_cut", child_fakes.works)
    await client.patch("/items/L-001", json={"cutout": "redo"})
    assert await status(client) == "ok"  # a fresh child


async def test_requests_never_run_the_model(client, fakes, monkeypatch):
    await initial_album(fakes)  # synced, nothing cut out yet
    calls = []

    async def model(img, category):
        calls.append(category)  # recorded: the callers swallow exceptions
        pytest.fail("a request ran the cut-out model")

    monkeypatch.setattr(cutout, "_in_child", model)
    fakes["llm"].handlers["outfits"] = {"outfits": [outfit(1, "Plain", "T-001", "B-001", "S-001")]}
    first = (await client.post("/outfits", json={"occasion": "date", "collages": 1})).json()
    assert len(first["collages"]) == 1
    fakes["llm"].handlers["outfits"] = {"outfits": [outfit(1, "Other", "T-002", "B-001", "S-001")]}
    r = await client.post(f"/outfits/{first['set_id']}/another", json={"collages": 1})
    assert r.status_code == 200 and len(r.json()["collages"]) == 1
    assert picture(await client.get("/items/T-001/photo")).format == "JPEG"
    assert not calls


async def test_a_resync_with_no_changes_cuts_nothing(client, fakes, segmenter, monkeypatch):
    one_photo(fakes)
    await full_sync()
    assert len(segmenter) == 1
    monkeypatch.setattr(cutout, "_new_pool", lambda: pytest.fail("a child was started"))
    await catalogue.sync()
    await catalogue.make_cutouts()
    assert len(segmenter) == 1 and await status(client) == "ok"


def test_linux_memory_counts_swap_and_the_peak():
    assert cutout._linux_used("VmHWM:\t 500 kB\nVmRSS:\t 100 kB\nVmSwap:\t 900 kB\n") == 1000 * 1024
    assert cutout._linux_used("VmHWM:\t 500 kB\nVmRSS:\t 100 kB\nVmSwap:\t 0 kB\n") == 500 * 1024
