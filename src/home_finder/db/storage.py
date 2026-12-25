"""SQLite storage for tracked properties."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import aiosqlite

from home_finder.db.delivery import (
    DeliveryRepository,
    suppress_stopped_deliveries,
)
from home_finder.db.enrichment_recovery import request_enrichment_recovery
from home_finder.db.image_ops import (
    load_images_by_property,
    load_property_images,
    upsert_property_images,
)
from home_finder.db.listing_projection import (
    SourceMembership,
    apply_source_texts,
    persist_merged_text,
    projected_price_range,
    refresh_merged_projections,
    text_from_property_row,
    text_from_source_row,
)
from home_finder.db.merge_safety import MergeBlockedError, ensure_staging_merge, staging_blockers
from home_finder.db.migrations import run_migrations
from home_finder.db.price_changes import record_price_changes
from home_finder.db.processing_repo import ProcessingRepository
from home_finder.db.row_mappers import (
    build_base_insert,
    build_merged_insert_columns,
    row_to_merged_property,
    row_to_property,
)
from home_finder.db.runs import RunRepository
from home_finder.db.source_listing_ops import link_source_listings_by_url, retain_source_listings
from home_finder.db.spend import SpendRepository
from home_finder.db.sql import id_batches
from home_finder.db.web_queries import WebQueryService, register_dashboard_functions
from home_finder.filters.fit_score import compute_fit_score
from home_finder.logging import get_logger
from home_finder.models import (
    ListingTextEvidence,
    MergedProperty,
    NotificationStatus,
    Property,
    PropertyImage,
    PropertyQualityAnalysis,
    PropertySource,
    TrackedProperty,
    TransportMode,
    UserStatus,
)
from home_finder.models.listing_text import merge_listing_text
from home_finder.utils.async_tasks import finish_before_cancelling as _settle

# Default lookback window for cross-platform dedup anchors
_DEDUP_LOOKBACK_DAYS: Final = 30

# Re-export TypedDicts for backward compatibility
__all__ = ["PropertyStorage"]

logger = get_logger(__name__)


async def _execute_control(conn: aiosqlite.Connection, sql: str) -> None:
    """Finish a transaction/PRAGMA statement without leaving an open cursor."""
    cursor = await conn.execute(sql)
    await cursor.close()


class DuplicateTelegramUpdateError(Exception):
    """The callback's status change has already been committed."""


_CONNECTION_PRAGMAS: Final[tuple[str, ...]] = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA busy_timeout=5000",
    # Paid-attempt reservations must reach durable storage before dispatch.
    "PRAGMA synchronous=FULL",
    "PRAGMA foreign_keys=ON",
    "PRAGMA cache_size=-32000",
    "PRAGMA temp_store=MEMORY",
    "PRAGMA optimize=0x10002",
)

_CLOSE_PRAGMAS: Final[tuple[str, ...]] = (
    "PRAGMA optimize",
    "PRAGMA wal_checkpoint(PASSIVE)",
)


