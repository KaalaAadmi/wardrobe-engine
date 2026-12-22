
import os
from pathlib import Path
import pytest
from app.config import get_settings
from app.prompts import system_prompt
from tests.conftest import NO_PROMPTS
from datetime import date

from app.fetcher import parse_jsonld, parse_opengraph
from app.llm import extract_json
from app.models import CatalogueItem, CatalogueResult, OutfitsResult
from app.outfits import validate
from app.weather import resolve_window, season


def test_extract_json_handles_think_and_fences():
    raw = '<think>hmm {"no": 1}</think>\nSure! ```json\n{"a": {"b": [1, 2]}}\n``` hope that helps'
    assert extract_json(raw) == {"a": {"b": [1, 2]}}


def test_catalogue_coercion_and_normalise():
    r = CatalogueResult.model_validate({"photo_type": "Mirror selfie", "items": [
        {"category": "Jeans", "name": "jeans", "colour": "dark indigo", "colour_family": "Indigo",
         "leg": "relaxed straight", "rise": "High", "top_length": "cropped", "confidence": "0.9",
         "box": [0.1, 0.2, 0.6, 0.95], "warmth": "medium"}]})
    it = r.items[0].normalised()
    assert r.photo_type == "on_body"
    assert (it.category, it.colour_family, it.leg, it.rise, it.top_length, it.warmth) == \
        ("bottom", "denim", "relaxed_straight", "high", "n/a", "mid")
    assert it.box == [100, 200, 600, 950]


def test_whites_never_flagged_as_duplicates():
    it = CatalogueItem(category="top", name="tee", colour="optic white", colour_family="white",
                       possible_same_as="T-001").normalised()
    assert it.possible_same_as is None


def test_season_and_hemisphere():
    assert season(date(2026, 12, 12), 53.3) == "winter"
    assert season(date(2026, 12, 12), -33.9) == "summer"


def test_window_tonight():
    w = resolve_window("tomorrow night", None, None, None, "Europe/Dublin")
    assert (w.start.hour, w.end.hour) == (18, 23)


def test_outfit_validation():
    cat = {"T-001": {"category": "top"}, "B-001": {"category": "bottom"}, "S-001": {"category": "shoes"},
           "L-001": {"category": "layer"}}
    good, bad = OutfitsResult.model_validate({"outfits": [
        {"rank": 1, "name": "a", "top": "t-001", "layers": ["L-001"], "bottom": "B-001", "shoes": "S-001"},
        {"rank": 2, "name": "b", "top": "B-001", "bottom": "B-001", "shoes": "S-999"},
    ]}).outfits
    assert validate(good, cat) == []
    errs = validate(bad, cat)
    assert any("can't go in top" in e for e in errs) and any("S-999" in e for e in errs) \
        and any("used twice" in e for e in errs)


PRODUCT_PAGE = """<html><head>
<meta property="og:title" content="Overshirt">
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"BreadcrumbList"},
{"@type":"ProductGroup","name":"Wool Overshirt","brand":{"@type":"Brand","name":"Acme"},
 "description":"Model is 185 cm and wears M.","material":"Wool blend",
 "hasVariant":[
  {"@type":"Product","color":"Rust","image":"/img/rust.jpg","offers":{"price":"79.00","priceCurrency":"EUR","availability":"https://schema.org/OutOfStock"}},
  {"@type":"Product","color":"Rust","image":"/img/rust.jpg","offers":{"price":"79.00","priceCurrency":"EUR","availability":"https://schema.org/InStock"}},
  {"@type":"Product","color":"Stone","image":["https://cdn.shop/stone.jpg"],"offers":{"price":"79.00","priceCurrency":"EUR","availability":"https://schema.org/InStock"}},
  {"@type":"Product","color":"Black","offers":{"price":"79.00"}}
 ]}]}</script></head></html>"""


def test_jsonld_product_group():
    product, cws = parse_jsonld(PRODUCT_PAGE, "https://shop.test/p/1")
    assert product["name"] == "Wool Overshirt" and product["brand"] == "Acme" and product["price"] == "79.00"
    names = [c.colour_name for c in cws]
    assert names == ["Rust", "Stone", "Black"]
    rust = cws[0]
    assert rust.image_url == "https://shop.test/img/rust.jpg" and rust.in_stock is True
    assert cws[2].image_url is None


def test_opengraph_fallback():
    page = '<meta content="https://cdn/x.jpg" property="og:image"><meta property="og:title" content="Tee &amp; co">'
    product, cws = parse_opengraph(page, "https://shop.test")
    assert product["name"] == "Tee & co" and cws[0].image_url == "https://cdn/x.jpg"


def test_the_real_prompts_are_unreachable(env):
    stand_in = get_settings().prompts_dir
    assert not Path(NO_PROMPTS).exists() and str(stand_in) == os.environ["PROMPTS_DIR"] != NO_PROMPTS
    (stand_in / "profile.md").unlink()
    with pytest.raises(FileNotFoundError):  # no falling back to prompts/
        system_prompt("outfits")
