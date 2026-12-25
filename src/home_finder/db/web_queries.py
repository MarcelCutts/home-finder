"""Web dashboard query service — read-only queries for the web UI."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import TYPE_CHECKING, Any, cast

import aiosqlite
from pydantic import HttpUrl, ValidationError

from home_finder.data.location_mappings import resolve_area_outcodes
from home_finder.db.image_ops import load_property_images
from home_finder.db.listing_projection import text_from_property_row
from home_finder.db.row_mappers import (
    PropertyDetailItem,
    PropertyListItem,
    parse_json_fields,
)
from home_finder.db.sql import PROPERTY_OUTCODE_SQL
from home_finder.logging import get_logger
from home_finder.models import PropertyLowlight, PropertyQualityAnalysis
from home_finder.models.notifications import NotificationDecision
from home_finder.models.quality import OUTDOOR_SPACE_FLAGS
from home_finder.utils.listing_facts import supported_band
from home_finder.web.filters import ADDED_OPTIONS, page_count

if TYPE_CHECKING:
    from home_finder.web.filters import PropertyFilter

logger = get_logger(__name__)

# ── Shared SQL fragments for card-format queries ──────────────────────


def _read_assessment(raw: str, rating: int) -> PropertyQualityAnalysis | None:
    """Apply the same historical repairs and strict rating gate on every dashboard path."""
    try:
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or type(data.get("overall_rating")) is not int
            or data["overall_rating"] != rating
            or data.get("analysis_failure") is not None
        ):
            return None
        return PropertyQualityAnalysis.model_validate(data)
    except (ValueError, TypeError, RecursionError):
        return None


def _dashboard_fields(raw: str, rating: int) -> str | None:
    """Only keep fields used in SQL. Never rewrite a historical assessment on read."""
    analysis = _read_assessment(raw, rating)
    if analysis is None:
        return None
    return analysis.model_dump_json(
        include={
            "listing_extraction": {"property_type", "pets_allowed", "broadband_type"},
            "light_space": {"natural_light", "floor_level"},
            "flooring_noise": {"building_construction", "hosting_noise_risk"},
            "bedroom": {"office_separation"},
            "space": {"hosting_layout", "living_room_sqm", "total_area_sqm"},
            "kitchen": {"hob_type"},
            "value": {"rating", "quality_adjusted_rating"},
            "outdoor_space": True,
            "highlights": True,
            "lowlights": True,
            "one_line": True,
        }
    )


def _usable_url(value: str) -> bool:
    try:
        HttpUrl(value)
    except ValidationError:
        return False
    return True


async def register_dashboard_functions(conn: aiosqlite.Connection) -> None:
    # Cache only within this connection. The raw document and rating form the
    # key, so edits or a rollback cannot leave stale fields behind.
    cached = lru_cache(maxsize=2048)(_dashboard_fields)

    def fields(raw: str, rating: int) -> str | None:
        # Keep unusually large historical documents out of the cache.
        if not isinstance(raw, str):
            return None
        return cached(raw, rating) if len(raw) <= 16384 else _dashboard_fields(raw, rating)

    await conn.create_function("dashboard_fields", 2, fields, deterministic=True)
    await conn.create_function("usable_url", 1, _usable_url, deterministic=True)


_FIELDS_SQL = """(CASE WHEN q.fit_score IS NOT NULL AND q.overall_rating BETWEEN 1 AND 5
    THEN dashboard_fields(q.analysis_json, q.overall_rating) END)"""
_ASSESSED_SQL = f"({_FIELDS_SQL} IS NOT NULL)"


def _assessment_field(path: str) -> str:
    """Only callers supply paths. All filter values are bound separately."""
    return f"json_extract({_FIELDS_SQL}, '$.{path}')"


_VALUE_RATING_SQL = f"""COALESCE(
    {_assessment_field("value.quality_adjusted_rating")},
    {_assessment_field("value.rating")})"""

# Old denormalized zeros mean all type flags were false, which also represented
# unknown. Derive filters from retained evidence without relabelling historical JSON.
_OUTDOOR_POSITIVE_SQL = " OR ".join(
    f"{_assessment_field('outdoor_space.' + name)} = 1" for name in OUTDOOR_SPACE_FLAGS
)
_OUTDOOR_AVAILABILITY_SQL = f"""(CASE
    WHEN {_OUTDOOR_POSITIVE_SQL}
        OR {_assessment_field("outdoor_space.availability")} = 'yes' THEN 'yes'
    WHEN {_assessment_field("outdoor_space.availability")} = 'no' THEN 'no'
    ELSE 'unknown' END)"""

_CARD_COLUMNS = f"""
    p.*, q.overall_rating as quality_rating,
    {_ASSESSED_SQL} as is_assessed,
    q.reanalysis_requested_at,
    q.condition_concerns as quality_concerns,
    q.concern_severity as quality_severity,
    q.analysis_json,
    d.state as discovery_state, d.reason as discovery_reason, d.selection_json,
    (SELECT pi.url FROM property_images pi
     WHERE pi.property_unique_id = p.unique_id
     AND pi.image_type = 'gallery' AND usable_url(pi.url)
     AND LOWER(pi.url) NOT LIKE '%epc%'
     AND LOWER(pi.url) NOT LIKE '%energy-performance%'
     AND LOWER(pi.url) NOT LIKE '%energy_performance%'
     ORDER BY pi.id LIMIT 1) as first_gallery_url,
    (SELECT ph.change_amount FROM price_history ph
     WHERE ph.property_unique_id = p.unique_id
     ORDER BY ph.detected_at DESC, ph.id DESC LIMIT 1) as last_price_change,
    (SELECT ph.detected_at FROM price_history ph
     WHERE ph.property_unique_id = p.unique_id
     ORDER BY ph.detected_at DESC, ph.id DESC LIMIT 1) as price_changed_at
