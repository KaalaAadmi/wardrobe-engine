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
| One opinion | Buy/skip runs on the local model. When you ask, a cloud model reviews it as the **second opinion**. |

## Architecture

```
                 ┌───────────────── K8 Plus (Docker) ─────────────────┐
 Immich album ──►│  immich_server :2283 (host.docker.internal)        │
 (your photos)   │      ▲ read-only API key                            │
                 │      │                       db network             │
 YETI ──────────►│  wardrobe-engine (FastAPI) ─────────► postgres      │
 (homelab        │      │   │   │                          (wardrobe)  │
  network)       │      │   │   └─ fetch guard ──► shops, Open-Meteo,  │
                 │      │   │                      Discord CDN/webhook │
                 │      │   └─ wardrobe-browser network ─► browserless │
                 │      └─ homelab network ─► LiteLLM (wardrobe key)   │
                 └──────────────────────────────┼──────────────────────┘
                                 ┌──────────────┴──────────────┐
                                 ▼                             ▼
                  wardrobe-vision / wardrobe-text        wardrobe-review
                  Qwen4 on the AI box (llama-swap)       cloud reviewer (only when asked)
```

- **Your wardrobe photos never leave the house.** Catalogue and outfit calls go to `wardrobe-vision` / `wardrobe-text`, which LiteLLM routes to the AI box with no fallback. The reviewer is only called when you ask; it gets your profile, the text catalogue and the shop's product images (plus any photos you sent with that check).
- Cloud spend is the second opinions you ask for, capped by the `wardrobe` key's LiteLLM budget.
- `FALLBACK_MODEL` (empty by default) names a LiteLLM route to retry the local stages on if their route fails. Your own photos would then go wherever that route goes, so leave it empty unless you mean it.

## Flow 1: catalogue sync (replaces "send batches, say all done")

**Triggers:** a schedule (`SYNC_CRON`), the `sync wardrobe` command, and automatically after you say "bought" on a verdict.

**Set `SYNC_CRON=*/15 * * * *`** so a photo you add to the album is ready within about 15 minutes (plus the cataloguing and cut-out time). The built-in default is every 6 h. A run with nothing new only lists the album: no model calls, no cut-outs. A scheduled run posts to `NOTIFY_WEBHOOK_URL` only when something changed or failed, so a photo that keeps failing is reported on every run until you fix or remove it.

There's no webhook to use instead: Immich v3 has a webhook action in its workflows, but no released "added to album" trigger to fire it ([immich#30524](https://github.com/immich-app/immich/pull/30524) was still open on 23 December 2026).

1. **List the album.** `GET /api/albums/{WARDROBE_ALBUM_ID}` checks the album exists (in Immich v3 it no longer returns assets), then `POST /api/search/metadata` with `filter.albumIds.any` and `withExif` pages through the photos by cursor. Servers before v3.2 get the older `albumIds`/`page` form. Each photo's change key is its checksum plus thumbhash, so an edit made in Immich counts as a change.
2. **Diff** against the `album_assets` table:
   - **new** asset: catalogue it
   - **changed** checksum (photo edited or replaced) or an edited Immich note: re-catalogue it, keeping IDs and your manual overrides
   - **gone** from the album: mark its items `retired`, but don't delete them (wear history and old verdicts still point at them)
3. **For each new asset, one at a time** so each call sees the items before it:
   - get the preview with `GET /api/assets/{id}/thumbnail?size=preview&edited=true` (your edited version if you made one)
   - the description you typed in Immich (`exifInfo.description`) comes with the search results and goes in as `OWNER_NOTE`
   - call **`catalogue.md`** on the local vision model, with `EXISTING_ITEMS` (active + pending purchases)
   - validate the JSON (schema-constrained output plus Pydantic), retrying once if it fails
   - **the code assigns IDs**: `T-` tops, `B-` bottoms, `L-` layers, `S-` shoes, `A-` accessories
