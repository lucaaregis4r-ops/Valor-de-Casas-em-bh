from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

from ..models import normalize_url
from ..geocoding_cache import NeighborhoodGeocodingCache
from ..normalize import normalize_portal_item
from .base import Collector
from .source_01 import CollectionDeadlineExceeded


logger = logging.getLogger(__name__)
_LISTING_ID = re.compile(r"(?:id-|/)(\d+)/?$", re.IGNORECASE)
_UNAVAILABLE = re.compile(
    r"(?:im[oó]vel|an[uú]ncio|apartamento)\s+(?:est[aá]\s+)?(?:indispon[ií]vel|n[aã]o\s+est[aá]\s+mais\s+dispon[ií]vel)",
    re.IGNORECASE,
)
_NEIGHBORHOOD_IN_TITLE = re.compile(r"(?:,|\bem\s+)([^,]+),\s*Belo Horizonte\b", re.IGNORECASE)
_PARKING_IN_TITLE = re.compile(r"\b(\d+)\s*vagas?\b", re.IGNORECASE)
_APARTMENT_TYPES = {"apartment", "apartamento", "kitnet", "studio", "loft", "cobertura"}


class _JsonLdScripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.scripts: list[str] = []
        self._is_jsonld = False
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        attributes = {name.lower(): value or "" for name, value in attrs}
        self._is_jsonld = "ld+json" in attributes.get("type", "").lower()
        self._parts = []

    def handle_data(self, data: str) -> None:
        if self._is_jsonld:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._is_jsonld:
            self.scripts.append("".join(self._parts))
            self._is_jsonld = False
            self._parts = []


def _jsonld_nodes(page: str) -> list[Any]:
    parser = _JsonLdScripts()
    parser.feed(page)
    nodes: list[Any] = []
    for script in parser.scripts:
        try:
            node = json.loads(script)
        except (json.JSONDecodeError, TypeError):
            continue
        nodes.extend(node if isinstance(node, list) else [node])
    return nodes


def _listing_nodes(node: Any) -> list[dict[str, Any]]:
    """Flatten the ItemList and Offer structures used by the source portals."""
    if not isinstance(node, dict):
        return []
    if isinstance(node.get("@graph"), list):
        return [item for child in node["@graph"] for item in _listing_nodes(child)]

    kind = node.get("@type")
    if kind == "ItemList":
        return [
            item
            for entry in node.get("itemListElement", [])
            if isinstance(entry, dict)
            for item in _listing_nodes(entry.get("item") or entry)
        ]
    if kind == "RealEstateListing":
        offers = node.get("offers") or {}
        if isinstance(offers, dict):
            return _listing_nodes(offers)
        return []
    if kind == "Offer":
        item = node.get("itemOffered")
        if not isinstance(item, dict):
            return []
        return [{"item": item, "offer": node}]
    if kind == "ListItem":
        return _listing_nodes(node.get("item"))
    if isinstance(node.get("itemListElement"), list):
        return [item for child in node["itemListElement"] for item in _listing_nodes(child)]

    offer = node.get("offers") or {}
    if isinstance(offer, list):
        offer = next((candidate for candidate in offer if isinstance(candidate, dict)), {})
    if not isinstance(offer, dict):
        offer = {}
    return [{"item": node, "offer": offer}]


def _as_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    text = re.sub(r"[^\d,.\-]", "", str(value).replace("R$", "").replace("m²", ""))
    if not text:
        return None
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", text):
        text = text.replace(".", "")
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    result = re.sub(r"\s+", " ", str(value)).strip(" ,\t\r\n")
    return result or None


def _source_id(url: str) -> str | None:
    path = urlsplit(url).path.rstrip("/")
    match = _LISTING_ID.search(path)
    return match.group(1) if match else None


