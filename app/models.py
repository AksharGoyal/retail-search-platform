from pydantic import BaseModel, ConfigDict, Field


class Product(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str
    category: str
    brand: str
    price: float = Field(gt=0)
    stock: int = Field(ge=0)