"""

_CARD_JOINS = """
    FROM properties p
    LEFT JOIN quality_analyses q ON p.unique_id = q.property_unique_id
    LEFT JOIN notification_deliveries d ON d.event_key = 'discovery:' || p.unique_id
"""

_QUALITY_FIELD_DEFAULTS: dict[str, Any] = {
    "quality_summary": "",
    "value_rating": None,
    "highlights": None,
    "lowlights": None,
    "one_line": None,
    "property_type": None,
    "epc_rating": None,
    "epc_unverified": False,
    "living_room_sqm": None,
}


def _add_processing_state(prop: dict[str, Any]) -> None:
    """Describe recorded processing state, independently of the owner's triage status."""
    prop["is_assessed"] = bool(prop["is_assessed"])
    if prop.get("analysis_exhausted_reason"):
        state = "analysis_exhausted"
        label = (
            "Assessment refresh stopped" if prop["is_assessed"] else "Assessment attempts exhausted"
        )
    elif prop.get("notification_status") == "dropped":
        state, label = "excluded", "Excluded from search"
    elif prop.get("reanalysis_requested_at") and prop["is_assessed"]:
        state, label = "refresh_requested", "Assessment refresh requested"
    elif prop["is_assessed"]:
        state, label = "assessed", "Assessed"
    elif prop.get("enrichment_status") == "pending":
        state, label = "awaiting_details", "Awaiting listing details"
    elif prop.get("enrichment_status") == "failed":
        state, label = "details_incomplete", "Listing details incomplete"
    elif prop.get("analysis_attempts") or prop.get("analysis_json"):
        state, label = "assessment_incomplete", "Assessment incomplete"
    elif prop.get("notification_status") == "pending_analysis":
        state, label = "awaiting_assessment", "Awaiting assessment"
    else:
        state, label = "unassessed", "Not assessed"
    prop["processing_state"] = state
    prop["processing_label"] = label


