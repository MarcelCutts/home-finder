"""Source observations and membership links within the caller's transaction."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import aiosqlite
from pydantic import HttpUrl

from home_finder.db.listing_projection import apply_source_texts, refresh_merged_projections
from home_finder.db.merge_safety import MergeBlockedError, ensure_staging_merge
from home_finder.models import ListingTextEvidence, Property, PropertySource

_INSERT = """
    INSERT INTO source_listings (
        unique_id, source, source_id, url, title, price_pcm, bedrooms, address,
        postcode, latitude, longitude, description, image_url, available_from,
        first_seen, last_seen, merged_id
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(unique_id) DO UPDATE SET
        last_seen = excluded.last_seen,
        merged_id = COALESCE(excluded.merged_id, merged_id)
"""
_REFRESH_DETAILS = """
    , price_pcm = excluded.price_pcm,
      title = excluded.title,
      latitude = COALESCE(excluded.latitude, latitude),
      longitude = COALESCE(excluded.longitude, longitude),
      postcode = COALESCE(excluded.postcode, postcode)
"""


def _source_values(
    prop: Property, now: str, *, canonical: bool
) -> tuple[str | int | float | None, ...]:
    return (
        prop.unique_id,
        prop.source.value,
        prop.source_id,
        str(prop.url),
        prop.title,
        prop.price_pcm,
        prop.bedrooms,
        prop.address,
        prop.postcode,
        prop.latitude,
        prop.longitude,
        prop.description,
        str(prop.image_url) if prop.image_url else None,
        prop.available_from.isoformat() if prop.available_from else None,
        prop.first_seen.isoformat(),
        now,
        prop.unique_id if canonical else None,
    )


async def retain_source_listings(
    conn: aiosqlite.Connection,
    properties: Sequence[Property],
    *,
    canonical: bool = False,
    search_receipt: bool = False,
) -> None:
    """Retain portal fields and source text. Only explicit saves establish ownership."""
    now = datetime.now(UTC).isoformat()
    statement = _INSERT + _REFRESH_DETAILS + ", image_url = excluded.image_url"
    if search_receipt:
        # Unowned search rows can acquire a new slug before their first
        # promotion. Processing checkpoints must not attest to a real quote.
        statement += """, is_backfilled = 0,
            url = CASE WHEN merged_id IS NULL OR is_backfilled THEN excluded.url ELSE url END"""
    await conn.executemany(
        statement,
        [_source_values(prop, now, canonical=canonical) for prop in properties],
    )
    linked = await apply_source_texts(
        conn,
        (
            (prop.unique_id, prop.search_text or ListingTextEvidence(description=prop.description))
            for prop in properties
        ),
    )
    await refresh_merged_projections(
        conn, linked, observed_ids=None if canonical else {prop.unique_id for prop in properties}
    )


async def link_canonical_listing(
    conn: aiosqlite.Connection, prop: Property, *, refresh_details: bool = False
) -> None:
    """Link a processing checkpoint without replacing its search image or receipt text.

    Waiting and dropped rows retain existing quotes. Promotion to assessment
    also saves the enriched address fields. Callers persist all merged text
    together after linking the other sources.
    """
    await conn.execute(
        _INSERT + (_REFRESH_DETAILS if refresh_details else ""),
        _source_values(prop, datetime.now(UTC).isoformat(), canonical=True),
    )


async def link_source_listings_by_url(
    conn: aiosqlite.Connection,
    merged_id: str,
    source_urls: dict[PropertySource, HttpUrl],
    *,
    absorb_pending: bool = False,
) -> None:
    """Link unlinked source_listings to golden record by URL match.

    When in-run dedup merges two new properties, only the canonical
    source_listing gets ``merged_id`` set by the normal upsert.  This
    helper catches the non-canonical sources by matching their URL.
    """
    requested = {(source.value, str(url)) for source, url in source_urls.items()}
    if not requested:
        return
    donors: set[str] = set()
    if absorb_pending:
        for source, url in requested:
            async with conn.execute(
                "SELECT DISTINCT merged_id FROM source_listings "
                "WHERE source = ? AND url = ? AND merged_id IS NOT NULL AND merged_id != ?",
                (source, url, merged_id),
            ) as cur:
                donors.update(row[0] for row in await cur.fetchall())
        if donors:
            await ensure_staging_merge(conn, merged_id, sorted(donors))
            # A same-platform collision can hide one of a donor's source URLs.
            # Refuse that partial group instead of retiring unrepresented work.
            for donor in sorted(donors):
                async with conn.execute(
                    "SELECT source, url FROM source_listings WHERE merged_id = ?", (donor,)
                ) as cur:
                    if any((row[0], row[1]) not in requested for row in await cur.fetchall()):
                        raise MergeBlockedError({donor: ["unrepresented_source_listing"]})
            await conn.executemany(
                "UPDATE source_listings SET merged_id = ? WHERE merged_id = ?",
                [(merged_id, donor) for donor in sorted(donors)],
            )
            await conn.executemany(
                "DELETE FROM properties WHERE unique_id = ?", [(donor,) for donor in sorted(donors)]
            )
    await conn.executemany(
        "UPDATE source_listings SET merged_id = ? "
        "WHERE source = ? AND url = ? AND merged_id IS NULL",
        [(merged_id, source, url) for source, url in sorted(requested)],
    )
