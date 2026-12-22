# Session prompt (in the `wardrobe-engine` repo): keep a cut-out from taking the service down

Run this in the `wardrobe-engine` repo, on the existing `yeti-routes` branch. First check that
`.claude/settings.json` exists with the deny rules from prompt 41: `cat .claude/settings.json`.
Last session it didn't exist.

`prompts/` holds Arnav's profile.
- Never open, print or grep it.
- Tests use the stand-in prompts you added last time, never the real files. Make sure no test
  can fall back to `prompts/`: a missing stand-in must fail the test, not load the real file.

## The problem

On an 8 GB Mac, `birefnet-general` peaked at 7.6 GB and took 48 s per item. Cut-outs run inside
the API process, so running out of memory kills the whole service, outfits and buy-checks
included.

## How cut-outs must work (Arnav's rule)

A cut-out is made **once, when an item is added to the Immich album "Clothes"** (or when its
photo is edited, or on `redo`). It is stored, and every later use reuses the stored file. That
covers collages, `GET /items/{id}/photo` and "another set". Nothing makes a cut-out while
answering a request.

## Steps

0. **Check the rule above against the code, and close any gap:**
   - **Storage:** cut-outs live in the persistent cache volume (`~/volumes/wardrobe`), not in
     the container's own filesystem, so a rebuild or restart keeps them. Say which path.
   - **Request paths:** `POST /outfits`, `POST /outfits/{set_id}/another` and
     `GET /items/{id}/photo` never call the cut-out model. If an item has no cut-out yet, they
     use its crop and leave the cut-out to the sync. Test it: with the model stubbed to fail
     the test if called, a collage and a photo request still succeed.
   - **Reuse:** a re-sync with no changed photos makes no new cut-outs. Test it.
   - **Picking up new photos:** the sync only runs on `SYNC_CRON` (every 6 hours), `/sync` and
     "bought". Diffing the album is cheap, because only new or changed photos are catalogued and
     cut out. Make the README recommend `*/15 * * * *`, so a new photo is ready within 15
     minutes. Say whether Immich v3 offers a webhook for album additions. If it does, describe
     it in the README as an option, but don't build it.
1. **Cut-outs run in a child process** (one at a time, as now), with a memory cap from a
   `CUTOUT_MAX_MEMORY_MB` setting.
   - If the child dies or goes over the cap, that item gets `cutout: "use_crop"` and a warning
     is logged. The API keeps serving.
   - The child exits after each sync's batch, so its memory goes back to the box.
   - Tests:
     - a child that dies (simulated) leaves the item on its crop, and the API still answers;
     - a normal cut-out still works through the child.
2. **The compose file and the README:**
   - give the service a memory limit with headroom for one cut-out;
   - say `birefnet-general-lite` is the choice for a box short of memory;
   - give the build argument to switch models.
3. **The stand-in prompts:** check that the test setup can't load the real `prompts/`, as
   above.

Commit small and push `yeti-routes`, without merging. No AI attribution. Tests run with
`set -o pipefail`, and each commit needs exit code 0.

## Report

Put all of this in your final reply:
- what step 0 found: where cut-outs are stored, and whether any request path could cut;
- what changed;
- the test results;
- the commits;
- the peak memory of the API process alone during a cut-out, measured;
- confirmation that nothing under `prompts/` was read or loaded.