class PropertyStorage:
    """SQLite-based storage for tracked properties.

    Core property CRUD and domain methods live directly on this class.
    Processing transitions: ``self.processing`` (ProcessingRepository).
    Run and event telemetry: ``self.runs`` (RunRepository).
    Web dashboard queries: ``self.web`` (WebQueryService).
    """

    # Interval between SELECT 1 health probes (seconds)
    _HEALTH_CHECK_INTERVAL: Final = 30.0

    def __init__(self, db_path: str) -> None:
        """Initialize storage with database path.

        Args:
            db_path: Path to SQLite database file, or ":memory:" for in-memory.
        """
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._last_health_check: float = 0.0
        self._connection_lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None
        self._writing = False
        self._connection_failed = False
        self._ensure_directory()
        self._web = WebQueryService(self._read_connection)
        self._processing = ProcessingRepository(
            self._read_connection,
            self.save_quality_analysis,
            self._transaction,
        )
        self.runs = RunRepository(self._read_connection, self._transaction)
        self.deliveries = DeliveryRepository(self._read_connection, self._transaction)
        self._spend = SpendRepository(self._read_connection, self._transaction)

    @property
    def spend(self) -> SpendRepository:
        """Durable paid-attempt reservations and accounting."""
        return self._spend

    @property
    def processing(self) -> ProcessingRepository:
        """Atomic evidence persistence, assessment completion, and recovery queues."""
        return self._processing

    @property
    def web(self) -> WebQueryService:
        """Read-only web dashboard query operations."""
        return self._web

    def _ensure_directory(self) -> None:
        """Ensure the directory for the database exists."""
        if self.db_path != ":memory:":
            path = Path(self.db_path)
            path.parent.mkdir(parents=True, exist_ok=True)

    async def _get_connection(self) -> aiosqlite.Connection:
        """Open/probe the connection while a database scope owns it.

        Raw access is private and retained for isolated fixture setup only.
        Application operations use _read_connection or _transaction throughout
        their work, including fetches. Never abandon a live worker on reconnect.
        """
        if self._owner is not None and self._owner is not asyncio.current_task():
            raise RuntimeError("Database connection belongs to another task")
        if self._connection_failed:
            raise RuntimeError("Database connection cleanup failed; close storage before reuse")
        if self._conn is not None:  # noqa: SIM102
            # Throttled SELECT 1 probe
            if (time.monotonic() - self._last_health_check) > self._HEALTH_CHECK_INTERVAL:
                try:
                    cursor = await asyncio.wait_for(self._conn.execute("SELECT 1"), timeout=5.0)
                    await cursor.close()
                    self._last_health_check = time.monotonic()
                except Exception:
                    logger.warning("db_connection_dead", db_path=self.db_path)
                    await _settle(self._discard_connection(self._conn))

        if self._conn is None:
            # Complete opening even if cancelled so its worker can be closed.
            async def open_connection() -> None:
                self._conn = await aiosqlite.connect(self.db_path)

            try:
                await _settle(open_connection())
                assert self._conn is not None
                self._conn.row_factory = aiosqlite.Row
                await register_dashboard_functions(self._conn)
                for pragma in _CONNECTION_PRAGMAS:
                    await _execute_control(self._conn, pragma)
            except BaseException:
                if self._conn is not None:
                    await _settle(self._discard_connection(self._conn))
                raise
            self._last_health_check = time.monotonic()
        assert self._conn is not None
        return self._conn

    async def _discard_connection(self, conn: aiosqlite.Connection) -> None:
        """Close before permitting a replacement; fail closed if cleanup fails."""
        self._connection_failed = True
        await conn.close()
        self._conn = None
        self._connection_failed = False

    @asynccontextmanager
    async def _exclusive(self, operation: str) -> AsyncIterator[None]:
        """Own the shared connection from acquisition through final cleanup."""
        task = asyncio.current_task()
        if task is self._owner:
            raise RuntimeError("Nested database scope requires an explicit connection handle")
        waiting_since = time.monotonic()
        async with self._connection_lock:
            acquired = time.monotonic()
            self._owner = task
            try:
                yield
            finally:
                self._owner = None
                logger.debug(
                    "db_scope_finished",
                    operation=operation,
                    wait_ms=round((acquired - waiting_since) * 1000, 2),
                    duration_ms=round((time.monotonic() - acquired) * 1000, 2),
                )

    def _validate_handle(self, conn: aiosqlite.Connection, *, write: bool = False) -> None:
        if conn is not self._conn or self._owner is not asyncio.current_task():
            raise RuntimeError("Database handle is not owned by this task")
        if write and not self._writing:
            raise RuntimeError("A write requires an active write transaction")

    async def _rollback(self, conn: aiosqlite.Connection) -> None:
        try:
            await conn.rollback()
        except BaseException:
            await self._discard_connection(conn)
            raise

    @asynccontextmanager
    async def _read_connection(
        self, *, conn: aiosqlite.Connection | None = None
    ) -> AsyncIterator[aiosqlite.Connection]:
        """Read one consistent snapshot; unrelated readers wait for the owner.

        Passing the owner's handle permits read-after-write within its unit of
        work. Child tasks never inherit ownership. No network work belongs here.
        """
        if conn is not None:
            self._validate_handle(conn)
            yield conn
            return
        async with self._exclusive("read"):
            conn = await self._get_connection()
            if conn.in_transaction:
                raise RuntimeError("Database has an unmanaged transaction")

            async def finish_read() -> None:
                try:
                    await conn.rollback()
                    await _execute_control(conn, "PRAGMA query_only=OFF")
                except BaseException:
                    await self._discard_connection(conn)
                    raise

            try:
                await _execute_control(conn, "PRAGMA query_only=ON")
                await _execute_control(conn, "BEGIN")
                yield conn
            finally:
                await _settle(finish_read())

    async def __aenter__(self) -> PropertyStorage:
        await self.initialize()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Drain the active owner before closing, including during cancellation."""
        async with self._exclusive("close"):
            if self._conn is not None:
                conn = self._conn

                async def finish_close() -> None:
                    try:
                        for pragma in _CLOSE_PRAGMAS:
                            await _execute_control(conn, pragma)
                    except Exception:
                        logger.debug("close_pragmas_failed", exc_info=True)
                    await self._discard_connection(conn)

                await _settle(finish_close())

    @asynccontextmanager
    async def _transaction(
        self, *, conn: aiosqlite.Connection | None = None
    ) -> AsyncIterator[aiosqlite.Connection]:
        """Own a complete write, or explicitly join the caller's transaction.

        Joined helpers neither begin nor commit; failures propagate to the owner.
        There are no implicit nesting or savepoints. SQLite waits up to 5 seconds
        for external locks, then fails without replaying application work. Once
        commit begins, cancellation waits for it and may leave the whole write
        committed; callers must not blindly retry a cancelled operation.
        """
        if conn is not None:
            self._validate_handle(conn, write=True)
            yield conn
            return
        async with self._exclusive("write"):
            conn = await self._get_connection()
            if conn.in_transaction:
                raise RuntimeError("Database has an unmanaged transaction")
            try:
                # BEGIN is inside the guard: cancellation can arrive after the
                # worker starts it but before its result reaches this coroutine.
                await _execute_control(conn, "BEGIN IMMEDIATE")
                self._writing = True
                yield conn
                await _settle(conn.commit())
            except BaseException:
                await _settle(self._rollback(conn))
                raise
            finally:
                self._writing = False

    async def initialize(self) -> None:
        """Initialize the database schema via versioned migrations."""
        async with self._exclusive("initialize"):
            conn = await self._get_connection()
            try:
                version = await run_migrations(conn)
                await _execute_control(conn, "BEGIN IMMEDIATE")
                await self._backfill_fit_scores(conn)
                await _settle(conn.commit())
            except BaseException:
                await _settle(self._rollback(conn))
                raise
        logger.info("database_initialized", db_path=self.db_path, schema_version=version)

    async def _backfill_fit_scores(self, conn: aiosqlite.Connection) -> None:
        """Backfill fit_score for rows that lack it or have an outdated version."""
        from home_finder.filters.fit_score import FIT_SCORE_VERSION

        cursor = await conn.execute(
            """
            SELECT q.property_unique_id, q.analysis_json, p.bedrooms, p.postcode
            FROM quality_analyses q
            JOIN properties p ON p.unique_id = q.property_unique_id
            WHERE q.analysis_json IS NOT NULL
              AND (q.fit_score_version IS NULL
                   OR q.fit_score_version != ?)
            """,
            (FIT_SCORE_VERSION,),
        )
        rows = await cursor.fetchall()
        if not rows:
            return

        updates: list[tuple[int | None, int, str]] = []
        for row in rows:
            try:
                analysis = json.loads(row["analysis_json"])
            except (json.JSONDecodeError, TypeError):
                analysis = None
            bedrooms = row["bedrooms"] or 0
            score = compute_fit_score(analysis, bedrooms, postcode=row["postcode"])
            updates.append((score, FIT_SCORE_VERSION, row["property_unique_id"]))

        if updates:
            await conn.executemany(
                "UPDATE quality_analyses SET fit_score = ?, fit_score_version = ?"
                " WHERE property_unique_id = ?",
                updates,
            )
            logger.info(
                "fit_score_backfill_complete", updated=len(updates), version=FIT_SCORE_VERSION
            )

    async def save_property(
        self,
        prop: Property,
        *,
        commute_minutes: int | None = None,
        transport_mode: TransportMode | None = None,
    ) -> None:
        """Save or update a property.

        Args:
            prop: Property to save.
            commute_minutes: Commute time in minutes (if calculated).
            transport_mode: Transport mode used for commute calculation.
        """
        async with self._transaction() as conn:
            columns, values = build_base_insert(
                prop,
                commute_minutes=commute_minutes,
                transport_mode=transport_mode,
                notification_status=NotificationStatus.PENDING,
            )
            col_list = ", ".join(columns)
            placeholders = ", ".join("?" for _ in columns)
            await conn.execute(
                f"""
                INSERT INTO properties ({col_list})
                VALUES ({placeholders})
                ON CONFLICT(unique_id) DO UPDATE SET
                    price_pcm = excluded.price_pcm,
                    title = excluded.title,
                    image_url = excluded.image_url,
                    commute_minutes = COALESCE(excluded.commute_minutes, commute_minutes),
                    transport_mode = COALESCE(excluded.transport_mode, transport_mode)
            """,
                values,
            )
            try:
                await retain_source_listings(conn, [prop], canonical=True)
            except aiosqlite.OperationalError as exc:
                # Legacy callers can seed properties before migration 004.
                # That migration backfills their canonical listings.
                if str(exc) != "no such table: source_listings":
                    raise

        logger.debug("property_saved", unique_id=prop.unique_id)

    async def is_seen(self, unique_id: str) -> bool:
        """Check if a property has been seen before.

        A property is "seen" if it has been promoted to a golden record
        (``merged_id IS NOT NULL`` in ``source_listings``).  Unlinked
        scrape-time entries are not considered "seen" — they haven't
        passed through the pipeline yet.

        Args:
            unique_id: Unique property identifier.

        Returns:
            True if property exists in source_listings with a merged_id.
        """
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                "SELECT 1 FROM source_listings "
                "WHERE unique_id = ? AND merged_id IS NOT NULL LIMIT 1",
                (unique_id,),
            )
            row = await cursor.fetchone()
            return row is not None

    async def get_property(
        self, unique_id: str, *, _conn: aiosqlite.Connection | None = None
    ) -> TrackedProperty | None:
        """Get a tracked property by unique ID.

        Args:
            unique_id: Unique property identifier.

        Returns:
            TrackedProperty if found, None otherwise.
        """
        async with self._read_connection(conn=_conn) as conn:
            cursor = await conn.execute(
                "SELECT * FROM properties WHERE unique_id = ?",
                (unique_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            return self._row_to_tracked_property(row)

    async def get_all_properties(self) -> list[TrackedProperty]:
        """Get all tracked properties.

        Returns:
            List of all tracked properties.
        """
        async with self._read_connection() as conn:
            cursor = await conn.execute("SELECT * FROM properties ORDER BY first_seen DESC")
            rows = await cursor.fetchall()
            return [self._row_to_tracked_property(row) for row in rows]

    async def get_pending_notifications(self) -> list[TrackedProperty]:
        """Get properties pending notification.

        Returns:
            List of properties with pending notification status.
        """
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM properties WHERE notification_status = ? ORDER BY first_seen ASC",
                (NotificationStatus.PENDING.value,),
            )
            rows = await cursor.fetchall()
            return [self._row_to_tracked_property(row) for row in rows]

    async def get_unsent_notifications(self) -> list[TrackedProperty]:
        """Get properties that need notification (pending or previously failed).

        Returns:
            List of properties with pending or failed notification status.
        """
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                """SELECT * FROM properties
                   WHERE notification_status IN (?, ?)
                   ORDER BY first_seen ASC""",
                (NotificationStatus.PENDING.value, NotificationStatus.FAILED.value),
            )
            rows = await cursor.fetchall()
            return [self._row_to_tracked_property(row) for row in rows]

    async def mark_notified(self, unique_id: str) -> None:
        """Mark a property as notified.

        Args:
            unique_id: Unique property identifier.
        """
        async with self._transaction() as conn:
            await conn.execute(
                """
                UPDATE properties
                SET notification_status = ?, notified_at = ?
                WHERE unique_id = ?
            """,
                (
                    NotificationStatus.SENT.value,
                    datetime.now(UTC).isoformat(),
                    unique_id,
                ),
            )

        logger.debug("property_marked_notified", unique_id=unique_id)

    async def mark_notification_failed(self, unique_id: str) -> None:
        """Mark a property notification as failed.

        Args:
            unique_id: Unique property identifier.
        """
        async with self._transaction() as conn:
            await conn.execute(
                """
                UPDATE properties
                SET notification_status = ?
                WHERE unique_id = ?
            """,
                (NotificationStatus.FAILED.value, unique_id),
            )

        logger.debug("property_notification_failed", unique_id=unique_id)

    async def _get_seen_ids(self, unique_ids: list[str]) -> set[str]:
        """Batch-check which unique IDs have been promoted to golden records.

        Only source_listings with ``merged_id IS NOT NULL`` are considered
        "seen" — unlinked scrape-time entries haven't passed through the
        pipeline yet and should not block processing.

        Args:
            unique_ids: List of unique IDs to check.

        Returns:
            Set of IDs that have been promoted in source_listings.
        """
        if not unique_ids:
            return set()
        async with self._read_connection() as conn:
            seen: set[str] = set()
            for placeholders, chunk in id_batches(unique_ids):
                cursor = await conn.execute(
                    f"SELECT unique_id FROM source_listings"
                    f" WHERE unique_id IN ({placeholders}) AND merged_id IS NOT NULL",
                    chunk,
                )
                rows = await cursor.fetchall()
                seen.update(row[0] for row in rows)
            return seen

    async def filter_new(self, properties: list[Property]) -> list[Property]:
        """Filter to only properties not yet seen.

        Args:
            properties: List of properties to filter.

        Returns:
            List of properties not in the database.
        """
        seen = await self._get_seen_ids([p.unique_id for p in properties])
        return [p for p in properties if p.unique_id not in seen]

    async def filter_new_merged(self, properties: list[MergedProperty]) -> list[MergedProperty]:
        """Filter to only merged properties not yet promoted to golden records.

        A merged property is considered "seen" if its canonical unique_id has
        ``merged_id IS NOT NULL`` in ``source_listings`` — i.e. it belongs to a
        home, possibly its own staging row.  Listings that were only scraped but
        never saved (filtered out by criteria or location) are *not* seen and
        will be re-processed.  Every new selected listing gets a staging row before
        enrichment, so one whose enrichment failed or expired stays seen; the
        enrichment backlog or a recovery grant retries it, not rediscovery.

        Args:
            properties: List of merged properties to filter.

        Returns:
            List of merged properties not yet promoted.
        """
        seen = await self._get_seen_ids([m.canonical.unique_id for m in properties])
        return [m for m in properties if m.canonical.unique_id not in seen]

    async def delete_property(self, unique_id: str) -> None:
        """Retire only an unused pending staging row; preserve established history.

        Canonical merges use absorb_staging_properties so source reassociation
        and retirement share one transaction. This standalone cleanup leaves
        source evidence intact and unlinked. It is not an erase-history API.
        """
        async with self._transaction() as conn:
            blockers = await staging_blockers(conn, [unique_id])
            if blockers:
                raise MergeBlockedError(blockers)
            await conn.execute(
                "DELETE FROM properties WHERE unique_id = ?",
                (unique_id,),
            )
        logger.debug("property_deleted", unique_id=unique_id)

    async def get_recent_properties_for_dedup(
        self, days: int | None = _DEDUP_LOOKBACK_DAYS
    ) -> list[MergedProperty]:
        """Load recent DB properties as MergedProperty objects for dedup anchoring.

        Used to detect cross-platform duplicates across pipeline runs: new
        properties from platform B can be matched against existing DB records
        from platform A.

        Args:
            days: Lookback window in days (default 30). Pass None to load all.

        Returns:
            List of MergedProperty objects reconstructed from DB rows.
        """
        async with self._read_connection() as conn:
            if days is not None:
                cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
                cursor = await conn.execute(
                    """
                    SELECT * FROM properties
                    WHERE first_seen >= ?
                      AND (COALESCE(enrichment_status, 'enriched') != 'pending'
                           OR enrichment_recovery_requested_at IS NOT NULL)
                    ORDER BY first_seen DESC
                    """,
                    (cutoff,),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT * FROM properties
                    WHERE COALESCE(enrichment_status, 'enriched') != 'pending'
                       OR enrichment_recovery_requested_at IS NOT NULL
                    ORDER BY first_seen DESC
                    """
                )

            rows = await cursor.fetchall()
            if not rows:
                logger.debug("loaded_dedup_anchors", count=0, days=days)
                return []

            # Reconstruct one group at a time so a long lookback neither retains
            # every member row nor decodes the entire archive without yielding.
            homes = {row["unique_id"]: row for row in rows}
            results: list[MergedProperty] = []
            for placeholders, chunk in id_batches(homes):
                members: dict[str, list[aiosqlite.Row]] = {}
                async with conn.execute(
                    f"SELECT * FROM source_listings WHERE merged_id IN ({placeholders})",
                    chunk,
                ) as cursor:
                    for listing in await cursor.fetchall():
                        members.setdefault(listing["merged_id"], []).append(listing)
                images = await load_images_by_property(conn, chunk)
                results.extend(
                    row_to_merged_property(
                        homes[uid], source_listings=members.get(uid), images=images.get(uid, ())
                    )
                    for uid in chunk
                )

            logger.debug(
                "loaded_dedup_anchors",
                count=len(results),
                days=days,
            )
            return results

    async def update_merged_sources(
        self,
        existing_unique_id: str,
        merged: MergedProperty,
        *,
        absorbed_ids: list[str] | None = None,
        _conn: aiosqlite.Connection | None = None,
    ) -> int | None:
        """Update golden record's denormalized caches from source_listings.

        Called after cross-run dedup links new source listings to an anchor.
        Rebuilds JSON columns and price range from source_listings rows.

        Args:
            existing_unique_id: The unique_id of the existing DB record.
            merged: The MergedProperty containing combined source data
                (used for saving new images and source text).
            absorbed_ids: Pending or unpromoted source identities to link. All
                source rows owned by an absorbed staging property move together.
                Established properties and protected histories require review.
            _conn: Explicitly join an owning merge transaction.

        Returns the lowest newly linked platform quote if it beats the
        selected rent. The caller decides whether to record a revision.
        """
        absorbed_ids = sorted(set(absorbed_ids or []) - {existing_unique_id})
        async with self._transaction(conn=_conn) as conn:
            if absorbed_ids:
                await ensure_staging_merge(conn, existing_unique_id, absorbed_ids)
            async with conn.execute(
                """SELECT p.price_pcm, p.min_price, p.max_price, p.sources, p.source_urls,
                          p.source, p.url, sl.unique_id AS member_id, sl.source AS member_source
                   FROM properties p LEFT JOIN source_listings sl ON sl.merged_id = p.unique_id
                   WHERE p.unique_id = ?""",
                (existing_unique_id,),
            ) as cursor:
                previous = list(await cursor.fetchall())
            if not previous:
                logger.warning("update_merged_sources_missing_home", unique_id=existing_unique_id)
                return None
            home = previous[0]
            declared = SourceMembership.from_row(home)
            if not declared.valid:
                raise MergeBlockedError({existing_unique_id: ["invalid_source_membership"]})
            previous_members = {r["member_id"] for r in previous if r["member_id"] is not None}
            # Link absorbed source listings to this golden record
            if absorbed_ids:
                await conn.executemany(
                    "UPDATE source_listings SET merged_id = ? WHERE unique_id = ? OR merged_id = ?",
                    [(existing_unique_id, uid, uid) for uid in absorbed_ids],
                )

            # Rebuild denormalized caches from source_listings
            cursor = await conn.execute(
                """SELECT unique_id, source, url, description, price_pcm, is_backfilled
                   FROM source_listings WHERE merged_id = ?
                   ORDER BY last_seen ASC""",
                (existing_unique_id,),
            )
            rows = list(await cursor.fetchall())
            if not rows:
                logger.warning("update_merged_sources_no_listings", unique_id=existing_unique_id)
                return None

            # Deduplicate sources (same platform may appear via multiple listings)
            # ORDER BY last_seen ASC retains the existing URL selection policy.
            membership = declared.with_listings(rows)
            low, high = projected_price_range(home, rows, home["price_pcm"], declared=declared)
            # Compare only platforms that actually joined under this write lock.
            # Replaying a merge must not manufacture a second price event.
            previous_sources = {*declared.sources, *(r["member_source"] for r in previous)}
            lower_quote = min(
                (
                    row["price_pcm"]
                    for row in rows
                    if row["source"] not in previous_sources
                    and not row["is_backfilled"]
                    and row["price_pcm"] < home["price_pcm"]
                ),
                default=None,
            )

            await conn.execute(
                """
                UPDATE properties SET
                    sources = ?,
                    source_urls = ?,
                    min_price = ?,
                    max_price = ?,
                    sources_updated_at = ?
                WHERE unique_id = ?
                """,
                (
                    json.dumps(membership.sources),
                    json.dumps(membership.urls),
                    low,
                    high,
                    datetime.now(UTC).isoformat(),
                    existing_unique_id,
                ),
            )

            await persist_merged_text(conn, merged, unique_id=existing_unique_id)
            if {row["unique_id"] for row in rows} - previous_members:
                # A committed source merge must survive a crash before cache
                # copies. Assessed homes get a refresh request; a retained
                # unassessed dropped/failed anchor gets one detail-recovery grant.
                await conn.execute(
                    "UPDATE quality_analyses "
                    "SET reanalysis_requested_at = COALESCE(reanalysis_requested_at, ?) "
                    "WHERE property_unique_id = ?",
                    (datetime.now(UTC).isoformat(), existing_unique_id),
                )
                await request_enrichment_recovery(
                    conn, [existing_unique_id], reason="accepted_new_source"
                )

            # Save any new images from the merged property
            new_images = list(merged.images)
            if merged.floorplan:
                new_images.append(merged.floorplan)
            if new_images:
                await self.save_property_images(existing_unique_id, new_images, _conn=conn)

        logger.info(
            "merged_sources_updated" if _conn is None else "merge_projection_prepared",
            unique_id=existing_unique_id,
            sources=membership.sources,
            min_price=low,
            max_price=high,
        )
        return lower_quote

    async def absorb_staging_properties(
        self,
        anchor_id: str,
        merged: MergedProperty,
        *,
        absorbed_ids: list[str],
        select_new_source_price: bool = False,
    ) -> list[str]:
        """Atomically move source membership and retire only unprotected staging rows.

        Images on disk are deliberately retained. A failed group leaves both
        sides and their source memberships intact. Live collection also records
        a lower newly linked quote and any alert here. Maintenance merges
        preserve the selected price.
        Returns the IDs of property rows actually retired (sources may have no
        promoted property row yet). Established identity merge/split is separate.
        """
        ids = sorted(set(absorbed_ids) - {anchor_id})
        retired: list[str] = []
        try:
            async with self._transaction() as conn:
                if not ids:
                    await ensure_staging_merge(conn, anchor_id, ids)
                lower_quote = await self.update_merged_sources(
                    anchor_id, merged, absorbed_ids=ids, _conn=conn
                )
                changes = []
                if select_new_source_price and lower_quote is not None:
                    changes = await record_price_changes(
                        conn, [(anchor_id, lower_quote, "cross_platform")]
                    )
                for uid in ids:
                    async with conn.execute(
                        "DELETE FROM properties WHERE unique_id = ?", (uid,)
                    ) as cur:
                        if cur.rowcount:
                            retired.append(uid)
        except MergeBlockedError as exc:
            logger.warning(
                "canonical_merge_deferred",
                anchor_id=anchor_id,
                absorbed_ids=ids,
                reason="protected_or_unresolved_identity",
                blockers=exc.blockers,
            )
            raise
        except BaseException as exc:
            # Cancellation can arrive while COMMIT is being acknowledged. Do
            # not log a guessed rollback outcome or automatically replay writes.
            logger.error(
                "canonical_merge_interrupted",
                anchor_id=anchor_id,
                absorbed_ids=ids,
                error_type=type(exc).__name__,
                recovery="inspect_membership_before_retry",
                exc_info=True,
            )
            raise
        for change in changes:
            change.log()
            logger.info(
                "cross_platform_price_drop",
                anchor_id=anchor_id,
                change=change.amount,
                new_price=change.new_price,
            )
        logger.info(
            "canonical_merge_committed",
            anchor_id=anchor_id,
            absorbed_ids=ids,
            retired_staging_ids=retired,
            source_cache_cleanup="retained",
        )
        return retired

    async def save_merged_property(
        self,
        merged: MergedProperty,
        *,
        commute_minutes: int | None = None,
        transport_mode: TransportMode | None = None,
        ward: str | None = None,
    ) -> None:
        """Save a merged property with multi-source data.

        Args:
            merged: Merged property to save.
            commute_minutes: Commute time in minutes (if calculated).
            transport_mode: Transport mode used for commute calculation.
            ward: Official ward name from postcodes.io lookup.
        """
        async with self._transaction() as conn:
            columns, values = build_merged_insert_columns(
                merged,
                commute_minutes=commute_minutes,
                transport_mode=transport_mode,
                notification_status=NotificationStatus.PENDING,
                extra={"ward": ward},
            )
            col_list = ", ".join(columns)
            placeholders = ", ".join("?" for _ in columns)

            await conn.execute(
                f"""
                INSERT INTO properties ({col_list})
                VALUES ({placeholders})
                ON CONFLICT(unique_id) DO UPDATE SET
                    price_pcm = excluded.price_pcm,
                    title = excluded.title,
                    image_url = excluded.image_url,
                    commute_minutes = COALESCE(excluded.commute_minutes, commute_minutes),
                    transport_mode = COALESCE(excluded.transport_mode, transport_mode),
                    sources = excluded.sources,
                    source_urls = excluded.source_urls,
                    min_price = excluded.min_price,
                    max_price = excluded.max_price,
                    ward = COALESCE(excluded.ward, ward)
            """,
                values,
            )
            # Keep source_listings in sync — write canonical source
            await retain_source_listings(conn, [merged.canonical], canonical=True)
            # Link non-canonical source_listings by URL (in-run dedup absorbed sources)
            await link_source_listings_by_url(conn, merged.canonical.unique_id, merged.source_urls)
            await persist_merged_text(conn, merged)

        logger.debug(
            "merged_property_saved",
            unique_id=merged.canonical.unique_id,
            sources=[s.value for s in merged.sources],
        )

    async def update_wards(self, ward_map: dict[str, str]) -> int:
        """Batch update ward column for multiple properties.

        Args:
            ward_map: Mapping of unique_id -> ward name.

        Returns:
            Number of rows updated.
        """
        if not ward_map:
            return 0
        async with self._transaction() as conn:
            cursor = await conn.executemany(
                "UPDATE properties SET ward = ? WHERE unique_id = ?",
                [(ward, uid) for uid, ward in ward_map.items()],
            )
        return cursor.rowcount

    async def get_properties_without_ward(
        self,
    ) -> list[dict[str, Any]]:
        """Get properties that don't have a ward set yet.

        Returns dicts with unique_id, postcode, latitude, longitude.
        """
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT unique_id, postcode, latitude, longitude
                FROM properties
                WHERE ward IS NULL
                """
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def save_property_images(
        self,
        unique_id: str,
        images: list[PropertyImage],
        *,
        _conn: aiosqlite.Connection | None = None,
    ) -> None:
        """Save property images to the database.

        Args:
            unique_id: Property unique ID.
            images: List of images to save.
            _conn: Explicit handle when joining the caller's owned transaction.
        """
        if not images:
            return

        async with self._transaction(conn=_conn) as conn:
            await upsert_property_images(conn, unique_id, images)

        logger.debug(
            "property_images_saved",
            unique_id=unique_id,
            image_count=len(images),
        )

    async def get_property_images(
        self, unique_id: str, *, _conn: aiosqlite.Connection | None = None
    ) -> list[PropertyImage]:
        """Read images from an existing database scope or a new snapshot."""
        async with self._read_connection(conn=_conn) as conn:
            return await load_property_images(conn, unique_id)

    async def get_merged_cache_memberships(
        self, property_ids: list[str] | None = None
    ) -> list[tuple[str, str]]:
        """Committed source ownership is the recovery record for cache consolidation.

        Include retired staging identities: their source listings and original
        cache directories survive a merge. Never infer permission from a proposal.
        """
        if property_ids == []:
            return []
        pairs: list[tuple[str, str]] = []
        async with self._read_connection() as conn:
            chunks = (
                [property_ids[i : i + 500] for i in range(0, len(property_ids), 500)]
                if property_ids is not None
                else [None]
            )
            for chunk in chunks:
                restriction = (
                    f" AND sl.merged_id IN ({','.join('?' for _ in chunk)})" if chunk else ""
                )
                cursor = await conn.execute(
                    "SELECT sl.unique_id, sl.merged_id FROM source_listings sl "
                    "JOIN properties p ON p.unique_id = sl.merged_id "
                    "WHERE sl.unique_id != sl.merged_id" + restriction + " ORDER BY 1, 2",
                    chunk or [],
                )
                pairs.extend((row[0], row[1]) for row in await cursor.fetchall())
        return pairs

    async def get_property_images_and_row(
        self, unique_id: str
    ) -> tuple[list[PropertyImage], Property | None, dict[PropertySource, ListingTextEvidence]]:
        """Read the images, property and source text from the same database snapshot."""
        async with self._read_connection() as conn:
            images = await load_property_images(conn, unique_id)
            prop_cursor = await conn.execute(
                "SELECT * FROM properties WHERE unique_id = ?",
                (unique_id,),
            )
            prop_row = await prop_cursor.fetchone()
            prop = row_to_property(prop_row) if prop_row is not None else None

            return images, prop, text_from_property_row(prop_row) if prop_row else {}

    async def get_properties_needing_commute(self) -> list[Property]:
        """Get properties with coordinates but no commute data.

        Used by the --backfill-commute command to find properties that
        can be sent to the TravelTime API.

        Returns:
            List of Property objects with lat/lon but no commute_minutes.
        """
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM properties
                WHERE latitude IS NOT NULL AND longitude IS NOT NULL
                  AND commute_minutes IS NULL
                """
            )
            rows = await cursor.fetchall()
            return [row_to_property(row) for row in rows]

    async def update_commute_data(
        self,
        commute_lookup: dict[str, tuple[int, TransportMode]],
    ) -> int:
        """Batch update commute_minutes and transport_mode for properties.

        Args:
            commute_lookup: Mapping of unique_id -> (minutes, transport_mode).

        Returns:
            Number of rows updated.
        """
        if not commute_lookup:
            return 0
        async with self._transaction() as conn:
            await conn.executemany(
                """
                UPDATE properties
                SET commute_minutes = ?, transport_mode = ?
                WHERE unique_id = ?
                """,
                [
                    (minutes, mode.value, unique_id)
                    for unique_id, (minutes, mode) in commute_lookup.items()
                ],
            )
        return len(commute_lookup)

    # ------------------------------------------------------------------
    # Source listings (Layer 1 of golden record pattern)
    # ------------------------------------------------------------------

    async def record_search_observations(self, properties: list[Property]) -> None:
        """Commit an area's receipts, price revisions and delivery decisions together.

        Unselected listings still refresh known prices. New observations do not
        establish canonical membership or authorize enrichment or analysis.
        """
        if not properties:
            return
        async with self._transaction() as conn:
            # Read the previous portal quote before replacing it. The selected
            # rent can be a lower offer from an entirely different portal.
            changes = await record_price_changes(
                conn,
                [(p.unique_id, p.price_pcm, p.source.value) for p in properties],
                search_receipts=True,
            )
            await retain_source_listings(conn, properties, search_receipt=True)
        logger.info("source_listings_upserted", count=len(properties))
        for change in changes:
            change.log()

    async def upsert_source_listings(self, properties: list[Property]) -> int:
        """Retain source fields for consolidation without recording a new price event."""
        if not properties:
            return 0
        async with self._transaction() as conn:
            await retain_source_listings(conn, properties)
        return len(properties)

    async def link_source_listings(self, links: list[tuple[str, str]]) -> None:
        """Link source listings to their golden record.

        Each tuple is (source_listing_unique_id, merged_property_unique_id).
        """
        if not links:
            return
        async with self._transaction() as conn:
            await conn.executemany(
                "UPDATE source_listings SET merged_id = ? WHERE unique_id = ?",
                [(merged_id, uid) for uid, merged_id in links],
            )
            await refresh_merged_projections(conn, {merged_id for _, merged_id in links})

    async def update_source_text(
        self, source_unique_id: str, evidence: ListingTextEvidence
    ) -> bool:
        """Apply dated text/corrections without touching prices or personal state."""
        async with self._transaction() as conn:
            cursor = await conn.execute(
                "SELECT description, text_json FROM source_listings WHERE unique_id = ?",
                (source_unique_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return False
            previous = text_from_source_row(row)
            if merge_listing_text(previous, evidence) == previous:
                return False
            linked = await apply_source_texts(conn, [(source_unique_id, evidence)])
            await refresh_merged_projections(conn, linked)
        return True

    async def get_all_known_source_ids(self) -> dict[str, set[str]]:
        """Get all source_ids grouped by property source.

        Queries the retained source inventory. Presence here does not prove
        that a previous search completed, so routine scraping must not use
        this set as a pagination completion marker.

        Returns:
            Dict mapping source name to set of source_ids.
        """
        async with self._read_connection() as conn:
            cursor = await conn.execute("SELECT source, source_id FROM source_listings")
            rows = await cursor.fetchall()
            result: dict[str, set[str]] = {}
            for source, source_id in rows:
                result.setdefault(source, set()).add(source_id)
            return result

    async def save_quality_analysis(
        self,
        unique_id: str,
        analysis: PropertyQualityAnalysis,
        *,
        _conn: aiosqlite.Connection | None = None,
    ) -> None:
        """Save a quality analysis result for a property.

        Args:
            unique_id: Property unique ID.
            analysis: PropertyQualityAnalysis instance.
            _conn: Explicit handle when joining the caller's owned transaction.
        """
        async with self._transaction(conn=_conn) as conn:
            # Use model_dump(mode="json") + json.dumps() instead of model_dump_json()
            # to guarantee valid JSON. Pydantic's Rust serializer can produce invalid
            # JSON for edge cases (e.g. NaN floats), while json.dumps() is strict.
            try:
                analysis_json = json.dumps(analysis.model_dump(mode="json"))
            except (ValueError, TypeError) as e:
                logger.error(
                    "analysis_json_serialization_failed",
                    unique_id=unique_id,
                    error=str(e),
                    exc_info=True,
                )
                return

            # Denormalize key fields for SQL filtering
            overall_rating = analysis.overall_rating
            condition_concerns = analysis.condition_concerns
            concern_severity = analysis.concern_severity

            # Extract denormalized fields from new analysis dimensions
            epc_rating = (
                analysis.listing_extraction.epc_rating if analysis.listing_extraction else None
            )
            has_outdoor_space = None
            if analysis.outdoor_space:
                availability = analysis.outdoor_space.effective_availability
                if availability != "unknown":
                    has_outdoor_space = availability == "yes"
            red_flag_count = (
                analysis.listing_red_flags.red_flag_count if analysis.listing_red_flags else None
            )

            # Compute fit_score for SQL-based sorting
            fit_score_val: int | None = None
            prop_cursor = await conn.execute(
                "SELECT bedrooms, postcode FROM properties WHERE unique_id = ?",
                (unique_id,),
            )
            prop_row = await prop_cursor.fetchone()
            if prop_row:
                analysis_dict = json.loads(analysis_json)
                fit_score_val = compute_fit_score(
                    analysis_dict, prop_row["bedrooms"] or 0, postcode=prop_row["postcode"]
                )

            from home_finder.filters.fit_score import FIT_SCORE_VERSION

            # created_at is the time of the analysis this row holds, so a reanalysis
            # moves it; nothing reads it as the first-analysed time.
            await conn.execute(
                """
                INSERT INTO quality_analyses (
                    property_unique_id, analysis_json, overall_rating,
                    condition_concerns, concern_severity, epc_rating,
                    has_outdoor_space, red_flag_count, fit_score,
                    fit_score_version, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(property_unique_id) DO UPDATE SET
                    analysis_json = excluded.analysis_json,
                    overall_rating = excluded.overall_rating,
                    condition_concerns = excluded.condition_concerns,
                    concern_severity = excluded.concern_severity,
                    epc_rating = excluded.epc_rating,
                    has_outdoor_space = excluded.has_outdoor_space,
                    red_flag_count = excluded.red_flag_count,
                    fit_score = excluded.fit_score,
                    fit_score_version = excluded.fit_score_version,
                    created_at = excluded.created_at
                """,
                (
                    unique_id,
                    analysis_json,
                    overall_rating,
                    condition_concerns,
                    concern_severity,
                    epc_rating,
                    has_outdoor_space,
                    red_flag_count,
                    fit_score_val,
                    FIT_SCORE_VERSION,
                    datetime.now(UTC).isoformat(),
                ),
            )
            provenance = analysis.analysis_provenance
            if (
                analysis.overall_rating is not None
                and analysis.analysis_failure is None
                and provenance is not None
                and provenance.visual_input_sha256 is not None
            ):
                # Completion and consumption commit together. A newer checkpoint
                # created for changed inputs must survive this older completion.
                await conn.execute(
                    "DELETE FROM visual_checkpoints WHERE property_id=? AND input_sha256=?",
                    (unique_id, provenance.visual_input_sha256),
                )
        logger.debug("quality_analysis_saved", unique_id=unique_id)

    async def get_quality_analysis(self, unique_id: str) -> PropertyQualityAnalysis | None:
        """Get quality analysis for a property.

        Args:
            unique_id: Property unique ID.

        Returns:
            PropertyQualityAnalysis if found, None otherwise.
        """
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                "SELECT analysis_json FROM quality_analyses WHERE property_unique_id = ?",
                (unique_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            return PropertyQualityAnalysis.model_validate_json(row["analysis_json"])

    async def update_floor_area(
        self, unique_id: str, floor_area_sqm: float, floor_area_source: str
    ) -> None:
        """Update floor area for a property (only if not already set)."""
        async with self._transaction() as conn:
            await conn.execute(
                """
                UPDATE properties
                SET floor_area_sqm = ?, floor_area_source = ?
                WHERE unique_id = ? AND floor_area_sqm IS NULL
                """,
                (floor_area_sqm, floor_area_source, unique_id),
            )

    # ------------------------------------------------------------------
    # User status tracking (Ticket 7)
    # ------------------------------------------------------------------

    async def update_user_status(
        self,
        unique_id: str,
        new_status: UserStatus,
        *,
        note: str | None = None,
        source: str = "web",
        telegram_update_id: int | None = None,
    ) -> UserStatus | None:
        """Update property user_status and log the event.

        Returns the previous status, or None if property not found. A replayed
        Telegram update raises DuplicateTelegramUpdateError without changing state.
        """
        async with self._transaction() as conn:
            if telegram_update_id is not None:
                if source != "telegram" or not 0 <= telegram_update_id < 2**63:
                    raise ValueError("Invalid Telegram update identity")
                cursor = await conn.execute(
                    "SELECT 1 FROM status_events WHERE telegram_update_id = ?",
                    (telegram_update_id,),
                )
                if await cursor.fetchone():
                    raise DuplicateTelegramUpdateError
            cursor = await conn.execute(
                "SELECT user_status FROM properties WHERE unique_id = ?",
                (unique_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None

            from_status = row["user_status"] or "new"

            await conn.execute(
                "UPDATE properties SET user_status = ? WHERE unique_id = ?",
                (new_status.value, unique_id),
            )
            await conn.execute(
                """INSERT INTO status_events
                   (property_unique_id, from_status, to_status, note, source, telegram_update_id)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (unique_id, from_status, new_status.value, note, source, telegram_update_id),
            )
            await suppress_stopped_deliveries(conn, unique_id)
        logger.debug(
            "user_status_updated",
            unique_id=unique_id,
            from_status=from_status,
            to_status=new_status.value,
        )
        return UserStatus(from_status)

    async def get_status_history(self, unique_id: str) -> list[dict[str, Any]]:
        """Get status change history for a property, ordered chronologically."""
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                """SELECT from_status, to_status, note, source, created_at
                   FROM status_events
                   WHERE property_unique_id = ?
                   ORDER BY created_at ASC""",
                (unique_id,),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Viewing messages (Ticket 8)
    # ------------------------------------------------------------------

    async def get_viewing_message(self, unique_id: str) -> str | None:
        """Get cached viewing message for a property."""
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                "SELECT message FROM viewing_messages WHERE property_unique_id = ?",
                (unique_id,),
            )
            row = await cursor.fetchone()
            return row["message"] if row else None

    async def save_viewing_message(self, unique_id: str, message: str) -> None:
        """Save or replace a viewing message for a property."""
        async with self._transaction() as conn:
            await conn.execute(
                """INSERT INTO viewing_messages (property_unique_id, message)
                   VALUES (?, ?)
                   ON CONFLICT(property_unique_id) DO UPDATE SET
                       message = excluded.message,
                       created_at = CURRENT_TIMESTAMP""",
                (unique_id, message),
            )

    async def delete_viewing_message(self, unique_id: str) -> None:
        """Delete cached viewing message (for regeneration)."""
        async with self._transaction() as conn:
            await conn.execute(
                "DELETE FROM viewing_messages WHERE property_unique_id = ?",
                (unique_id,),
            )

    # ------------------------------------------------------------------
    # Price history (Ticket 10)
    # ------------------------------------------------------------------

    async def detect_and_record_price_change(
        self,
        unique_id: str,
        new_price: int,
        source: str | None = None,
    ) -> int | None:
        """Compare new_price against DB; record change if different.

        When a price change is detected, also recomputes the rule-based
        value rating and fit_score in quality_analyses (if analysis exists).
        Clears the stale LLM quality_adjusted_rating since it was assessed
        at the old price.

        Returns change_amount (negative = drop) or None if no change / not found.
        """
        async with self._transaction() as conn:
            changes = await record_price_changes(conn, [(unique_id, new_price, source)])
        if not changes:
            return None
        change = changes[0]
        change.log()
        return change.amount

    async def get_price_history(self, unique_id: str) -> list[dict[str, Any]]:
        """Get price change history for a property, newest first."""
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                """SELECT old_price, new_price, change_amount, source, detected_at
                   FROM price_history
                   WHERE property_unique_id = ?
                   ORDER BY detected_at DESC, id DESC""",
                (unique_id,),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_unsent_price_drops(self) -> list[dict[str, Any]]:
        """Get properties with unnotified price drops for Telegram alerts."""
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                """SELECT p.unique_id, p.title, p.postcode, p.first_seen, p.url,
                          ph.old_price, ph.new_price, ph.change_amount
                   FROM properties p
                   JOIN price_history ph ON ph.property_unique_id = p.unique_id
                   WHERE p.price_drop_notified = 0
                     AND ph.change_amount < 0
                     AND p.notification_status = 'sent'
                     AND ph.id = (SELECT MAX(id) FROM price_history
                                  WHERE property_unique_id = p.unique_id)
                   ORDER BY ph.id DESC"""
            )
            rows = await cursor.fetchall()
            # Deduplicate: only latest drop per property
            seen: set[str] = set()
            results: list[dict[str, Any]] = []
            for row in rows:
                uid = row["unique_id"]
                if uid not in seen:
                    seen.add(uid)
                    results.append(dict(row))
            return results

    async def mark_price_drop_notified(self, unique_id: str) -> None:
        """Mark a property's price drop as notified."""
        async with self._transaction() as conn:
            await conn.execute(
                "UPDATE properties SET price_drop_notified = 1 WHERE unique_id = ?",
                (unique_id,),
            )

    # ------------------------------------------------------------------
    # Enquiry log (Ticket 9)
    # ------------------------------------------------------------------

    async def log_enquiry(self, result: dict[str, Any]) -> None:
        """Record an enquiry attempt (INSERT or UPDATE on conflict)."""
        async with self._transaction() as conn:
            await conn.execute(
                """INSERT INTO enquiry_log
                   (property_unique_id, portal, message, status,
                    submitted_at, error, screenshot_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(property_unique_id, portal) DO UPDATE SET
                       status = excluded.status,
                       submitted_at = excluded.submitted_at,
                       error = excluded.error,
                       screenshot_path = excluded.screenshot_path""",
                (
                    result["property_unique_id"],
                    result["portal"],
                    result["message"],
                    result["status"],
                    result.get("submitted_at"),
                    result.get("error"),
                    result.get("screenshot_path"),
                ),
            )

    async def get_enquiries_for_property(self, unique_id: str) -> list[dict[str, Any]]:
        """Get all enquiry attempts for a property."""
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                "SELECT * FROM enquiry_log WHERE property_unique_id = ? ORDER BY created_at DESC",
                (unique_id,),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def has_enquiry(self, unique_id: str, portal: str) -> bool:
        """Check if an enquiry has already been submitted for this property+portal."""
        async with self._read_connection() as conn:
            cursor = await conn.execute(
                """SELECT 1 FROM enquiry_log
                   WHERE property_unique_id = ? AND portal = ? AND status = 'submitted'""",
                (unique_id, portal),
            )
            return await cursor.fetchone() is not None

    # ------------------------------------------------------------------
    # Off-market detection
    # ------------------------------------------------------------------

    async def mark_off_market(self, unique_id: str, *, reason: str | None = None) -> bool:
        """Mark a property as off-market. Preserves original off_market_since date.

        Returns True if the row was updated, False if property not found.
        """
        async with self._transaction() as conn:
            now = datetime.now(UTC).isoformat()
            cursor = await conn.execute(
                """
                UPDATE properties
                SET is_off_market = 1,
                    off_market_since = COALESCE(off_market_since, ?),
                    off_market_reason = COALESCE(off_market_reason, ?)
                WHERE unique_id = ?
                """,
                (now, reason, unique_id),
            )
            if cursor.rowcount:
                await suppress_stopped_deliveries(conn, unique_id)
        updated = cursor.rowcount > 0
        if updated:
            logger.info(
                "property_marked_off_market",
                unique_id=unique_id,
                reason=reason,
            )
        return updated

    async def mark_returned_to_market(self, unique_id: str) -> bool:
        """Clear off-market flag and append to history.

        Before clearing, reads current off_market_since/reason and appends
        a ``{"off": ..., "back": ..., "reason": ...}`` entry to
        ``off_market_history``.

        Returns True if the row was updated, False if property not found.
        """
        async with self._transaction() as conn:
            now = datetime.now(UTC).isoformat()

            # Read current off-market state for history
            cursor = await conn.execute(
                "SELECT off_market_since, off_market_reason, off_market_history "
                "FROM properties WHERE unique_id = ?",
                (unique_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return False

            # Build history entry
            history: list[dict[str, str | None]] = []
            if row["off_market_history"]:
                with contextlib.suppress(json.JSONDecodeError, TypeError):
                    history = json.loads(row["off_market_history"])
            if row["off_market_since"]:
                history.append(
                    {
                        "off": row["off_market_since"],
                        "back": now,
                        "reason": row["off_market_reason"],
                    }
                )

            cursor = await conn.execute(
                """
                UPDATE properties
                SET is_off_market = 0,
                    off_market_since = NULL,
                    off_market_reason = NULL,
                    off_market_history = ?
                WHERE unique_id = ?
                """,
                (json.dumps(history) if history else None, unique_id),
            )
        updated = cursor.rowcount > 0
        if updated:
            logger.info("property_returned_to_market", unique_id=unique_id)
        return updated

    async def get_properties_for_off_market_check(
        self, *, sources: set[str] | None = None
    ) -> list[dict[str, Any]]:
        """Get golden records with per-source URLs for off-market checking.

        For each golden record, prefers source_listings (authoritative) when
        linked rows exist, falling back to properties.source_urls JSON for
        legacy records without linkage.

        Returns list of dicts with keys:
            unique_id, url, source, source_urls, is_off_market,
            source_listings (list of dicts with unique_id, source, url,
            is_off_market, last_checked_at — or empty list for legacy).
        """
        async with self._read_connection() as conn:
            # Step 1: Get eligible golden records
            cursor = await conn.execute(
                """
                SELECT unique_id, url, source, source_urls, is_off_market
                FROM properties
                WHERE COALESCE(enrichment_status, 'enriched') != 'pending'
                  AND notification_status NOT IN
                      ('pending_enrichment', 'pending_analysis', 'dropped')
                ORDER BY first_seen DESC
                """
            )
            rows = await cursor.fetchall()
            golden_records = [dict(row) for row in rows]

            if not golden_records:
                return []

            # Step 2: Batch-fetch all linked source_listings
            all_ids = [r["unique_id"] for r in golden_records]
            placeholders = ",".join("?" * len(all_ids))
            cursor = await conn.execute(
                f"""
                SELECT unique_id, source, url, merged_id, is_off_market, last_checked_at
                FROM source_listings
                WHERE merged_id IN ({placeholders})
                """,
                all_ids,
            )
            sl_rows = await cursor.fetchall()

            # Group source_listings by merged_id
            sl_by_merged: dict[str, list[dict[str, Any]]] = {}
            for sl_row in sl_rows:
                sl = dict(sl_row)
                sl_by_merged.setdefault(sl["merged_id"], []).append(sl)

            # Step 3: Attach source_listings to golden records
            results: list[dict[str, Any]] = []
            for gr in golden_records:
                linked_sls = sl_by_merged.get(gr["unique_id"], [])
                gr["source_listings"] = linked_sls
                results.append(gr)

            # Step 4: Filter by source if requested
            if sources:
                filtered = []
                for r in results:
                    # Check source_listings first
                    if r["source_listings"] and any(
                        sl["source"] in sources for sl in r["source_listings"]
                    ):
                        filtered.append(r)
                        continue
                    # Also check primary source and source_urls JSON
                    # (covers partial linkage and legacy records)
                    if r["source"] in sources:
                        filtered.append(r)
                        continue
                    if r.get("source_urls"):
                        try:
                            urls_dict = json.loads(r["source_urls"])
                            if any(s in sources for s in urls_dict):
                                filtered.append(r)
                        except (json.JSONDecodeError, TypeError):
                            pass
                results = filtered

            return results

    # ------------------------------------------------------------------
    # Per-source off-market tracking (source_listings)
    # ------------------------------------------------------------------

    async def mark_source_listing_off_market(self, unique_id: str, reason: str) -> bool:
        """Mark a source_listing as off-market. Preserves original timestamp.

        Returns True if the row was updated, False if not found.
        """
        async with self._transaction() as conn:
            now = datetime.now(UTC).isoformat()
            cursor = await conn.execute(
                """
                UPDATE source_listings
                SET is_off_market = 1,
                    off_market_since = COALESCE(off_market_since, ?),
                    off_market_reason = ?
                WHERE unique_id = ?
                """,
                (now, reason, unique_id),
            )
        return cursor.rowcount > 0

    async def mark_source_listing_active(self, unique_id: str) -> bool:
        """Clear off-market flags on a source_listing (return-to-market).

        Returns True if the row was updated, False if not found.
        """
        async with self._transaction() as conn:
            cursor = await conn.execute(
                """
                UPDATE source_listings
                SET is_off_market = 0, off_market_since = NULL, off_market_reason = NULL
                WHERE unique_id = ?
                """,
                (unique_id,),
            )
        return cursor.rowcount > 0

    async def update_source_listing_last_checked(self, unique_id: str) -> bool:
        """Stamp last_checked_at on a source_listing.

        Returns True if the row was updated, False if not found.
        """
        async with self._transaction() as conn:
            now = datetime.now(UTC).isoformat()
            cursor = await conn.execute(
                "UPDATE source_listings SET last_checked_at = ? WHERE unique_id = ?",
                (now, unique_id),
            )
        return cursor.rowcount > 0

    async def update_property_last_checked(self, unique_id: str) -> bool:
        """Stamp last_checked_at on a golden record.

        Returns True if the row was updated, False if not found.
        """
        async with self._transaction() as conn:
            now = datetime.now(UTC).isoformat()
            cursor = await conn.execute(
                "UPDATE properties SET last_checked_at = ? WHERE unique_id = ?",
                (now, unique_id),
            )
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _row_to_tracked_property(self, row: aiosqlite.Row) -> TrackedProperty:
        """Convert a database row to a TrackedProperty.

        Args:
            row: Database row.

        Returns:
            TrackedProperty instance.
        """
        notified_at = datetime.fromisoformat(row["notified_at"]) if row["notified_at"] else None
        return TrackedProperty(
            property=row_to_property(row),
            commute_minutes=row["commute_minutes"],
            transport_mode=(
                TransportMode(row["transport_mode"]) if row["transport_mode"] else None
            ),
            notification_status=NotificationStatus(row["notification_status"]),
            notified_at=notified_at,
        )
