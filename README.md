# Wardrobe Engine: K8 Plus service

The Wardrobe Engine prompt, turned into a service on the K8 Plus. Your wardrobe photos come from an Immich album instead of being pasted into a chat. The catalogue lives in Postgres instead of a table you paste back each time. Buy-or-skip checks come in through chat (the YETI Discord bot now, the YETI app later).

## What changed from the chat version

| Chat version | Service version |
|---|---|
| You send photos in batches, then say "all done" | A sync job reads the Immich album. New photos get catalogued; photos removed from the album retire their items. |
| You paste the catalogue back at the start of each chat | The catalogue is stored in Postgres. `catalogue` exports the same markdown table if you ever want it in a normal Claude chat. |
| "Check today's date / assume typical Dublin weather" | The code adds the date, season and a **live forecast** (Open-Meteo) for the place and time. |
| "Open the link and look at every colour" | A fetcher pulls the product page, its colourways and their images before the model sees anything. |
| One big prompt with three modes | `profile.md` plus one prompt per stage, each returning JSON. The code validates item IDs and formats the reply. |
| One opinion | Buy/skip runs on the local model, then a cloud model reviews it as the **second opinion**. |

## Architecture

```
                 ┌──────────── K8 Plus (Docker) ────────────┐
 Immich album ──►│  immich_server                           │
 (your photos)   │      ▲ read-only API key                  │
                 │      │                                    │
 YETI Discord ──►│  wardrobe-engine (FastAPI) ──► postgres   │
 bot / YETI app  │      │        │                (wardrobe) │
 (outfit asks,   │      │        └──► Open-Meteo (weather)   │
  buy links,     │      │        └──► product page fetcher   │
  photos)        └──────┼────────────────────────────────────┘
                        │
          ┌─────────────┴──────────────┐
          ▼                            ▼
  AI box (MS-S1 Max)            OpenRouter / OmniRoute
  local vision + text model     cloud reviewer (buy/skip only)
```

- **Your wardrobe photos never leave the house.** Catalogue and outfit calls run on the local model. The cloud reviewer only gets the text catalogue plus the shop's product images.
- Cloud spend is buy/skip reviews only: a handful of calls a month, well inside the €20 YETI budget.
- If the AI box is unreachable (e.g. while travelling), `FALLBACK_TO_CLOUD=true` routes every stage to the cloud model. Your own photos would then be sent to the cloud provider, so it's off by default.

## Flow 1: catalogue sync (replaces "send batches, say all done")

**Triggers:** a schedule (`SYNC_CRON`, default every 6 h), the `sync wardrobe` command, and automatically after you say "bought" on a verdict.

1. **List the album.** `GET /api/albums/{WARDROBE_ALBUM_ID}` gives you `assets[]` with `id`, `checksum` and `updatedAt`. If your Immich version leaves assets out of that response, use `POST /api/search/metadata` filtered to the album instead. Check against your version's API docs.
2. **Diff** against the `album_assets` table:
   - **new** asset: catalogue it
   - **changed** checksum (photo edited or replaced) or an edited Immich note: re-catalogue it, keeping IDs and your manual overrides
   - **gone** from the album: mark its items `retired`, but don't delete them (wear history and old verdicts still point at them)
3. **For each new asset, one at a time** so each call sees the items before it:
   - get the preview with `GET /api/assets/{id}/thumbnail?size=preview` (big enough, much smaller than the original)
   - get the description you typed in Immich (`exifInfo.description`) from `GET /api/assets/{id}`, and send it as `OWNER_NOTE`
   - call **`catalogue.md`** on the local vision model, with `EXISTING_ITEMS` (active + pending purchases)
   - validate the JSON (schema-constrained output plus Pydantic), retrying once if it fails
   - **the code assigns IDs**: `T-` tops, `B-` bottoms, `L-` layers, `S-` shoes, `A-` accessories
4. **Auto-accept vs. ask.** An item goes straight to `active` unless it has `confidence < AUTO_ACCEPT_CONFIDENCE` (0.7) or a `possible_same_as`. Those land as `pending`. Items whose fit can't be judged (`top_length` / `rise` / `leg` unknown, which is normal for flat lays) still go `active`, and the report lists them so you can add an on-body photo or an Immich note.
5. **Report back in chat:** "Added 7 (T-012…S-004). 2 need a look:", then `same <id>` / `accept <id>` / `discard <id>` for each pending item. Corrections like `T-014 colour: navy` go into `overrides`, which always win over model output and survive re-syncs. Scheduled syncs post this report to `NOTIFY_WEBHOOK_URL` (only when something changed, failed or needs a look).
6. If anything changed, **re-run `gaps.md`** and include the gap list in the same message.

