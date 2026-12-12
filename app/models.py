"""Pydantic models for every stage's JSON output.

Literal types keep the enums in the JSON schema sent to the model. A "before"
validator maps anything off-list to a safe fallback, so a local model that says
"Boxy fit" or "olive green" doesn't burn a retry.
"""
from __future__ import annotations

import re
from typing import Any, Literal, get_args

from pydantic import BaseModel, Field, field_validator


def _norm(v: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(v).strip().lower())


def _coerce(value: Any, literal_type: Any, fallback: str, aliases: dict[str, str] | None = None) -> Any:
    if value is None:
        return fallback
    allowed = get_args(literal_type)
    n = _norm(value)
    if aliases and n in aliases:
        return aliases[n]
    if n in allowed:
        return n
    # "olive green" -> "olive", "relaxed straight" -> "relaxed_straight"
    for a in sorted(allowed, key=len, reverse=True):
        if a != fallback and (n.startswith(a) or a in n.split("_")):
            return a
    return fallback


# ---------- catalogue ----------

Category = Literal["top", "bottom", "layer", "shoes", "accessory"]
PhotoType = Literal["flat_lay", "hanger", "on_body", "product_shot", "mixed"]
ColourFamily = Literal[
    "white", "cream", "grey", "charcoal", "black", "navy", "blue", "denim", "brown", "tan",
    "camel", "beige", "olive", "green", "burgundy", "red", "rust", "orange", "mustard",
    "yellow", "pink", "purple", "teal", "multi",
]
Undertone = Literal["warm", "cool", "neutral"]
Pattern = Literal["solid", "stripe", "check", "graphic", "texture", "other"]
Fit = Literal["boxy", "regular", "slim", "oversized", "relaxed", "straight", "tapered", "skinny", "wide", "unknown"]
TopLength = Literal["cropped_above_waistband", "at_waistband", "hip", "covers_seat", "n/a", "unknown"]
Rise = Literal["low", "mid", "high", "n/a", "unknown"]
Leg = Literal["skinny", "slim", "straight", "relaxed_straight", "tapered", "wide", "n/a", "unknown"]
HemBreak = Literal["none", "slight", "full", "pooling", "n/a", "unknown"]
Warmth = Literal["light", "mid", "heavy"]
Weather = Literal["none", "water_resistant", "waterproof", "unknown"]

CATEGORY_ALIASES = {
    "tops": "top", "shirt": "top", "tee": "top", "knit": "top", "bottoms": "bottom", "trousers": "bottom",
    "jeans": "bottom", "layers": "layer", "outerwear": "layer", "jacket": "layer", "coat": "layer",
    "shoe": "shoes", "footwear": "shoes", "accessories": "accessory",
}
COLOUR_ALIASES = {"gray": "grey", "off_white": "cream", "ecru": "cream", "ivory": "cream", "khaki": "olive",
                  "maroon": "burgundy", "terracotta": "rust", "dark_grey": "charcoal", "stone": "beige",
                  "sand": "beige", "light_blue": "blue", "indigo": "denim"}
NA_FOR = {
    "top_length": {"bottom", "shoes", "accessory"},
    "rise": {"top", "layer", "shoes", "accessory"},
    "leg": {"top", "layer", "shoes", "accessory"},
    "hem_break": {"top", "layer", "shoes", "accessory"},
}


