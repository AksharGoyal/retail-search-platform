from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_list_products_returns_full_catalog():
    response = client.get("/products")

    assert response.status_code == 200
    products = response.json()
    assert len(products) == 15
    assert {"id", "name", "price", "stock"} <= products[0].keys()


def test_get_product_by_id():
    response = client.get("/products/P001")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "P001"
    assert body["name"] == "TrailRunner 5 Running Shoes"


def test_get_out_of_stock_product_still_returned():
    response = client.get("/products/P005")

    assert response.status_code == 200
    assert response.json()["stock"] == 0


def test_get_missing_product_returns_404():
    response = client.get("/products/NOPE")

    assert response.status_code == 404
    assert response.json() == {"detail": "Product NOPE not found"}
