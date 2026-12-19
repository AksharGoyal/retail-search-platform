from fastapi import FastAPI, HTTPException

from app import repository
from app.models import Product

app = FastAPI(title="Retail Search Platform")


@app.get("/products")
def list_products() -> list[Product]:
    return repository.get_all_products()


@app.get("/products/{product_id}", responses={404: {"description": "Product not found"}})
def read_product(product_id: str) -> Product:
    product = repository.get_product(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Product {product_id} not found")
    return product