4. **Cut-out.** Made once, when a photo is added to the album or edited (or on `redo`), then reused: collages, `GET /items/{id}/photo` and "another set" read the stored file, and no request runs the model (an item without a cut-out shows its crop). After the sync has replied (and, for scheduled syncs, posted its report), the items are cut out one at a time in a child process (`rembg` on the CPU, `CUTOUT_MODEL`) that exits after the batch, and saved as transparent PNGs in the cache volume (`~/volumes/wardrobe/cutouts/` on the box, `/app/data/cutouts/` in the container), keyed by the photo's checksum and the item's box. If the child dies or uses more than `CUTOUT_MAX_MEMORY_MB`, that item keeps its crop (`use_crop`) until you `redo` it or edit its photo; the API keeps serving. Photos catalogued as `on_body` (mirror selfies) or `mixed` are never cut out: the item uses its plain crop. So does one whose mask looks wrong. A failed cut-out never fails the sync and is retried next time. `PATCH /items/{id}` with `{"cutout": "use_crop"}` or `{"cutout": "redo"}` overrides it.
5. **Auto-accept vs. ask.** An item goes straight to `active` unless it has `confidence < AUTO_ACCEPT_CONFIDENCE` (0.7) or a `possible_same_as`. Those land as `pending`. Items whose fit can't be judged (`top_length` / `rise` / `leg` unknown, which is normal for flat lays) still go `active`, and the report lists them so you can add an on-body photo or an Immich note.
6. **Report back in chat:** "Added 7 (T-012…S-004). 2 need a look:", then `same <id>` / `accept <id>` / `discard <id>` for each pending item. Corrections like `T-014 colour: navy` go into `overrides`, which always win over model output and survive re-syncs. Scheduled syncs post this report to `NOTIFY_WEBHOOK_URL` (only when something changed or failed).
7. If anything changed, **re-run `gaps.md`** and include the gap list in the same message.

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
6. **Render** in the original format, plus a **collage** for the top outfits (`collages`, 0 to 5, default 2): a 1080 × 1350 flat-lay of the cut-outs arranged by slot (layers behind and beside the top, bottom below, shoes at the foot, accessories to one side), each with a soft shadow, on `COLLAGE_BACKGROUND`. An item without a cut-out shows its crop in a rounded frame. `COLLAGE_LABELS=true` adds the outfit's name. Collages are served only with the bearer token.

   > **1. Olive and ecru, rain-ready**
   > Top: T-004 ecru boxy tee · Layer: L-002 olive overshirt → L-005 navy wax jacket · Bottom: B-001 dark straight jeans · Shoes: S-003 black leather low-tops
   > **Why it works:** ecru at the neck gives contrast; dark jeans + black shoes make one long leg line.
   > **Occasion/weather fit:** smart enough for a date; the wax jacket covers the 70% rain after 8pm.

7. **Store the set.** Every set and suggestion is kept (`outfit_sets`, `outfit_suggestions`), with the request and weather it came from and who asked (`source`).
8. Buttons: *Wearing #1* / *#2* … log to `wear_log` (send the `suggestion_id` so the pick is recorded), which feeds `RECENTLY_WORN` and gap analysis `WEAR_STATS`.

**Another set** (`POST /outfits/{set_id}/another`): same request and stored weather, current wardrobe. No combination (set of item IDs) already shown anywhere in that chain of sets comes back; the code checks it. When nothing new is possible, `text` says so and `outfits` is empty.

**Availability:** `T-003 out` (in the wash, lent) / `T-003 back`. Items that are out are left out of outfit requests.

## Flow 3: buy or skip (second opinion)

**Triggers:** send YETI a **link**, one or more **photos** (screenshots of colourways are fine), or both, with or without a note ("€79, thinking of the rust").

1. **Fetch (links only):**
   1. Plain HTTP GET with a normal browser User-Agent, then parse `application/ld+json`: `Product`/`ProductGroup` gives name, brand, offers (price, currency, availability), material, and `hasVariant` (colour plus image per variant).
   2. If that comes back thin, fall back to OpenGraph tags, then a **headless browser** (the optional `browserless` container, via its `/content` endpoint) to render JS-heavy shops and read the colour swatches. browserless only gets URLs that passed the fetch guard (see Model routing → Outside content).
   3. If the shop blocks it, **say so in chat** ("Couldn't read the page, send me screenshots of the colours") rather than judging one random image. Set `fetch_status` honestly.
   4. Download at most 6 images, one per colourway, and record the model height and size worn if the page states them.
