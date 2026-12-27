from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, HttpUrl, PostgresDsn, RedisDsn, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Read from environment variables (case-insensitive), then a local .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    database_url: PostgresDsn
    db_pool_min_size: int = Field(default=1, ge=1)
    db_pool_max_size: int = Field(default=5, ge=1)
    db_pool_timeout_seconds: float = Field(default=10.0, gt=0)
    # sample: the 15-product CSV used by tests and CI. wands: 43k real products, fetched on first load.
    catalog_source: Literal["sample", "wands"] = "sample"
    catalog_csv: Path = ROOT / "data" / "products.csv"
    wands_dir: Path = ROOT / "data" / "wands"

    # Unset disables caching: every read goes to Postgres.
    redis_url: RedisDsn | None = None
    cache_ttl_seconds: int = Field(default=300, gt=0)
    redis_timeout_seconds: float = Field(default=0.2, gt=0)

    # Unset disables search: /search returns 503 and the loader skips indexing.
    elasticsearch_url: HttpUrl | None = None
    search_index: str = Field(default="products", min_length=1)
    elasticsearch_timeout_seconds: float = Field(default=2.0, gt=0)

    # Semantic and hybrid search need Elasticsearch plus a local embedding model (downloaded on first use).
    semantic_search_enabled: bool = True
    embedding_model: str = Field(default="sentence-transformers/all-MiniLM-L6-v2", min_length=1)
    embedding_device: str = "cpu"
    # Cosine similarity below this counts as "not related", so nonsense queries return nothing.
    semantic_min_similarity: float = Field(default=0.25, ge=-1, le=1)
    # Hybrid: candidates taken from each ranker before fusing, and the RRF damping constant.
    hybrid_candidates: int = Field(default=50, ge=1, le=1000)
    rrf_k: int = Field(default=60, ge=1)

    # Required in the X-API-Key header to change products. Unset: every write is refused.
    admin_api_key: SecretStr | None = None
    # Searches allowed per client IP per minute, counted in Redis. 0 disables the limit.
    search_rate_limit_per_minute: int = Field(default=60, ge=0)

    # Shopping assistant model.
    # local: a small open model run in-process with transformers (free, offline, downloaded once).
    # api: any OpenAI-compatible chat API, e.g. Hugging Face Inference Providers, which needs LLM_API_KEY
    #      (a token with "Make calls to Inference Providers" permission and pre-paid credits).
    #      Without a key for a remote URL, or with LLM_BASE_URL unset, the assistant returns 503.
    llm_provider: Literal["local", "api"] = "local"
    llm_local_model: str = Field(default="Qwen/Qwen2.5-0.5B-Instruct", min_length=1)
    llm_device: str = "cpu"
    llm_max_new_tokens: int = Field(default=160, ge=16, le=2048)
    # Questions running or waiting for the model at once; more get a 503. The local model answers one at a time,
    # so 2 means at most one waits. Raise it for a hosted API that answers in parallel.
    llm_max_pending: int = Field(default=2, ge=1, le=20)
    llm_base_url: HttpUrl | None = HttpUrl("https://router.huggingface.co/v1")
    llm_model: str = Field(default="google/gemma-3-12b-it", min_length=1)
    llm_api_key: SecretStr | None = None
    llm_timeout_seconds: float = Field(default=60.0, gt=0)
    # Questions whose best product match is below this cosine similarity are refused as off-topic.
    assistant_min_similarity: float = Field(default=0.45, ge=-1, le=1)
    # Products retrieved and shown to the model.
    assistant_context_size: int = Field(default=5, ge=1, le=20)
    # The model is slow and expensive, so it gets a tighter limit than search.
    assistant_rate_limit_per_minute: int = Field(default=10, ge=0)

    @model_validator(mode="after")
    def check_pool_sizes(self) -> "Settings":
        if self.db_pool_max_size < self.db_pool_min_size:
            raise ValueError("DB_POOL_MAX_SIZE must be >= DB_POOL_MIN_SIZE")
        return self


def load_settings() -> Settings:
    # Fields come from the environment, which the type checker can't see.
    return Settings()  # pyright: ignore[reportCallIssue]


# Parsed once and reused; a missing DATABASE_URL fails here with a clear error.
@lru_cache
def get_settings() -> Settings:
    return load_settings()
