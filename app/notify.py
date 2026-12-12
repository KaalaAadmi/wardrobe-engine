"""Chat text for sync and gap reports, and posting to a Discord webhook."""
from __future__ import annotations

import logging

from . import safefetch
from .config import get_settings

log = logging.getLogger(__name__)


def render_gaps(report: dict) -> str:
    lines = [f"**Gaps** — {report.get('summary', '')}".rstrip(" —")]
    for g in report.get("gaps", []):
        buy = g.get("buy", {})
        look = buy.get("item", "")
        if buy.get("colours"):
            look += " in " + " / ".join(buy["colours"])
        if buy.get("cut"):
            look += f"; {buy['cut']}"
        lines.append(f"{g['rank']}. **{g['gap']}** — {g['why']} Look for: {look}. (+{g.get('unlocks', 0)} outfits)")
    if not report.get("gaps"):
        lines.append("Nothing worth buying right now.")
    return "\n".join(lines)


def render_sync(s: dict) -> str:
    if s.get("status") == "already_running":
        return "A sync is already running."
    head = f"**Wardrobe sync** — {s['photos']} photos"
    bits = []
    if s["added"]:
        bits.append(f"+{len(s['added'])} added ({', '.join(s['added'])})")
    if s["updated"]:
        bits.append(f"{len(s['updated'])} updated")
    if s["retired"]:
        bits.append(f"{len(s['retired'])} retired ({', '.join(s['retired'])})")
    lines = [head + (" · " + " · ".join(bits) if bits else " · no changes")]
    pending = s.get("pending") or []
    if pending:
        lines.append(f"\n**Needs a look ({len(pending)}):**")
        for i in pending:
            why = (f"looks like {i['possible_same_as']}" if i.get("possible_same_as")
                   else f"low confidence ({i.get('confidence') or 0:.2f})")
            if i.get("uncertain"):
                why += f"; unsure about {', '.join(i['uncertain'])}"
            lines.append(f"· {i['id']} {i.get('name', '')} ({i.get('colour', '')}) — {why}")
        lines.append("Reply `same <id>`, `accept <id>` or `discard <id>`.")
    if s.get("fit_unknown"):
        lines.append(f"\nFit unknown (add an on-body photo or a note in Immich): {', '.join(s['fit_unknown'])}")
    if s.get("errors"):
        lines.append(f"\n{len(s['errors'])} photo(s) failed; they'll be retried next sync.")
    if s.get("gaps"):
        lines.append("\n" + render_gaps(s["gaps"]))
    return "\n".join(lines)


async def post(text: str) -> None:
    url = get_settings().notify_webhook_url
    if not url:
        return
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):  # Discord caps messages at 2000 chars
        if len(cur) + len(line) > 1900:
            chunks.append(cur)
            cur = ""
        cur += line
    chunks.append(cur)
    for chunk in chunks:
        if not chunk.strip():
            continue
        try:
            r = await safefetch.fetch(url, method="POST", json_body={"content": chunk},
                                      headers={"Accept": "application/json"})
        except (safefetch.FetchBlocked, safefetch.FetchFailed) as e:
            log.warning("webhook not sent: %s", e)
            return
        if r.status >= 400:
            log.warning("webhook returned %s: %s", r.status, r.text[:200])