2. **First pass:** **`buy_or_skip.md`** on the local vision model, with the candidate, images, catalogue and current gaps.
3. **Code checks:** validate every `pairs` ID and count the outfits that survive. Check `redundant_with` isn't a white item (if it is, drop the redundancy finding).
4. **Store the check** (first pass only) and reply. No cloud model is called.
5. **Render:**

   > **Verdict: BUY ONLY IF it hits the waistband on you** · get the **Rust**
   > Fills your #1 gap (warm mid-layer); 5 solid outfits with what you own.
   > · Colour: rust lifts you near the face; skip Stone, too close to your skin at the neck.
   > · Proportion: shot on a 6'1" model where it lands at the hip, so on you it'll cover the seat. Try it on.
   > *Second opinion available if you ask.*

   **Second opinion, only when you ask** (`POST /buy-check/{id}/second-opinion`): **`buy_review.md`** on `REVIEW_MODEL` (the cloud reviewer), with the profile, the text catalogue and gaps, the shop images (plus any photos you sent with that check), the first-pass JSON and the pairs check, all as stored at check time. Asking again returns the stored review; `?again=true` runs a fresh one, and both are kept. If the two disagree, show both. You're the tiebreaker.
6. **Follow-up buttons:** *Bought* / *Skipped*.
   - **Bought** catalogues the chosen colourway's product image and adds it straight away as an `active` item (`source = purchase`), so it shows up in outfits immediately (collages use the product image). When you add a real photo to the album, the catalogue step matches it via `PENDING_PURCHASES` → `possible_same_as`. You confirm with `same`, and the purchase item takes over your photo, keeping its ID.
   - Every check is stored in `buy_checks`, so you can ask "what did you say about that jacket last week?" and gap analysis doesn't send you back to something it told you to skip.

## Data model (Postgres, own database `wardrobe` on the shared instance)

The full schema is in `app/schema.sql` and is applied on startup. The main tables:

- `items`: one row per physical piece. `attrs` (jsonb) is the normalised catalogue output and `overrides` (jsonb) holds your corrections. The effective item is `attrs` with `overrides` on top. Status is `active | pending | out | retired | merged`, and source is `album | purchase`.
- `album_assets`: one row per Immich photo, with the checksum and a hash of your note, so edits to either trigger a re-catalogue.
- `wear_log`, `gap_reports`.
- `buy_checks`: one row per check, with what the reviewer would be sent. `second_opinions`: every review you asked for (`buy_checks.review` is the latest).
- `outfit_sets`: each set's request, weather, `source` and `previous_set_id`. `outfit_suggestions`: each outfit's rank, fields, `item_ids`, collage file and `chosen_at`.
- `items.cutout` is `ok`, `use_crop` or `none` (not made yet, or failed).

IDs are assigned by the code (`T-`, `B-`, `L-`, `S-`, `A-` + three digits) and never reused.

## Service API (what YETI calls as tools)

Everything returns JSON. Most responses include a ready-to-post `text` field in the chat format.