The first run is the same flow with every photo "new". When the sync finishes, that's your "all done".

### Album conventions (better photos, better catalogue)
- One item per photo where you can, on a plain background in daylight. Multi-item photos still work; the model splits them and returns a crop box for each.
- **Shoot trousers full length**, so rise and leg shape are visible.
- **On-body photos (mirror selfies) are the most useful for fit.** They're the only way the model can see where a top lands on you and how a hem breaks. The catalogue prompt fills `top_length`/`hem_break` from these and marks them `unknown` on flat lays.
- **Type notes into the Immich description** for anything a photo can't show ("hits the waistband", "this is navy", "size M"). The pipeline treats these as ground truth.
- Whites: photograph each one. Two white-tee photos become two white-tee items, and are never flagged as duplicates.

## Flow 2: outfits

**Triggers:** `outfit for <occasion> [in <place>] [<when>]`, e.g. "date tonight", "camera tomorrow 2pm", "casual Saturday in London". It can also feed YETI's morning brief, with the occasion taken from a calendar event.

1. **Resolve the request:** occasion, location (default Dublin), time window (default today, with "tonight" meaning 18:00–23:00).
2. **Weather:** geocode the place with Open-Meteo geocoding, then call `api.open-meteo.com/v1/forecast` with hourly `temperature_2m, apparent_temperature, precipitation_probability, precipitation, wind_speed_10m`. Reduce that to the **coldest feels-like, peak rain probability, total rain and max wind** in the window. Beyond the 16-day forecast range, send seasonal normals and say so.
3. **Season** from the date and hemisphere. In Dublin: Dec–Feb winter, Mar–May spring, Jun–Aug summer, Sep–Nov autumn.
4. Call **`outfits.md`** on the local **text** model. No images are needed: the catalogue carries the visual detail, which keeps this fast.
5. **Validate:** every ID exists, is `active` and fits its slot (a top in `top`, shoes in `shoes`). On failure, retry once with the errors appended. Drop any outfit that still fails.
6. **Render** in the original format, plus a **collage** for the top 1–2 outfits. The collage is item crops pulled from Immich using each item's `box`, stitched with Pillow.

   > **1. Olive and ecru, rain-ready**
   > Top: T-004 ecru boxy tee · Layer: L-002 olive overshirt → L-005 navy wax jacket · Bottom: B-001 dark straight jeans · Shoes: S-003 black leather low-tops
   > **Why it works:** ecru at the neck gives contrast; dark jeans + black shoes make one long leg line.
   > **Occasion/weather fit:** smart enough for a date; the wax jacket covers the 70% rain after 8pm.

7. Buttons: *Wearing #1* / *#2* … log to `wear_log`, which feeds `RECENTLY_WORN` and gap analysis `WEAR_STATS`.

**Availability:** `T-003 out` (in the wash, lent) / `T-003 back`. Items that are out are left out of outfit requests.

## Flow 3: buy or skip (second opinion)

**Triggers:** send YETI a **link**, one or more **photos** (screenshots of colourways are fine), or both, with or without a note ("€79, thinking of the rust").

1. **Fetch (links only):**
   1. Plain HTTP GET with a normal browser User-Agent, then parse `application/ld+json`: `Product`/`ProductGroup` gives name, brand, offers (price, currency, availability), material, and `hasVariant` (colour plus image per variant).
   2. If that comes back thin, fall back to OpenGraph tags, then a **headless browser** (the optional `browserless` container, via its `/content` endpoint) to render JS-heavy shops and read the colour swatches.
   3. If the shop blocks it, **say so in chat** ("Couldn't read the page, send me screenshots of the colours") rather than judging one random image. Set `fetch_status` honestly.
   4. Download at most 6 images, one per colourway, and record the model height and size worn if the page states them.
2. **First pass:** **`buy_or_skip.md`** on the local vision model, with the candidate, images, catalogue and current gaps.
3. **Code checks:** validate every `pairs` ID and count the outfits that survive. Check `redundant_with` isn't a white item (if it is, drop the redundancy finding).
4. **Second opinion:** **`buy_review.md`** on the cloud model, with the same inputs, the first-pass JSON and the pairs check.
5. **Render:**

   > **Verdict: BUY ONLY IF it hits the waistband on you** · get the **Rust**
   > Fills your #1 gap (warm mid-layer); 5 solid outfits with what you own.
   > · Colour: rust lifts you near the face; skip Stone, too close to your skin at the neck.
   > · Proportion: shot on a 6'1" model where it lands at the hip, so on you it'll cover the seat. Try it on.
   > **Second opinion: agrees.** *(or: "Disagrees → SKIP: L-003 already does this job…")*

   If the two disagree, show both. You're the tiebreaker.
