from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

from app.models import Product

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer


class Embedder:
    """Turns text into unit-length vectors; similar meaning gives a high cosine similarity."""

    def __init__(self, model: SentenceTransformer, model_name: str) -> None:
        self.model = model
        self.model_name = model_name
        dims = model.get_embedding_dimension()
        if dims is None:
            raise ValueError(f"{model_name} does not report an embedding size")
        self.dims: int = dims

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = self.model.encode(texts, normalize_embeddings=True, convert_to_numpy=True)
        return vectors.tolist()

    def embed_one(self, text: str) -> list[float]:
        return self.embed([text])[0]


@lru_cache
def load_embedder(model_name: str, device: str) -> Embedder:
    """Load once per process: loading takes seconds, encoding a query takes milliseconds."""
    # Imported here because torch takes seconds to import and most code paths never need it.
    from sentence_transformers import SentenceTransformer

    return Embedder(SentenceTransformer(model_name, device=device), model_name)


def product_text(product: Product) -> str:
    # Brand and price carry no meaning for the model; keyword search handles brand names.
    return f"{product.name}. {product.category}. {product.description}"
