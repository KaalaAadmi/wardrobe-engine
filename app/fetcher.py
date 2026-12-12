"""Product page fetcher: name, price, materials and every colourway with an image.

Order: guarded HTTP + JSON-LD -> OpenGraph -> browserless-rendered HTML + JSON-LD.
Every URL goes through app.safefetch; browserless only gets URLs that passed the same check.
"""
from __future__ import annotations

import html as htmllib
import json
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

import httpx

from . import safefetch
from .config import get_settings

log = logging.getLogger(__name__)

# Belt and braces for browserless: refuse sub-requests to obviously internal targets by URL.
# (Names that only resolve to private addresses are why browserless sits on its own network.)
BROWSERLESS_REJECT = [
    r"^(?!https?://)",                                     # file:, data:, chrome:, ...
    r"^https?://[^/]*@",                                    # credentials
    r"^https?://(localhost|[^/.:]+)(:\d+)?(/|$)",           # localhost and single-label names (postgres, litellm)
    r"^https?://[^/]*\.(local|internal|lan|home\.arpa|ts\.net)(:\d+)?(/|$)",
    r"^https?://(10|127|0)\.",
    r"^https?://169\.254\.",
    r"^https?://192\.168\.",
    r"^https?://172\.(1[6-9]|2\d|3[01])\.",
    r"^https?://100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.",   # CGNAT, incl. Tailscale
    r"^https?://\[",                                        # any IPv6 literal
]

_LDJSON = re.compile(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I)
_META = re.compile(r"<meta\s+[^>]*?(?:property|name)=[\"']([^\"']+)[\"'][^>]*?content=[\"']([^\"']*)[\"']", re.I)
_META_REV = re.compile(r"<meta\s+[^>]*?content=[\"']([^\"']*)[\"'][^>]*?(?:property|name)=[\"']([^\"']+)[\"']", re.I)


@dataclass
class Colourway:
    colour_name: str
    image_url: str | None = None
    in_stock: bool | None = None


@dataclass
class FetchedProduct:
    url: str
    product: dict = field(default_factory=dict)
    colourways: list[Colourway] = field(default_factory=list)
    status: str = "failed"  # complete | partial | failed | blocked
    error: str | None = None
    via: str | None = None


def _types(node: dict) -> set[str]:
    t = node.get("@type", [])
    return {str(x).split("/")[-1] for x in (t if isinstance(t, list) else [t])}


def _walk(obj):
    if isinstance(obj, list):
        for x in obj:
            yield from _walk(x)
    elif isinstance(obj, dict):
        yield obj
        for k in ("@graph", "mainEntity", "itemListElement"):
            if k in obj:
                yield from _walk(obj[k])


def _ld_nodes(page: str) -> list[dict]:
    nodes = []
    for raw in _LDJSON.findall(page):
        raw = raw.strip()
        for candidate in (raw, htmllib.unescape(raw)):
            try:
                nodes.extend(_walk(json.loads(candidate)))
                break
            except json.JSONDecodeError:
                continue
    return nodes


def _image(v) -> str | None:
    if isinstance(v, list):
        for x in v:
            if (u := _image(x)):
                return u
        return None
    if isinstance(v, dict):
        return v.get("url") or v.get("contentUrl")
    return v or None


def _name(v) -> str | None:
    if isinstance(v, dict):
        return v.get("name")
    if isinstance(v, list):
        return _name(v[0]) if v else None
    return v or None


def _offer(v) -> dict:
    offers = v if isinstance(v, list) else [v] if v else []
    out: dict = {}
    for o in offers:
        if not isinstance(o, dict):
            continue
        if o.get("@type") == "AggregateOffer":
            out.setdefault("price", o.get("lowPrice") or o.get("price"))
        else:
            out.setdefault("price", o.get("price"))
        out.setdefault("currency", o.get("priceCurrency"))
        avail = str(o.get("availability", ""))
        if avail:
            out["in_stock"] = out.get("in_stock", False) or "InStock" in avail
    return out