6. **Follow-up buttons:** *Bought* / *Skipped*.
   - **Bought** catalogues the chosen colourway's product image and adds it straight away as an `active` item (`source = purchase`), so it shows up in outfits immediately (collages use the product image). When you add a real photo to the album, the catalogue step matches it via `PENDING_PURCHASES` → `possible_same_as`. You confirm with `same`, and the purchase item takes over your photo, keeping its ID.
   - Every check is stored in `buy_checks`, so you can ask "what did you say about that jacket last week?" and gap analysis doesn't send you back to something it told you to skip.

## Data model (Postgres, own database `wardrobe` on the shared instance)

The full schema is in `app/schema.sql` and is applied on startup. The main tables:

- `items`: one row per physical piece. `attrs` (jsonb) is the normalised catalogue output and `overrides` (jsonb) holds your corrections. The effective item is `attrs` with `overrides` on top. Status is `active | pending | out | retired | merged`, and source is `album | purchase`.
- `album_assets`: one row per Immich photo, with the checksum and a hash of your note, so edits to either trigger a re-catalogue.
- `wear_log`, `buy_checks`, `gap_reports`.

IDs are assigned by the code (`T-`, `B-`, `L-`, `S-`, `A-` + three digits) and never reused.

## Service API (what YETI calls as tools)

Everything returns JSON. Most responses include a ready-to-post `text` field in the chat format.

| Method | Path | Body / params | Does |
|---|---|---|---|
| GET | `/health` | | Liveness (no auth). |
| POST | `/sync` | | Catalogue sync now. Returns added/updated/retired/pending/fit_unknown/gaps plus `text`. |
| GET | `/catalogue` | `?format=json\|md&status=active,out,pending` | Catalogue. `md` is the old `ID \| Category \| Item \| Colour \| Fit/cut \| Notes` table. |
| GET | `/items/{id}` | | One item. |
| PATCH | `/items/{id}` | `{"overrides": {"colour": "navy"}, "status": "out"}` | Corrections, and status `out` / `back` / `retired`. |
| POST | `/items/{id}/resolve` | `{"action": "accept\|same\|discard", "target": "L-003"}` | Settle a pending item. `target` defaults to its `possible_same_as`. |
| GET | `/gaps` | `?force=false` | Latest gap report. Regenerates only if the catalogue changed. |
| POST | `/outfits` | `{"occasion": "date", "location": "London", "when": "tomorrow night", "date": "2026-12-20", "start": "19:00", "end": "23:00", "collages": 2}` | 3–5 ranked outfits, with collage URLs under `/files/collages/`. Only `occasion` is required. |
| POST | `/wears` | `{"item_ids": ["T-001","B-001"], "occasion": "date"}` | Log what you wore. |
| POST | `/buy-check` | `{"url": "...", "image_urls": ["discord cdn url"], "images_b64": [], "note": "€79"}` | Verdict plus second opinion. Returns `status: need_images` if the shop can't be read and no photos were sent. |
| POST | `/buy-check/{id}/decision` | `{"decision": "bought\|skipped", "colour": "Rust"}` | Record the outcome. `bought` adds the item. |

If `API_TOKEN` is set, send `Authorization: Bearer <token>`. Errors come back as `{"error": "..."}` with 400 / 404 / 502 (502 means the model or Immich failed).

YETI handles the natural language and maps it onto these endpoints:

| You say | YETI calls |
|---|---|
| "what should I wear tonight, date in town" | `POST /outfits {"occasion": "date", "when": "tonight"}` |
| "wearing number 1" | `POST /wears` with that outfit's IDs |
| "should I get this?" + link or photos | `POST /buy-check` |
| "bought it" / "skipped" (reply to a verdict) | `POST /buy-check/{id}/decision` |
| "sync my wardrobe" | `POST /sync` |
| "same L-006" / "accept T-015" / "discard A-004" | `POST /items/{id}/resolve` |
| "T-014 is navy" | `PATCH /items/T-014 {"overrides": {"colour": "navy", "colour_family": "navy"}}` |
| "T-003's in the wash" / "T-003's back" | `PATCH /items/T-003 {"status": "out"}` / `{"status": "back"}` |
| "what am I missing?" | `GET /gaps` |

## Model routing

