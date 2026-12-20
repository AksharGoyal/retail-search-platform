import logging
from collections.abc import Iterable
from itertools import batched

from pydantic import ValidationError
from redis import Redis, RedisError

from app.config import Settings
from app.models import Product

logger = logging.getLogger(__name__)


# Bump the version whenever Product's JSON shape changes: hits are served as stored, unvalidated.
KEY_VERSION = "v1"


def product_key(product_id: str) -> str:
    return f"product:{KEY_VERSION}:{product_id}"


class ProductCache:
    """Cache-aside helper. Redis failures are logged and treated as misses, never raised."""

    def __init__(self, client: Redis | None, ttl_seconds: int) -> None:
        self.client = client
        self.ttl_seconds = ttl_seconds

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def get_json(self, product_id: str) -> bytes | None:
        """The cached product exactly as stored: ready-to-send JSON bytes."""
        if self.client is None:
            return None
        try:
            raw = self.client.get(product_key(product_id))
        except RedisError as e:
            logger.warning("cache get failed for %s: %s", product_id, e)
            return None
        return raw if isinstance(raw, bytes) else None

    def get(self, product_id: str) -> Product | None:
        raw = self.get_json(product_id)
        if raw is None:
            return None
        try:
            return Product.model_validate_json(raw)
        except ValidationError:
            # Entry written by an older schema: treat as a miss.
            return None

    def set(self, product: Product) -> None:
        if self.client is None:
            return
        try:
            self.client.set(product_key(product.id), product.model_dump_json(), ex=self.ttl_seconds)
        except RedisError as e:
            logger.warning("cache set failed for %s: %s", product.id, e)

    def delete(self, product_ids: Iterable[str]) -> None:
        if self.client is None:
            return
        keys = [product_key(pid) for pid in product_ids]
        if not keys:
            return
        try:
            # A full catalog load can invalidate 40k+ keys: send DELs of 1,000 keys in one round trip.
            pipe = self.client.pipeline(transaction=False)
            for chunk in batched(keys, 1000, strict=False):
                pipe.delete(*chunk)
            pipe.execute()
        except RedisError:
            # The entry stays stale until its TTL expires.
            logger.exception("cache invalidation failed for %d keys", len(keys))

    def close(self) -> None:
        if self.client is not None:
            self.client.close()


def create_cache(settings: Settings) -> ProductCache:
    if settings.redis_url is None:
        return ProductCache(None, settings.cache_ttl_seconds)
    client = Redis.from_url(
        str(settings.redis_url),
        socket_timeout=settings.redis_timeout_seconds,
        socket_connect_timeout=settings.redis_timeout_seconds,
    )
    return ProductCache(client, settings.cache_ttl_seconds)
