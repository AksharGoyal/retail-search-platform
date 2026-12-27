import pytest


def test_list_products_first_page(client):
    response = client.get("/products", params={"limit": 10})

    assert response.status_code == 200
    page = response.json()
    ids = [p["id"] for p in page["items"]]
    assert ids == sorted(ids) == [f"P{i:03d}" for i in range(1, 11)]
    assert page["next_after"] == "P010"


def test_following_next_after_walks_whole_catalog_once(client):
    seen, after = [], None
    while True:
        params = {"limit": 4} | ({"after": after} if after else {})
        page = client.get("/products", params=params).json()
        seen += [p["id"] for p in page["items"]]
        after = page["next_after"]
        if after is None:
            break

    assert len(seen) == len(set(seen)) == 15


def test_last_page_has_no_next(client):
    page = client.get("/products", params={"after": "P010", "limit": 5}).json()

    assert [p["id"] for p in page["items"]] == ["P011", "P012", "P013", "P014", "P015"]
    assert page["next_after"] is None


def test_page_after_last_id_is_empty(client):
    assert client.get("/products", params={"after": "P015"}).json() == {"items": [], "next_after": None}


@pytest.mark.parametrize("limit", [0, 201, "abc"])
def test_invalid_limit_is_rejected(client, limit):
    assert client.get("/products", params={"limit": limit}).status_code == 422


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
    [
        {},
        {"price": -1},
        {"price": 0},
        {"price": 0.001},  # NUMERIC(10, 2) would round it to 0.00
        {"price": 1e12},
        {"stock": -1},
        {"stock": 3_000_000_000},  # larger than a Postgres INTEGER
        {"name": "Renamed"},
    ],
)
def test_patch_rejects_invalid_body(client, body):
    response = client.patch("/products/P001", json=body)

    assert response.status_code == 422
    assert client.get("/products/P001").json()["price"] == 119.99


@pytest.mark.parametrize("path", ["/products/%00", "/products?after=%00"])
def test_null_byte_in_id_is_rejected(client, path):
    # Postgres text can't hold a null byte, so it must never reach a query.
    assert client.get(path).status_code == 422