def parse_jsonld(page: str, base_url: str) -> tuple[dict, list[Colourway]]:
    products = [n for n in _ld_nodes(page) if _types(n) & {"Product", "ProductGroup"}]
    if not products:
        return {}, []
    group = next((p for p in products if "ProductGroup" in _types(p)), None)
    main = group or products[0]
    offer = _offer(main.get("offers"))
    product = {
        "name": main.get("name"),
        "brand": _name(main.get("brand")),
        "description": (main.get("description") or "")[:1500] or None,
        "material": _name(main.get("material")),
        "price": offer.get("price"),
        "currency": offer.get("currency"),
    }
    variants = group.get("hasVariant", []) if group else []
    if isinstance(variants, dict):
        variants = [variants]
    if not variants:
        variants = [p for p in products if p is not main] or [main]
    colours: dict[str, Colourway] = {}
    for v in variants:
        if not isinstance(v, dict):
            continue
        colour = _name(v.get("color")) or _name(main.get("color")) or "as shown"
        img = _image(v.get("image")) or _image(main.get("image"))
        vo = _offer(v.get("offers"))
        product["price"] = product["price"] or vo.get("price")
        product["currency"] = product["currency"] or vo.get("currency")
        key = colour.strip().lower()
        cw = colours.get(key)
        if cw is None:
            colours[key] = Colourway(colour.strip(), urljoin(base_url, img) if img else None, vo.get("in_stock"))
        else:  # several sizes per colour: in stock if any size is
            if cw.image_url is None and img:
                cw.image_url = urljoin(base_url, img)
            if vo.get("in_stock"):
                cw.in_stock = True
    return {k: v for k, v in product.items() if v not in (None, "")}, list(colours.values())


def parse_opengraph(page: str, base_url: str) -> tuple[dict, list[Colourway]]:
    meta = {k.lower(): v for k, v in _META.findall(page)}
    meta.update({k.lower(): v for v, k in _META_REV.findall(page)})
    if not meta.get("og:image") and not meta.get("og:title"):
        return {}, []
    product = {
        "name": htmllib.unescape(meta.get("og:title", "")) or None,
        "description": htmllib.unescape(meta.get("og:description", ""))[:1500] or None,
        "price": meta.get("product:price:amount") or meta.get("og:price:amount"),
        "currency": meta.get("product:price:currency") or meta.get("og:price:currency"),
        "brand": meta.get("product:brand") or meta.get("og:site_name"),
    }
    colour = meta.get("product:color") or "as shown"
    img = meta.get("og:image")
    return ({k: v for k, v in product.items() if v},
            [Colourway(colour, urljoin(base_url, img) if img else None)])


def _status(colourways: list[Colourway]) -> str:
    if not colourways or not any(c.image_url for c in colourways):
        return "failed"
    return "complete" if all(c.image_url for c in colourways) else "partial"


def _parse(page: str, url: str) -> tuple[dict, list[Colourway], str]:
    product, cws = parse_jsonld(page, url)
    if _status(cws) != "failed":
        return product, cws, "json-ld"
    p2, c2 = parse_opengraph(page, url)
    if _status(c2) != "failed":
        return {**p2, **product}, c2, "opengraph"
    return product or p2, cws or c2, "none"


async def _rendered(url: str) -> str | None:
    """HTML rendered by browserless. Only called with a URL that already passed the guard."""
    s = get_settings()
    if not s.browserless_url:
        return None
    url = await safefetch.check_public(url)
    params = {"token": s.browserless_token} if s.browserless_token else {}
    body = {"url": url, "rejectRequestPattern": BROWSERLESS_REJECT,
            "gotoOptions": {"waitUntil": "networkidle2", "timeout": 20000}}
    async with httpx.AsyncClient(timeout=30, trust_env=False) as c:
        r = await c.post(f"{s.browserless_url.rstrip('/')}/content", params=params, json=body)
        if r.status_code >= 400:
            log.warning("browserless %s for %s", r.status_code, url)
            return None
        return r.text[: safefetch.PAGE_CAP]


async def fetch_product(url: str) -> FetchedProduct:
    fp = FetchedProduct(url=url)
    page = None
    try:
        r = await safefetch.fetch(url)
        if r.status < 400:
            page, url = r.text, r.url
        else:
            fp.error = f"shop returned {r.status}"
    except safefetch.FetchBlocked as e:
        fp.error = f"refused: {e}"
        fp.status = "blocked"
        return fp  # never hand a refused URL to browserless
    except safefetch.FetchFailed as e:
        fp.error = f"couldn't fetch the page: {e}"
    if page:
        fp.product, fp.colourways, fp.via = _parse(page, url)
    # One colour or nothing found often means the colour swatches are rendered by JS.
    if _status(fp.colourways) == "failed" or len(fp.colourways) <= 1:
        try:
            rendered = await _rendered(url)
        except (httpx.HTTPError, safefetch.FetchBlocked, safefetch.FetchFailed) as e:
            rendered = None
            log.warning("browserless skipped: %s", e)
        if rendered:
            p, cws, via = _parse(rendered, url)
            if len([c for c in cws if c.image_url]) > len([c for c in fp.colourways if c.image_url]):
                fp.product, fp.colourways, fp.via = {**fp.product, **p}, cws, f"browserless+{via}"
    fp.status = _status(fp.colourways)
    if fp.status == "failed" and not fp.error:
        fp.error = "no product data or images found on the page"
    return fp
