"""Latency benchmark for GET /products/{id}. Run from the repo root:

  uv run python -m scripts.benchmark http --url http://localhost:8000
  uv run python -m scripts.benchmark component

http:       end-to-end requests against a running API (one keep-alive connection).
component:  in-process timing of a Postgres lookup vs a Redis lookup, without HTTP.
"""

import argparse
import http.client
import statistics
import time
from collections import Counter
from collections.abc import Callable
from urllib.parse import urlparse

PRODUCT_IDS = [f"P{i:03d}" for i in range(1, 16)]


def summarize(label: str, samples_ms: list[float]) -> None:
    cuts = statistics.quantiles(samples_ms, n=100)
    print(
        f"{label:<22} n={len(samples_ms):<5} "
        f"p50={cuts[49]:.3f}ms  p95={cuts[94]:.3f}ms  p99={cuts[98]:.3f}ms  "
        f"mean={statistics.fmean(samples_ms):.3f}ms"
    )


def time_calls(fn: Callable[[str], object], requests: int, warmup: int) -> list[float]:
    for i in range(warmup):
        fn(PRODUCT_IDS[i % len(PRODUCT_IDS)])
    samples = []
    for i in range(requests):
        start = time.perf_counter()
        fn(PRODUCT_IDS[i % len(PRODUCT_IDS)])
        samples.append((time.perf_counter() - start) * 1000)
    return samples


def bench_http(base_url: str, requests: int, warmup: int, label: str) -> None:
    url = urlparse(base_url)
    if url.hostname is None:
        raise SystemExit(f"invalid --url: {base_url}")
    conn = http.client.HTTPConnection(url.hostname, url.port or 80)
    cache_status: Counter[str] = Counter()

    def get(product_id: str) -> None:
        conn.request("GET", f"/products/{product_id}")
        response = conn.getresponse()
        response.read()
        if response.status != 200:
            raise RuntimeError(f"{product_id}: HTTP {response.status}")
        cache_status[response.getheader("X-Cache", "none")] += 1

    samples = time_calls(get, requests, warmup)
    conn.close()
    summarize(label, samples)
    print(f"{'':<22} X-Cache: {dict(cache_status)}")


def bench_component(requests: int, warmup: int) -> None:
    from app import repository
    from app.cache import create_cache
    from app.config import get_settings
    from app.db import create_pool

    settings = get_settings()
    if settings.redis_url is None:
        raise SystemExit("component mode needs REDIS_URL")
    pool = create_pool(settings)
    pool.open(wait=True)
    cache = create_cache(settings)
    for pid in PRODUCT_IDS:
        product = repository.get_product(pool, pid)
        if product is None:
            raise SystemExit(f"{pid} not in database: run the loader first")
        cache.set(product)

    summarize("postgres lookup", time_calls(lambda pid: repository.get_product(pool, pid), requests, warmup))
    summarize("redis lookup", time_calls(cache.get, requests, warmup))
    cache.close()
    pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    http_cmd = sub.add_parser("http")
    http_cmd.add_argument("--url", default="http://localhost:8000")
    http_cmd.add_argument("--label", default="http")
    component_cmd = sub.add_parser("component")
    for cmd in (http_cmd, component_cmd):
        cmd.add_argument("--requests", type=int, default=2000)
        cmd.add_argument("--warmup", type=int, default=200)
    args = parser.parse_args()

    if args.mode == "http":
        bench_http(args.url, args.requests, args.warmup, args.label)
    else:
        bench_component(args.requests, args.warmup)


if __name__ == "__main__":
    main()
