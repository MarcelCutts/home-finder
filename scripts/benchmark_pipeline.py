"""Measure synthetic pipeline work with no external services or owner data.

Run with 'uv run python scripts/benchmark_pipeline.py' after installing dev extras.
One traced warmup records query counts. Report medians of five untraced operations.
"""

import asyncio
import logging
import os
import platform
import random
import sqlite3
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import chdir
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import TypeVar
from unittest.mock import patch

import pytest_socket
from pydantic import HttpUrl

from home_finder.config import Settings
from home_finder.db import PropertyStorage
from home_finder.logging import configure_logging
from home_finder.models import ListingTextEvidence, MergedProperty, Property, PropertySource
from home_finder.pipeline.candidates import prepare_candidates
from home_finder.pipeline.contracts import CandidateBatch
from home_finder.scrapers.base import ScrapeResult
from home_finder.utils.image_hash import count_gallery_hash_matches

Result = TypeVar("Result")


async def measure(
    db: PropertyStorage,
    label: str,
    operation: Callable[[], Awaitable[Result]],
    check: Callable[[Result], None],
) -> None:
    counts: Counter[str] = Counter()

    def trace(statement: str) -> None:
        sql = " ".join(statement.lower().split())
        counts[sql.partition(" ")[0]] += 1
        if "from property_images" in sql:
            counts["image reads"] += 1

    conn = await db._get_connection()
    await conn.set_trace_callback(trace)
    try:
        check(await operation())
    finally:
        # sqlite3 disables tracing with None. The aiosqlite annotation omits it.
        await conn.set_trace_callback(None)  # type: ignore[arg-type]
    times = []
    for _ in range(5):
        start = perf_counter()
        result = await operation()
        times.append(1000 * (perf_counter() - start))
        check(result)
    print(
        f"{label:<28} {median(times):8.2f} ms    {counts['commit']:4} commits"
        f"    {counts['select']:4} reads    {counts['image reads']:4} image reads"
    )


def make_listing(i: int) -> Property:
    text = ListingTextEvidence.observed(
        observed_at=datetime.now(UTC), description="Sunny flat", origin="search"
    )
    return Property(
        source=PropertySource.OPENRENT,
        source_id=str(i),
        url=HttpUrl(f"https://example.org/{i}"),
        title=f"Home {i}",
        address=f"{i} Test Road",
        postcode="E8 3RH",
        price_pcm=1850,
        bedrooms=2,
        description=text.description,
        search_text=text,
    )


async def measure_storage(directory: str) -> None:
    path = str(Path(directory) / "benchmark.db")
    settings = Settings(
        database_path=path,
        min_price=1450,
        max_price=2500,
        min_bedrooms=1,
        max_bedrooms=2,
        search_areas="E8",
        enable_quality_filter=False,
        enable_image_hash_matching=False,
    )
    homes = [make_listing(i) for i in range(500)]
    async with PropertyStorage(path) as db:
        for home in homes:
            await db.save_property(home)
        async with db._transaction() as conn:
            await conn.executemany(
                """INSERT INTO property_images (property_unique_id, source, url, image_type)
                   VALUES (?, 'openrent', ?, 'gallery')""",
                [
                    (p.unique_id, f"https://example.org/{p.source_id}/{i}.jpg")
                    for p in homes
                    for i in range(5)
                ],
            )
        observed = homes[:200]

        def check_collection(batch: CandidateBatch) -> None:
            assert batch.progress.observed_listing_count == len(observed)
            assert batch.progress.criteria_passed_count == len(observed)
            assert batch.progress.new_listing_count == 0

        async def collect() -> CandidateBatch:
            return await prepare_candidates(settings, db, only_scrapers={"openrent"})

        result = ScrapeResult(pages_fetched=10, properties=observed, observations=observed)
        with patch("home_finder.pipeline.collection.OpenRentScraper.scrape", return_value=result):
            await measure(db, "Collect 200 known listings", collect, check_collection)

        def check_homes(merged: list[MergedProperty]) -> None:
            assert len(merged) == 500 and all(len(p.images) == 5 for p in merged)

        await measure(db, "Read 500 anchors", db.get_recent_properties_for_dedup, check_homes)
        async with db._transaction() as conn:
            await conn.execute("UPDATE properties SET notification_status='pending_analysis'")
        await measure(
            db, "Read 500 pending", db.processing.get_pending_analysis_properties, check_homes
        )

        async def limited() -> tuple[int, list[MergedProperty]]:
            # The previous runner loaded all pending homes before applying its cap.
            if not hasattr(db.processing, "pending_analysis_batch"):
                queue = await db.processing.get_pending_analysis_properties()
                return len(queue), queue[:75]
            batch = await db.processing.pending_analysis_batch(limit=75)
            return batch.total, batch.properties

        def check_limit(result: tuple[int, list[MergedProperty]]) -> None:
            total, selected = result
            assert total == 500 and len(selected) == 75
            assert all(len(p.images) == 5 for p in selected)

        await measure(db, "Admit 75 of 500 pending", limited, check_limit)


def measure_matching() -> None:
    rng = random.Random(42)

    def gallery() -> list[str]:
        return [f"{rng.getrandbits(64):016x}" for _ in range(20)]

    pairs = [(gallery(), gallery()) for _ in range(100)]
    for label, data, expected in (
        ("unrelated", pairs, 0),
        ("mixed", [(a, b[:10] + a[:10][::-1]) for a, b in pairs], 10),
        ("identical", [(a, a) for a, _ in pairs], 20),
    ):
        times = []
        for _ in range(5):
            start = perf_counter()
            matches = [count_gallery_hash_matches(a, b) for a, b in data]
            times.append((perf_counter() - start) * 1000)
            assert matches == [expected] * 100
        print(f"100 {label:<9} gallery pairs   {median(times):8.2f} ms")


if __name__ == "__main__":
    configure_logging(level=logging.ERROR)
    print(f"Python {platform.python_version()}    SQLite {sqlite3.sqlite_version}")
    pytest_socket.disable_socket(allow_unix_socket=True)
    # Keep relative paths, the settings file and environment independent of the checkout.
    with TemporaryDirectory() as directory, chdir(directory), patch.dict(os.environ, clear=True):
        asyncio.run(measure_storage(directory))
    measure_matching()
