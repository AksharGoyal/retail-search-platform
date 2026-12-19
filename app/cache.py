import logging
from collections.abc import Iterable

from pydantic import ValidationError
from redis import Redis, RedisError

from app.config import Settings
from app.models import Product

logger = logging.getLogger(__name__)


def product_key(product_id: str) -> str:
    return f"product:{product_id}"


class ProductCache:
    """Cache-aside helper. Redis failures are logged and treated as misses, never raised."""

    def __init__(self, client: Redis | None, ttl_seconds: int) -> None:
        self.client = client
        self.ttl_seconds = ttl_seconds

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def get(self, product_id: str) -> Product | None:
        if self.client is None:
            return None
        try:
            raw = self.client.get(product_key(product_id))
        except RedisError as e:
            logger.warning("cache get failed for %s: %s", product_id, e)
            return None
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
            self.client.delete(*keys)
        except RedisError as e:
            # The entry stays stale until its TTL expires.
            logger.error("cache invalidation failed for %d keys: %s", len(keys), e)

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
