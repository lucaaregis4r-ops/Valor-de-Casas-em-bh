from __future__ import annotations

import argparse
import logging
import os
import signal
import time
from decimal import Decimal
from pathlib import Path

from .collectors.source_01 import QuintoAndarCollector, SEARCH_URLS
from .collectors.real_estate_portals import ChavesNaMaoCollector, ZapCollector
from .database import PostgresDatabase
from .geocoding_cache import NeighborhoodGeocodingCache
from .run_collection import run_collection
from .validation import CollectionValidationPolicy


def main() -> None:
    parser = argparse.ArgumentParser(description="Coleta aluguéis públicos do QuintoAndar para BH e RMBH.")
    parser.add_argument("--max-pages", type=int, default=100)
    parser.add_argument("--delay-seconds", type=float, default=1.0)
    parser.add_argument("--limit-sitemaps", type=int)
    parser.add_argument("--min-records", type=int, default=1)
    parser.add_argument("--max-drop-percent", type=float, default=70.0)
    parser.add_argument("--max-invalid-fraction", type=float, default=0.05)
    parser.add_argument("--max-page-failure-fraction", type=float, default=0.0)
    parser.add_argument("--min-parse-success-fraction", type=float, default=0.8)
    parser.add_argument("--min-monthly-rent", type=Decimal, default=Decimal("100"))
    parser.add_argument("--max-monthly-rent", type=Decimal, default=Decimal("100000"))
    parser.add_argument("--max-duration-seconds", type=float, default=14400)
    parser.add_argument(
        "--portal-delay-seconds",
        type=float,
        default=float(os.environ.get("PORTAL_DELAY_SECONDS", "1")),
    )
    parser.add_argument(
        "--portal-max-duration-seconds",
        type=float,
        default=float(os.environ.get("PORTAL_MAX_DURATION_SECONDS", "1800")),
    )
    parser.add_argument(
        "--portal-min-records",
        type=int,
        default=int(os.environ.get("PORTAL_MIN_RECORDS", "5")),
    )
    parser.add_argument("--skip-additional-portals", action="store_true")
    parser.add_argument(
        "--allow-truncated-initial",
        action="store_true",
        help="Aceita uma amostra parcial somente quando ainda não existe coleta válida.",
    )
    parser.add_argument(
        "--geocoding-cache",
        type=Path,
        default=Path(os.environ.get("GEOCODING_CACHE_PATH", "data/geocoding_cache.json")),
    )
    args = parser.parse_args()

    geocoding_cache = NeighborhoodGeocodingCache(args.geocoding_cache)
    if geocoding_cache.load_warning:
        logging.warning("Cache de geocodificação ignorado: %s", geocoding_cache.load_warning)
    portal_summaries = []
    portal_coordinate_rows = []
    collection_started = time.monotonic()
    with PostgresDatabase.from_env() as database:
        collector = QuintoAndarCollector(
            max_pages=args.max_pages,
            delay_seconds=args.delay_seconds,
            limit_sitemaps=args.limit_sitemaps,
            max_duration_seconds=args.max_duration_seconds,
            geocoding_cache=geocoding_cache,
            search_urls=SEARCH_URLS,
            known_listing_urls=database.known_available_listing_urls(QuintoAndarCollector.source),
        )
        summary = run_collection(
            collector,
            database,
            policy=CollectionValidationPolicy(
                min_records=args.min_records,
                max_drop_percent=args.max_drop_percent,
                max_invalid_fraction=args.max_invalid_fraction,
                max_page_failure_fraction=args.max_page_failure_fraction,
                min_parse_success_fraction=args.min_parse_success_fraction,
                min_monthly_rent=args.min_monthly_rent,
                max_monthly_rent=args.max_monthly_rent,
                max_duration_seconds=args.max_duration_seconds,
                allow_truncated_initial=args.allow_truncated_initial,
            ),
        )
        cache_entries_updated = geocoding_cache.update_from(collector.source_coordinate_rows)
        if cache_entries_updated:
            try:
                geocoding_cache.save()
            except OSError as error:
                logging.warning("Coleta salva, mas o cache de geocodificação não foi atualizado: %s", error)
        if not args.skip_additional_portals:
            portal_types = (ZapCollector, ChavesNaMaoCollector)
            for index, portal_type in enumerate(portal_types):
                remaining_seconds = args.max_duration_seconds - (time.monotonic() - collection_started)
                duration_budget = min(
                    args.portal_max_duration_seconds,
                    remaining_seconds / (len(portal_types) - index),
                )
                if duration_budget < 30:
                    logging.warning("Sem tempo suficiente para consultar %s nesta execução.", portal_type.source)
                    continue
                portal = portal_type(
                    delay_seconds=args.portal_delay_seconds,
                    max_duration_seconds=duration_budget,
                    known_listing_urls=database.known_available_listing_urls(portal_type.source),
                    geocoding_cache=geocoding_cache,
                )
                try:
                    portal_summary = run_collection(
                        portal,
                        database,
                        policy=CollectionValidationPolicy(
                            min_records=args.portal_min_records,
                            max_drop_percent=args.max_drop_percent,
                            max_invalid_fraction=max(args.max_invalid_fraction, 0.10),
                            max_page_failure_fraction=max(args.max_page_failure_fraction, 0.10),
                            min_parse_success_fraction=min(args.min_parse_success_fraction, 0.75),
                            min_monthly_rent=args.min_monthly_rent,
                            max_monthly_rent=args.max_monthly_rent,
                            max_duration_seconds=duration_budget,
                        ),
                    )
                    portal_summaries.append((portal_type.source, portal_summary, portal.metrics))
                    portal_coordinate_rows.extend(portal.source_coordinate_rows)
                except Exception:
                    logging.exception("Coleta complementar falhou para %s; mantendo o último lote válido.", portal_type.source)
            if portal_coordinate_rows:
                cache_entries_updated = geocoding_cache.update_from(portal_coordinate_rows)
                if cache_entries_updated:
                    try:
                        geocoding_cache.save()
                    except OSError as error:
                        logging.warning("Coletas salvas, mas o cache geográfico não foi atualizado: %s", error)
    print(
        f"Coleta QuintoAndar concluída: {summary.records_found} registros, "
        f"{summary.records_new} novos, {summary.records_updated} já conhecidos, "
        f"{summary.records_missing} retirados; "
        f"{collector.metrics.get('geocoding_cache_hits', 0)} coordenadas recuperadas do cache."
    )
    for source, portal_summary, metrics in portal_summaries:
        print(
            f"Coleta {source} concluída: {portal_summary.records_found} registros, "
            f"{portal_summary.records_new} novos, {portal_summary.records_updated} atualizados, "
            f"{portal_summary.records_missing} retirados; "
            f"{metrics.get('search_candidates', 0)} encontrados na busca pública."
        )


def _handle_shutdown(signum, _frame) -> None:
    raise InterruptedError(f"coleta interrompida ({signal.Signals(signum).name})")


if __name__ == "__main__":
    for shutdown_signal in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(shutdown_signal, _handle_shutdown)
    main()