| Method | Path | Body / params | Does |
|---|---|---|---|
| GET | `/health` | | Liveness (no auth). |
| POST | `/sync` | | Catalogue sync now. Returns added/updated/retired/pending/fit_unknown/gaps plus `text`. |
| GET | `/catalogue` | `?format=json\|md&status=active,out,pending` | Catalogue. `md` is the old `ID \| Category \| Item \| Colour \| Fit/cut \| Notes` table. |
| GET | `/items/{id}` | | One item. |
| PATCH | `/items/{id}` | `{"overrides": {"colour": "navy"}, "status": "out", "cutout": "use_crop\|redo"}` | Corrections, status `out` / `back` / `retired`, and the cut-out override. `redo` replies with `cutout: "none"` and cuts after the reply. |
| GET | `/items/{id}/photo` | `?kind=cutout\|crop` | `cutout`: the stored PNG with alpha, or the crop (JPEG) when there's no good cut-out. `crop`: JPEG. Long edge ≤ 1280. 404 if the item or its image doesn't exist. |
| POST | `/items/{id}/resolve` | `{"action": "accept\|same\|discard", "target": "L-003"}` | Settle a pending item. `target` defaults to its `possible_same_as`. |
| GET | `/gaps` | `?force=false` | Latest gap report. Regenerates only if the catalogue changed. |
| POST | `/outfits` | `{"occasion": "date", "location": "London", "when": "tomorrow night", "date": "2026-12-20", "start": "19:00", "end": "23:00", "collages": 2, "source": "chat"}` | 3–5 ranked outfits, stored: `set_id` and a `suggestion_id` on each. `source`: `chat\|today\|brief\|screen\|discord`, with collage URLs under `/files/collages/`. Each outfit has `item_ids` and its own `collage` URL (`null` if it has none or it failed); the top-level `collages` lists only those that worked, so don't match it to outfits by position. Only `occasion` is required. |
| GET | `/files/collages/{name}` | | A collage PNG (Bearer token needed). |
| POST | `/outfits/{set_id}/another` | `{"source": "discord", "collages": 2}` (body optional) | A new set for the same request, nothing repeated. Same response as `/outfits`. |
| GET | `/outfit-sets` | `?limit=20` (1–100) | `{sets: [{id, created_at, request, source, previous_set_id, suggestions: [{id, rank, name, item_ids, has_collage, chosen_at}]}]}`, newest first. |
| POST | `/wears` | `{"item_ids": ["T-001","B-001"], "suggestion_id": 12, "occasion": "date"}` | Log what you wore. With `suggestion_id`, marks it chosen and `item_ids` defaults to its items. |
| POST | `/buy-check` | `{"url": "...", "image_urls": ["discord cdn url"], "images_b64": [], "note": "€79"}` | First-pass verdict (`review: null`, `second_opinion: "available"`). Returns `status: need_images` if the shop can't be read and no photos were sent. |
| GET | `/buy-checks` | `?limit=20` (1–100) | `{checks: [{id, created_at, url, note, product_name, first_verdict, second_opinions: [{requested_at, verdict, agree}], decision, item_id}]}`, newest first. |
| POST | `/buy-check/{id}/second-opinion` | `?again=true` | Cloud review of a stored check: `{id, requested_at, review, text}`. 502 if the reviewer fails or is unset. |
| POST | `/buy-check/{id}/decision` | `{"decision": "bought\|skipped", "colour": "Rust"}` | Record the outcome. `bought` adds the item. |

Every request except `/health` needs `Authorization: Bearer <API_TOKEN>`. Errors come back as `{"error": "..."}` with 400 / 404 / 502 (502 means the model or Immich failed).

YETI handles the natural language and maps it onto these endpoints:

| You say | YETI calls |
|---|---|
| "what should I wear tonight, date in town" | `POST /outfits {"occasion": "date", "when": "tonight"}` |
| "wearing number 1" | `POST /wears` with that outfit's `suggestion_id` |
| "another set" | `POST /outfits/{set_id}/another` |
| "what did you suggest / say?" | `GET /outfit-sets`, `GET /buy-checks` |
| "should I get this?" + link or photos | `POST /buy-check` |
| "get a second opinion" | `POST /buy-check/{id}/second-opinion` |
| "bought it" / "skipped" (reply to a verdict) | `POST /buy-check/{id}/decision` |
| "sync my wardrobe" | `POST /sync` |
| "same L-006" / "accept T-015" / "discard A-004" | `POST /items/{id}/resolve` |
| "T-014 is navy" | `PATCH /items/T-014 {"overrides": {"colour": "navy", "colour_family": "navy"}}` |
| "T-003's in the wash" / "T-003's back" | `PATCH /items/T-003 {"status": "out"}` / `{"status": "back"}` |
| "what am I missing?" | `GET /gaps` |

## Model routing

Every model call goes to LiteLLM (`LLM_BASE_URL`, `http://litellm:4000/v1` on the `homelab` network) with the service's own virtual key (`LLM_API_KEY`). The app holds no provider keys and sends no model or thinking settings. Routing, fallbacks, budgets and Qwen4's thinking switch all live in LiteLLM's routes.

| Stage | Setting | LiteLLM route (default) | Goes to | Images |
|---|---|---|---|---|
| catalogue | `VISION_MODEL` | `wardrobe-vision` | Qwen4 + vision projector on the AI box, thinking off, no fallback | 1 photo |
| buy_or_skip | `VISION_MODEL` | `wardrobe-vision` | same | ≤ 6 |
| gaps | `TEXT_MODEL` | `wardrobe-text` | Qwen4 on the AI box, thinking off, no fallback | none |
| outfits | `TEXT_MODEL` | `wardrobe-text` | same | none |
| buy_review (only when you ask) | `REVIEW_MODEL` | `wardrobe-review` | a cloud vision model (Gemini Flash for now), no fallback. Receives the profile, the text catalogue and the shop images (plus photos you sent with that check) | ≤ 6 |