def _add_notification_state(prop: dict[str, Any]) -> None:
    """Expose bounded selection reasons, independent of current assessment readiness."""
    prop["notification_label"] = None
    if prop.get("discovery_state") != "suppressed":
        return
    reason = prop.get("discovery_reason")
    explanations = {
        "assessment_unavailable": "assessment unavailable at selection",
        "user_archived": "archived",
        "user_rejected": "rejected",
        "off_market": "off market",
        "operator_suppressed": "alert stopped by operator",
    }
    if reason == "already_sent":
        return
    detail = explanations.get(reason or "", "alert stopped")
    if reason == "below_min_fit" and prop.get("selection_json"):
        try:
            decision = NotificationDecision.model_validate_json(prop["selection_json"])
            detail = (
                f"fit {decision.fit_score} below alert minimum "
                f"{decision.min_fit_score} at selection"
            )
        except ValidationError:
            pass
    prop["notification_label"] = f"Dashboard only — {detail}"


def _dashboard_property(row: aiosqlite.Row) -> dict[str, Any]:
    """Read the same validated assessment for card badges, fit scores and detail."""
    prop_dict = dict(row)
    parse_json_fields(prop_dict)
    prop_dict["quality_analysis"] = None
    if prop_dict["is_assessed"]:
        prop_dict["quality_analysis"] = _read_assessment(
            prop_dict["analysis_json"], prop_dict["quality_rating"]
        )
    _add_processing_state(prop_dict)
    _add_notification_state(prop_dict)
    return prop_dict


def _card_tags(tags: list[str] | None) -> list[str] | None:
    return None if tags is None else [t for t in tags if t.strip() not in ("", ",")]


def _row_to_card_dict(row: aiosqlite.Row) -> PropertyListItem:
    """Convert a raw DB row (with card columns) into a PropertyListItem dict."""
    prop_dict = _dashboard_property(row)

    if prop_dict.get("first_gallery_url"):
        prop_dict["image_url"] = prop_dict["first_gallery_url"]

    analysis: PropertyQualityAnalysis | None = prop_dict["quality_analysis"]
    if analysis is None:
        prop_dict.update(_QUALITY_FIELD_DEFAULTS)
        prop_dict["quality_concerns"] = None
        return cast(PropertyListItem, prop_dict)

    prop_dict["quality_summary"] = analysis.summary
    valuation = analysis.value
    prop_dict["value_rating"] = (
        valuation.quality_adjusted_rating or valuation.rating if valuation else None
    )
    prop_dict["highlights"] = _card_tags(analysis.highlights)
    prop_dict["lowlights"] = _card_tags(analysis.display_lowlights)
    prop_dict["one_line"] = analysis.one_line
    listing_ext = analysis.listing_extraction
    prop_dict["property_type"] = listing_ext.property_type.value if listing_ext else None
    prop_dict["epc_rating"] = listing_ext.epc_rating if listing_ext else None
    evidence = text_from_property_row(row)
    text = "\n".join(
        part
        for value in evidence.values()
        for part in (value.description or "", *(value.features or ()))
    )
    supported = supported_band("epc", prop_dict["epc_rating"], text, None)
    prop_dict["epc_unverified"] = supported != prop_dict["epc_rating"]

    prop_dict["living_room_sqm"] = analysis.space.living_room_sqm

    # Backfill floor_area_sqm from Claude's total_area_sqm estimate
    if not prop_dict.get("floor_area_sqm"):
        total_sqm = analysis.space.total_area_sqm
        if total_sqm is not None and total_sqm > 0:
            prop_dict["floor_area_sqm"] = round(total_sqm, 1)
            prop_dict["floor_area_source"] = "estimated"

    return cast(PropertyListItem, prop_dict)


