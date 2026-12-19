# Retail Search Platform

[![CI](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/ci.yml)

A product search backend for an online store, built step by step: a REST API over a product catalog, then a database, caching, keyword and vector search, and an AI shopping assistant.

All product data is synthetic.

## Architecture

```
data/products.csv ──► loader (validate + upsert) ──► Postgres ◄── FastAPI (connection pool) ◄── client
```

## Run it

### With Docker (recommended)

```bash
docker compose up --build
```

This starts Postgres, runs the loader once to create the table and load the catalog, then starts the API after the load succeeds.

Open http://localhost:8000/docs for interactive API docs.

### Locally

Requires [uv](https://docs.astral.sh/uv/) and Docker for Postgres.

```bash
uv sync
echo 'DATABASE_URL=postgresql://retail:retail@localhost:5432/retail' > .env
docker compose up -d db
uv run python -m app.loader
uv run uvicorn app.main:app --reload
```

## Configuration

Settings are read from environment variables, or from a local `.env` file, which is git-ignored. They're validated at startup, so a missing or malformed value fails immediately with a clear error.

| Variable | Default | Purpose |
|----------|---------|---------|
| `DATABASE_URL` | **required** | Postgres connection string |
| `DB_POOL_MIN_SIZE` | `1` | Connections kept open |
| `DB_POOL_MAX_SIZE` | `5` | Upper limit on connections |
| `DB_POOL_TIMEOUT_SECONDS` | `10` | How long to wait for a connection |
| `CATALOG_CSV` | `data/products.csv` | Default file for the loader |

Docker Compose builds `DATABASE_URL` from `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB`, with local defaults of `retail`. `POSTGRES_PORT` and `API_PORT` change the host ports if 5432 or 8000 are taken.

## Loading data

`data/products.csv` is the source feed. To reload after editing it:

```bash
docker compose run --rm loader
```

To load a different file locally: `uv run python -m app.loader --csv path/to/file.csv`.

The loader:
1. Validates every row with the `Product` model and reports **all** bad rows at once, with line numbers.
2. Rejects duplicate IDs.
3. Upserts every row in a single transaction, so either the whole file loads or nothing changes.

Running it again is safe: rows are updated in place, never duplicated.

## Tests

```bash
docker compose up -d db
uv run pytest
```

21 tests, most against a real Postgres 18 database:
- **API:** list, lookup, 404, out-of-stock items, and changes in the database showing up through the API.
- **Loader:** bad prices, negative stock, empty names, wrong types, unknown columns, duplicate IDs, all errors reported together, loading twice is idempotent, upserts update existing rows.
- **Database:** the `CHECK` constraint rejects a negative price, even when inserted directly.
- **Configuration:** `DATABASE_URL` is required, non-Postgres URLs and invalid pool sizes are rejected.

CI runs the tests against a Postgres service container, then starts the full compose stack and smoke-tests the API.

## API

| Method | Path | Returns |
|--------|------|---------|
| GET | `/products` | All products, ordered by ID |
| GET | `/products/{id}` | One product, or `404` if the ID doesn't exist |

```bash
curl localhost:8000/products/P001
```

## Project layout

```
app/
  main.py         # HTTP routes, status codes, connection pool lifecycle
  models.py       # Product schema and validation rules
  repository.py   # data access: SQL queries
  config.py       # typed settings from environment variables
  db.py           # connection pool
  loader.py       # CSV → validate → upsert into Postgres
sql/
  schema.sql      # products table with constraints
data/
  products.csv    # synthetic catalog (15 products)
tests/
  conftest.py     # fresh database per test, loaded from the CSV
  test_api.py
  test_loader.py
```

Routes only call `repository.py`. When storage moved from a JSON file to Postgres, the routes and API responses stayed the same.

## Decisions & trade-offs

**Plain SQL with psycopg, not an ORM.** Two queries and one upsert are easy to read as SQL, and the queries the database runs are exactly what's in the code. The cost: no automatic migrations or model-to-table mapping. If the schema grows, SQLAlchemy plus Alembic for migrations would be worth it.

**Upsert on product ID (`INSERT … ON CONFLICT DO UPDATE`).** The loader can be re-run after a crash or after editing the CSV, with no duplicates and no "already exists" errors. The cost: rows removed from the CSV are not deleted from the database. A full sync would need a delete step or soft deletes.

**All-or-nothing load in one transaction.** If any row is invalid, nothing changes and the previous catalog keeps serving. That's right for a small catalog we own. For a large supplier feed, one bad row shouldn't block a million good ones: there we'd load the valid rows, quarantine the bad ones, and alert.

**Validate in both Pydantic and Postgres.** Pydantic gives clear error messages with line numbers before anything is written. Postgres `CHECK` constraints protect the data from any other writer, such as a manual SQL fix or a future service. The cost is keeping the two sets of rules in sync.

**Money as `NUMERIC(10, 2)` in Postgres.** Exact decimal storage, unlike floating point. The API still returns prices as JSON numbers.

**Connection pool (1–5 connections) opened at startup.** Opening a Postgres connection takes a network round trip and authentication. Reusing pooled connections avoids that on every request, and the cap protects the database from too many connections.

**Startup order with healthchecks.** Compose waits for Postgres to report healthy, runs the loader, and starts the API only if the load succeeds. Without this, the API could start before the database is ready.

**Reject unknown fields (`extra="forbid"`).** A typo like `prcie` in the CSV header fails loudly instead of being silently dropped. The cost: adding a field needs a schema change first.

**Docker image installs dependencies before copying code.** Docker caches each layer, so changing code doesn't reinstall packages. The app runs as a non-root user. Image size: 338 MB on `python:3.13-slim`.

**Configuration from the environment, validated with pydantic-settings.** No connection strings or credentials in the Python code, following the twelve-factor app approach: the same image runs anywhere, with config injected at runtime. `DATABASE_URL` has no default on purpose, so a misconfigured deployment fails at startup instead of quietly connecting to the wrong database. Tuning values such as pool sizes have safe defaults. Compose's `retail`/`retail` defaults are for local development only; a real deployment would supply `DATABASE_URL` from a secret manager.

**Postgres 18.** The current major version, so a new project starts with the longest support window.

**`GET /products` returns everything, with no pagination.** Fine for 15 items. With a large catalog this needs `limit`/`offset` or cursor pagination.
