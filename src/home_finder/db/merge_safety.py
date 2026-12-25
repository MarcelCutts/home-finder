"""Preservation gates for retiring pending rows during canonical matching.

Established homes need a reversible membership operation. This narrow gate only
permits disposal of staging rows before user, delivery or analysis history exists.
Run it inside the transaction that will change membership and delete those rows.
"""

from collections.abc import Iterable

import aiosqlite

from home_finder.db.listing_projection import SourceMembership

_PROTECTED_CHILDREN = (
    ("property_images", "property_unique_id"),
    ("quality_analyses", "property_unique_id"),
    ("status_events", "property_unique_id"),
    ("viewing_messages", "property_unique_id"),
    ("price_history", "property_unique_id"),
    ("enquiry_log", "property_unique_id"),
    ("source_aliases", "anchor_id"),
    ("paid_attempts", "property_id"),
    ("notification_deliveries", "property_id"),
)


class MergeBlockedError(Exception):
    """A proposed retirement or reassociation requires history-aware review."""

    def __init__(self, blockers: dict[str, list[str]]) -> None:
        self.blockers = blockers
        super().__init__("Merge requires review: " + ", ".join(sorted(blockers)))


async def ensure_canonical_source_owner(conn: aiosqlite.Connection, unique_id: str) -> None:
    """A stale proposal cannot steal its canonical source from an accepted home."""
    async with conn.execute(
        "SELECT merged_id FROM source_listings WHERE unique_id = ?", (unique_id,)
    ) as cursor:
        source = await cursor.fetchone()
    if source is not None and source[0] not in {None, unique_id}:
        raise MergeBlockedError({unique_id: ["canonical_source_owned_by_other_home"]})


async def staging_blockers(
    conn: aiosqlite.Connection, unique_ids: Iterable[str]
) -> dict[str, list[str]]:
    """Inspect live state under the caller's write lock, without modifying it."""
    blockers: dict[str, list[str]] = {}
    for uid in sorted(set(unique_ids)):
        reasons: list[str] = []
        async with conn.execute("SELECT * FROM properties WHERE unique_id = ?", (uid,)) as cur:
            row = await cur.fetchone()
        if row is not None:
            if row["enrichment_recovery_requested_at"]:
                reasons.append("processing_recovery")
            if row["enrichment_status"] != "pending":
                reasons.append("established_property")
            if row["notification_status"] != "pending_enrichment" or row["notified_at"]:
                reasons.append("delivery_state")
            if row["user_status"] != "new":
                reasons.append("user_state")
            if row["analysis_attempts"]:
                reasons.append("analysis_attempts")
            if not reasons:
                # Retirement moves provider rows, not the donor's projection.
                # A portal retained only in legacy JSON would otherwise vanish.
                async with conn.execute(
                    "SELECT source, url FROM source_listings WHERE merged_id=? OR unique_id=?",
                    (uid, uid),
                ) as cur:
                    members = list(await cur.fetchall())
                if not SourceMembership.from_row(row).represented_by(members):
                    reasons.append("unrepresented_source_listing")
        for table, column in _PROTECTED_CHILDREN:
            async with conn.execute(
                f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1", (uid,)
            ) as cur:
                if await cur.fetchone() is not None:
                    reasons.append(table)
        if reasons:
            blockers[uid] = reasons
    return blockers


async def ensure_staging_merge(
    conn: aiosqlite.Connection, anchor_id: str, absorbed_ids: list[str]
) -> None:
    """Reject the whole group before any source link or projection is changed."""
    async with conn.execute("SELECT 1 FROM properties WHERE unique_id = ?", (anchor_id,)) as cur:
        if await cur.fetchone() is None:
            raise MergeBlockedError({anchor_id: ["missing_anchor"]})
    blockers = await staging_blockers(conn, absorbed_ids)
    for uid in absorbed_ids:
        async with conn.execute(
            "SELECT merged_id FROM source_listings WHERE unique_id = ?", (uid,)
        ) as cur:
            source = await cur.fetchone()
        if source is None:
            blockers.setdefault(uid, []).append("missing_source_listing")
        elif source["merged_id"] not in {None, anchor_id, *absorbed_ids}:
            blockers.setdefault(uid, []).append("source_owned_by_other_canonical")
    if blockers:
        raise MergeBlockedError(blockers)
