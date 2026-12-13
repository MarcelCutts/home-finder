"""Scraper orchestration — platform-level scraping and coordination."""

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from home_finder.config import Settings
from home_finder.data.location_mappings import resolve_area_outcodes
from home_finder.db import PropertyStorage
from home_finder.logging import get_logger
from home_finder.models import (
    FurnishType,
    PropertyAggregate,
    SourceListing,
)
from home_finder.pipeline.contracts import CollectedListings, ScraperMetrics
from home_finder.pipeline.run_lock import exclusive_runner
from home_finder.scrapers import (
    OnTheMarketScraper,
    OpenRentScraper,
    RightmoveScraper,
    ZooplaScraper,
)
from home_finder.scrapers.base import ScrapeCancelled, ScrapeResult
from home_finder.utils.address import is_outcode
from home_finder.utils.async_tasks import finish_before_cancelling

logger = get_logger(__name__)


async def collect_listings(
    settings: Settings,
    storage: PropertyStorage,
    *,
    max_per_scraper: int | None = None,
    only_scrapers: set[str] | None = None,
    full_scrape: bool = False,
    metrics_out: list[ScraperMetrics] | None = None,
) -> CollectedListings:
    """Retain observations and return selected listings with collection health."""
    criteria = settings.get_search_criteria()
    search_areas = settings.get_search_areas()

    # A known prefix does not prove that earlier collection finished. Continue
    # within the normal page/rate limits so crashes and caps cannot hide later homes.
    known_ids_by_source = None

    logger.info("pipeline_started", phase="scraping")

    retained: dict[str, SourceListing] = {}

    async def retain_observations(properties: list[SourceListing]) -> None:
        # A later area may supply a newer receipt for the same listing.
        await storage.record_search_observations(properties)
        retained.update((prop.unique_id, prop) for prop in properties)

    all_properties, scraper_metrics = await scrape_all_platforms(
        min_price=criteria.min_price,
        max_price=criteria.max_price,
        min_bedrooms=criteria.min_bedrooms,
        max_bedrooms=criteria.max_bedrooms,
        search_areas=search_areas,
        furnish_types=settings.get_furnish_types(),
        min_bathrooms=settings.min_bathrooms,
        include_let_agreed=settings.include_let_agreed,
        max_per_scraper=max_per_scraper,
        known_ids_by_source=known_ids_by_source,
        proxy_url=settings.proxy_url.get_secret_value(),
        only_scrapers=only_scrapers,
        zoopla_max_areas=settings.zoopla_max_areas_per_run,
        metrics_out=metrics_out,
        on_observations=retain_observations,
    )
    if metrics_out is not None and scraper_metrics is not metrics_out:
        metrics_out[:] = scraper_metrics
    # Some adapters return selections without reporting all receipts. Never
    # replay a selection over the newer facts already committed by a callback.
    missing = [prop for prop in all_properties if prop.unique_id not in retained]
    if missing:
        await finish_before_cancelling(retain_observations(missing))
    all_properties = [retained[prop.unique_id] for prop in all_properties]
    logger.info(
        "scraping_summary",
        total_found=len(all_properties),
        by_source=count_by_source(all_properties),
    )

    if not all_properties:
        logger.info("no_properties_found")

    return CollectedListings(all_properties, scraper_metrics)


@exclusive_runner
async def run_scrape_only(
    settings: Settings,
    *,
    max_per_scraper: int | None = None,
    only_scrapers: set[str] | None = None,
) -> None:
    """Run scraping only and print results (no filtering, storage, or notifications).

    Args:
        settings: Application settings.
        max_per_scraper: Maximum properties per scraper (None for unlimited).
        only_scrapers: If set, only run these scrapers (by source value).
    """
    criteria = settings.get_search_criteria()
    search_areas = settings.get_search_areas()

    logger.info("scrape_only_started")
    all_properties, _metrics = await scrape_all_platforms(
        min_price=criteria.min_price,
        max_price=criteria.max_price,
        min_bedrooms=criteria.min_bedrooms,
        max_bedrooms=criteria.max_bedrooms,
        search_areas=search_areas,
        furnish_types=settings.get_furnish_types(),
        min_bathrooms=settings.min_bathrooms,
        include_let_agreed=settings.include_let_agreed,
        max_per_scraper=max_per_scraper,
        proxy_url=settings.proxy_url.get_secret_value(),
        only_scrapers=only_scrapers,
        zoopla_max_areas=settings.zoopla_max_areas_per_run,
    )

    logger.info("scrape_only_complete", count=len(all_properties))

    for prop in all_properties:
        logger.info(
            "scraped_property",
            source=prop.source.value,
            title=prop.title,
            price_pcm=prop.price_pcm,
            bedrooms=prop.bedrooms,
            address=prop.address,
            postcode=prop.postcode,
            url=str(prop.url),
        )


