# Session prompt (in the `wardrobe-engine` repo): give each outfit its own collage and item IDs

Run this in the `wardrobe-engine` repo, on `yeti-routes`. `.claude/settings.json` must deny
`Read(./prompts/**)`. Check it with `cat .claude/settings.json` first. Never read `prompts/`.

## The bug

In `outfits._suggest`, `out["collages"]` only grows when a collage succeeds. If outfit 1's
collage fails, outfit 2's URL takes its place at index 0. A client that matches collages to
outfits by position then shows the wrong picture.

## Steps

1. Each outfit in the response of `POST /outfits` and `POST /outfits/{set_id}/another` gets:
   - `collage`: its own URL, or `null` when it has none or its collage failed;
   - `item_ids`: the same list `Outfit.item_ids()` gives.

   Keep the top-level `collages` list for the chat text and older callers, unchanged.
2. Tests:
   - with the second of two collages forced to fail, outfit 1 keeps its URL and outfit 2 has
     `null`;
   - with the first forced to fail, outfit 1 has `null` and outfit 2 keeps its own URL;
   - `item_ids` matches the slots.
3. Update the README's Service API row for `/outfits`.

Commit small and push `yeti-routes`, without merging. No AI attribution. Tests run with
`set -o pipefail`, and each commit needs exit code 0.

## Report

Put all of this in your final reply:
- the change;
- the tests, with exit code 0;
- the commits;
- confirmation that `prompts/` was not read.