def build_filter_clauses(
    filters: PropertyFilter,
) -> tuple[str, list[Any]]:
    """Build WHERE clause and params for property filtering.

    Args:
        filters: Validated filter parameters.

    Returns:
        Tuple of (where_sql, params).
    """
    where_clauses: list[str] = ["p.notification_status != 'dropped'"]
    params: list[Any] = []

    if filters.min_price is not None:
        where_clauses.append("p.price_pcm >= ?")
        params.append(filters.min_price)
    if filters.max_price is not None:
        where_clauses.append("p.price_pcm <= ?")
        params.append(filters.max_price)
    if filters.bedrooms is not None:
        where_clauses.append("p.bedrooms = ?")
        params.append(filters.bedrooms)
    if filters.min_fit_score is not None:
        where_clauses.append("q.fit_score >= ?")
        params.append(filters.min_fit_score)
    if filters.processing == "unassessed":
        where_clauses.append(f"NOT {_ASSESSED_SQL}")
    if filters.area:
        # The same configured area can be a borough, an alias or an outcode.
        # Rightmove can supply only the outcode before detail enrichment.
        try:
            outcodes = sorted(resolve_area_outcodes([filters.area]))
        except ValueError:
            where_clauses.append("0")  # An unknown area cannot match a home.
        else:
            placeholders = ", ".join("?" for _ in outcodes)
            where_clauses.append(f"{PROPERTY_OUTCODE_SQL} IN ({placeholders})")
            params.extend(outcodes)
    if filters.added:
        days_map = {v: d for v, _, d in ADDED_OPTIONS}
        days = days_map.get(filters.added)
        if days is not None:
            where_clauses.append("p.first_seen >= ?")
            cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
            params.append(cutoff)
    if filters.status:
        where_clauses.append("COALESCE(p.user_status, 'new') = ?")
        params.append(filters.status)
    if filters.min_floor_area_sqm is not None:
        where_clauses.append(
            "COALESCE("
            "    p.floor_area_sqm,"
            f"    CASE WHEN {_ASSESSED_SQL} THEN "
            f"        CAST({_assessment_field('space.total_area_sqm')} AS REAL) END"
            ") >= ?"
        )
        params.append(filters.min_floor_area_sqm)

    # Keep all evidence-only filters behind one guard. A separate WHERE
    # predicate cannot guarantee which expression SQLite evaluates first.
    assessment_clauses: list[str] = []
    for value, path in (
        (filters.property_type, "listing_extraction.property_type"),
        (filters.natural_light, "light_space.natural_light"),
        (filters.pets, "listing_extraction.pets_allowed"),
        (filters.hob_type, "kitchen.hob_type"),
        (filters.floor_level, "light_space.floor_level"),
        (filters.building_construction, "flooring_noise.building_construction"),
        (filters.office_separation, "bedroom.office_separation"),
        (filters.hosting_layout, "space.hosting_layout"),
        (filters.hosting_noise_risk, "flooring_noise.hosting_noise_risk"),
        (filters.broadband_type, "listing_extraction.broadband_type"),
    ):
        if value is not None:
            assessment_clauses.append(f"{_assessment_field(path)} = ?")
            params.append(value)
    if filters.outdoor_space:
        assessment_clauses.append(f"{_OUTDOOR_AVAILABILITY_SQL} = ?")
        params.append(filters.outdoor_space)
    if filters.value_rating:
        assessment_clauses.append(f"{_VALUE_RATING_SQL} = ?")
        params.append(filters.value_rating)
    if filters.min_living_room_sqm is not None:
        assessment_clauses.append(
            f"CAST({_assessment_field('space.living_room_sqm')} AS REAL) >= ?"
        )
        params.append(filters.min_living_room_sqm)
    if filters.tags:
        for t in filters.tags:
            if t == PropertyLowlight.NO_OUTDOOR_SPACE:
                assessment_clauses.append(f"{_OUTDOOR_AVAILABILITY_SQL} = 'no'")
            assessment_clauses.append(
                f"(EXISTS (SELECT 1 FROM json_each({_FIELDS_SQL}, '$.highlights') "
                "WHERE type='text' AND value=?) "
                f"OR EXISTS (SELECT 1 FROM json_each({_FIELDS_SQL}, '$.lowlights') "
                "WHERE type='text' AND value=?))"
            )
            params.extend([t, t])
    if assessment_clauses:
        evidence = " AND ".join(assessment_clauses)
        where_clauses.append(f"CASE WHEN {_ASSESSED_SQL} THEN {evidence} ELSE 0 END")
    elif filters.processing == "assessed" or filters.min_fit_score is not None:
        where_clauses.append(_ASSESSED_SQL)

    # Off-market filter: default hides off-market, "show" shows all, "only" shows only off-market
    if filters.off_market == "only":
        where_clauses.append("COALESCE(p.is_off_market, 0) = 1")
    elif filters.off_market != "show":
        # Default: hide off-market properties
        where_clauses.append("COALESCE(p.is_off_market, 0) = 0")

    return " AND ".join(where_clauses), params


