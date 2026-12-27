from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Limits match the columns in sql/schema.sql, so a bad value is a clear 422 here and not a database error.
Price = Annotated[float, Field(ge=0.01, le=99_999_999.99)]
Stock = Annotated[int, Field(ge=0, le=2_147_483_647)]
# Postgres text can't hold a null byte.
ProductId = Annotated[str, Field(min_length=1, pattern=r"^[^\x00]+$")]


class Product(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: ProductId
    name: str = Field(min_length=1)
    description: str
    category: str
    brand: str
    price: Price
    stock: Stock


class ProductUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price: Price | None = None
    stock: Stock | None = None

    @model_validator(mode="after")
    def require_a_field(self) -> "ProductUpdate":
        if self.price is None and self.stock is None:
            raise ValueError("Provide price, stock, or both")
        return self


class ProductPage(BaseModel):
    items: list[Product]
    # Pass as ?after= to get the next page; null on the last page.
    next_after: str | None
