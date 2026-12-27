# Decisions & trade-offs

Each entry: what was chosen, why, and what it costs. Grouped by area.

- [Data and loading](#data-and-loading)
- [Storage](#storage)
- [Caching](#caching)
- [Search](#search)
- [Shopping assistant](#shopping-assistant)
- [Security](#security)
- [Packaging and configuration](#packaging-and-configuration)
- [Hosting](#hosting)

## Data and loading

**Real public data (WANDS) with synthetic price and stock.**
- Why: 15 made-up products can't show how search behaves at scale, and 15 hand-written queries can't measure it. WANDS has 43k real products and 480 real queries with human labels (MIT license).
- Cost: WANDS has no prices, stock or brands. Price and stock are generated from a fixed seed per product (same values every run) and labelled synthetic. The brand field and its search boost do nothing on this catalog.

**Fetched from a pinned commit, checked by SHA-256, not committed to git.**
- Why: ~96 MB is too big for the repo. Pinning and hashing makes every machine load the exact same bytes; a changed or corrupt download fails loudly.
- Cost: the first run needs network access.

**Skip the load when the catalog hasn't changed.**
- Why: embedding 43k products takes minutes. Each load is keyed on the file's SHA-256 + embedding model + index name, and only skipped if Postgres and Elasticsearch still hold that many products (so a wiped volume still reloads).
- Cost: one extra table (`catalog_state`). `--force` reloads anyway.

**The catalog file is a full snapshot: upsert everything, delete what's missing, in one transaction.**
- Why: re-running never duplicates, removed products disappear, and either the whole catalog changes or nothing does.
- Cost: a valid but truncated file would delete most of the catalog. A real supplier feed would add a guard (refuse to delete more than a few percent without a flag) or soft deletes. For a large feed, one bad row shouldn't block a million good ones: load valid rows, quarantine bad ones, alert.

**Validate in both Pydantic and Postgres.**
- Why: Pydantic gives clear errors with line numbers before anything is written. Postgres `CHECK` constraints protect against any other writer (a manual SQL fix, a future service).
- Cost: two sets of rules to keep in sync.

**Reject unknown CSV columns (`extra="forbid"`).**
- Why: a typo like `prcie` fails loudly instead of being silently dropped.
- Cost: adding a field needs a schema change first.

**Embed and index in batches of 500, with a 120 s timeout for bulk requests.**
- Why: embedding all 43k at once would hold ~400 MB of Python floats. The API keeps a 2 s Elasticsearch timeout (a slow search should fail fast); bulk writes legitimately take longer.

**Tests and CI use the 15-product sample, not WANDS.**
- Why: tests need known products and exact expected results; CI shouldn't depend on a 96 MB download. Tests also use their own database, index and Redis DB, so they never wipe the dev catalog.

## Storage

**Postgres is the source of truth; Elasticsearch is a rebuildable copy.**
- Why: writes go to Postgres first; the index can always be rebuilt by re-running the loader. Data is never lost.
- Cost: search can be briefly out of date. Anything that must be exact (checkout) reads price and stock from Postgres.

**Plain SQL with psycopg, not an ORM.**
- Why: a few queries are easy to read as SQL, and what the database runs is exactly what's in the code.
- Cost: no automatic migrations. If the schema grows, SQLAlchemy + Alembic would be worth it.

**Keyset pagination on `/products`, not `OFFSET`.**
- Why: `WHERE id > :after ORDER BY id LIMIT n` uses the primary key index, so page 800 is as fast as page 1. `OFFSET 40000` reads and discards 40,000 rows. One extra row is fetched to know if there's a next page, without `COUNT(*)`.
- Cost: no jumping to page N. IDs sort as text (`W10` before `W2`).

**Money as `NUMERIC(10, 2)`.** Exact decimals, unlike floating point. The API still returns prices as JSON numbers.

**Connection pool (1–5) opened at startup.** Skips a connection handshake per request; the cap protects the database.

**Startup order with healthchecks.** Compose waits for healthy Postgres, Redis and Elasticsearch, runs the loader, and starts the API only if the load succeeds.

**Postgres 18.** Current major version, longest support window.

## Caching

**Cache-aside with Redis on `GET /products/{id}` only.**
- Why: single-product reads are the hot path and easy to invalidate by key. Only products people read take cache space.
- Cost: the first read of each product is a miss; the code handles invalidation itself. Lists and 404s aren't cached (a list would need invalidating on any change; a product created later should show up immediately).

**Delete the key on write, don't update it.**
- Why: `PATCH` commits to Postgres, then deletes the key; the next read refills it. Writing the new value instead can race and leave the older value cached.
- Cost: a rare race remains (a slow read re-caching data from just before the update). The TTL bounds it.

**TTL of 5 minutes as a safety net.** API and loader writes invalidate immediately; the TTL only catches writes that bypass both (a manual SQL fix).

**Redis failures never fail a request.** 200 ms timeout, then Postgres, then a log line. The risk: during a long Redis outage, Postgres takes the full load.

**Cache hits are served as stored JSON bytes, without re-validating.**
- Why: skips parse, validate and re-serialize on every hit (part of the measured 50% latency cut).
- Cost: if `Product` changes shape, old entries would be served in the old shape. The version in the key (`product:v1:…`) is bumped on schema changes.

## Search

**Keyword, semantic and hybrid on one endpoint, all in Elasticsearch.**
- Why: one system holds text, vectors and filters, with one write path. A separate vector database (pgvector, Qdrant) is worth it at tens of millions of vectors or when vector search must scale separately.

**Explicit mappings with `dynamic: strict`.** Text fields use the English analyzer (stemming, stop words). Filter fields are `keyword` with a `.text` sub-field. Unexpected fields are rejected instead of guessed.

**`best_fields` with a 0.3 tie-breaker, boosts name 3×, category/brand 2×, description 1×.** A product with "rain jacket" in its name isn't outscored by one mentioning "rain" in several fields. Boosts are starting points, not tuned yet.

**Filters in `filter` context, not `must`.** They don't affect scores and Elasticsearch can cache them.

**A small local embedding model (all-MiniLM-L6-v2), not an API.**
- Why: free, offline, query text stays on our machines.
- Cost: weaker on rare words ("parka"). The eval makes swapping models measurable.

**Minimum cosine similarity 0.25.** kNN always returns a nearest neighbour, even for nonsense. 0.25 was picked from measured scores (nonsense 0.15–0.28, real matches 0.29–0.78). Calibrated on the sample catalog, not yet on WANDS.

**Filters run inside kNN.** Asking for 5 in-stock products returns 5 in-stock products, not "the nearest 5 minus the sold-out ones".

**Full float vectors, plain HNSW.** Elasticsearch quantizes by default to save memory. At this size memory doesn't matter and full precision keeps the eval exact. At millions of products, quantization is worth measuring.

**Rank fusion (RRF) in Python, k = 60.**
- Why: a pure function, unit-tested without Elasticsearch. Uses ranks only, so BM25 scores (0–20+) and cosine (0–1) never need the same scale. k = 60 (from the original paper) makes agreement between lists count more than one first place.
- Cost: two round trips; a product outside both top-50 lists can't appear. k is not tuned.

**Index kept in sync by a dual write, not a change stream.**
- Why: `PATCH` updates Postgres, then re-indexes that one document. Simple, fine at this scale.
- If indexing fails, the product is noted in `search_pending`, and the next loader run re-indexes it from Postgres.
- Cost: search shows old values until then, and a crash between the two writes leaves no note. Robust alternatives: an outbox table or change data capture (Debezium), at the cost of more infrastructure.

**`PATCH` re-embeds the product.** A few ms per update; skipping it would leave a stale vector if names ever become editable.

**Search fails with 503, no Postgres fallback.** A `LIKE '%boots%'` fallback would behave differently from normal search, which is more confusing than a clear "temporarily unavailable". If only the model fails to load, keyword search keeps working.

**One shard, no replicas.** Right for one local node. Production would add replicas and size shards by data volume.

## Shopping assistant

**Facts are enforced in code, not trusted to the prompt.**
- Why: a model can ignore instructions. Prices and stock in the response come from Postgres; any sentence of the model's with a price or a discount claim is removed; IDs the model wasn't shown are dropped.
- Cost: regexes catch the common patterns ("$9.99", "20% off", "on sale"), not every possible wording.

**Off-topic questions are refused before calling the model.**
- Why: cheaper and more reliable than asking the model to refuse. Calibrated on the 43k catalog: cosine 0.45, or every word in a product name (for brand names the model doesn't understand).
- Cost: 7 of 480 real queries are refused, mostly brand names not present in any product name.

**At most two questions running or waiting for the model; more get `503` at once.**
- Why: every waiting question holds a worker thread. In a test with 50 questions at 0.25 s each, a product read went from 3 ms to 1.8 s; with the limit it took 9 ms. A quick "try again" also beats waiting minutes for an answer.
- Cost: a burst of questions sees errors. A hosted API that answers in parallel should raise `LLM_MAX_PENDING`.

**Retrieve in-stock products only.** The assistant shouldn't recommend something the shopper can't buy. Asking about out-of-stock items isn't supported.

**A free local 0.5B model, with answers rebuilt from the database when they're poor.**
- Why: no account, no cost, offline. Hugging Face's hosted API needs paid credits; Ollama was too heavy to install.
- Cost: the model picks well but writes poorly, so most answers are template text. It's slow on CPU in Docker (~48 s), fast on a Mac GPU (~1 s). A larger or hosted model is one setting away (`LLM_PROVIDER=api`).

**The model is baked into the image, except in CI.** Containers never download at runtime. CI never calls the assistant, so it skips the 1 GB download (`BAKE_LLM=false`). Image: 4.05 GB.

**Its own rate limit (10 per minute) and one generation at a time.** The model is the most expensive thing in the API; parallel generations would only compete for the same CPU or GPU.

## Security

**One admin API key for writes, constant-time check, fails closed.**
- Why: `PATCH` changes prices. `secrets.compare_digest` doesn't leak how many characters matched. No key configured (including Compose's empty default) means every write is refused.
- Cost: one shared key fits one admin. Several clients would need per-client keys (stored hashed, revocable) or OAuth.

**Search rate limit: per client IP, fixed 1-minute window, counted in Redis.**
- Why: `INCR` is atomic, so several API processes share one count; keys expire on their own. Only `/search` is limited, because it's the expensive endpoint.
- Cost: a fixed window allows up to 2× the limit across a window boundary (a sliding window or token bucket smooths that). Redis down = no limit (fail open, same as the cache). Only the connection IP counts, since `X-Forwarded-For` can be forged; behind a proxy, the real IP would come from a header only that proxy sets. IPv6 is grouped by /64.

## Packaging and configuration

**Code layout: routers per area, typed shared clients.** Routes live in `app/routers/` (products, search, assistant); `main.py` only wires them up. Shared clients are one typed `Services` object instead of untyped attributes on `app.state`, so a typo is a type error, not a runtime crash. Model backends (`llm.py`) are separate from the assistant's prompt and guardrails (`assistant.py`).

**Ruff for lint and formatting, enforced in CI.** One fast tool replaces flake8, isort, pyupgrade and black. Rules: pycodestyle, pyflakes, import order, bugbear, pyupgrade, simplify, comprehensions, perf, Ruff's own.

**Logging configured once at startup** (`LOG_LEVEL`). Without it Python drops INFO messages. Log calls pass arguments (`logger.info("%d rows", n)`) instead of f-strings, so formatting only happens when the message is actually emitted.

**Config from environment variables, validated at startup (pydantic-settings).** The same image runs anywhere. `DATABASE_URL` has no default, so a misconfigured deployment fails at startup instead of connecting to the wrong database.

**Docker image: dependencies before code, non-root user, uv cache in a build mount.** Code changes don't reinstall packages. Image size 2.27 GB, mostly PyTorch (~700 MB even CPU-only).

**CPU-only PyTorch on Linux.** The default Linux wheels bundle several GB of GPU libraries. An ONNX runtime (e.g. `fastembed`) would shrink the image further, at the cost of a different library.

**Embedding model baked into the image.** No download at container start, no dependency on Hugging Face being reachable, no silent version change (`HF_HUB_OFFLINE=1`).

**Architecture diagram in Mermaid, not an image.** It is text in the README, so diagram changes show up in PR diffs next to the code they describe, and GitHub renders it. Cost: little control over layout, and viewers without Mermaid support show the source.

## Hosting

**Runs locally with one command, not hosted.**
- Why: free hosting doesn't fit this stack. FastAPI Cloud's free tier (0.1 CPU, 500 MiB) can't hold PyTorch, and Elasticsearch has no free managed option. Hosting for free would mean swapping Elasticsearch for Postgres search and PyTorch for ONNX, weakening the search this project is about.
- Cost: reviewers run it locally (`docker compose up --build`) instead of clicking a link.
