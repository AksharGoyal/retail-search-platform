# Retail Search Platform

[![CI](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/ci.yml)

A product search backend for an online store, built step by step: a REST API over a product catalog, then a database, caching, keyword and vector search, and an AI shopping assistant.

All product data is synthetic.

## Run it

### With Docker

```bash
docker compose up --build
```

### Locally

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run uvicorn app.main:app --reload
```

Either way, open http://localhost:8000/docs for interactive API docs.

## Tests

```bash
uv run pytest
```

13 tests cover the API (list, lookup, 404) and data validation (bad price, negative stock, empty name, wrong types, unknown fields, missing fields, duplicate IDs). CI runs them on every push and pull request, then builds the Docker image.

## API

| Method | Path | Returns |
|--------|------|---------|
| GET | `/products` | All products |
| GET | `/products/{id}` | One product, or `404` if the ID doesn't exist |

```bash
curl localhost:8000/products/P001
```

## Project layout

```
app/
  main.py         # HTTP routes and status codes
  models.py       # Product schema and validation rules
  repository.py   # data access: loads and validates the catalog, looks up products
data/
  products.json   # synthetic catalog (15 products)
tests/
  test_api.py         # endpoint behaviour through FastAPI's TestClient
  test_repository.py  # validation of bad catalog data
```

Routes only call `repository.py` and never read the data file themselves, so the storage can change without changing the API.

## Decisions & trade-offs

**Start with a JSON file, not a database.** For 15 products, a file is the simplest working option, and it keeps the focus on the API contract. The cost: no writes, no concurrent updates, and edits need a restart. The plan is to move to Postgres behind the same repository functions, so the routes don't change.

**Index products by ID in a dict at startup.** Lookup by ID is O(1) on average instead of an O(n) scan of a list. The cost is one pass to build the dict and holding the whole catalog in memory, which is fine at this size but not at millions of products.

**Validate the whole catalog at startup, and fail if any record is bad.** A negative price or a duplicate ID stops the app from starting, instead of reaching a customer. The cost: one bad record takes the whole API down. At scale, an ingestion pipeline would validate on write, skip and report bad rows, and keep serving the good ones.

**Reject unknown fields (`extra="forbid"`).** A typo like `prcie` fails loudly instead of being silently dropped. The cost: adding a field needs a schema change first.

**Docker image installs dependencies before copying code.** Docker caches each layer, so changing code doesn't reinstall packages. The app runs as a non-root user. Image size: 297 MB on `python:3.13-slim`.

**`GET /products` returns everything, with no pagination.** Fine for 15 items. With a large catalog this needs `limit`/`offset` or cursor pagination.
