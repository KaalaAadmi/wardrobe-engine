# Session prompt (in the `wardrobe-engine` repo): what YETI needs from the Engine

**Run this in the `wardrobe-engine` repo, not in `yeti-assistant`.** Do this first, before
starting Claude:

```bash
cd ~/projects/wardrobe-engine && git pull
mkdir -p .claude && cat > .claude/settings.json <<'EOF'
{
  "attribution": { "commit": "", "pr": "", "sessionUrl": false },
  "permissions": {
    "deny": [
      "Read(./prompts/**)",
      "Read(./.env)",
      "Read(./.env.local)",
      "Bash(git push --force *)",
      "Bash(git add .)",
      "Bash(git add -A *)"
    ]
  }
}
EOF
```

**`prompts/` holds Arnav's profile.**
- Never open, print, grep or quote anything in it.
- Never pass it as a test fixture. Tests stub it.
- No change in this session needs a prompt edited. If you believe one does, write the exact
  change in your report and Arnav makes it.

**No real photos anywhere.** Tests use generated images only: shapes drawn on plain or textured
backgrounds.

## Context

YETI, Arnav's assistant, calls this service, and Arnav is its only user. He wants:
- **The cloud second opinion only when he asks.** Today every buy-check runs the cloud
  reviewer, with his profile, right after the local first pass.
- **Good-looking outfit collages.** Each item cut out with a transparent background, arranged
  as a styled flat-lay. Not the raw photo crops used now.
- **"Another set" of outfits** on request, different from what he has already been shown.
- **Everything tracked:** every outfit set and suggestion, what he picked and wore, and every
  verdict and second opinion.

Keep to this repo's style, its README and its tests (respx fakes, a throwaway Postgres). Make the
smallest change that does each job. Work on a branch:
- `git switch -c yeti-routes`;
- commit small, push the branch, never merge;
- Arnav merges and redeploys at home;
- commits carry no AI attribution;
- run tests with `set -o pipefail` or with no pipe; commit only after an exit code of 0.

## Steps

1. **Second opinion on request only.**
   - `POST /buy-check` runs the local first pass only. It stores the check and returns
     `review: null` and `second_opinion: "available"`. It never calls `REVIEW_MODEL` by
     itself.
   - New: `POST /buy-check/{id}/second-opinion` runs the cloud review on that stored check,
     with the same inputs as today, the profile included. It stores the result with
     `requested_at`, and returns it.
     - Calling it again returns the stored review. `?again=true` runs it fresh, kept as a new
       row: the history holds both.
     - It returns 502 with `{"error"}` if `REVIEW_MODEL` fails or is empty.
   - Tests:
     - a buy-check makes no call to the review route (assert on the respx route);
     - the second opinion makes exactly one;
     - a repeat call returns the stored review without a model call.
   - Update the README's flow 3 and model-routing table. The reviewer receives the profile,
     the text catalogue and the shop images, and only when Arnav asks.
2. **Cut-outs with a transparent background, made in the house.**
   - Use `rembg` (ONNX, CPU) with a model chosen by a `CUTOUT_MODEL` setting. Default to
     `birefnet-general`. Bake the weights into the Docker image at build time, so nothing
     downloads at run time and no photo leaves the box.
   - At sync time, after an item is catalogued, cut out its region: the item's `box` crop with
     some margin. Save a trimmed PNG with alpha, keyed by the asset's checksum and the item's
     box, in the cache volume.
     - An edited photo gets a new cut-out.
     - A cut-out that fails never fails the sync; that item falls back to its crop.
   - **Photos with Arnav in them** (mirror selfies, on-body shots) must never produce a cut-out
     of a person.
     - Add `cutout` to the item's bookkeeping: `ok`, `use_crop` or `none`.
     - A sanity check on the mask marks `use_crop` when it fails: mask area too small or too
       large for the category, or the mask touching too many edges.
     - Arnav can force it with `PATCH /items/{id}` `{"cutout": "use_crop"}` or
       `{"cutout": "redo"}`.
   - New: `GET /items/{id}/photo?kind=cutout|crop` (Bearer auth).
     - `cutout` gives the PNG with alpha. It falls back to the crop when there is no good
       cut-out.
     - `crop` gives a JPEG.
     - A purchase item without a photo returns its product image (cut out the same way).
     - Long edge at most 1280 px.
     - 404 `{"error"}` for an unknown item, or one with no image.
   - Tests:
     - a generated shape on a plain background comes back with transparent corners;
     - caching by checksum;
     - a re-cut after an edit;
     - a failed or suspicious mask falls back to the crop;
     - 401 without a token.
