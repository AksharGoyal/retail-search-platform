import pytest


def test_list_products_returns_full_catalog(client):
    response = client.get("/products")

    assert response.status_code == 200
    products = response.json()
    assert len(products) == 15
    assert [p["id"] for p in products] == sorted(p["id"] for p in products)


def test_get_product_by_id(client):
    response = client.get("/products/P001")

    assert response.status_code == 200
    assert response.json() == {
        "id": "P001",
        "name": "TrailRunner 5 Running Shoes",
        "description": (
            "Lightweight trail running shoes with a grippy rubber outsole"
            " and cushioned midsole for muddy or rocky paths."
        ),
        "category": "Footwear",
        "brand": "Northpeak",
        "price": 119.99,
        "stock": 42,
    }


def test_get_out_of_stock_product_still_returned(client):
    response = client.get("/products/P005")

    assert response.status_code == 200
    assert response.json()["stock"] == 0


def test_get_missing_product_returns_404(client):
    response = client.get("/products/NOPE")

    assert response.status_code == 404
    assert response.json() == {"detail": "Product NOPE not found"}


def test_api_reflects_database_changes(client, db):
    db.execute("UPDATE products SET stock = 7 WHERE id = 'P001'")

    assert client.get("/products/P001").json()["stock"] == 7


def test_patch_updates_price_and_keeps_stock(client):
    response = client.patch("/products/P001", json={"price": 89.5})

    assert response.status_code == 200
    assert response.json()["price"] == 89.5
    assert response.json()["stock"] == 42
    assert client.get("/products/P001").json()["price"] == 89.5


def test_patch_missing_product_returns_404(client):
    response = client.patch("/products/NOPE", json={"stock": 1})

    assert response.status_code == 404


@pytest.mark.parametrize(
    "body",
    [{}, {"price": -1}, {"price": 0}, {"stock": -1}, {"name": "Renamed"}],
)
def test_patch_rejects_invalid_body(client, body):
    response = client.patch("/products/P001", json=body)

    assert response.status_code == 422
    assert client.get("/products/P001").json()["price"] == 119.99
