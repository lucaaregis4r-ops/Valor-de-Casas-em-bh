from __future__ import annotations

import logging
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import replace
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

from ..geocoding_cache import NeighborhoodGeocodingCache
from ..models import normalize_url
from ..normalize import normalize_quintoandar_item
from .base import Collector

# Reuse the established QuintoAndar structured-data parser. This collector has
# its own conservative HTTP client and never calls the legacy browser-like one.
from scrape_imoveis_bh import (  # noqa: E402
    is_rm_bh_city,
    looks_like_rm_bh,
    parse_quintoandar_listing,
)


SITEMAP_URL = "https://www.quintoandar.com.br/sitemap-v2.xml"
QUINTOANDAR_HOST = "quintoandar.com.br"
SEARCH_URLS = tuple(
    f"https://www.quintoandar.com.br/alugar/imovel/{city}-mg-brasil"
    for city in ("belo-horizonte", "contagem", "betim", "nova-lima")
)
logger = logging.getLogger(__name__)
_SOURCE_ID_IN_PATH = re.compile(r"/(?:imovel|imóvel)/([^/]+)", re.IGNORECASE)
_RENTAL_PATH = re.compile(r"^/imovel/\d+/alugar/[^/]+/?$", re.IGNORECASE)
_UNAVAILABLE_LISTING = re.compile(
    r"(?:"
    r"<caption\b[^>]*>\s*<p\b[^>]*>\s*<span\b[^>]*>\s*Esse imóvel está indisponível\b"
    r"|<title\b[^>]*>\s*Imóvel indisponível\b"
    r")",
    re.IGNORECASE,
)


class CollectionDeadlineExceeded(TimeoutError):
    """The configured whole-run deadline was reached."""


def _sitemap_entries(xml_text: str) -> list[dict[str, str]]:
    root = ET.fromstring(xml_text)
    entries = []
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] not in {"url", "sitemap"}:
            continue
        fields = {child.tag.rsplit("}", 1)[-1]: (child.text or "").strip() for child in node}
        if fields.get("loc"):
            entries.append({"loc": fields["loc"], "lastmod": fields.get("lastmod", "")})
    return entries


def _is_quintoandar_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host == QUINTOANDAR_HOST or host.endswith(f".{QUINTOANDAR_HOST}")


def _fetch_public_text(url: str, timeout: float = 25) -> str:
    if not _is_quintoandar_url(url):
        raise ValueError(f"URL fora do domínio público esperado: {url}")
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/xml,text/xml,text/html,application/xhtml+xml"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


