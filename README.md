# Retail Search Platform

A product search backend for an online store, built step by step: a REST API over a product catalog, then a database, caching, keyword and vector search, and an AI shopping assistant.

All product data is synthetic.

## Current status

| Milestone | What | Status |
|-----------|------|--------|
| M1a | FastAPI catalog API serving products from a JSON file | Done |
| M1b | Tests, validation, Docker, CI | Next |

## Run it

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run uvicorn app.main:app --reload
```

Then open http://localhost:8000/docs for interactive API docs.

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
  repository.py   # data access: loads the catalog, looks up products
data/
  products.json   # synthetic catalog (15 products)
```

Routes only call `repository.py` and never read the data file themselves, so the storage can change without changing the API.

## Decisions & trade-offs

**Start with a JSON file, not a database.** For 15 products, a file is the simplest working option, and it keeps the first milestone focused on the API contract. The cost: no writes, no concurrent updates, and edits need a restart. Postgres replaces it in M2, behind the same repository functions.

**Index products by ID in a dict at startup.** Lookup by ID is O(1) on average instead of an O(n) scan of a list. The cost is one pass to build the dict and holding the whole catalog in memory, which is fine at this size but not at millions of products.

**`GET /products` returns everything, with no pagination.** Fine for 15 items. With a large catalog this needs `limit`/`offset` or cursor pagination.
