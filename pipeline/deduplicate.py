from __future__ import annotations

from collections.abc import Iterable, Iterator
import re
import unicodedata
from typing import Any

from .models import Listing, Observation


def deduplicate_snapshots(
    snapshots: Iterable[tuple[Listing, Observation]],
) -> Iterator[tuple[Listing, Observation]]:
    """Keep the first normalized record for each source-scoped identity in a run."""
    seen: set[tuple[str, str]] = set()
    for listing, observation in snapshots:
        key = (listing.source, listing.identity_key)
        if key in seen:
            continue
        seen.add(key)
        yield listing, observation


def _normalized_address(value: Any) -> str | None:
    if not value:
        return None
    text = unicodedata.normalize("NFKD", str(value).casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = re.sub(r"\b(?:r\.?|rua)\b", "rua", text)
    text = re.sub(r"\b(?:av\.?|avenida)\b", "avenida", text)
    text = re.sub(r"\b(?:al\.?|alameda)\b", "alameda", text)
    text = re.sub(r"\b(?:pca\.?|praca)\b", "praca", text)
    if any(marker in text for marker in ("nao disponivel", "nao informado", "sem endereco")):
        return None
    if not re.search(r"\b\d+[a-z]?\b", text):
        return None
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _field(row: dict[str, Any], public: str, stored: str) -> Any:
    return row.get(public) if public in row else row.get(stored)


def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _dedup_signature(row: dict[str, Any]) -> tuple[str, str] | None:
    address = _normalized_address(row.get("address"))
    city = " ".join(re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", str(row.get("city") or "").casefold())))
    if not address or not city:
        return None
    return city, address


def _same_apartment(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if str(left.get("source") or "").casefold() == str(right.get("source") or "").casefold():
        return False
    if _dedup_signature(left) is None or _dedup_signature(left) != _dedup_signature(right):
        return False
    left_type = left.get("property_type")
    right_type = right.get("property_type")
    if left_type and right_type and str(left_type).casefold() != str(right_type).casefold():
        return False

    left_area = _number(_field(left, "area", "area_m2"))
    right_area = _number(_field(right, "area", "area_m2"))
    left_rooms = _number(_field(left, "rooms", "bedrooms"))
    right_rooms = _number(_field(right, "rooms", "bedrooms"))
    left_bathrooms = _number(left.get("bathrooms"))
    right_bathrooms = _number(right.get("bathrooms"))
    left_parking = _number(left.get("parking_spaces"))
    right_parking = _number(right.get("parking_spaces"))
    left_price = _number(_field(left, "price", "rent_price"))
    right_price = _number(_field(right, "price", "rent_price"))

    # Without a unit number, require the main physical details and a similar
    # asking rent. This avoids merging different apartments in one building.
    if None in (left_area, right_area, left_rooms, right_rooms, left_price, right_price):
        return False
    if abs(left_area - right_area) > max(2.0, max(left_area, right_area) * 0.03):
        return False
    if left_rooms != right_rooms:
        return False
    if left_bathrooms is not None and right_bathrooms is not None and left_bathrooms != right_bathrooms:
        return False
    if left_parking is not None and right_parking is not None and left_parking != right_parking:
        return False
    return abs(left_price - right_price) <= max(left_price, right_price) * 0.12


def _listing_quality(row: dict[str, Any]) -> tuple[int, int, int, str, str]:
    filled = sum(
        row.get(field) is not None
        for field in ("address", "latitude", "longitude", "condo_fee", "iptu", "area", "area_m2", "rooms", "bedrooms", "bathrooms", "parking_spaces")
    )
    precise = int(row.get("location_precision") == "source")
    stable_history = int(row.get("source") == "quintoandar")
    return filled, precise, stable_history, str(row.get("source") or ""), str(row.get("id") or row.get("listing_id") or "")


def deduplicate_public_listings(
    listings: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Hide high-confidence cross-source duplicates from public listing feeds."""
    rows = [dict(row) for row in listings]
    ordered = sorted(rows, key=_listing_quality, reverse=True)
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    kept: list[dict[str, Any]] = []
    removed = 0
    for row in ordered:
        signature = _dedup_signature(row)
        matches = groups.get(signature, []) if signature else []
        if any(_same_apartment(row, previous) for previous in matches):
            removed += 1
            continue
        kept.append(row)
        if signature:
            groups.setdefault(signature, []).append(row)
    kept.sort(key=lambda row: (str(row.get("source") or ""), str(row.get("city") or ""),
                               str(row.get("neighborhood") or ""), str(row.get("id") or "")))
    return kept, removed
