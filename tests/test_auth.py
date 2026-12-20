import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app


@pytest.fixture
def anonymous(client):
    """Same app and database as `client`, but sends no API key by default."""
    return TestClient(app)


def test_patch_without_key_is_rejected(anonymous):
    response = anonymous.patch("/products/P001", json={"price": 1.0})

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or missing API key"}


def test_patch_with_wrong_key_is_rejected_and_changes_nothing(anonymous, client):
    response = anonymous.patch("/products/P001", json={"price": 1.0}, headers={"X-API-Key": "wrong"})

    assert response.status_code == 401
    assert client.get("/products/P001").json()["price"] == 119.99


def test_patch_with_key_succeeds(client):
    assert client.patch("/products/P001", json={"price": 1.0}).status_code == 200


@pytest.mark.parametrize("configured", [None, ""])
def test_writes_refused_when_no_key_is_configured(client, monkeypatch, configured):
    # Fail closed: a deployment that forgot to set ADMIN_API_KEY must not accept writes from anyone.
    # Compose passes an unset variable as "", which must not match an empty header.
    if configured is None:
        monkeypatch.delenv("ADMIN_API_KEY")
    else:
        monkeypatch.setenv("ADMIN_API_KEY", configured)
    get_settings.cache_clear()
    try:
        assert client.patch("/products/P001", json={"price": 1.0}).status_code == 401
        assert client.patch("/products/P001", json={"price": 1.0}, headers={"X-API-Key": ""}).status_code == 401
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_reads_need_no_key(anonymous):
    assert anonymous.get("/products/P001").status_code == 200
    assert anonymous.get("/products", params={"limit": 1}).status_code == 200
