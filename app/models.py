from pydantic import BaseModel, ConfigDict, Field, model_validator


class Product(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str
    category: str
    brand: str
    price: float = Field(gt=0)
    stock: int = Field(ge=0)


class ProductUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price: float | None = Field(default=None, gt=0)
    stock: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def require_a_field(self) -> "ProductUpdate":
        if self.price is None and self.stock is None:
            raise ValueError("Provide price, stock, or both")
        return self


class ProductPage(BaseModel):
    items: list[Product]
    # Pass as ?after= to get the next page; null on the last page.
    next_after: str | None
