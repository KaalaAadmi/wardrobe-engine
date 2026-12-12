"""Gap analysis: regenerated when the catalogue changes."""
from __future__ import annotations

from datetime import date

from . import catalogue, db
from .config import get_settings
from .llm import call_stage
from .models import GapsResult
from .prompts import blocks
from .weather import season


async def _wear_stats(ids: list[str]) -> str | None:
    rows = await db.pool().fetch(
        """SELECT unnest(item_ids) AS id, count(*) AS n FROM wear_log
           WHERE worn_on > current_date - 90 GROUP BY 1""")
    if not rows:
        return None
    counts = {r["id"]: r["n"] for r in rows}
    return "\n".join(f"{i}: {counts.get(i, 0)}" for i in ids)


async def _recent_verdicts() -> str | None:
    rows = await db.pool().fetch(
        """SELECT product->>'name' AS name, first_pass->>'verdict' AS v, first_pass->>'reason' AS reason,
                  review->>'verdict' AS rv, decision FROM buy_checks
           WHERE created_at > now() - interval '60 days' AND first_pass IS NOT NULL ORDER BY created_at DESC LIMIT 15""")
    if not rows:
        return None
    return "\n".join(f"{r['name'] or 'item'}: {r['v']}" + (f" (review {r['rv']})" if r["rv"] else "")
                     + (f", you {r['decision']} it" if r["decision"] else "") + f" — {r['reason']}" for r in rows)


async def current(force: bool = False) -> dict:
    """Latest gap report; regenerated only if the catalogue changed since the last one."""
    items = await catalogue.list_items(("active", "out"))
    h = catalogue.catalogue_hash(items)
    if not force:
        row = await db.pool().fetchrow(
            "SELECT * FROM gap_reports WHERE catalogue_hash=$1 ORDER BY id DESC LIMIT 1", h)
        if row:
            return {**row["report"], "generated_at": row["created_at"].isoformat(), "cached": True}
    if not items:
        return {"summary": "Catalogue is empty — sync the album first.", "gaps": [], "cached": False}
    today = date.today()
    ids = [i["id"] for i in items]
    user = blocks(catalogue=catalogue.catalogue_text(items), date=today.isoformat(),
                  season=season(today, get_settings().default_lat),
                  wear_stats=await _wear_stats(ids), recent_verdicts=await _recent_verdicts())
    result = await call_stage("gaps", user, GapsResult, role="text", temperature=0.4)
    known = set(ids)
    for g in result.gaps:
        g.pairs_with = [p for p in g.pairs_with if p in known]
    report = result.model_dump()
    row = await db.pool().fetchrow(
        "INSERT INTO gap_reports (catalogue_hash, report) VALUES ($1,$2) RETURNING created_at", h, report)
    return {**report, "generated_at": row["created_at"].isoformat(), "cached": False}