async def scrape_all_platforms(
    *,
    min_price: int,
    max_price: int,
    min_bedrooms: int,
    max_bedrooms: int,
    search_areas: list[str] | None = None,
    furnish_types: tuple[FurnishType, ...] = (),
    min_bathrooms: int = 0,
    include_let_agreed: bool = True,
    max_per_scraper: int | None = None,
    known_ids_by_source: dict[str, set[str]] | None = None,
    proxy_url: str = "",
    only_scrapers: set[str] | None = None,
    zoopla_max_areas: int | None = None,
    metrics_out: list[ScraperMetrics] | None = None,
    on_observations: Callable[[list[SourceListing]], Awaitable[None]] | None = None,
) -> tuple[list[SourceListing], list[ScraperMetrics]]:
    """Scrape all platforms for matching properties.

    Args:
        min_price: Minimum monthly rent.
        max_price: Maximum monthly rent.
        min_bedrooms: Minimum bedrooms.
        max_bedrooms: Maximum bedrooms.
        search_areas: Areas to search (boroughs or outcodes).
        furnish_types: Furnishing types to include.
        min_bathrooms: Minimum number of bathrooms.
        include_let_agreed: Whether to include already-let properties.
        max_per_scraper: Maximum properties per scraper (None for unlimited).
        known_ids_by_source: Known source IDs per platform for early-stop pagination.
        only_scrapers: If set, only run scrapers whose source value is in this set.
        zoopla_max_areas: Max areas for Zoopla scraper (None for unlimited).

    Returns:
        Tuple of (combined list of properties, list of per-scraper metrics).
    """
    areas = list(search_areas or [])
    resolve_area_outcodes(areas)
    if not areas:
        logger.warning("no_search_areas_configured")
        return ([], [])
    # Shuffle so rate-limited scrapers (Zoopla) don't always block the same areas
    random.shuffle(areas)
    scrapers = [
        OpenRentScraper(proxy_url=proxy_url),
        RightmoveScraper(),
        ZooplaScraper(proxy_url=proxy_url, max_areas=zoopla_max_areas),
        OnTheMarketScraper(proxy_url=proxy_url),
    ]
    if only_scrapers:
        scrapers = [s for s in scrapers if s.source.value in only_scrapers]

    all_properties: list[SourceListing] = []
    all_metrics = metrics_out if metrics_out is not None else []

    try:
        for scraper in scrapers:
            scraper_known = (
                known_ids_by_source.get(scraper.source.value) if known_ids_by_source else None
            )
            selected: dict[str, SourceListing] = {}
            observed_ids: set[str] = set()
            metrics = ScraperMetrics(
                scraper_name=scraper.source.value,
                started_at=datetime.now(UTC).isoformat(),
            )
            # Register before any await so cancellation still leaves a snapshot.
            all_metrics.append(metrics)
            t_scraper = time.monotonic()
            scraper_areas = areas
            if scraper.max_areas_per_run is not None:
                scraper_areas = areas[: scraper.max_areas_per_run]
                logger.info(
                    "area_subset_applied",
                    platform=scraper.source.value,
                    total_areas=len(areas),
                    subset_size=len(scraper_areas),
                )

            async def consume(
                result: ScrapeResult,
                area: str,
                *,
                metrics: ScraperMetrics = metrics,
                observed_ids: set[str] = observed_ids,
                selected: dict[str, SourceListing] = selected,
            ) -> None:
                metrics.pages_fetched += result.pages_fetched
                metrics.pages_failed += result.pages_failed
                metrics.parse_errors += result.parse_errors
                if result.failure_reasons:
                    metrics.error_message = ",".join(result.failure_reasons)
                elif result.parse_errors:
                    metrics.error_message = "parse_error"
                elif result.pages_failed:
                    metrics.error_message = "page_error"
                if result.stop_reason != "cancelled":
                    metrics.areas_completed += 1
                observations = result.observations or result.properties
                if is_outcode(area):
                    observations = [
                        p.model_copy(update={"postcode": area.upper()}) if p.postcode is None else p
                        for p in observations
                    ]
                by_id = {p.source_id: p for p in observations}
                observed_ids.update(by_id)
                metrics.properties_found = len(observed_ids)
                for uid in selected:
                    if uid in by_id:
                        selected[uid] = by_id[uid]
                for prop in result.properties:
                    if prop.source_id in selected:
                        continue
                    if max_per_scraper is not None and len(selected) >= max_per_scraper:
                        break
                    selected[prop.source_id] = by_id.get(prop.source_id, prop)
                if on_observations is not None and observations:
                    await on_observations(observations)
                logger.info(
                    "scraping_complete",
                    platform=metrics.scraper_name,
                    area=area,
                    observed=len(observations),
                    selected=len(selected),
                    pages_fetched=result.pages_fetched,
                    pages_failed=result.pages_failed,
                    parse_errors=result.parse_errors,
                    stop_reason=result.stop_reason,
                )

            try:
                for index, area in enumerate(scraper_areas):
                    if max_per_scraper is not None and len(selected) >= max_per_scraper:
                        break
                    if scraper.should_skip_remaining_areas:
                        logger.warning(
                            "skipping_remaining_areas",
                            platform=scraper.source.value,
                            areas_remaining=len(scraper_areas) - index,
                        )
                        break
                    metrics.areas_attempted += 1
                    remaining = (
                        max_per_scraper - len(selected) if max_per_scraper is not None else None
                    )
                    try:
                        result = await scraper.scrape(
                            min_price=min_price,
                            max_price=max_price,
                            min_bedrooms=min_bedrooms,
                            max_bedrooms=max_bedrooms,
                            area=area,
                            furnish_types=furnish_types,
                            min_bathrooms=min_bathrooms,
                            include_let_agreed=include_let_agreed,
                            max_results=remaining,
                            known_source_ids=scraper_known,
                        )
                    except ScrapeCancelled as exc:
                        metrics.error_message = "cancelled"
                        await finish_before_cancelling(consume(exc.result, area))
                        raise
                    except asyncio.CancelledError:
                        metrics.error_message = "cancelled"
                        raise
                    except Exception as exc:
                        # Keep previously received observations; a failed area is
                        # not a zero-result success, and does not erase earlier areas.
                        metrics.error_message = type(exc).__name__
                        logger.error(
                            "scraping_failed",
                            platform=scraper.source.value,
                            area=area,
                            error_type=type(exc).__name__,
                        )
                    else:
                        await finish_before_cancelling(consume(result, area))
                    if index < len(scraper_areas) - 1 and (
                        max_per_scraper is None or len(selected) < max_per_scraper
                    ):
                        await scraper.area_delay()
            except asyncio.CancelledError:
                metrics.error_message = "cancelled"
                raise
            finally:
                metrics.completed_at = datetime.now(UTC).isoformat()
                metrics.duration_seconds = time.monotonic() - t_scraper
                metrics.is_healthy = (
                    metrics.pages_fetched > 0
                    and metrics.pages_failed == 0
                    and metrics.parse_errors == 0
                    and metrics.error_message is None
                )
            all_properties.extend(selected.values())
    finally:

        async def close_scrapers() -> None:
            outcomes = await asyncio.gather(
                *(scraper.close() for scraper in scrapers), return_exceptions=True
            )
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome

        await finish_before_cancelling(close_scrapers())

    return all_properties, all_metrics


def count_by_source(properties: list[SourceListing] | list[PropertyAggregate]) -> dict[str, int]:
    """Count properties by source for diagnostic logging."""
    counts: dict[str, int] = {}
    for p in properties:
        src = p.source.value if isinstance(p, SourceListing) else p.canonical.source.value
        counts[src] = counts.get(src, 0) + 1
    return counts
