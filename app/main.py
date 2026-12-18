from fastapi import FastAPI, HTTPException

from app import repository

app = FastAPI(title="Retail Search Platform")


@app.get("/products")
def list_products() -> list[repository.Product]:
    return repository.get_all_products()


@app.get("/products/{product_id}")
def read_product(product_id: str) -> repository.Product:
    product = repository.get_product(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Product {product_id} not found")
    return product