class CatalogueItem(BaseModel):
    category: Category
    subtype: str = "other"
    name: str
    colour: str
    colour_family: ColourFamily = "multi"
    undertone: Undertone = "neutral"
    close_to_skin_tone: bool = False
    pattern: Pattern = "solid"
    material: str = "unknown"
    fit: Fit = "unknown"
    top_length: TopLength = "unknown"
    rise: Rise = "unknown"
    leg: Leg = "unknown"
    hem_break: HemBreak = "unknown"
    formality: int = Field(2, ge=1, le=5)
    warmth: Warmth = "mid"
    weather: Weather = "unknown"
    notes: str = ""
    box: list[int] | None = None
    possible_same_as: str | None = None
    confidence: float = Field(0.5, ge=0, le=1)
    uncertain: list[str] = []

    @field_validator("category", mode="before")
    @classmethod
    def _cat(cls, v):
        return _coerce(v, Category, "accessory", CATEGORY_ALIASES)

    @field_validator("colour_family", mode="before")
    @classmethod
    def _cf(cls, v):
        return _coerce(v, ColourFamily, "multi", COLOUR_ALIASES)

    @field_validator("undertone", mode="before")
    @classmethod
    def _ut(cls, v):
        return _coerce(v, Undertone, "neutral")

    @field_validator("pattern", mode="before")
    @classmethod
    def _pat(cls, v):
        return _coerce(v, Pattern, "other", {"plain": "solid", "striped": "stripe", "checked": "check", "plaid": "check"})

    @field_validator("fit", mode="before")
    @classmethod
    def _fit(cls, v):
        return _coerce(v, Fit, "unknown", {"relaxed_straight": "relaxed", "loose": "relaxed", "fitted": "slim"})

    @field_validator("top_length", mode="before")
    @classmethod
    def _tl(cls, v):
        return _coerce(v, TopLength, "unknown", {"cropped": "cropped_above_waistband", "waist": "at_waistband",
                                                  "na": "n/a", "none": "n/a"})

    @field_validator("rise", mode="before")
    @classmethod
    def _rise(cls, v):
        return _coerce(v, Rise, "unknown", {"na": "n/a", "none": "n/a"})

    @field_validator("leg", mode="before")
    @classmethod
    def _leg(cls, v):
        return _coerce(v, Leg, "unknown", {"na": "n/a", "none": "n/a"})

    @field_validator("hem_break", mode="before")
    @classmethod
    def _hb(cls, v):
        return _coerce(v, HemBreak, "unknown", {"na": "n/a", "no_break": "none"})

    @field_validator("warmth", mode="before")
    @classmethod
    def _warm(cls, v):
        return _coerce(v, Warmth, "mid", {"medium": "mid", "warm": "heavy", "lightweight": "light"})

    @field_validator("weather", mode="before")
    @classmethod
    def _wx(cls, v):
        return _coerce(v, Weather, "unknown", {"water_repellent": "water_resistant", "rainproof": "waterproof"})

    @field_validator("formality", mode="before")
    @classmethod
    def _form(cls, v):
        try:
            return min(5, max(1, int(round(float(v)))))
        except (TypeError, ValueError):
            return 2

    @field_validator("confidence", mode="before")
    @classmethod
    def _conf(cls, v):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return 0.5
        return f / 100 if f > 1 else max(0.0, f)

    @field_validator("box", mode="before")
    @classmethod
    def _box(cls, v):
        if not isinstance(v, (list, tuple)) or len(v) != 4:
            return None
        try:
            b = [int(round(float(x))) for x in v]
        except (TypeError, ValueError):
            return None
        if all(0 <= x <= 1 for x in v):  # model used 0-1 floats
            b = [int(round(float(x) * 1000)) for x in v]
        x1, y1, x2, y2 = (max(0, min(1000, x)) for x in b)
        if x2 - x1 < 20 or y2 - y1 < 20:
            return None
        return [x1, y1, x2, y2]

    @field_validator("possible_same_as", mode="before")
    @classmethod
    def _psa(cls, v):
        if not v or str(v).strip().lower() in {"null", "none", ""}:
            return None
        return str(v).strip().upper()

    @field_validator("uncertain", mode="before")
    @classmethod
    def _unc(cls, v):
        if isinstance(v, str):
            return [s.strip() for s in v.split(",") if s.strip()]
        return v or []

    def normalised(self) -> "CatalogueItem":
        """Force n/a on fields that don't apply to this category; whites are never duplicates."""
        data = self.model_dump()
        for field, cats in NA_FOR.items():
            if self.category in cats:
                data[field] = "n/a"
        if self.colour_family == "white":
            data["possible_same_as"] = None
        return CatalogueItem.model_validate(data)


class CatalogueResult(BaseModel):
    photo_type: PhotoType = "mixed"
    items: list[CatalogueItem] = []

    @field_validator("photo_type", mode="before")
    @classmethod
    def _pt(cls, v):
        return _coerce(v, PhotoType, "mixed", {"flatlay": "flat_lay", "mirror_selfie": "on_body", "worn": "on_body"})


# Attributes stored in items.attrs (everything except per-photo bookkeeping)
ATTR_FIELDS = [f for f in CatalogueItem.model_fields if f not in {"box", "possible_same_as", "confidence", "uncertain"}]