- **The key:** a LiteLLM virtual key allowed only the three routes, with a $5 budget (ENV-SETUP.md → wardrobe in `homelab-new`):
  ```bash
  curl -s http://localhost:4000/key/generate -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
    -H 'Content-Type: application/json' \
    -d '{"key_alias":"wardrobe","models":["wardrobe-vision","wardrobe-text","wardrobe-review"],"max_budget":5}' | jq -r .key
  ```
- **Replies:** only `message.content` is read. llama.cpp puts any reasoning in `message.reasoning_content`, which is ignored; `<think>` blocks are still stripped as a safety net.
- **Structured output:** each stage's schema goes out as `response_format` `json_schema`, which llama.cpp turns into a grammar. The schema sent is flattened for llama.cpp's converter: every `$ref` inlined (no `$defs`, so no cycles), objects closed with `additionalProperties: false`, and only keywords the converter honours (it silently ignores the rest), so the grammar enforces the enums, the 1–5 formality range and the three-gap cap. If a route rejects `json_schema`, the client retries once with `json_object`. Off-list enum values are mapped to the closest allowed value, and invalid output gets one retry with the error attached.
- **Timeouts and retries:** 180 s per call, because the first call after llama-swap loads the model can take a minute. A connection error is retried once; after that, or on a 5xx/429 from LiteLLM, the call fails and the API returns 502. A 4xx (bad key, model not allowed) fails straight away.
- **`FALLBACK_MODEL`:** empty means off. Set it to a LiteLLM route name to retry the catalogue, buy_or_skip, gaps and outfits stages there when their route fails. **That sends your own wardrobe photos to wherever that route goes, usually a cloud provider.** The reviewer never falls back: if `REVIEW_MODEL` fails or is empty, buy-checks are unaffected and the second-opinion route returns 502.
- **Images:** every image is resized so its long edge is at most 1280 px and re-encoded as JPEG quality 85 before it's sent, and a call carries at most 6. Qwen4 caps an image at about 2,100 tokens, so the largest buy-check stays well inside a 32K request slot.
- **Temperature:** 0.2 for catalogue, 0.4 for gaps, 0.6 for outfits (you want variety), 0.3 for buy/skip, 0.2 for the review.

### Outside content: the fetch guard

A buy-check link, every product image, Discord CDN image URLs, the Discord webhook and Open-Meteo all go through one guard (`app/safefetch.py`). The only other HTTP calls are to configured internal services: Immich, LiteLLM and browserless.