3. **A styled flat-lay collage.** Replace the current tile collage.
   - **Canvas:** one portrait canvas, 1080 × 1350. The background colour comes from a
     `COLLAGE_BACKGROUND` setting (default a warm off-white).
   - **Layout:** a flat-lay arranged by slot. Layers and top in the upper part (a layer
     beside or behind the top), bottom below, shoes at the foot, accessories to one side.
   - **Scale:** each piece is sized to a sensible proportion for its category, never
     stretched.
   - **Shadow:** a soft drop shadow under each cut-out.
   - **Labels:** an optional small caption with the outfit's name, from a `COLLAGE_LABELS`
     setting (default off).
   - **Missing cut-out:** an item with none uses its crop in a rounded frame, so the collage
     still works.
   - Collages are made for the top outfits as now (`collages` 0 to 5), saved in the cache, and
     served only through an authenticated route.
   - Replace the open `StaticFiles` mount at `/files/collages` with a Bearer-protected route
     that serves only files in the collage folder.
   - Tests:
     - canvas size;
     - slot order (top above bottom above shoes);
     - the crop fallback;
     - `../` and absolute paths can't escape the folder;
     - 401.
   - Commit three sample collages made from generated shapes, in `docs/samples/`, so Arnav can
     judge the look.
4. **Track every outfit set, and "another set".**
   - **New tables:**
     - `outfit_sets`: `id`, `created_at`, the request (occasion, location, when and window),
       the weather snapshot, `source` (`chat`, `today`, `brief`, `screen`, `discord`) and
       `previous_set_id`;
     - `outfit_suggestions`: `id`, `set_id`, `rank`, the outfit fields, `item_ids`,
       `collage` and `chosen_at`.

     Add them to `schema.sql`. It is applied on startup, so it must be safe on an existing
     database.
   - **`POST /outfits`** stores the set and its suggestions. It returns `set_id`, plus a
     `suggestion_id` on each outfit. It also takes `source`.
   - **New: `POST /outfits/{set_id}/another`.**
     - It reuses that set's request and weather.
     - It asks for outfits that repeat no combination already shown anywhere in that chain of
       sets. The code checks it; don't trust the model. A combination is the set of item IDs.
     - It stores the new set with `previous_set_id`.
     - When the catalogue can't make anything new, it says so in `text`, with an empty
       `outfits`.
   - **`POST /wears`** takes an optional `suggestion_id`. It sets that suggestion's
     `chosen_at`, and its `item_ids` default to the suggestion's.
   - **New: `GET /outfit-sets?limit=20`** (1 to 100): newest first. Each set has its request,
     source, `previous_set_id` and suggestions: rank, name, `item_ids`, whether it has a
     collage, and `chosen_at`. No images inline.
   - Tests:
     - a set and its suggestions are stored;
     - "another" never repeats a shown combination across a chain of three;
     - the empty case;
     - a wear by `suggestion_id`;
     - history order and limits;
     - 401.
5. **Track every verdict.** New: `GET /buy-checks?limit=20` (1 to 100), newest first. Each
   check has:
   - `id`, `created_at`, `url`, `note`, `product_name`, `first_verdict`;
   - `second_opinions`: a list with `requested_at`, `verdict` and `agree`;
   - `decision`, `item_id`.

   No images, and no full model output. Tests: order, limits, 401.
6. **The README.** Update the Service API table, flows 2 and 3, the model-routing table, the
   data model and the Files list.

## Report

Put all of this in your final reply:
- each route added or changed, with its request and response shapes, so YETI's
  `docs/wardrobe-engine-api.md` can be updated from it;
- the test results, every exit code 0;
- the commits on `yeti-routes`;
- the new settings (`CUTOUT_MODEL`, `COLLAGE_BACKGROUND`, `COLLAGE_LABELS`) and the image size
  change from the baked model weights;
- the paths of the sample collages;
- confirmation that no file under `prompts/` was read, and any prompt change you think is
  needed, written out for Arnav.