| Stage | Model | Images | Output |
|---|---|---|---|
| catalogue | local **vision** model | yes, 1 photo | JSON (schema-constrained) |
| gaps | local text model | no | JSON |
| outfits | local text model | no | JSON |
| buy_or_skip | local **vision** model | yes, ≤6 | JSON |
| buy_review | cloud model (vision-capable) | yes, ≤6 | JSON |

- Both providers are called through the **OpenAI-compatible** API (Ollama/llama.cpp on the AI box, OpenRouter/OmniRoute in the cloud), so switching is just base URL + model name.
- System prompt = `profile.md` + the stage file. User message = labelled input blocks (`REQUEST:`, `WEATHER:`, `CATALOGUE:` …) plus images as JPEG data URLs.
- **Schema:** every call sends the stage's JSON schema as `response_format`, and the schema is also written in the prompt. If a server rejects `json_schema`, the client retries with `json_object`. Off-list enum values are mapped to the closest allowed value (e.g. "olive green" → `olive`) rather than failing, and invalid output gets one retry with the error attached.
- **Thinking:** `<think>` blocks are stripped from output. To turn thinking off on a thinking model, set `LOCAL_EXTRA_BODY` to whatever your server takes (it applies to every local call).
- **Temperature:** 0.2 for catalogue, 0.4 for gaps, 0.6 for outfits (you want variety), 0.3 for buy/skip, 0.2 for the review.
- **Fallback:** with `FALLBACK_TO_CLOUD=true`, a local connection failure reroutes that call to the cloud model.

## Running it on the K8 Plus

1. **Immich:** create an API key (Account Settings → API Keys) with read-only permissions for albums and assets (`album.read`, `asset.read`, `asset.view`). Copy the wardrobe album's ID from its URL.
2. **Postgres:** create the database and user on the shared instance:
   ```sql
   CREATE USER wardrobe WITH PASSWORD '...';
   CREATE DATABASE wardrobe OWNER wardrobe;
   ```
3. **Models:** pull a vision model on the AI box (e.g. a Qwen3-VL instruct tag in Ollama) and put its exact tag in `LOCAL_VISION_MODEL` / `LOCAL_TEXT_MODEL`. Set `CLOUD_API_KEY` and `CLOUD_REVIEW_MODEL` for the second opinion. Without them, buy-checks still work and just say the second opinion is unavailable.
4. Copy this folder into the homelab repo, then `cp .env.example .env` and fill it in. Change the three network names in `docker-compose.yml` to the networks your Immich, Postgres and YETI containers are on.
5. `mkdir -p data/cache && sudo chown 1000 data/cache` (the container runs as uid 1000), then `docker compose up -d --build`.
6. **First sync:** `docker compose exec wardrobe-engine curl -s -X POST localhost:8000/sync | jq -r .text`, then check the catalogue with `curl -s 'localhost:8000/catalogue?format=md'`. The first run catalogues every photo one at a time, so expect a few minutes on the local model.

`profile.md` is re-read on every request, so edit it (e.g. when the cut phase changes) without restarting. The same goes for the stage prompts.

## Development

```bash
pip install -r requirements-dev.txt
# tests need a throwaway Postgres; point TEST_DATABASE_URL at it (default postgresql://postgres@localhost:54329/wardrobe_test)
pytest
```

The tests fake Immich, the models, Open-Meteo and a shop page (respx), and run against real Postgres. They cover the sync lifecycle (two white tees stay two items, a duplicate photo goes pending then merges, corrections survive a re-catalogue, a removed photo retires its item), outfit ID validation and retry, collages, buy-check pairs/whites checks with a disagreeing second opinion, bought → photographed → merged, blocked shops, gap caching, invalid-JSON retry, and API auth.

## Files

```
app/main.py         FastAPI routes, auth, scheduled sync
app/catalogue.py    Immich album sync, IDs, corrections, pending/merge
app/outfits.py      outfit stage, ID/slot validation, chat text, collages, wear log
app/buycheck.py     buy/skip first pass + second opinion, bought flow
app/fetcher.py      product page → colourways (JSON-LD → OpenGraph → browserless)
app/gaps.py         gap analysis, cached by catalogue hash
app/weather.py      time windows, seasons, Open-Meteo
app/llm.py          OpenAI-compatible client, schema output, retries, fallback
app/immich.py       read-only Immich client with a preview cache
app/models.py       Pydantic models for every stage's JSON
app/notify.py       sync/gap chat text, Discord webhook
app/schema.sql      Postgres schema
prompts/*.md        profile + one prompt per stage
tests/              pytest suite
```
