"""Wardrobe Engine HTTP API. YETI calls these endpoints as tools."""
from __future__ import annotations

import hmac
import logging
import re
from contextlib import asynccontextmanager
from typing import Literal

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

from . import buycheck, catalogue, cutout, db, gaps, immich, notify, outfits
from .config import get_settings
from .immich import ImmichError
from .llm import LLMError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("wardrobe")


async def scheduled_sync() -> None:
    try:
        summary = await catalogue.sync()
    except Exception as e:  # noqa: BLE001
        log.exception("scheduled sync failed")
        await notify.post(f"**Wardrobe sync failed:** {str(e)[:300]}")
        return
    # not "pending" alone: new ones count as changed, and old ones would be re-posted on every run
    if summary.get("changed") or summary.get("errors"):
        await notify.post(notify.render_sync(summary))
    await catalogue.make_cutouts()


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    s.check_required()  # API_TOKEN and LLM_API_KEY must be set; removed settings must be gone
    s.cache_dir.mkdir(parents=True, exist_ok=True)
    await db.connect(s.database_url)
    version = await immich.server_version()
    if version is None:
        log.warning("Immich not reachable at %s yet", s.immich_url)
    elif not version.startswith("3."):
        log.warning("Immich is %s; this client was checked against v3", version)
    else:
        log.info("Immich %s", version)
    scheduler = AsyncIOScheduler(timezone=s.tz)
    if s.sync_cron:
        scheduler.add_job(scheduled_sync, CronTrigger.from_crontab(s.sync_cron, timezone=s.tz),
                          id="sync", max_instances=1, coalesce=True)
    scheduler.start()
    yield
    scheduler.shutdown(wait=False)
    await db.close()


async def auth(authorization: str | None = Header(None)) -> None:
    token = get_settings().api_token
    if not token:  # fail closed (startup refuses this anyway)
        raise HTTPException(503, "API_TOKEN is not set")
    if not hmac.compare_digest(authorization or "", f"Bearer {token}"):
        raise HTTPException(401, "bad or missing token")


app = FastAPI(title="Wardrobe Engine", lifespan=lifespan)


@app.exception_handler(catalogue.NotFound)
async def _nf(_: Request, e: Exception):
    return JSONResponse({"error": str(e)}, status_code=404)


@app.exception_handler(catalogue.BadRequest)
async def _br(_: Request, e: Exception):
    return JSONResponse({"error": str(e)}, status_code=400)


@app.exception_handler(LLMError)
async def _llm(_: Request, e: Exception):
    return JSONResponse({"error": f"model call failed: {e}"}, status_code=502)


@app.exception_handler(ImmichError)
async def _im(_: Request, e: Exception):
    return JSONResponse({"error": f"immich: {e}"}, status_code=502)


@app.get("/health")
async def health():
    await db.pool().fetchval("SELECT 1")
    return {"ok": True}


# ---------- catalogue ----------

@app.post("/sync", dependencies=[Depends(auth)])
async def sync_now(background: BackgroundTasks):
    s = await catalogue.sync()
    background.add_task(catalogue.make_cutouts)
    return {**s, "text": notify.render_sync(s)}


@app.get("/catalogue", dependencies=[Depends(auth)])
async def get_catalogue(format: str = "json", status: str = "active,out,pending"):
    items = await catalogue.list_items(tuple(x.strip() for x in status.split(",") if x.strip()))
    if format == "md":
        return PlainTextResponse(catalogue.catalogue_markdown(items))
    return {"count": len(items), "items": items}


@app.get("/items/{item_id}", dependencies=[Depends(auth)])
async def get_item(item_id: str):
    return await catalogue.get_item(item_id)


class ItemPatch(BaseModel):
    overrides: dict | None = None
    status: str | None = None  # active | back | out | retired
    cutout: str | None = None  # use_crop | redo


@app.patch("/items/{item_id}", dependencies=[Depends(auth)])
async def patch_item(item_id: str, body: ItemPatch, background: BackgroundTasks):
    if body.cutout not in (None, "use_crop", "redo"):
        raise catalogue.BadRequest("cutout must be use_crop or redo")
    item = await catalogue.update_item(item_id, body.overrides, body.status)
    if body.cutout:
        await cutout.force(item, body.cutout)
        item = await catalogue.get_item(item_id)
        if body.cutout == "redo":
            background.add_task(catalogue.make_cutouts)
    return item


