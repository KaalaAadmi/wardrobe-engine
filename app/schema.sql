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
