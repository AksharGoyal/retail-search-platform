"""WANDS, Wayfair's public product search dataset: real products, queries and human relevance labels.

https://github.com/wayfair/WANDS (MIT). Files are fetched once from a pinned commit, checked against
known SHA-256 hashes and cached. The products are converted to this app's CSV schema.
WANDS has no prices, stock or brands: price and stock are generated (synthetic, fixed seed), brand is empty.
"""

import csv
import hashlib
import logging
import math
import random
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

COMMIT = "3b74dcf4ba29ab8ff3e6a50b5b09fc627cb882b5"
BASE_URL = f"https://raw.githubusercontent.com/wayfair/WANDS/{COMMIT}/dataset"
FILES = {
    "product.csv": "d993926254572e6eba96c8fd87cc549a17fb91ad3748308036eee4cf92b10ac6",
    "query.csv": "63b61660560fecc33ec490804c7e2b81402ee3e7c31a9cbb5e03736639f68e95",
    "label.csv": "c11fe81ad62f17f56f316b0ec9630ebe8fbe1393578cb0ca4f05c17253a180ef",
}
# Bump when the mapping below changes: a new file name means a new checksum, so the loader reloads.
CATALOG_NAME = "catalog-v1.csv"
CATALOG_FIELDS = ["id", "name", "description", "category", "brand", "price", "stock"]
ID_PREFIX = "W"
# Product features worth adding to the description; the rest are mostly dimensions and compliance flags.
DESCRIBED_FEATURES = {"color": "Color", "dsprimaryproductstyle": "Style"}
GRADES = {"Exact": 2, "Partial": 1, "Irrelevant": 0}

# WANDS descriptions and feature lists can exceed csv's default 128 KB field limit.
csv.field_size_limit(sys.maxsize)

logger = logging.getLogger(__name__)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fetch(data_dir: Path) -> None:
    """Download any missing or corrupt file; a cached file with the right hash is reused."""
    data_dir.mkdir(parents=True, exist_ok=True)
    for name, expected in FILES.items():
        path = data_dir / name
        if path.exists() and sha256(path) == expected:
            continue
        logger.info("fetching WANDS %s", name)
        partial = path.with_suffix(".part")
        urllib.request.urlretrieve(f"{BASE_URL}/{name}", partial)
        actual = sha256(partial)
        if actual != expected:
            partial.unlink()
            raise ValueError(f"{name}: SHA-256 {actual} does not match the pinned {expected}")
        # Rename only after the check, so a half-downloaded file is never mistaken for a good one.
        partial.replace(path)


def product_id(wands_id: str) -> str:
    return f"{ID_PREFIX}{wands_id}"


def category(product_class: str, hierarchy: str) -> str:
    # product_class can hold several classes ("Sofas|Sectionals"); the first is the main one.
    first_class = product_class.split("|")[0].strip()
    if first_class:
        return first_class
    leaf = hierarchy.split("/")[-1].strip()
    return leaf or "Uncategorized"


def description(text: str, features: str) -> str:
    # A feature can repeat ("color : caramel|color : chocolate"): group values under one label, in order.
    values: dict[str, list[str]] = {}
    for part in features.split("|"):
        key, _, value = part.partition(":")
        label, value = DESCRIBED_FEATURES.get(key.strip()), value.strip()
        if label and value and value not in values.setdefault(label, []):
            values[label].append(value)
    extras = [f"{label}: {', '.join(vals)}." for label, vals in values.items() if vals]
    return " ".join([text.strip(), *extras]).strip()


def synthetic_price_and_stock(wands_id: str) -> tuple[float, int]:
    """Same ID, same values on every run. Log-normal prices: most items cheap, a few expensive."""
    rng = random.Random(f"wands-{wands_id}")
    price = min(max(math.exp(rng.gauss(math.log(150), 0.9)), 5.0), 5000.0)
    stock = 0 if rng.random() < 0.1 else rng.randint(1, 250)
    return round(price, 2), stock


def convert(data_dir: Path) -> Path:
    """Write WANDS products in the app's CSV schema; reuses the file if this version already exists."""
    target = data_dir / CATALOG_NAME
    if target.exists():
        return target
    partial = target.with_suffix(".part")
    with (
        (data_dir / "product.csv").open(newline="", encoding="utf-8") as src,
        partial.open("w", newline="", encoding="utf-8") as dst,
    ):
        writer = csv.DictWriter(dst, fieldnames=CATALOG_FIELDS)
        writer.writeheader()
        for row in csv.DictReader(src, delimiter="\t"):
            price, stock = synthetic_price_and_stock(row["product_id"])
            writer.writerow(
                {
                    "id": product_id(row["product_id"]),
                    "name": row["product_name"].strip(),
                    "description": description(row["product_description"], row["product_features"]),
                    "category": category(row["product_class"], row["category hierarchy"]),
                    "brand": "",
                    "price": price,
                    "stock": stock,
                }
            )
    partial.replace(target)
    return target


def prepare(data_dir: Path) -> Path:
    """Fetch (if needed) and convert; returns the catalog CSV to load."""
    fetch(data_dir)
    return convert(data_dir)


@dataclass(frozen=True, slots=True)
class JudgedQuery:
    query: str
    # Product ID -> grade (2 Exact, 1 Partial, 0 Irrelevant). Unjudged products count as 0.
    grades: dict[str, int]


def read_judgments(data_dir: Path) -> list[JudgedQuery]:
    with (data_dir / "query.csv").open(newline="", encoding="utf-8") as f:
        queries = {row["query_id"]: row["query"] for row in csv.DictReader(f, delimiter="\t")}
    grades: dict[str, dict[str, int]] = {query_id: {} for query_id in queries}
    with (data_dir / "label.csv").open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            grades[row["query_id"]][product_id(row["product_id"])] = GRADES[row["label"]]
    return [JudgedQuery(queries[query_id], grades[query_id]) for query_id in queries]