def _canonical_listing_url(url: Any) -> str | None:
    cleaned = _text(url)
    if not cleaned:
        return None
    parts = urlsplit(cleaned)
    return normalize_url(urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")))


def _property_type(node: dict[str, Any], title: str) -> str | None:
    kinds = node.get("@type")
    if isinstance(kinds, str):
        kinds = [kinds]
    normalized = {str(kind).casefold() for kind in kinds or []}
    if normalized.intersection({"apartment", "residence", "accommodation"}):
        return "apartment"
    if any(re.search(rf"\b{re.escape(term)}\b", title, re.IGNORECASE) for term in _APARTMENT_TYPES):
        return "apartment"
    return None


def _extra_fees(node: dict[str, Any], offer: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    condo = None
    iptu = None
    for parent in (offer, node):
        properties = parent.get("additionalProperty") or []
        if isinstance(properties, dict):
            properties = [properties]
        if not isinstance(properties, list):
            continue
        for prop in properties:
            if not isinstance(prop, dict):
                continue
            name = str(prop.get("name", "")).casefold()
            value = _as_decimal(prop.get("value"))
            if value is None:
                continue
            if any(word in name for word in ("condominium", "condomínio", "condominio", "condo fee")):
                condo = value
            elif "iptu" in name or "property tax" in name:
                iptu = value
    return condo, iptu


def _raw_listing(record: dict[str, Any], *, source: str, forced_type: str | None) -> dict[str, Any] | None:
    node = record.get("item")
    offer = record.get("offer")
    if not isinstance(node, dict) or not isinstance(offer, dict):
        return None
    title = _text(offer.get("name") or node.get("name"))
    url = _canonical_listing_url(offer.get("url") or node.get("url") or node.get("@id"))
    listing_id = _source_id(url or "")
    if not title or not url or not listing_id:
        return None

    property_type = forced_type or _property_type(node, title)
    if property_type != "apartment":
        return None

    address = node.get("address") or {}
    if not isinstance(address, dict):
        address = {}
    street = _text(address.get("streetAddress"))
    if street and street.casefold() in {"não disponível", "nao disponivel", "não informado", "-"}:
        street = None
    neighborhood = _text(address.get("neighborhood")) or _text(address.get("addressLocality"))
    if not neighborhood or neighborhood.casefold() == "belo horizonte":
        match = _NEIGHBORHOOD_IN_TITLE.search(title)
        neighborhood = match.group(1).strip() if match else neighborhood
    if neighborhood and neighborhood.casefold() == "belo horizonte":
        neighborhood = None
    city = _text(address.get("addressLocality"))
    region = _text(address.get("addressRegion")) or ""
    if "belo horizonte" in region.casefold() or "belo horizonte" in title.casefold():
        city = "Belo Horizonte"
    elif not city:
        city = "Belo Horizonte"

    floor_size = node.get("floorSize") or {}
    if not isinstance(floor_size, dict):
        floor_size = {"value": floor_size}
    area = _as_decimal(floor_size.get("value"))
    if area is None:
        area = _as_decimal(floor_size.get("unitText"))
    bedrooms = _as_decimal(node.get("numberOfBedrooms"))
    if not bedrooms:
        bedrooms = _as_decimal(node.get("numberOfRooms"))
    bathrooms = _as_decimal(node.get("numberOfBathroomsTotal"))
    parking = _as_decimal(node.get("numberOfParkingSpaces"))
    if parking is None:
        match = _PARKING_IN_TITLE.search(title)
        parking = _as_decimal(match.group(1)) if match else None
    rent = _as_decimal(offer.get("price"))
    if rent is None or rent <= 0:
        return None

    condo_fee, iptu = _extra_fees(node, offer)
    geo = node.get("geo") or {}
    if not isinstance(geo, dict):
        geo = {}
    latitude = _as_decimal(geo.get("latitude"))
    longitude = _as_decimal(geo.get("longitude"))
    availability = str(offer.get("availability", "")).casefold()
    available = not any(token in availability for token in ("outofstock", "soldout", "discontinued"))
    precision = "source" if street and re.search(r"\b\d+\b", street) else "neighborhood"
    return {
        "source": source,
        "listing_id": listing_id,
        "url": url,
        "title": title,
        "property_type": property_type,
        "address": street,
        "neighborhood": neighborhood,
        "city": city,
        "latitude": float(latitude) if latitude is not None else None,
        "longitude": float(longitude) if longitude is not None else None,
        "location_precision": precision,
        "area_m2": area,
        "bedrooms": bedrooms,
        "bathrooms": bathrooms,
        "parking_spaces": parking,
        "rent_price": rent,
        "condo_fee": condo_fee,
        "iptu": iptu,
        "available": available,
    }


def _unavailable_by_page(page: str) -> bool:
    return bool(_UNAVAILABLE.search(re.sub(r"<[^>]+>", " ", page)))


def _fetch_public_text(url: str, timeout: float = 25) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/ld+json",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


class PublicPortalCollector(Collector):
    """Collect public apartment results and recheck previously observed offers."""

    source = "portal"
    search_url = ""
    allowed_host = ""

    def __init__(
        self,
        *,
        delay_seconds: float = 1.0,
        max_duration_seconds: float = 1800,
        fetch_text: Callable[[str], str] | None = None,
        known_listing_urls: tuple[str, ...] = (),
        geocoding_cache: NeighborhoodGeocodingCache | None = None,
    ):
        if delay_seconds < 0:
            raise ValueError("delay_seconds não pode ser negativo")
        if max_duration_seconds < 1:
            raise ValueError("max_duration_seconds precisa ser pelo menos 1")
        self.delay_seconds = delay_seconds
        self.max_duration_seconds = max_duration_seconds
        self.fetch_text = fetch_text or _fetch_public_text
        self.known_listing_urls = known_listing_urls
        self.geocoding_cache = geocoding_cache
        self._started = 0.0
        self._requests = 0
        self._metrics: dict[str, Any] = {}
        self._missing_source_listing_ids: set[str] = set()
        self._source_coordinate_rows: list[dict[str, Any]] = []

    @property
    def metrics(self) -> dict[str, Any]:
        return dict(self._metrics)

    @property
    def missing_source_listing_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._missing_source_listing_ids))

    @property
    def source_coordinate_rows(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._source_coordinate_rows]

    def normalize(self, item: dict[str, Any], observed_at):
        listing, observation = normalize_portal_item(item, observed_at)
        if listing.latitude is not None and listing.longitude is not None:
            if listing.city and listing.neighborhood:
                self._source_coordinate_rows.append({
                    "city": listing.city,
                    "neighborhood": listing.neighborhood,
                    "latitude": listing.latitude,
                    "longitude": listing.longitude,
                })
            return listing, observation

        if self.geocoding_cache is not None:
            coordinates = self.geocoding_cache.lookup(listing.city, listing.neighborhood)
            if coordinates is None:
                self._metrics["geocoding_cache_misses"] += 1
            else:
                self._metrics["geocoding_cache_hits"] += 1
                listing = replace(
                    listing,
                    latitude=coordinates[0],
                    longitude=coordinates[1],
                    location_precision="neighborhood",
                )
        return listing, observation

    def _fetch(self, url: str, *, is_search: bool = False) -> str | None:
        host = (urlsplit(url).hostname or "").lower()
        if host != self.allowed_host and not host.endswith(f".{self.allowed_host}"):
            raise ValueError(f"URL fora do domínio esperado para {self.source}: {url}")
        self._metrics["pages_attempted"] += 1
        for attempt in range(2):
            remaining = self.max_duration_seconds - (time.monotonic() - self._started)
            if remaining <= 0:
                raise CollectionDeadlineExceeded("tempo máximo da coleta complementar excedido")
            if self._requests and self.delay_seconds:
                time.sleep(self.delay_seconds)
            self._requests += 1
            try:
                page = self.fetch_text(url)
                self._metrics["pages_fetched"] += 1
                return page
            except urllib.error.HTTPError as error:
                if error.code in {404, 410}:
                    self._metrics["pages_not_found"] += 1
                    return None
                transient = error.code in {408, 425} or 500 <= error.code < 600
                if transient and attempt == 0:
                    self._metrics["pages_retried"] += 1
                    continue
                self._metrics["pages_failed"] += 1
                if is_search:
                    self._metrics["search_pages_failed"] += 1
                logger.warning("Falha ao consultar %s em %s: %s", self.source, url, error)
                raise
            except (urllib.error.URLError, TimeoutError) as error:
                if attempt == 0:
                    self._metrics["pages_retried"] += 1
                    continue
                self._metrics["pages_failed"] += 1
                if is_search:
                    self._metrics["search_pages_failed"] += 1
                logger.warning("Falha ao consultar %s em %s: %s", self.source, url, error)
                raise
        return None

    def _parse_page(self, page: str) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for node in _jsonld_nodes(page):
            for record in _listing_nodes(node):
                parsed = _raw_listing(record, source=self.source, forced_type="apartment")
                if not parsed or parsed["url"] in seen_urls:
                    continue
                seen_urls.add(parsed["url"])
                output.append(parsed)
        return output

    def collect(self) -> list[dict[str, Any]]:
        self._started = time.monotonic()
        self._requests = 0
        self._missing_source_listing_ids = set()
        self._source_coordinate_rows = []
        self._metrics = {
            "candidate_pages": 1,
            "pages_attempted": 0,
            "pages_not_found": 0,
            "pages_unavailable": 0,
            "pages_failed": 0,
            "pages_retried": 0,
            "pages_fetched": 0,
            "pages_unparsed": 0,
            "pages_parsed": 0,
            "records_parsed": 0,
            "truncated": False,
            "page_failure_samples": [],
            "geocoding_cache_hits": 0,
            "geocoding_cache_misses": 0,
            "geocoding_cache_load_warning": bool(
                self.geocoding_cache and self.geocoding_cache.load_warning
            ),
            "search_pages_attempted": 1,
            "search_pages_failed": 0,
            "search_pages_empty": 0,
            "search_candidates": 0,
        }
        records: list[dict[str, Any]] = []
        known_by_id = {
            _source_id(url): url
            for url in self.known_listing_urls
            if _source_id(url) and (urlsplit(url).hostname or "").lower().endswith(self.allowed_host)
        }
        seen_ids: set[str] = set()

        search_page = self._fetch(self.search_url, is_search=True)
        if search_page is None:
            self._metrics["search_pages_empty"] += 1
        else:
            found = self._parse_page(search_page)
            self._metrics["pages_parsed"] += int(bool(found))
            self._metrics["records_parsed"] += len(found)
            if not found:
                self._metrics["pages_unparsed"] += 1
                self._metrics["search_pages_empty"] += 1
            for item in found:
                listing_id = item["listing_id"]
                seen_ids.add(listing_id)
                if item["available"]:
                    records.append(item)
                elif listing_id in known_by_id:
                    self._missing_source_listing_ids.add(listing_id)
            self._metrics["search_candidates"] = len(found)

        self._metrics["candidate_pages"] += len(known_by_id)
        for listing_id, url in known_by_id.items():
            if listing_id in seen_ids:
                continue
            try:
                page = self._fetch(url)
            except CollectionDeadlineExceeded:
                raise
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError):
                continue
            if page is None:
                self._missing_source_listing_ids.add(listing_id)
                continue
            found = self._parse_page(page)
            target = next((item for item in found if item["listing_id"] == listing_id), None)
            if target is None:
                if _unavailable_by_page(page):
                    self._metrics["pages_unavailable"] += 1
                    self._missing_source_listing_ids.add(listing_id)
                else:
                    self._metrics["pages_unparsed"] += 1
                continue
            self._metrics["pages_parsed"] += 1
            self._metrics["records_parsed"] += 1
            if target["available"]:
                records.append(target)
            else:
                self._metrics["pages_unavailable"] += 1
                self._missing_source_listing_ids.add(listing_id)
        return records


class ZapCollector(PublicPortalCollector):
    source = "zap"
    allowed_host = "zapimoveis.com.br"
    search_url = "https://www.zapimoveis.com.br/aluguel/apartamentos/mg+belo-horizonte/"


class ChavesNaMaoCollector(PublicPortalCollector):
    source = "chavesnamao"
    allowed_host = "chavesnamao.com.br"
    search_url = "https://www.chavesnamao.com.br/apartamentos-para-alugar/mg-belo-horizonte/"
