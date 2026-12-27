-- Applied on startup; every statement is idempotent.

CREATE TABLE IF NOT EXISTS items (
    id               text PRIMARY KEY,               -- T-012
    asset_id         text,                            -- Immich asset (null for unphotographed purchases)
    box              int[],                           -- crop in the photo, 0-1000 scale
    attrs            jsonb NOT NULL,                  -- normalised catalogue fields from the model
    overrides        jsonb NOT NULL DEFAULT '{}',     -- your corrections; always win
    status           text NOT NULL,                   -- active | pending | out | retired | merged
    source           text NOT NULL DEFAULT 'album',   -- album | purchase
    confidence       real,
    uncertain        text[] NOT NULL DEFAULT '{}',
    possible_same_as text,
    merged_into      text,
    product_image    text,                            -- cached file for purchase items
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS items_status_idx ON items (status);
CREATE INDEX IF NOT EXISTS items_asset_idx ON items (asset_id);

CREATE TABLE IF NOT EXISTS album_assets (
    asset_id      text PRIMARY KEY,
    checksum      text NOT NULL,
    note_hash     text NOT NULL DEFAULT '',
    photo_type    text,
    last_seen     timestamptz NOT NULL DEFAULT now(),
    catalogued_at timestamptz
);

CREATE TABLE IF NOT EXISTS wear_log (
    id       serial PRIMARY KEY,
    worn_on  date NOT NULL DEFAULT current_date,
    item_ids text[] NOT NULL,
    occasion text
);

CREATE TABLE IF NOT EXISTS buy_checks (
    id         serial PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    url        text,
    note       text,
    product    jsonb,
    colourways jsonb,
    images     text[] NOT NULL DEFAULT '{}',          -- cached candidate image files
    first_pass jsonb,
    review     jsonb,
    decision   text,                                  -- bought | skipped | null
    item_id    text                                   -- item created when bought
);

CREATE TABLE IF NOT EXISTS gap_reports (
    id             serial PRIMARY KEY,
    created_at     timestamptz NOT NULL DEFAULT now(),
    catalogue_hash text NOT NULL,
    report         jsonb NOT NULL
);

-- buy_checks.review holds the latest second opinion; second_opinions keeps every one.
ALTER TABLE buy_checks ADD COLUMN IF NOT EXISTS review_input text;   -- what the reviewer is sent
CREATE TABLE IF NOT EXISTS second_opinions (
    id           serial PRIMARY KEY,
    check_id     int NOT NULL REFERENCES buy_checks(id) ON DELETE CASCADE,
    requested_at timestamptz NOT NULL DEFAULT now(),
    review       jsonb NOT NULL
);
-- Reviews made before this table existed.
INSERT INTO second_opinions (check_id, requested_at, review)
SELECT id, created_at, review FROM buy_checks b
WHERE jsonb_typeof(review) = 'object' AND NOT EXISTS (SELECT 1 FROM second_opinions s WHERE s.check_id = b.id);

-- Cut-outs: ok | use_crop | none (not made yet, or failed). cutout_forced = you chose the crop.
ALTER TABLE items ADD COLUMN IF NOT EXISTS cutout text NOT NULL DEFAULT 'none';
ALTER TABLE items ADD COLUMN IF NOT EXISTS cutout_forced boolean NOT NULL DEFAULT false;
ALTER TABLE items ADD COLUMN IF NOT EXISTS photo_type text;   -- purchases only; album photos use album_assets

-- Every outfit set shown, so "another set" never repeats one and you can see what you picked.
CREATE TABLE IF NOT EXISTS outfit_sets (
    id              serial PRIMARY KEY,
    created_at      timestamptz NOT NULL DEFAULT now(),
    request         jsonb NOT NULL,      -- occasion, location, when (as asked), date/start/end, window, season
    weather         jsonb NOT NULL,
    source          text NOT NULL,       -- chat | today | brief | screen | discord
    previous_set_id int REFERENCES outfit_sets(id)
);
CREATE TABLE IF NOT EXISTS outfit_suggestions (
    id        serial PRIMARY KEY,
    set_id    int NOT NULL REFERENCES outfit_sets(id) ON DELETE CASCADE,
    rank      int NOT NULL,
    outfit    jsonb NOT NULL,            -- name, slots, styling, needs, why, conditions
    item_ids  text[] NOT NULL,
    collage   text,                      -- file name in the collage folder
    chosen_at timestamptz
);