async def _filter_count(conn: aiosqlite.Connection, where_sql: str, params: list[Any]) -> int:
    """Count with the same filter parameters and snapshot as the page query."""
    cursor = await conn.execute(
        f"""
        SELECT COUNT(*) FROM properties p
        LEFT JOIN quality_analyses q ON p.unique_id = q.property_unique_id
        WHERE {where_sql}
        """,
        params,
    )
    row = await cursor.fetchone()
    return row[0] if row else 0


class WebQueryService:
    """Read-only query service for the web dashboard."""

    def __init__(
        self,
        read_connection: Callable[[], AbstractAsyncContextManager[aiosqlite.Connection]],
    ) -> None:
        self._read_connection = read_connection

    async def get_filter_count(
        self,
        filters: PropertyFilter,
    ) -> int:
        """Get count of properties matching filters (no data fetch).

        Args:
            filters: Validated filter parameters.

        Returns:
            Total count of matching properties.
        """
        async with self._read_connection() as conn:
            where_sql, params = build_filter_clauses(filters)
            return await _filter_count(conn, where_sql, params)

    async def get_map_markers(
        self,
        filters: PropertyFilter,
    ) -> list[dict[str, Any]]:
        """Get lightweight map marker data for all matching properties with coordinates.

        Same filters as get_properties_paginated but no pagination and only
        map-relevant columns. Returns only properties that have lat/lon.

        Args:
            filters: Validated filter parameters.

        Returns:
            List of dicts with map marker fields.
        """
        async with self._read_connection() as conn:
            where_sql, params = build_filter_clauses(filters)
            cursor = await conn.execute(
                f"""
                SELECT p.unique_id, p.latitude, p.longitude, p.price_pcm,
                       p.bedrooms, p.title, p.postcode,
                       p.commute_minutes, p.image_url,
                       p.is_off_market,
                       {_ASSESSED_SQL} as is_assessed,
                       q.overall_rating as quality_rating, q.fit_score,
                       {_VALUE_RATING_SQL} as value_rating,
                       {_assessment_field("one_line")} as one_line
                FROM properties p
                LEFT JOIN quality_analyses q ON p.unique_id = q.property_unique_id
                WHERE {where_sql}
                  AND p.latitude IS NOT NULL AND p.longitude IS NOT NULL
                """,
                params,
            )
            rows = await cursor.fetchall()
            return [
                {
                    "id": row["unique_id"],
                    "lat": row["latitude"],
                    "lon": row["longitude"],
                    "price": row["price_pcm"],
                    "bedrooms": row["bedrooms"],
                    "rating": row["quality_rating"] if row["is_assessed"] else None,
                    "fit_score": row["fit_score"] if row["is_assessed"] else None,
                    "title": row["title"],
                    "url": f"/property/{row['unique_id']}",
                    "image_url": row["image_url"],
                    "postcode": row["postcode"],
                    "commute_minutes": row["commute_minutes"],
                    "value_rating": row["value_rating"],
                    "one_line": row["one_line"],
                    "is_assessed": bool(row["is_assessed"]),
                    "is_off_market": bool(row["is_off_market"]),
                }
                for row in rows
            ]

    async def get_properties_paginated(
        self,
        filters: PropertyFilter,
        *,
        sort: str = "newest",
        page: int = 1,
        per_page: int = 24,
    ) -> tuple[list[PropertyListItem], int]:
        """Get paginated properties with optional filters.

        Args:
            filters: Validated filter parameters.
            sort: Sort order key.
            page: Page number (1-indexed).
            per_page: Items per page.

        Returns:
            Tuple of (property dicts, total count).
        """
        async with self._read_connection() as conn:
            where_sql, params = build_filter_clauses(filters)

            order_map = {
                "newest": "p.first_seen DESC",
                "price_asc": "p.price_pcm ASC",
                "price_desc": "p.price_pcm DESC",
                "fit_desc": (
                    f"CASE WHEN {_ASSESSED_SQL} THEN COALESCE(q.fit_score, -1) "
                    "ELSE -1 END DESC, p.first_seen DESC"
                ),
                "longest_listed": "p.first_seen ASC",
            }
            order_sql = order_map.get(sort, "p.first_seen DESC")

            # Clamp before binding OFFSET, including page numbers beyond SQLite's
            # signed integer range. Count and final page stay in one snapshot.
            total = await _filter_count(conn, where_sql, params)
            page = min(max(1, page), page_count(total, per_page))
            offset = (page - 1) * per_page
            cursor = await conn.execute(
                f"SELECT {_CARD_COLUMNS} {_CARD_JOINS}"
                f" WHERE {where_sql} ORDER BY {order_sql}, p.unique_id LIMIT ? OFFSET ?",
                [*params, per_page, offset],
            )
            rows = await cursor.fetchall()

            return [_row_to_card_dict(row) for row in rows], total

    async def get_property_card(self, unique_id: str) -> PropertyListItem | None:
        """Get a single property in card-list format (same shape as get_properties_paginated).

        Used by the card endpoint to render a single property card partial
        when the card isn't on the current paginated page.
        """
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                f"SELECT {_CARD_COLUMNS} {_CARD_JOINS} WHERE p.unique_id = ? LIMIT 1",
                [unique_id],
            )
            row = await cursor.fetchone()
            return _row_to_card_dict(row) if row else None

    async def get_property_detail(self, unique_id: str) -> PropertyDetailItem | None:
        """Get full property detail including quality analysis and images.

        Args:
            unique_id: Property unique ID.

        Returns:
            Dict with property data, quality analysis, and images, or None.
        """
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                f"""
                SELECT p.*, q.analysis_json, q.overall_rating as quality_rating,
                       q.created_at as analysed_at,  -- the stored analysis, updated on reanalysis
                       {_ASSESSED_SQL} as is_assessed, q.reanalysis_requested_at,
                       d.state as discovery_state, d.reason as discovery_reason, d.selection_json
                FROM properties p
                LEFT JOIN quality_analyses q ON p.unique_id = q.property_unique_id
                LEFT JOIN notification_deliveries d ON d.event_key = 'discovery:' || p.unique_id
                WHERE p.unique_id = ?
                """,
                (unique_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None

            prop_dict = _dashboard_property(row)
            prop_dict["listing_evidence"] = text_from_property_row(row)

            # Get images
            images = await load_property_images(conn, unique_id)
            prop_dict["gallery_images"] = [img for img in images if img.image_type == "gallery"]
            prop_dict["floorplan_images"] = [img for img in images if img.image_type == "floorplan"]

            return cast(PropertyDetailItem, prop_dict)

    async def get_processing_counts(self) -> dict[str, int]:
        """Count current recorded states, including excluded and off-market records."""
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                f"SELECT p.notification_status, p.enrichment_status, p.analysis_attempts, "
                f"p.analysis_exhausted_reason, "
                f"q.reanalysis_requested_at, q.analysis_json IS NOT NULL as analysis_json, "
                f"{_ASSESSED_SQL} as is_assessed "
                f"{_CARD_JOINS}"
            )
            counts: dict[str, int] = {}
            for row in await cursor.fetchall():
                prop = dict(row)
                _add_processing_state(prop)
                state = prop["processing_state"]
                counts[state] = counts.get(state, 0) + 1
            return counts

    async def get_property_count(self) -> int:
        """Get total number of tracked properties.

        Returns:
            Count of properties in database.
        """
        async with self._read_connection() as conn:
            cursor = await conn.execute("SELECT COUNT(*) FROM properties")
            row = await cursor.fetchone()
            return row[0] if row else 0