# ---------- gaps ----------

class GapBuy(BaseModel):
    item: str
    colours: list[str] = []
    cut: str = ""


class Gap(BaseModel):
    rank: int
    gap: str
    why: str
    buy: GapBuy
    unlocks: int = 0
    pairs_with: list[str] = []


class GapsResult(BaseModel):
    summary: str = ""
    gaps: list[Gap] = Field(default_factory=list, max_length=3)

    @field_validator("gaps", mode="before")
    @classmethod
    def _cap(cls, v):
        return (v or [])[:3]


# ---------- outfits ----------

class Outfit(BaseModel):
    rank: int
    name: str
    top: str | None = None
    layers: list[str] = []
    bottom: str | None = None
    shoes: str | None = None
    accessories: list[str] = []
    styling: str = ""
    needs: list[str] = []
    why: str = ""
    conditions: str = ""

    @field_validator("top", "bottom", "shoes", mode="before")
    @classmethod
    def _id(cls, v):
        if not v or str(v).strip().lower() in {"null", "none", ""}:
            return None
        return str(v).strip().upper()

    @field_validator("layers", "accessories", mode="before")
    @classmethod
    def _ids(cls, v):
        if not v:
            return []
        if isinstance(v, str):
            v = [v]
        return [str(x).strip().upper() for x in v if x and str(x).strip().lower() not in {"null", "none"}]

    @field_validator("needs", mode="before")
    @classmethod
    def _needs(cls, v):
        if isinstance(v, str):
            return [v] if v.strip() else []
        return v or []

    def item_ids(self) -> list[str]:
        ids = [self.top, *self.layers, self.bottom, self.shoes, *self.accessories]
        return [i for i in ids if i]


class Rejected(BaseModel):
    idea: str
    reason: str


class OutfitsResult(BaseModel):
    outfits: list[Outfit] = []
    rejected: list[Rejected] = []


# ---------- buy or skip ----------

Verdict = Literal["BUY", "SKIP", "BUY_ONLY_IF"]
CheckName = Literal["pairability", "gap", "colour", "proportion", "occasion", "cost_per_wear"]


def _verdict(v):
    n = str(v or "").strip().upper().replace(" ", "_").replace("-", "_")
    if n.startswith("BUY_ONLY") or n.startswith("BUY_IF"):
        return "BUY_ONLY_IF"
    if n.startswith("BUY"):
        return "BUY"
    return "SKIP"


class ColourwayRank(BaseModel):
    colour: str
    works: bool
    note: str = ""


class Colourway(BaseModel):
    pick: str | None = None
    ranked: list[ColourwayRank] = []


class Finding(BaseModel):
    check: CheckName
    finding: str

    @field_validator("check", mode="before")
    @classmethod
    def _chk(cls, v):
        return _coerce(v, CheckName, "pairability", {"redundancy": "gap", "color": "colour", "undertone": "colour",
                                                      "cost": "cost_per_wear", "fit": "proportion"})


class Pair(BaseModel):
    items: list[str]
    occasion: str = ""

    @field_validator("items", mode="before")
    @classmethod
    def _ids(cls, v):
        return [str(x).strip().upper() for x in (v or []) if x]


class BuyResult(BaseModel):
    verdict: Verdict
    condition: str | None = None
    reason: str
    colourway: Colourway = Colourway()
    decided_by: list[Finding] = []
    pairs: list[Pair] = []
    redundant_with: str | None = None
    fills_gap: str | None = None
    beats_it: str | None = None
    buy_instead: str | None = None
    unassessed_colours: list[str] = []

    @field_validator("verdict", mode="before")
    @classmethod
    def _vd(cls, v):
        return _verdict(v)

    @field_validator("redundant_with", "beats_it", mode="before")
    @classmethod
    def _id(cls, v):
        if not v or str(v).strip().lower() in {"null", "none", ""}:
            return None
        return str(v).strip().upper()


class ReviewResult(BaseModel):
    agree: bool
    verdict: Verdict
    condition: str | None = None
    colourway: str | None = None
    reason: str
    corrections: list[str] = []

    @field_validator("verdict", mode="before")
    @classmethod
    def _vd(cls, v):
        return _verdict(v)
