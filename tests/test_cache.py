from redis import Redis

from app.cache import ProductCache, product_key
from app.dependencies import get_cache
from app.main import app


def test_first_read_misses_then_hits(client, redis_client):
    first = client.get("/products/P001")
    second = client.get("/products/P001")

    assert first.headers["X-Cache"] == "MISS"
    assert second.headers["X-Cache"] == "HIT"
    assert first.json() == second.json()
    assert 0 < redis_client.ttl(product_key("P001")) <= 300


def test_cache_serves_stale_data_until_invalidated(client, db, redis_client):
    client.get("/products/P001")
    # A write that bypasses the API: the cache can't know about it.
    db.execute("UPDATE products SET stock = 7 WHERE id = 'P001'")

    stale = client.get("/products/P001")
    assert stale.headers["X-Cache"] == "HIT"
    assert stale.json()["stock"] == 42

    client.patch("/products/P001", json={"stock": 3})

    fresh = client.get("/products/P001")
    assert fresh.headers["X-Cache"] == "MISS"
    assert fresh.json()["stock"] == 3


def test_patch_deletes_cache_entry(client, redis_client):
    client.get("/products/P001")
    assert redis_client.exists(product_key("P001"))

    client.patch("/products/P001", json={"price": 99.0})

    assert not redis_client.exists(product_key("P001"))


def test_missing_product_is_not_cached(client, redis_client):
    assert client.get("/products/NOPE").status_code == 404

    assert redis_client.dbsize() == 0


def test_redis_down_falls_back_to_postgres(client):
    unreachable = Redis.from_url("redis://localhost:1", socket_timeout=0.1, socket_connect_timeout=0.1)
    app.dependency_overrides[get_cache] = lambda: ProductCache(unreachable, ttl_seconds=300)

    read = client.get("/products/P001")
    write = client.patch("/products/P001", json={"stock": 5})

    assert read.status_code == 200
    assert read.json()["id"] == "P001"
    assert write.status_code == 200


def test_cache_disabled_reads_from_postgres(client):
    app.dependency_overrides[get_cache] = lambda: ProductCache(None, ttl_seconds=300)

    response = client.get("/products/P001")

    assert response.status_code == 200
    assert response.headers["X-Cache"] == "BYPASS"
