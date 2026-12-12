"""Read-only Immich client: album listing, asset detail, preview thumbnails."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import httpx

from .config import get_settings

log = logging.getLogger(__name__)


@dataclass
class AlbumAsset:
    id: str
    checksum: str
    description: str = ""
    is_image: bool = True


class ImmichError(RuntimeError):
    pass


def _client() -> httpx.AsyncClient:
    s = get_settings()
    if not s.immich_api_key:
        raise ImmichError("IMMICH_API_KEY is not set")
    return httpx.AsyncClient(base_url=s.immich_url.rstrip("/") + "/api",
                             headers={"x-api-key": s.immich_api_key, "Accept": "application/json"},
                             timeout=60)


def _to_asset(a: dict) -> AlbumAsset:
    exif = a.get("exifInfo") or {}
    return AlbumAsset(
        id=a["id"],
        checksum=a.get("checksum") or a.get("updatedAt") or "",
        description=(exif.get("description") or "").strip(),
        is_image=(a.get("type", "IMAGE").upper() == "IMAGE"),
    )


async def list_album(album_id: str | None = None) -> list[AlbumAsset]:
    """All image assets in the wardrobe album.

    Uses GET /albums/{id}; if this Immich version leaves assets out of that
    response, falls back to POST /search/metadata filtered by album.
    """
    album_id = album_id or get_settings().wardrobe_album_id
    if not album_id:
        raise ImmichError("WARDROBE_ALBUM_ID is not set")
    async with _client() as c:
        r = await c.get(f"/albums/{album_id}", params={"withoutAssets": "false"})
        if r.status_code == 404:
            raise ImmichError(f"album {album_id} not found (check WARDROBE_ALBUM_ID and the key's album.read permission)")
        r.raise_for_status()
        album = r.json()
        raw = album.get("assets")
        if not raw and album.get("assetCount", 0) > 0:
            raw = await _search_album(c, album_id)
    return [a for a in map(_to_asset, raw or []) if a.is_image]


async def _search_album(c: httpx.AsyncClient, album_id: str) -> list[dict]:
    out: list[dict] = []
    page: int | None = 1
    while page:
        r = await c.post("/search/metadata", json={"albumIds": [album_id], "page": page, "size": 250, "withExif": True})
        r.raise_for_status()
        assets = r.json().get("assets", {})
        out.extend(assets.get("items", []))
        nxt = assets.get("nextPage")
        page = int(nxt) if nxt else None
    return out


async def asset_description(asset_id: str) -> str:
    """The note you typed into the photo's description in Immich (exifInfo.description)."""
    async with _client() as c:
        r = await c.get(f"/assets/{asset_id}")
        r.raise_for_status()
        return ((r.json().get("exifInfo") or {}).get("description") or "").strip()


async def preview(asset_id: str, checksum: str = "") -> bytes:
    """Preview-size thumbnail, cached on disk by asset id + checksum."""
    cache = get_settings().cache_dir / "previews"
    cache.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch for ch in checksum if ch.isalnum())[:16]
    path: Path = cache / f"{asset_id}-{safe}.img"
    if path.exists():
        return path.read_bytes()
    async with _client() as c:
        r = await c.get(f"/assets/{asset_id}/thumbnail", params={"size": "preview"})
        r.raise_for_status()
        data = r.content
    path.write_bytes(data)
    return data
