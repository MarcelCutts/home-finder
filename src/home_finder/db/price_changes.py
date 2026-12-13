"""Price revisions, alert eligibility and derived ratings share the caller's transaction."""

import json
from collections.abc import Sequence
from dataclasses import dataclass

import aiosqlite

from home_finder.analysis.value import assess_value
from home_finder.db.delivery import enqueue_price_drop
from home_finder.db.listing_projection import projected_price_range
from home_finder.db.sql import id_batches
from home_finder.filters.fit_score import FIT_SCORE_VERSION, compute_fit_score
from home_finder.logging import get_logger
from home_finder.models.quality import decode_quality_section

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class PriceChange:
    unique_id: str
    old_price: int
    new_price: int
    source: str | None

    @property
    def amount(self) -> int:
        return self.new_price - self.old_price

    def log(self) -> None:
        """Report a revision only after its enclosing write has committed."""
        logger.info(
            "price_change_detected",
            unique_id=self.unique_id,
            old_price=self.old_price,
            new_price=self.new_price,
            change=self.amount,
        )


async def record_price_changes(
    conn: aiosqlite.Connection,
    quotes: Sequence[tuple[str, int, str | None]],
    *,
    search_receipts: bool = False,
) -> list[PriceChange]:
    """Compare (listing ID, price, source) receipts with known homes in receipt order."""
    known: dict[str, tuple[int, aiosqlite.Row]] = {}
    prior_quotes: dict[str, int | None] = {}
    for placeholders, batch in id_batches(uid for uid, _, _ in quotes):
        async with conn.execute(
            f"""SELECT p.unique_id, p.price_pcm, p.source, p.url, p.sources, p.source_urls,
                       p.min_price, p.max_price, s.price_pcm AS prior_quote
                FROM properties p LEFT JOIN source_listings s
                  ON s.unique_id = p.unique_id AND s.is_backfilled = 0
                WHERE p.unique_id IN ({placeholders})""",
            batch,
        ) as cursor:
            for row in await cursor.fetchall():
                known[row["unique_id"]] = row["price_pcm"], row
                prior_quotes[row["unique_id"]] = row["prior_quote"]

    changes = []
    for uid, price, source in quotes:
        if uid not in known:
            continue
        old_price, home = known[uid]
        if source is not None and source not in {home["source"], "cross_platform"}:
            logger.warning("price_observation_source_mismatch", unique_id=uid)
            continue
        if search_receipts:
            if prior_quotes[uid] == price:
                continue
            prior_quotes[uid] = price
        if old_price == price:
            continue
        change = PriceChange(uid, old_price, price, source)
        await _record_revision(conn, change, home)
        known[uid] = price, home
        changes.append(change)
    return changes


async def _record_revision(
    conn: aiosqlite.Connection, change: PriceChange, home: aiosqlite.Row
) -> None:
    uid, price = change.unique_id, change.new_price
    # A lower quote from another portal can affect the selected price without
    # changing the amount that the canonical portal actually advertised.
    if change.source != "cross_platform":
        await conn.execute(
            """UPDATE source_listings SET price_pcm = ?
               WHERE unique_id = ? AND (merged_id = ? OR merged_id IS NULL)""",
            (price, uid, uid),
        )
    async with conn.execute(
        "SELECT source, url, price_pcm, is_backfilled FROM source_listings WHERE merged_id = ?",
        (uid,),
    ) as cursor:
        bounds = projected_price_range(home, list(await cursor.fetchall()), price)

    history = await conn.execute(
        """INSERT INTO price_history
           (property_unique_id, old_price, new_price, change_amount, source)
           VALUES (?, ?, ?, ?, ?)""",
        (uid, change.old_price, price, change.amount, change.source),
    )
    await conn.execute(
        """UPDATE properties SET price_pcm = ?, min_price = ?, max_price = ?,
           price_drop_notified = 0 WHERE unique_id = ?""",
        (price, *bounds, uid),
    )

    # An in-flight or uncertain alert retains its receipts and requires review.
    await conn.execute(
        """UPDATE notification_deliveries SET state='suppressed',
           reason='superseded_price',updated_at=CURRENT_TIMESTAMP
           WHERE property_id=? AND kind='price_drop' AND next_part=0
             AND state IN ('queued','ready','waiting','blocked')""",
        (uid,),
    )
    if change.amount < 0:
        assert history.lastrowid is not None
        await enqueue_price_drop(conn, uid, history.lastrowid, change.old_price, price)
    await _refresh_value(conn, uid, price)


async def _refresh_value(conn: aiosqlite.Connection, uid: str, price: int) -> None:
    """Recompute price-dependent fields, preserving other evidence and historical JSON."""
    cursor = await conn.execute(
        "SELECT q.analysis_json, p.postcode, p.bedrooms "
        "FROM quality_analyses q JOIN properties p ON p.unique_id = q.property_unique_id "
        "WHERE q.property_unique_id = ?",
        (uid,),
    )
    row = await cursor.fetchone()
    if not row or not row["analysis_json"]:
        return

    try:
        analysis = json.loads(row["analysis_json"])
        # Some historical assessments stored sections as nested JSON strings.
        # Refresh only the price-dependent section and keep all other evidence.
        if isinstance(analysis, dict) and isinstance(analysis.get("value"), str):
            analysis["value"] = decode_quality_section(analysis["value"])
    except (json.JSONDecodeError, TypeError):
        analysis = None
    if not isinstance(analysis, dict) or not isinstance(analysis.get("value"), dict | None):
        # Preserve the original evidence. Its old score is no longer trustworthy.
        await conn.execute(
            "UPDATE quality_analyses SET fit_score=NULL WHERE property_unique_id=?", (uid,)
        )
        logger.warning("value_recompute_skipped", unique_id=uid, reason="invalid_analysis")
        return

    bedrooms = row["bedrooms"] or 0
    postcode = row["postcode"]
    value = assess_value(price, postcode, bedrooms)
    analysis["value"] = {
        **(analysis.get("value") or {}),
        "area_average": value.area_average,
        "difference": value.difference,
        "rating": value.rating,
        "note": value.note,
        "quality_adjusted_rating": None,
        "quality_adjusted_note": "",
    }
    fit = compute_fit_score(analysis, bedrooms, postcode=postcode)
    await conn.execute(
        """UPDATE quality_analyses SET analysis_json = ?, fit_score = ?, fit_score_version = ?
           WHERE property_unique_id = ?""",
        (json.dumps(analysis), fit, FIT_SCORE_VERSION, uid),
    )