- `http`/`https` only, ports 80 and 443 only, no `user:password@`, no single-label names (`postgres`, `litellm`).
- The host is resolved and **every** answer must be public (`ipaddress … .is_global`), after unwrapping IPv4-mapped, NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`), 6to4 and Teredo addresses. That refuses private ranges, loopback, link-local (cloud metadata), CGNAT `100.64.0.0/10` (which includes Tailscale) and Docker networks.
- The connection goes to the IP that was checked (pinned), with the original `Host` header and TLS SNI, so a second DNS answer can't swap in a private address.
- At most 5 redirects, each checked the same way. One 10 s deadline for the whole fetch. The decoded body is capped at 5 MB for pages and 10 MB per image.
- `FETCH_BLOCKED_DOMAINS` (comma-separated) is refused outright, subdomains included.
- **browserless** runs on its own `wardrobe-browser` network (internet access only, never `db` or `homelab`) and is only handed URLs that passed the guard. It is also told to refuse sub-requests to obviously internal targets (private and CGNAT IP literals, single-label names, `.local`/`.internal`). A page's own JavaScript or redirects inside browserless aren't re-checked, which is why it's isolated. For more, drop that network's traffic to private ranges on the host:
  ```bash
  subnet=$(docker network inspect wardrobe-browser -f '{{(index .IPAM.Config 0).Subnet}}')
  sudo iptables -I DOCKER-USER -s "$subnet" -d 10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10 -j DROP
  ```
  (not persistent across reboots as written; untested on the K8 Plus's firewalld setup)
- **Page text is data.** Product name, brand, price, materials and description reach the model in a fenced `SHOP_CONTENT` block labelled as untrusted shop content, capped at 8,000 characters, with a random delimiter the page can't close. The prompts say to use it only as facts and ignore instructions in it. When you mark something bought, the shop's words go in that block too, never in the `OWNER_NOTE` the catalogue treats as ground truth.

## Running it on the K8 Plus

The code lives in its own repo; the deployment lives in `homelab-new` (`docker/wardrobe/`), built from `WARDROBE_SRC` like ShotListed. The steps are also in `homelab-new`'s README → Wardrobe Engine.

1. **Code:** `git clone git@github.com:KaalaAadmi/wardrobe-engine.git ~/projects/wardrobe-engine`
2. **Immich:** create an API key (Account Settings → API Keys → New, named `wardrobe`) with read-only permissions `album.read`, `asset.read` and `asset.view`. Copy the wardrobe album's ID from its URL. Checked against Immich v3's API (v3.4.2); startup logs the server's version and warns if it isn't 3.x.
3. **Database:** `wardrobe` is in `docker/postgres/init/10-app-databases.sh`, and `make-env.py` puts the same password in `postgres/.env` (`WARDROBE_DB_PASSWORD`) and `wardrobe/.env` (`DB_PASSWORD`). Init scripts only run on a fresh database, so on the existing Postgres run it once:
   ```bash
   cd ~/homelab/docker/postgres && docker compose up -d
   docker exec postgres bash /docker-entrypoint-initdb.d/10-app-databases.sh
   ```
   or by hand: `CREATE ROLE wardrobe LOGIN PASSWORD '<WARDROBE_DB_PASSWORD>';` and `CREATE DATABASE wardrobe OWNER wardrobe;`. Tables are created on first start.
4. **Models:** add the `wardrobe-vision`, `wardrobe-text` and `wardrobe-review` routes to `docker/ai/litellm/config.yaml`, `docker compose restart litellm`, then make the key with the command under Model routing and put it in `LLM_API_KEY`.
5. **Settings:** `python3 scripts/make-env.py` creates `docker/wardrobe/.env` and fills `DB_PASSWORD`, `API_TOKEN` and `BROWSERLESS_TOKEN`; fill `IMMICH_API_KEY`, `WARDROBE_ALBUM_ID` and `LLM_API_KEY` (ENV-SETUP.md → wardrobe). **`API_TOKEN` is required:** the service won't start without it (or without `LLM_API_KEY`), and every request except `/health` must send `Authorization: Bearer <API_TOKEN>`. Starting with any pre-LiteLLM setting still set (`CLOUD_API_KEY`, `CLOUD_REVIEW_MODEL`, `LOCAL_VISION_MODEL`, `LOCAL_TEXT_MODEL`, `LOCAL_EXTRA_BODY`, `FALLBACK_TO_CLOUD`) is an error that names them.
6. **Start:**
   ```bash
   mkdir -p ~/volumes/wardrobe            # yourself first, so it's owned by you (no sudo chown)
   cd ~/homelab/docker/wardrobe && docker compose up -d --build
   docker compose logs -f wardrobe-engine # "Immich 3.x.y", then "Application startup complete"
   ```
   - The data folder is mounted `:Z` (SELinux on Fedora: without it the container can't write there). `prompts/` is mounted read-only with `:z` from `WARDROBE_SRC`, so edits to `profile.md` apply on the next request without a rebuild, and code-server can still open the folder.
   - **No published port.** YETI calls `http://wardrobe-engine:8000` on `homelab`. For debugging only, uncomment `127.0.0.1:8098:8000` in the compose file (8095 is Music Assistant's).
   - Immich is reached on its published port at `http://host.docker.internal:2283` (`extra_hosts: host-gateway`), like ShotListed.
