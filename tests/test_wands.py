import csv
import hashlib

import pytest

from app import wands
from app.loader import read_products
from scripts.evaluate import ndcg_at_k

PRODUCT_HEADER = [
    "product_id",
    "product_name",
    "product_class",
    "category hierarchy",
    "product_description",
    "product_features",
    "rating_count",
    "average_rating",
    "review_count",
]


def write_tsv(path, header, rows):
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, delimiter="\t")
        writer.writerow(header)
        writer.writerows(rows)


@pytest.fixture
def wands_dir(tmp_path):
    write_tsv(
        tmp_path / "product.csv",
        PRODUCT_HEADER,
        [
            [
                "0",
                "solid wood bed",
                "Beds",
                "Furniture / Beds",
                "a sturdy bed .",
                "color : oak|color : oak|width:60",
                "",
                "",
                "",
            ],
            [
                "1",
                "corner sofa",
                "Sofas|Sectionals",
                "Furniture / Sofas",
                "",
                "dsprimaryproductstyle : modern",
                "",
                "",
                "",
            ],
            ["2", "mystery item", "", "Decor / Wall Art / Prints", "", "", "", "", ""],
        ],
    )
    write_tsv(tmp_path / "query.csv", ["query_id", "query", "query_class"], [["0", "wood bed", "Beds"]])
    write_tsv(
        tmp_path / "label.csv",
        ["id", "query_id", "product_id", "label"],
        [["0", "0", "0", "Exact"], ["1", "0", "1", "Irrelevant"], ["2", "0", "2", "Partial"]],
    )
    return tmp_path


def test_convert_maps_to_app_schema(wands_dir):
    products = read_products(wands.convert(wands_dir))

    assert [p.id for p in products] == ["W0", "W1", "W2"]
    bed, sofa, art = products
    assert bed.category == "Beds"
    # Repeated feature values appear once.
    assert bed.description == "a sturdy bed . Color: oak."
    # First of several classes; empty description gets the style feature.
    assert (sofa.category, sofa.description) == ("Sofas", "Style: modern.")
    # No class: fall back to the last category level.
    assert art.category == "Prints"
    assert all(p.brand == "" and p.price > 0 and p.stock >= 0 for p in products)


def test_synthetic_values_are_deterministic():
    assert wands.synthetic_price_and_stock("42") == wands.synthetic_price_and_stock("42")
    assert wands.synthetic_price_and_stock("42") != wands.synthetic_price_and_stock("43")


def test_convert_reuses_existing_catalog(wands_dir):
    first = wands.convert(wands_dir)
    (wands_dir / "product.csv").unlink()

    # The source is gone, so a second conversion would fail; it must reuse the file instead.
    assert wands.convert(wands_dir) == first


def test_read_judgments_grades_labels(wands_dir):
    [judged] = wands.read_judgments(wands_dir)

    assert judged.query == "wood bed"
    assert judged.grades == {"W0": 2, "W1": 0, "W2": 1}


def test_fetch_skips_files_with_matching_hash(tmp_path, monkeypatch):
    (tmp_path / "product.csv").write_bytes(b"cached")
    monkeypatch.setattr(wands, "FILES", {"product.csv": hashlib.sha256(b"cached").hexdigest()})

    def no_network(*_args):
        raise AssertionError("should not download a cached file")

    monkeypatch.setattr(wands.urllib.request, "urlretrieve", no_network)
    wands.fetch(tmp_path)


def test_fetch_rejects_wrong_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(wands, "FILES", {"product.csv": "0" * 64})
    monkeypatch.setattr(wands.urllib.request, "urlretrieve", lambda _url, path: path.write_bytes(b"tampered"))

    with pytest.raises(ValueError, match="does not match"):
        wands.fetch(tmp_path)
    # Neither the bad download nor a partial file is left to be trusted later.
    assert list(tmp_path.iterdir()) == []


def test_ndcg():
    grades = {"A": 2, "B": 1, "C": 0}

    assert ndcg_at_k(["A", "B", "C"], grades, k=3) == pytest.approx(1.0)
    assert ndcg_at_k(["X", "Y"], grades, k=2) == 0.0
    # Swapping the top two lowers the score but keeps it above zero.
    assert 0 < ndcg_at_k(["B", "A"], grades, k=2) < 1
    assert ndcg_at_k(["A"], {}, k=1) == 0.0
