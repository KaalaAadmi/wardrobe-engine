"""Read-only Immich client, checked against the v3 API (spec at the v3.4.2 tag).

Calls and the API key permissions they need:
    GET  /api/albums/{id}                 album.read   album exists, assetCount (v3 no longer returns assets here)
    POST /api/search/metadata             asset.read   the album's photos, with EXIF (so the description) included
    GET  /api/assets/{id}                 asset.read   description fallback if a result has no exifInfo
    GET  /api/assets/{id}/thumbnail       asset.view   ?size=preview&edited=true (your edit, if you made one)
    GET  /api/server/version              (none)       logged at startup

Listing an album: since v3.2 the search body is {"filter": {"albumIds": {"any": [id]}}, "cursor": ...};
the old top-level "albumIds"/"page" fields are deprecated. Servers before v3.2 reject "filter" with 400,
and then the old form is used.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import httpx

from .config import get_settings

log = logging.getLogger(__name__)

PAGE_SIZE = 1000  # the API's maximum


@dataclass
class AlbumAsset:
    id: str
    checksum: str            # change key: file checksum + thumbhash (an edit in Immich changes the thumbhash)
    description: str = ""
    has_exif: bool = False   # False = the search result had no exifInfo; ask /assets/{id} for the note


class ImmichError(RuntimeError):
    pass


def _client() -> httpx.AsyncClient:
    s = get_settings()
    if not s.immich_api_key:
        raise ImmichError("IMMICH_API_KEY is not set")
    return httpx.AsyncClient(base_url=s.immich_url.rstrip("/") + "/api",
                             headers={"x-api-key": s.immich_api_key, "Accept": "application/json"},
                             timeout=60, trust_env=False)


def _to_asset(a: dict) -> AlbumAsset:
    exif = a.get("exifInfo")
    key = a.get("checksum") or a.get("updatedAt") or ""
    if a.get("thumbhash"):
        key = f"{key}|{a['thumbhash']}"
    return AlbumAsset(id=a["id"], checksum=key,
                      description=((exif or {}).get("description") or "").strip(),
                      has_exif=exif is not None)


def _keep(a: dict) -> bool:
    return a.get("type", "IMAGE") == "IMAGE" and not a.get("isTrashed") and not a.get("isOffline")


def _raise_for(r: httpx.Response, what: str) -> None:
    if r.status_code == 401:
        raise ImmichError("Immich rejected the API key (401)")
    if r.status_code == 403:
        raise ImmichError(f"the API key lacks a permission for {what} (403): it needs album.read, asset.read, asset.view")
    if r.status_code >= 400:
        raise ImmichError(f"{what} returned {r.status_code}: {r.text[:200]}")


async def server_version() -> str | None:
    try:
        async with _client() as c:
            r = await c.get("/server/version")
            if r.status_code == 200:
                v = r.json()
                return f"{v.get('major')}.{v.get('minor')}.{v.get('patch')}"
    except (httpx.HTTPError, ImmichError) as e:
        log.warning("couldn't read Immich's version: %s", e)
    return None


async def list_album(album_id: str | None = None) -> list[AlbumAsset]:
    """Every image in the wardrobe album (not trashed, not offline)."""
    album_id = album_id or get_settings().wardrobe_album_id
    if not album_id:
        raise ImmichError("WARDROBE_ALBUM_ID is not set")
    async with _client() as c:
        r = await c.get(f"/albums/{album_id}")
        if r.status_code in (400, 404):
            raise ImmichError(f"album {album_id} not found (check WARDROBE_ALBUM_ID)")
        _raise_for(r, "reading the album")
        if r.json().get("assetCount", 0) == 0:
            return []
        raw = await _search_album(c, album_id)
    return [_to_asset(a) for a in raw if _keep(a)]


async def _search_album(c: httpx.AsyncClient, album_id: str) -> list[dict]:
    out: list[dict] = []
    cursor: str | None = None
    while True:  # v3.2+: filter + cursor
        body: dict = {"filter": {"albumIds": {"any": [album_id]}, "type": {"eq": "IMAGE"}},
                      "size": PAGE_SIZE, "withExif": True}
        if cursor:
            body["cursor"] = cursor
        r = await c.post("/search/metadata", json=body)
        if r.status_code == 400 and not out:
            log.info("Immich rejected the v3.2 search filter; using the older albumIds/page form")
            return await _search_album_legacy(c, album_id)
        _raise_for(r, "searching the album")
        assets = r.json().get("assets", {})
        out.extend(assets.get("items", []))
        cursor = assets.get("nextCursor")
        if not cursor:
            return out


async def _search_album_legacy(c: httpx.AsyncClient, album_id: str) -> list[dict]:
    out: list[dict] = []
    page: int | None = 1
    while page:
        r = await c.post("/search/metadata", json={"albumIds": [album_id], "type": "IMAGE", "page": page,
                                                   "size": PAGE_SIZE, "withExif": True})
        _raise_for(r, "searching the album")
        assets = r.json().get("assets", {})
        out.extend(assets.get("items", []))
        nxt = assets.get("nextPage")
        page = int(nxt) if nxt else None
    return out


async def asset_description(asset_id: str) -> str:
    """The note typed into the photo's description in Immich (exifInfo.description)."""
    async with _client() as c:
        r = await c.get(f"/assets/{asset_id}")
        _raise_for(r, "reading an asset")
        return ((r.json().get("exifInfo") or {}).get("description") or "").strip()


async def preview(asset_id: str, checksum: str = "") -> bytes:
    """Preview-size thumbnail (the edited version if there is one), cached by asset id + change key."""
    cache = get_settings().cache_dir / "previews"
    cache.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch for ch in checksum if ch.isalnum())[-24:]
    path: Path = cache / f"{asset_id}-{safe}.img"
    if path.exists():
        return path.read_bytes()
    async with _client() as c:
        r = await c.get(f"/assets/{asset_id}/thumbnail", params={"size": "preview", "edited": "true"})
        _raise_for(r, "fetching a thumbnail")
        data = r.content
    for old in cache.glob(f"{asset_id}-*.img"):  # drop previews of earlier versions
        old.unlink(missing_ok=True)
    path.write_bytes(data)
    return data
