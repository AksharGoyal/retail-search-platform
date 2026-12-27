CREATE TABLE IF NOT EXISTS products (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL CHECK (name <> ''),
    description TEXT NOT NULL,
    category    TEXT NOT NULL,
    brand       TEXT NOT NULL,
    price       NUMERIC(10, 2) NOT NULL CHECK (price > 0),
    stock       INTEGER NOT NULL CHECK (stock >= 0),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The last completed load (one row): lets the loader skip work when the same catalog is already loaded.
CREATE TABLE IF NOT EXISTS catalog_state (
    source_key  TEXT PRIMARY KEY,
    products    INTEGER NOT NULL,
    loaded_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Products whose search update failed: the next loader run re-indexes them from the products table.
CREATE TABLE IF NOT EXISTS search_pending (
    product_id  TEXT PRIMARY KEY REFERENCES products (id) ON DELETE CASCADE,
    marked_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