class _ListingLinks(HTMLParser):
    """Read public listing links from the HTML of a search results page."""

    def __init__(self, base_url: str):
        super().__init__()
        self.base_url = base_url
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        href = dict(attrs).get("href") or ""
        parts = urlsplit(urljoin(self.base_url, href))
        if (parts.scheme != "https" or not _is_quintoandar_url(parts.geturl())
                or not _RENTAL_PATH.fullmatch(parts.path)):
            return
        # Search links carry tracking parameters; the listing path is sufficient.
        self.urls.append(urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")))


class QuintoAndarCollector(Collector):
    """Collect rental listings from the public QuintoAndar sitemap and JSON-LD."""

    source = "quintoandar"

    def __init__(
        self,
        *,
        max_pages: int = 100,
        delay_seconds: float = 1.0,
        limit_sitemaps: int | None = None,
        max_duration_seconds: float = 14400,
        fetch_text: Callable[[str], str] | None = None,
        geocoding_cache: NeighborhoodGeocodingCache | None = None,
        search_urls: tuple[str, ...] = (),
        known_listing_urls: tuple[str, ...] = (),
    ):
        if max_pages < 1:
            raise ValueError("max_pages precisa ser pelo menos 1")
        if delay_seconds < 0:
            raise ValueError("delay_seconds não pode ser negativo")
        if limit_sitemaps is not None and limit_sitemaps < 1:
            raise ValueError("limit_sitemaps precisa ser pelo menos 1")
        if max_duration_seconds < 1:
            raise ValueError("max_duration_seconds precisa ser pelo menos 1")
        self.max_pages = max_pages
        self.delay_seconds = delay_seconds
        self.limit_sitemaps = limit_sitemaps
        self.max_duration_seconds = max_duration_seconds
        self.fetch_text = fetch_text or _fetch_public_text
        self.geocoding_cache = geocoding_cache
        self.search_urls = search_urls
        self.known_listing_urls = known_listing_urls
        self._requests_made = 0
        self._collection_started = 0.0
        self._metrics: dict[str, Any] = {}
        self._source_coordinate_rows: list[dict[str, Any]] = []
        self._missing_source_listing_ids: set[str] = set()

    @property
    def source_coordinate_rows(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._source_coordinate_rows]

    @property
    def missing_source_listing_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._missing_source_listing_ids))

    @property
    def metrics(self) -> dict[str, Any]:
        return dict(self._metrics)

    def _fetch(self, url: str) -> str:
        if time.monotonic() - self._collection_started > self.max_duration_seconds:
            raise CollectionDeadlineExceeded("tempo máximo da coleta excedido")
        if self._requests_made and self.delay_seconds:
            time.sleep(self.delay_seconds)
        if time.monotonic() - self._collection_started > self.max_duration_seconds:
            raise CollectionDeadlineExceeded("tempo máximo da coleta excedido")
        self._requests_made += 1
        result = self.fetch_text(url)
        if time.monotonic() - self._collection_started > self.max_duration_seconds:
            raise CollectionDeadlineExceeded("tempo máximo da coleta excedido")
        return result

    def _fetch_listing_with_retry(self, url: str) -> str:
        """Retry one transient page error; never retry access blocks or 404s."""
        for attempt in range(2):
            try:
                return self._fetch(url)
            except urllib.error.HTTPError as error:
                if error.code not in {408, 425} and not 500 <= error.code < 600:
                    raise
                if attempt:
                    raise
            except CollectionDeadlineExceeded:
                raise
            except (urllib.error.URLError, TimeoutError):
                if attempt:
                    raise
            self._metrics["pages_retried"] += 1
            logger.warning("Tentando novamente anúncio com erro temporário: %s", url)
        raise AssertionError("tentativa de leitura não concluída")

    def collect(self) -> list[dict[str, Any]]:
        self._requests_made = 0
        self._collection_started = time.monotonic()
        self._source_coordinate_rows = []
        self._missing_source_listing_ids = set()
        self._metrics = {
            "candidate_pages": 0,
            "pages_attempted": 0,
            "pages_not_found": 0,
            "pages_unavailable": 0,
            "pages_failed": 0,
            "pages_retried": 0,
            "pages_fetched": 0,
            "pages_unparsed": 0,
            "records_parsed": 0,
            "truncated": False,
            "geocoding_cache_hits": 0,
            "geocoding_cache_misses": 0,
            "geocoding_cache_load_warning": bool(
                self.geocoding_cache and self.geocoding_cache.load_warning
            ),
            "page_failure_samples": [],
            "search_pages_attempted": 0,
            "search_pages_failed": 0,
            "search_pages_empty": 0,
            "search_candidates": 0,
        }
        candidates: list[dict[str, str]] = []
        seen_ids: set[str] = set()

        def add_candidate(url: str, lastmod: str = "") -> bool:
            if not _is_quintoandar_url(url):
                return False
            parts = urlsplit(url)
            if (not _RENTAL_PATH.fullmatch(parts.path) or not looks_like_rm_bh(url)):
                return False
            match = _SOURCE_ID_IN_PATH.search(parts.path)
            if not match or match.group(1) in seen_ids:
                return False
            canonical = normalize_url(urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")))
            if not canonical:
                return False
            seen_ids.add(match.group(1))
            candidates.append({"loc": canonical, "lastmod": lastmod})
            return True

        # Current public search pages supplement the older sitemap. They are
        # sampled, not a claim to have discovered every listing in the market.
        for search_url in self.search_urls:
            self._metrics["search_pages_attempted"] += 1
            try:
                page = self._fetch(search_url)
            except urllib.error.HTTPError as error:
                if error.code not in {408, 425} and not 500 <= error.code < 600:
                    raise
                self._metrics["search_pages_failed"] += 1
                logger.warning("Busca pública indisponível em %s: %s", search_url, error)
                continue
            except CollectionDeadlineExceeded:
                raise
            except (urllib.error.URLError, TimeoutError) as error:
                self._metrics["search_pages_failed"] += 1
                logger.warning("Busca pública indisponível em %s: %s", search_url, error)
                continue
            parser = _ListingLinks(search_url)
            parser.feed(page)
            if not parser.urls:
                self._metrics["search_pages_empty"] += 1
            for url in parser.urls:
                if add_candidate(url):
                    self._metrics["search_candidates"] += 1

        # Listings found on earlier searches stay monitored after falling off
        # the first result page. Only previously accepted observations qualify.
        for url in self.known_listing_urls:
            add_candidate(url)

        index_entries = _sitemap_entries(self._fetch(SITEMAP_URL))
        sitemap_urls = [
            entry["loc"]
            for entry in index_entries
            if "sitemap-v2-listings-part" in entry["loc"]
        ]
        if self.limit_sitemaps is not None:
            sitemap_urls = sitemap_urls[: self.limit_sitemaps]

        for sitemap_url in sitemap_urls:
            if not _is_quintoandar_url(sitemap_url):
                raise ValueError(f"Sitemap fora do domínio QuintoAndar: {sitemap_url}")
            for entry in _sitemap_entries(self._fetch(sitemap_url)):
                url = entry["loc"]
                add_candidate(url, entry.get("lastmod", ""))

        self._metrics["candidate_pages"] = len(candidates)
        self._metrics["truncated"] = len(candidates) > self.max_pages
        target_pages = min(len(candidates), self.max_pages)
        print(f"Coleta iniciada. Páginas de anúncios para consultar: {target_pages}.", flush=True)
        records: list[dict[str, Any]] = []
        attempted = 0
        for entry in candidates:
            if attempted >= self.max_pages:
                break
            attempted += 1
            self._metrics["pages_attempted"] = attempted
            url = entry["loc"]
            try:
                page = self._fetch_listing_with_retry(url)
            except urllib.error.HTTPError as error:
                # A removed ad is expected; access blocks and rate limits stop the run.
                if error.code == 404:
                    self._record_unavailable(url, "pages_not_found")
                    continue
                if error.code in {408, 425} or 500 <= error.code < 600:
                    self._record_page_failure(url, error)
                    continue
                raise
            except CollectionDeadlineExceeded:
                raise
            except (urllib.error.URLError, TimeoutError) as error:
                self._record_page_failure(url, error)
                continue
            self._metrics["pages_fetched"] += 1
            # QuintoAndar can serve its explicit unavailable listing page as HTTP 200.
            if _UNAVAILABLE_LISTING.search(page):
                self._record_unavailable(url, "pages_unavailable")
                continue
            try:
                row = parse_quintoandar_listing(url, page, entry.get("lastmod", ""))
            except (ValueError, TypeError, KeyError, ET.ParseError) as error:
                self._metrics["pages_unparsed"] += 1
                self._record_page_failure(url, error)
                continue
            if not row or row.get("operation") != "rent" or (
                row.get("city") and not is_rm_bh_city(row["city"])
            ):
                self._metrics["pages_unparsed"] += 1
                continue

            records.append(row)
            self._metrics["records_parsed"] = len(records)
            print(
                f"[{attempted}/{target_pages}] Anúncio lido {len(records)}: "
                f"ID {row.get('listing_id') or '?'} | "
                f"{row.get('neighborhood') or 'bairro não informado'}, "
                f"{row.get('city') or 'cidade não informada'} | "
                f"aluguel R$ {row.get('price') or '?'}",
                flush=True,
            )
        print(
            f"Leitura concluída. Páginas tentadas: {attempted}; "
            f"anúncios encontrados: {len(records)}.",
            flush=True,
        )
        return records

    def normalize(self, item: dict[str, Any], observed_at):
        listing, observation = normalize_quintoandar_item(item, observed_at)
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
                self._metrics["geocoding_cache_misses"] = int(self._metrics.get("geocoding_cache_misses", 0)) + 1
            else:
                self._metrics["geocoding_cache_hits"] = int(self._metrics.get("geocoding_cache_hits", 0)) + 1
                listing = replace(
                    listing,
                    latitude=coordinates[0],
                    longitude=coordinates[1],
                    location_precision="neighborhood",
                )
        return listing, observation

    def _record_unavailable(self, url: str, metric: str) -> None:
        self._metrics[metric] += 1
        match = _SOURCE_ID_IN_PATH.search(urlsplit(url).path)
        if match:
            self._missing_source_listing_ids.add(match.group(1))

    def _record_page_failure(self, url: str, error: Exception) -> None:
        self._metrics["pages_failed"] = int(self._metrics.get("pages_failed", 0)) + 1
        samples = self._metrics.setdefault("page_failure_samples", [])
        if len(samples) < 5:
            samples.append({"url": url, "error": f"{type(error).__name__}: {error}"[:300]})
        logger.warning("Falha recuperável ao ler anúncio %s: %s: %s", url, type(error).__name__, error)
