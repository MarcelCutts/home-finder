"""Persist listing text and rebuild merged projections within the caller's transaction."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import aiosqlite
from pydantic import HttpUrl, ValidationError

from home_finder.db.sql import id_batches
from home_finder.models import ListingTextEvidence, MergedProperty, PropertySource
from home_finder.models.listing_text import merge_listing_text


def decode_source_text(value: str | None) -> dict[PropertySource, ListingTextEvidence]:
    if not value:
        return {}
    return {
        PropertySource(source): ListingTextEvidence.model_validate(evidence)
        for source, evidence in json.loads(value).items()
    }


def text_from_property_row(
    row: Mapping[str, Any] | aiosqlite.Row,
) -> dict[PropertySource, ListingTextEvidence]:
    """Recover saved evidence and undated legacy fields without inventing dates."""
    result = decode_source_text(row["source_text_json"])
    descriptions = json.loads(row["descriptions_json"] or "{}")
    if row["description"] and row["source"] not in descriptions:
        descriptions[row["source"]] = row["description"]
    for source, description in descriptions.items():
        key = PropertySource(source)
        result[key] = merge_listing_text(
            result.get(key, ListingTextEvidence()), ListingTextEvidence(description=description)
        )
    return result


def text_from_source_row(row: aiosqlite.Row) -> ListingTextEvidence:
    evidence = (
        ListingTextEvidence.model_validate_json(row["text_json"])
        if row["text_json"]
        else ListingTextEvidence()
    )
    return merge_listing_text(evidence, ListingTextEvidence(description=row["description"]))


async def apply_source_texts(
    conn: aiosqlite.Connection, observations: Iterable[tuple[str, ListingTextEvidence]]
) -> set[str]:
    """Merge receipts in arrival order and return the affected canonical IDs."""
    by_id: dict[str, list[ListingTextEvidence]] = {}
    for uid, incoming in observations:
        by_id.setdefault(uid, []).append(incoming)

    linked: set[str] = set()
    for placeholders, batch in id_batches(by_id):
        async with conn.execute(
            f"""SELECT unique_id, description, text_json, merged_id FROM source_listings
                WHERE unique_id IN ({placeholders})""",
            batch,
        ) as cursor:
            rows = await cursor.fetchall()

        updates = []
        for row in rows:
            uid = row["unique_id"]
            result = text_from_source_row(row)
            for evidence in by_id[uid]:
                result = merge_listing_text(result, evidence)
            encoded = result.model_dump_json()
            if encoded != row["text_json"] or result.description != row["description"]:
                updates.append((result.description, encoded, uid))
            if row["merged_id"]:
                linked.add(row["merged_id"])
        if updates:
            await conn.executemany(
                "UPDATE source_listings SET description = ?, text_json = ? WHERE unique_id = ?",
                updates,
            )
    return linked


def _project_text(
    row: aiosqlite.Row,
    sources: list[aiosqlite.Row],
    incoming: dict[PropertySource, ListingTextEvidence] | None,
) -> tuple[str | None, str | None, str, str]:
    """Keep richer evidence and explicit corrections when rebuilding a home."""
    result = text_from_property_row(row)
    for source, evidence in (incoming or {}).items():
        result[source] = merge_listing_text(result.get(source, ListingTextEvidence()), evidence)
    for source_row in sources:
        source = PropertySource(source_row["source"])
        result[source] = merge_listing_text(
            result.get(source, ListingTextEvidence()), text_from_source_row(source_row)
        )
    descriptions = {
        source.value: value.description
        for source, value in result.items()
        if value.description is not None
    }
    canonical = result.get(PropertySource(row["source"]), ListingTextEvidence())
    return (
        canonical.description if canonical.description is not None else row["description"],
        json.dumps(descriptions, ensure_ascii=False) if descriptions else None,
        json.dumps(
            {source.value: value.model_dump(mode="json") for source, value in result.items()},
            ensure_ascii=False,
        ),
        row["unique_id"],
    )


@dataclass(frozen=True, slots=True)
class SourceMembership:
    """Portal names and URLs can predate a link to a specific listing ID."""

    sources: tuple[str, ...]
    urls: dict[str, str]
    valid: bool = True

    @classmethod
    def from_row(cls, home: aiosqlite.Row) -> SourceMembership:
        canonical = home["source"]
        urls = {canonical: home["url"]}
        try:
            names = json.loads(home["sources"] or "[]")
            saved = json.loads(home["source_urls"] or "{}")
            if isinstance(names, list) and isinstance(saved, dict):
                platforms = (PropertySource(name).value for name in [canonical, *names, *saved])
                valid = True
                for source, url in saved.items():
                    try:
                        HttpUrl(url)
                    except ValidationError:
                        # The declaration remains evidence, but it is not a link
                        # and cannot authorize a destructive membership change.
                        valid = False
                    else:
                        urls[source] = url
                return cls(tuple(dict.fromkeys(platforms)), urls, valid=valid)
        except (TypeError, ValueError):
            pass
        # Unknown declarations must never grant permission to retire a row.
        return cls((canonical,), urls, valid=False)

    def represented_by(self, listings: Sequence[aiosqlite.Row]) -> bool:
        """Can these provider rows account for all the projected evidence?"""
        return (
            self.valid
            and set(self.sources) <= {r["source"] for r in listings}
            and self.urls.items() <= {(r["source"], r["url"]) for r in listings}
        )

    def with_listings(self, listings: Sequence[aiosqlite.Row]) -> SourceMembership:
        """Overlay current links while retaining portals with no linked row yet."""
        sources = dict.fromkeys(self.sources)
        urls = self.urls.copy()
        valid = self.valid
        for listing in listings:
            source = listing["source"]
            sources[source] = None
            try:
                HttpUrl(listing["url"])
            except ValidationError:
                valid = False
            else:
                urls[source] = listing["url"]
        return SourceMembership(tuple(sources), urls, valid)


def projected_price_range(
    home: aiosqlite.Row,
    members: Sequence[aiosqlite.Row],
    selected_price: int,
    *,
    declared: SourceMembership | None = None,
) -> tuple[int, int]:
    """Include the selected price even if a newer quote differs from a cross-platform pick."""
    # Migration 004 copied the anchor price into secondary rows. Only real
    # quotes can account for a legacy extreme, even when every URL is linked.
    observed = [member for member in members if not member["is_backfilled"]]
    prices = [selected_price, *(member["price_pcm"] for member in observed)]
    if not (declared or SourceMembership.from_row(home)).represented_by(observed):
        prices.extend(home[k] for k in ("min_price", "max_price") if home[k] is not None)
    return min(prices), max(prices)


async def refresh_merged_projections(
    conn: aiosqlite.Connection,
    unique_ids: Iterable[str],
    *,
    incoming: Mapping[str, dict[PropertySource, ListingTextEvidence]] | None = None,
    observed_ids: set[str] | None = None,
) -> None:
    """Rebuild affected projections from the full membership, including unobserved sources."""
    for placeholders, batch in id_batches(unique_ids):
        async with conn.execute(
            f"""SELECT unique_id, source, url, description, descriptions_json, source_text_json,
                       sources, source_urls, price_pcm, min_price, max_price
                FROM properties WHERE unique_id IN ({placeholders})""",
            batch,
        ) as cursor:
            homes = await cursor.fetchall()
        async with conn.execute(
            f"""SELECT merged_id, unique_id, source, url, price_pcm, is_backfilled,
                       description, text_json
                FROM source_listings
                WHERE merged_id IN ({placeholders}) ORDER BY merged_id, last_seen, unique_id""",
            batch,
        ) as cursor:
            sources: dict[str, list[aiosqlite.Row]] = {}
            for row in await cursor.fetchall():
                sources.setdefault(row["merged_id"], []).append(row)
        updates = []
        ranges = []
        for home in homes:
            uid = home["unique_id"]
            members = sources.get(uid, [])
            projected = _project_text(home, members, incoming.get(uid) if incoming else None)
            if projected[:3] != (
                home["description"],
                home["descriptions_json"],
                home["source_text_json"],
            ):
                updates.append(projected)
            # Either portal can converge on the selected rent without a revision.
            if observed_ids and any(m["unique_id"] in observed_ids for m in members):
                bounds = projected_price_range(home, members, home["price_pcm"])
                if bounds != (home["min_price"], home["max_price"]):
                    ranges.append((*bounds, uid))
        if updates:
            await conn.executemany(
                """UPDATE properties SET description = ?, descriptions_json = ?,
                   source_text_json = ?
                   WHERE unique_id = ?""",
                updates,
            )
        if ranges:
            await conn.executemany(
                "UPDATE properties SET min_price=?, max_price=? WHERE unique_id=?", ranges
            )


async def persist_merged_text(
    conn: aiosqlite.Connection, merged: MergedProperty, *, unique_id: str | None = None
) -> None:
    """Write each source's text to matching rows, then rebuild its projection.

    Never invent the non-canonical provider ID or move another home's rows.
    Missing source rows retain the evidence in the canonical projection until
    a matching provider row is available.
    """
    canonical_id = unique_id or merged.unique_id
    incoming = merged.text_by_source
    observations = []
    for source, evidence in incoming.items():
        url = merged.source_urls.get(source)
        if url is None:
            continue
        cursor = await conn.execute(
            "SELECT unique_id FROM source_listings WHERE source = ? AND url = ? "
            "AND (merged_id = ? OR merged_id IS NULL)",
            (source.value, str(url), canonical_id),
        )
        for row in await cursor.fetchall():
            observations.append((row["unique_id"], evidence))
    await apply_source_texts(conn, observations)
    await refresh_merged_projections(conn, [canonical_id], incoming={canonical_id: incoming})