@app.get("/items/{item_id}/photo", dependencies=[Depends(auth)])
async def item_photo(item_id: str, kind: Literal["cutout", "crop"] = "cutout"):
    item = await catalogue.get_item(item_id)
    if kind == "cutout" and (path := await cutout.good(item)):
        return FileResponse(path, media_type="image/png")
    data = await cutout.jpeg_crop(item)
    if data is None:
        raise catalogue.NotFound(f"no image for {item['id']}")
    return Response(data, media_type="image/jpeg")


class Resolve(BaseModel):
    action: str  # accept | same | discard
    target: str | None = None


@app.post("/items/{item_id}/resolve", dependencies=[Depends(auth)])
async def resolve_item(item_id: str, body: Resolve):
    return await catalogue.resolve(item_id, body.action, body.target)


@app.get("/gaps", dependencies=[Depends(auth)])
async def get_gaps(force: bool = False):
    report = await gaps.current(force=force)
    return {**report, "text": notify.render_gaps(report)}


# ---------- outfits ----------

Source = Literal["chat", "today", "brief", "screen", "discord"]


class OutfitRequest(BaseModel):
    occasion: str
    location: str | None = None
    when: str | None = None    # today | tonight | tomorrow | tomorrow night | this morning ...
    date: str | None = None    # YYYY-MM-DD, overrides the day in `when`
    start: str | None = None   # HH:MM
    end: str | None = None     # HH:MM
    collages: int = 2
    source: Source = "chat"


@app.post("/outfits", dependencies=[Depends(auth)])
async def make_outfits(body: OutfitRequest):
    try:
        return await outfits.generate(body.occasion, body.location, body.when, body.date, body.start,
                                      body.end, collages=max(0, min(body.collages, 5)), source=body.source)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


class Another(BaseModel):
    source: Source | None = None  # default: the earlier set's
    collages: int = 2


@app.post("/outfits/{set_id}/another", dependencies=[Depends(auth)])
async def another_outfits(set_id: int, body: Another | None = None):
    body = body or Another()
    return await outfits.another(set_id, body.source, collages=max(0, min(body.collages, 5)))


@app.get("/outfit-sets", dependencies=[Depends(auth)])
async def outfit_sets(limit: int = Query(20, ge=1, le=100)):
    return await outfits.history(limit)


class Wear(BaseModel):
    item_ids: list[str] | None = None
    suggestion_id: int | None = None
    occasion: str | None = None
    date: str | None = None


@app.post("/wears", dependencies=[Depends(auth)])
async def wear(body: Wear):
    return await outfits.log_wear(body.item_ids, body.occasion, body.date, body.suggestion_id)


@app.get("/files/collages/{name:path}", dependencies=[Depends(auth)])
async def collage_file(name: str):
    path = get_settings().cache_dir / "collages" / name
    if not re.fullmatch(r"[0-9a-f]{12}\.png", name) or not path.is_file():  # only our own file names
        raise catalogue.NotFound("no such collage")
    return FileResponse(path, media_type="image/png")


# ---------- buy or skip ----------

class BuyRequest(BaseModel):
    url: str | None = None
    image_urls: list[str] = []   # e.g. Discord attachment URLs
    images_b64: list[str] = []   # raw base64 or data URLs
    note: str | None = None


@app.post("/buy-check", dependencies=[Depends(auth)])
async def buy_check(body: BuyRequest):
    return await buycheck.check(body.url, body.image_urls, body.images_b64, body.note)


@app.get("/buy-checks", dependencies=[Depends(auth)])
async def buy_checks(limit: int = Query(20, ge=1, le=100)):
    return await buycheck.history(limit)


@app.post("/buy-check/{check_id}/second-opinion", dependencies=[Depends(auth)])
async def buy_second_opinion(check_id: int, again: bool = False):
    return await buycheck.second_opinion(check_id, again)


class Decision(BaseModel):
    decision: str  # bought | skipped
    colour: str | None = None


@app.post("/buy-check/{check_id}/decision", dependencies=[Depends(auth)])
async def buy_decision(check_id: int, body: Decision, background: BackgroundTasks):
    out = await buycheck.decide(check_id, body.decision, body.colour)
    if out.get("item"):  # the cut-out takes a while: don't keep the reply waiting for it
        background.add_task(catalogue.make_cutouts)
    return out
