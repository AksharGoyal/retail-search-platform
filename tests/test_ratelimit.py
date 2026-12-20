import pytest
from redis import Redis
from starlette.requests import Request

from app.dependencies import get_rate_limiter
from app.main import app
from app.ratelimit import RateLimiter, client_key


def make_request(host: str | None) -> Request:
    return Request({"type": "http", "headers": [], "client": (host, 1234) if host else None})


# --- Client key ---


def test_ipv4_is_used_as_is():
    assert client_key(make_request("203.0.113.7")) == "203.0.113.7"


def test_ipv6_addresses_in_same_block_share_a_key():
    a, b = make_request("2001:db8:1:2::aaaa"), make_request("2001:db8:1:2::bbbb")

    assert client_key(a) == client_key(b) == "2001:db8:1:2::/64"


@pytest.mark.parametrize("host", ["testclient", None])
def test_non_ip_or_missing_client_gets_shared_key(host):
    assert client_key(make_request(host)) == "unknown"


def test_forwarded_headers_are_not_trusted():
    # A client could send any X-Forwarded-For to dodge the limit; only the connection address counts.
    request = Request({"type": "http", "headers": [(b"x-forwarded-for", b"1.2.3.4")], "client": ("203.0.113.7", 1)})

    assert client_key(request) == "203.0.113.7"


# --- Limiter (real Redis) ---

NOW = 1_800_000_020.0  # 20 s into a minute window


@pytest.fixture
def limiter(redis_client: Redis) -> RateLimiter:
    return RateLimiter(redis_client, limit=3, name="test")


def test_allows_up_to_limit_then_blocks(limiter):
    decisions = [limiter.hit("1.2.3.4", NOW) for _ in range(4)]

    assert [d.allowed for d in decisions] == [True, True, True, False]
    assert [d.remaining for d in decisions] == [2, 1, 0, 0]
    assert decisions[-1].retry_after == 40


def test_clients_are_counted_separately(limiter):
    for _ in range(3):
        limiter.hit("1.2.3.4", NOW)

    assert limiter.hit("5.6.7.8", NOW).allowed


def test_next_window_starts_fresh(limiter):
    for _ in range(4):
        limiter.hit("1.2.3.4", NOW)

    assert limiter.hit("1.2.3.4", NOW + 60).allowed


def test_counter_expires_with_its_window(limiter, redis_client):
    limiter.hit("1.2.3.4", NOW)

    [key] = redis_client.keys("ratelimit:test:*")
    assert 0 < redis_client.ttl(key) <= 60


def test_redis_down_fails_open():
    unreachable = Redis(host="localhost", port=1, socket_timeout=0.1, socket_connect_timeout=0.1)
    limiter = RateLimiter(unreachable, limit=1)

    assert all(limiter.hit("1.2.3.4", NOW).allowed for _ in range(3))


def test_zero_limit_or_no_redis_disables(redis_client):
    assert not RateLimiter(redis_client, limit=0).enabled
    assert not RateLimiter(None, limit=10).enabled


# --- API ---


def test_search_returns_429_with_retry_after(client, search_index, redis_client):
    app.dependency_overrides[get_rate_limiter] = lambda: RateLimiter(redis_client, limit=2, name="api-test")

    responses = [client.get("/search", params={"q": "boots"}) for _ in range(3)]

    assert [r.status_code for r in responses] == [200, 200, 429]
    assert responses[0].headers["X-RateLimit-Remaining"] == "1"
    assert 1 <= int(responses[2].headers["Retry-After"]) <= 60
    # Only search is limited: product reads still work.
    assert client.get("/products/P001").status_code == 200
