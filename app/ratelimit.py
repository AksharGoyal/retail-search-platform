"""Fixed-window rate limit per client IP, counted in Redis so every API process shares the same count."""

import ipaddress
import logging
import time
from dataclasses import dataclass

from fastapi import Request
from redis import Redis, RedisError

from app.config import Settings

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 60


def client_key(request: Request) -> str:
    """The client's IP; an IPv6 /64 counts as one client, since one user often holds a whole block.

    Uses the connection's address only. Behind a proxy or CDN this would be the proxy's IP, and the real
    client IP would have to come from a header that only the proxy can set (e.g. cf-connecting-ip).
    """
    raw = request.client.host if request.client else "unknown"
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return "unknown"
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    limit: int
    remaining: int
    retry_after: int


class RateLimiter:
    def __init__(self, client: Redis | None, limit: int, name: str = "search") -> None:
        self.client = client
        self.limit = limit
        self.name = name

    @property
    def enabled(self) -> bool:
        return self.client is not None and self.limit > 0

    def hit(self, key: str, now: float | None = None) -> Decision:
        now = time.time() if now is None else now
        window = int(now // WINDOW_SECONDS)
        retry_after = WINDOW_SECONDS - int(now % WINDOW_SECONDS)
        if self.client is None or self.limit <= 0:
            return Decision(True, self.limit, self.limit, 0)
        redis_key = f"ratelimit:{self.name}:{key}:{window}"
        try:
            # INCR is atomic, so concurrent requests on different servers can't both read the same count.
            # The key expires after its window, so old counters clean themselves up.
            pipe = self.client.pipeline(transaction=False)
            pipe.incr(redis_key)
            pipe.expire(redis_key, WINDOW_SECONDS)
            count = int(pipe.execute()[0])
        except RedisError:
            # Fail open, like the cache: Redis down means no limit, not no search.
            logger.warning("rate limit check failed; allowing request", exc_info=True)
            return Decision(True, self.limit, self.limit, 0)
        return Decision(count <= self.limit, self.limit, max(self.limit - count, 0), retry_after)

    def close(self) -> None:
        if self.client is not None:
            self.client.close()


def create_rate_limiter(settings: Settings) -> RateLimiter:
    if settings.redis_url is None or settings.search_rate_limit_per_minute == 0:
        return RateLimiter(None, settings.search_rate_limit_per_minute)
    client = Redis.from_url(
        str(settings.redis_url),
        socket_timeout=settings.redis_timeout_seconds,
        socket_connect_timeout=settings.redis_timeout_seconds,
    )
    return RateLimiter(client, settings.search_rate_limit_per_minute)