**Cut-out model:** the build downloads the `CUTOUT_MODEL` weights into the image (`birefnet-general` is about 1 GB), so it needs internet access; nothing is downloaded after that. To change models, rebuild with `--build-arg CUTOUT_MODEL=<name>`. While cutting out, `birefnet-general` needs several GB of RAM (at least 7.6 GB: that was measured as resident memory on an 8 GB Mac, which leaves out what was compressed or swapped); **on a box short of memory use `birefnet-general-lite`**. `CUTOUT_MAX_MEMORY_MB` (default 10240) caps the cut-out process: keep it above the model's peak, or every item ends up on its crop. The cap hasn't been tried with the real model on Linux, so after deploying, `redo` one item and check that it becomes `ok` and the log has no `CUTOUT_MAX_MEMORY_MB` warning; if it does, raise the cap and `mem_limit` together, or use lite. After raising it or changing model, `redo` the items that were stopped. Give the service a memory limit with room for one cut-out plus the API, and pass the model to the build, in `docker/wardrobe/compose.yaml` (homelab repo):

```yaml
  wardrobe-engine:
    build:
      context: ${WARDROBE_SRC:-${HOME}/projects/wardrobe-engine}
      args:
        CUTOUT_MODEL: ${CUTOUT_MODEL:-birefnet-general}   # set CUTOUT_MODEL in .env to switch
    mem_limit: 11g                                        # CUTOUT_MAX_MEMORY_MB + about 1 GB
```

After the first sync replies, every item is cut out one at a time in the background, which can take a long while; items show their crop until then.
7. **First sync:** `docker exec wardrobe-engine sh -c 'curl -s -X POST localhost:8000/sync -H "Authorization: Bearer $API_TOKEN"' | jq -r .text`, then check `GET /catalogue?format=md` the same way. The first run catalogues every photo one at a time on the AI box, so expect a few minutes.

Updating: `cd ~/projects/wardrobe-engine && git pull && cd ~/homelab/docker/wardrobe && docker compose up -d --build`.

## Development

```bash
pip install -r requirements-dev.txt
tests/tools/gbnf/build.sh   # optional: builds llama.cpp's schema-to-grammar converter for the schema tests
# tests need a throwaway Postgres; point TEST_DATABASE_URL at it (default postgresql://postgres@localhost:54329/wardrobe_test)
pytest
```

The tests fake LiteLLM, Immich v3, DNS, the shops, Open-Meteo and Discord (respx) and run against real Postgres; outside URLs go through the real fetch guard. They cover the sync lifecycle, outfit validation and collages, buy-check with a second opinion on request, cut-outs (with a stand-in for the model, including a child process that dies or passes its memory cap), outfit history and "another set", the bought → photographed flow, the LiteLLM client (routing, content-only replies, retry, fallback, json_object fallback, image resizing, removed settings, required token), the fetch guard (private, loopback, link-local, CGNAT/Tailscale and Docker addresses, mapped/NAT64/6to4/Teredo, redirects to private hosts, size caps, deadline, blocked domains, a rebinding resolver, Discord CDN URLs, browserless), the Immich v3 client (filter + cursor paging, the pre-3.2 fallback, edited thumbnails, edits and note changes triggering re-catalogue), and that every stage schema converts with llama.cpp's own converter and uses only keywords it honours.

## Files

```
app/main.py         FastAPI routes, auth, scheduled sync
app/catalogue.py    Immich album sync, IDs, corrections, pending/merge
app/outfits.py      outfit stage, ID/slot validation, chat text, collages, sets, wear log
app/buycheck.py     buy/skip first pass, second opinion on request, history, bought flow
app/cutout.py       item crops and transparent cut-outs (rembg)
app/imaging.py      resizing, crops, the flat-lay collage
app/fetcher.py      product page → colourways (JSON-LD → OpenGraph → browserless)
app/safefetch.py    the guard every outside URL goes through
app/gaps.py         gap analysis, cached by catalogue hash
app/weather.py      time windows, seasons, Open-Meteo
app/llm.py          the one LiteLLM client: stage routing, llama.cpp-safe schemas, retries, fallback
app/immich.py       read-only Immich v3 client with a preview cache
app/models.py       Pydantic models for every stage's JSON
app/notify.py       sync/gap chat text, Discord webhook
app/schema.sql      Postgres schema
prompts/*.md        profile + one prompt per stage
docs/samples/       example collages made from generated shapes
tests/              pytest suite (tests/tools/gbnf: llama.cpp converter for schema tests)
```
