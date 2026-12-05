import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from urllib.error import HTTPError

from pipeline.collectors.source_01 import QuintoAndarCollector, SITEMAP_URL
from pipeline.models import CollectionStatus
from pipeline.run_collection import run_collection
from pipeline.database import PostgresDatabase
from db_support import SQLiteConnectionAdapter


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "quintoandar"
LISTING_URL = (
    "https://www.quintoandar.com.br/imovel/895532233/alugar/"
    "apartamento-2-quartos-prado-belo-horizonte"
)


def fixture_fetch(url):
    if url == SITEMAP_URL:
        return (FIXTURE_DIR / "sitemap_index.xml").read_text(encoding="utf-8")
    if url.endswith("sitemap-v2-listings-part-1.xml"):
        return (FIXTURE_DIR / "sitemap_listings.xml").read_text(encoding="utf-8")
    if url.rstrip("/") == LISTING_URL:
        return (FIXTURE_DIR / "listing_prado.html").read_text(encoding="utf-8")
    raise AssertionError(f"requisição inesperada: {url}")


class QuintoAndarCollectorTests(unittest.TestCase):
    def test_search_discovery_deduplicates_ids_and_keeps_previously_known_urls(self):
        search = "https://www.quintoandar.com.br/alugar/imovel/belo-horizonte-mg-brasil"
        new_url = LISTING_URL.replace("895532233", "895532234")
        known_url = LISTING_URL.replace("895532233", "895532235")
        calls = []
        listing = (FIXTURE_DIR / "listing_prado.html").read_text(encoding="utf-8")

        def fetch(url):
            calls.append(url)
            if url == search:
                return (f'<a href="{new_url}?search_id=abc">novo</a>'
                        f'<a href="{new_url}?search_id=outra">repetido</a>'
                        '<a href="https://quintoandar.com.br.example.test/imovel/999/alugar/casa-belo-horizonte">externo</a>')
            if url in (new_url, known_url):
                return listing.replace("895532233", url.split("/imovel/")[1].split("/")[0])
            return fixture_fetch(url)

        collector = QuintoAndarCollector(
            delay_seconds=0, fetch_text=fetch, search_urls=(search,),
            known_listing_urls=(known_url, new_url),
        )
        with redirect_stdout(StringIO()):
            records = collector.collect()

        self.assertEqual({row["listing_id"] for row in records}, {"895532233", "895532234", "895532235"})
        self.assertEqual(calls.count(new_url), 1)
        self.assertEqual(calls.count(known_url), 1)
        self.assertEqual(collector.metrics["search_candidates"], 1)
        self.assertEqual(collector.metrics["candidate_pages"], 3)

    def test_search_temporary_failure_is_reported_and_keeps_sitemap_results(self):
        search = "https://www.quintoandar.com.br/alugar/imovel/belo-horizonte-mg-brasil"

        def fetch(url):
            if url == search:
                raise HTTPError(url, 503, "temporariamente indisponível", None, None)
            return fixture_fetch(url)

        collector = QuintoAndarCollector(delay_seconds=0, fetch_text=fetch, search_urls=(search,))
        with redirect_stdout(StringIO()):
            records = collector.collect()
        self.assertEqual(len(records), 1)
        self.assertEqual(collector.metrics["search_pages_failed"], 1)

    def test_ignores_sitemap_entries_named_after_rmbh_cities_outside_the_region(self):
        outside = (
            "https://www.quintoandar.com.br/imovel/895505063/alugar/"
            "apartamento-2-quartos-jardim-sabara-porto-alegre"
        )

        def fetch(url):
            if url.endswith("sitemap-v2-listings-part-1.xml"):
                return f"<urlset><url><loc>{LISTING_URL}</loc></url><url><loc>{outside}</loc></url></urlset>"
            return fixture_fetch(url)

        collector = QuintoAndarCollector(delay_seconds=0, fetch_text=fetch)
        with redirect_stdout(StringIO()):
            records = collector.collect()

        self.assertEqual(len(records), 1)
        self.assertEqual(collector.metrics["candidate_pages"], 1)

    def test_explicitly_unavailable_http_200_is_excluded_from_parse_rate(self):
        unavailable = LISTING_URL.replace("895532233", "895532234")

        def fetch(url):
            if url.endswith("sitemap-v2-listings-part-1.xml"):
                return f"<urlset><url><loc>{LISTING_URL}</loc></url><url><loc>{unavailable}</loc></url></urlset>"
            if url == unavailable:
                return '<caption class="UnavailableWrapper_unavailableWrapper__FrmQU"><p><span>Esse imóvel está indisponível :(</span></p></caption>'
            return fixture_fetch(url)

        collector = QuintoAndarCollector(delay_seconds=0, fetch_text=fetch)
        database = PostgresDatabase(SQLiteConnectionAdapter())
        self.addCleanup(database.close)
        with redirect_stdout(StringIO()):
            run_collection(collector, database)

        metrics = database.get_collection_run(1).metrics
        self.assertEqual(metrics["pages_unavailable"], 1)
        self.assertEqual(metrics["pages_unparsed"], 0)
        self.assertEqual(metrics["page_parse_success_fraction"], 1.0)
        self.assertEqual(collector.missing_source_listing_ids, ("895532234",))

    def test_collects_and_normalizes_public_structured_listing(self):
        collector = QuintoAndarCollector(delay_seconds=0, fetch_text=fixture_fetch)
        output = StringIO()
        with redirect_stdout(output):
            records = collector.collect()

        self.assertEqual(len(records), 1)
        self.assertIn("Páginas de anúncios para consultar: 1", output.getvalue())
        self.assertIn("[1/1] Anúncio lido 1: ID 895532233", output.getvalue())
        self.assertIn("Prado, Belo Horizonte", output.getvalue())
        self.assertIn("Páginas tentadas: 1; anúncios encontrados: 1", output.getvalue())
        self.assertEqual(records[0]["listing_id"], "895532233")
        self.assertEqual(records[0]["title"], "Apartamento de 2 quartos no Prado")
        self.assertEqual(records[0]["property_type"], "apartment")

        observed_at = datetime(2026, 10, 6, tzinfo=timezone.utc)
        listing, observation = collector.normalize(records[0], observed_at)
        self.assertEqual(listing.identity_key, "source_id:895532233")
        self.assertNotIn("utm_source", listing.canonical_url)
        self.assertEqual(listing.neighborhood, "Prado")
        self.assertEqual(listing.city, "Belo Horizonte")
        self.assertEqual(listing.latitude, -19.9302)
        self.assertEqual(listing.area_m2, 60)
        self.assertEqual(listing.bedrooms, 2)
        self.assertEqual(listing.parking_spaces, 1)
        self.assertEqual(observation.rent_price, 1800)
        self.assertEqual(observation.condo_fee, 250)
        self.assertEqual(observation.total_price, 2050)
        self.assertEqual(observation.price_m2, 30)
        self.assertEqual(observation.observed_at, observed_at)

    def test_one_temporary_listing_error_does_not_discard_other_pages(self):
        failed_url = (
            "https://www.quintoandar.com.br/imovel/895532234/alugar/"
            "apartamento-2-quartos-prado-belo-horizonte"
        )
        index = """<sitemapindex><sitemap><loc>https://www.quintoandar.com.br/sitemap-v2-listings-part-1.xml</loc></sitemap></sitemapindex>"""
        sitemap = f"""<urlset><url><loc>{LISTING_URL}</loc></url><url><loc>{failed_url}</loc></url></urlset>"""

        def partial_fetch(url):
            if url == SITEMAP_URL:
                return index
            if url.endswith("sitemap-v2-listings-part-1.xml"):
                return sitemap
            if url.rstrip("/") == LISTING_URL:
                return (FIXTURE_DIR / "listing_prado.html").read_text(encoding="utf-8")
            if url.rstrip("/") == failed_url:
                raise HTTPError(url, 503, "temporariamente indisponível", None, None)
            raise AssertionError(f"requisição inesperada: {url}")

        collector = QuintoAndarCollector(delay_seconds=0, fetch_text=partial_fetch)
        records = collector.collect()

        self.assertEqual(len(records), 1)
        self.assertEqual(collector.metrics["pages_attempted"], 2)
        self.assertEqual(collector.metrics["pages_failed"], 1)
        self.assertEqual(collector.metrics["records_parsed"], 1)

    def test_transient_listing_error_is_retried_once(self):
        attempts = []

        def fetch(url):
            if url == LISTING_URL:
                attempts.append(url)
                if len(attempts) == 1:
                    raise HTTPError(url, 503, "temporariamente indisponível", None, None)
            return fixture_fetch(url)

        collector = QuintoAndarCollector(delay_seconds=0, fetch_text=fetch)
        with redirect_stdout(StringIO()):
            records = collector.collect()
        self.assertEqual(len(records), 1)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(collector.metrics["pages_retried"], 1)
        self.assertEqual(collector.metrics["pages_failed"], 0)

    def test_two_runs_keep_one_listing_and_add_two_observations(self):
        collector = QuintoAndarCollector(delay_seconds=0, fetch_text=fixture_fetch)
        database = PostgresDatabase(SQLiteConnectionAdapter())
        self.addCleanup(database.close)
        first_seen = datetime(2026, 10, 6, tzinfo=timezone.utc)

        first = run_collection(collector, database, observed_at=first_seen)
        second = run_collection(collector, database, observed_at=first_seen + timedelta(days=1))

        self.assertEqual(first.records_new, 1)
        self.assertEqual(second.records_updated, 1)
        connection = database.connection.connection
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM listings").fetchone()[0], 1)
        listing_id = connection.execute("SELECT id FROM listings").fetchone()[0]
        self.assertEqual(len(database.list_observations(listing_id)), 2)
        self.assertEqual(database.get_collection_run(1).status, CollectionStatus.SUCCESS)
        self.assertEqual(database.get_collection_run(2).status, CollectionStatus.SUCCESS)


if __name__ == "__main__":
    unittest.main()
