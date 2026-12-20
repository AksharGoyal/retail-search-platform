# Performance: product lookups

`GET /products/{id}`, measured on a MacBook (Apple Silicon) with Postgres and Redis in local Docker.

```bash
uv run python -m scripts.benchmark http --url http://localhost:8000
uv run python -m scripts.benchmark component
```

## Summary

| | p50 | p95 |
|---|---|---|
| Before optimizing (cache hit) | 1.42 ms | 2.56 ms |
| After optimizing, cache off (Postgres) | 0.80 ms | 1.57 ms |
| After optimizing, cache hit (Redis) | **0.70 ms** | **1.49 ms** |
| At 43k products (WANDS, one quick run) | 0.81 ms | 1.70 ms |

Method: 5,000 sequential requests over one keep-alive connection after 500 warm-up, median of 4 runs, cache on/off alternating. The 43k row is a single run of 500 requests.

## The story

**1. The cache made no difference at first.** p50 was 1.45 ms without it and 1.42 ms with it. The lookups themselves were fast (Postgres 0.42 ms, Redis 0.15 ms, timed in-process), so the time was going somewhere else.

**2. Found it: FastAPI's thread pool.** FastAPI runs every plain `def` route and dependency in a thread pool. A bare endpoint showed the cost:

| Minimal endpoint, no database | p50 |
|---|---|
| `async def` | 0.16 ms |
| plain `def` | 0.39 ms |

About 0.23 ms per hand-off, and this API had three per request.

**3. Fixed one thing at a time:**

| Step | p50 | p95 |
|---|---|---|
| Starting point | 1.42 ms | 2.56 ms |
| Serve cached JSON bytes directly (skip parse, validate, re-serialize) | 1.35 ms | 2.32 ms |
| `uvicorn[standard]` (faster event loop and HTTP parser) | 1.08 ms | 1.72 ms |
| `async def` dependencies (two fewer thread-pool hand-offs) | **0.70 ms** | **1.49 ms** |
| **Total** | **−50%** | **−42%** |

**4. Now the cache shows:** 0.70 ms with Redis vs 0.80 ms without (−12% at p50). It would matter more in production, where the database is on another machine and under load.

**At 43k products** a primary-key lookup is about as fast as at 15 (index depth grows logarithmically): in-process Postgres 0.60 ms vs Redis 0.20 ms.

## Not measured

Concurrent users, throughput (requests per second), or network distance between services. A next step would be fully async routes (async Postgres and Redis clients) to remove the last thread-pool hand-off, worth doing once a load test shows it's needed.
