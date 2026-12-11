"""Read and write image evidence inside the caller's database scope."""

from collections.abc import Iterable, Sequence

import aiosqlite
from pydantic import ValidationError

from home_finder.db.batches import id_batches
from home_finder.logging import get_logger
from home_finder.models import PropertyImage

logger = get_logger(__name__)


async def load_images_by_property(
    conn: aiosqlite.Connection, unique_ids: Iterable[str]
) -> dict[str, list[PropertyImage]]:
    """Keep gallery insertion order stable for cache indexes and delivery snapshots."""
    images: dict[str, list[PropertyImage]] = {}
    for placeholders, batch in id_batches(dict.fromkeys(unique_ids)):
        async with conn.execute(
            f"""SELECT property_unique_id, source, url, image_type, floorplan_origin
                FROM property_images WHERE property_unique_id IN ({placeholders})
                ORDER BY property_unique_id, image_type, id""",
            batch,
        ) as cursor:
            # Yield to other tasks between groups even for very large galleries.
            # A malformed historical item must not block every other home.
            invalid = 0
            while rows := await cursor.fetchmany(512):
                for row in rows:
                    try:
                        image = PropertyImage(
                            source=row["source"],
                            url=row["url"],
                            image_type=row["image_type"],
                            floorplan_origin=row["floorplan_origin"],
                        )
                    except ValidationError:
                        invalid += 1
                        if invalid == 1:
                            first_invalid_id = row["property_unique_id"]
                        continue
                    images.setdefault(row["property_unique_id"], []).append(image)
            if invalid:
                logger.warning(
                    "stored_images_skipped", count=invalid, first_property_id=first_invalid_id
                )
    return images


async def load_property_images(conn: aiosqlite.Connection, unique_id: str) -> list[PropertyImage]:
    """Read one gallery and its plans with the same ordering as bulk reads."""
    return (await load_images_by_property(conn, [unique_id])).get(unique_id, [])


async def upsert_property_images(
    conn: aiosqlite.Connection, unique_id: str, images: Sequence[PropertyImage]
) -> None:
    """Preserve source declarations inside the caller's existing transaction."""
    if not images:
        return
    await conn.executemany(
        """INSERT INTO property_images
           (property_unique_id, source, url, image_type, floorplan_origin)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(property_unique_id, url) DO UPDATE SET
               source = excluded.source,
               image_type = excluded.image_type,
               floorplan_origin = excluded.floorplan_origin
           WHERE (excluded.image_type = 'floorplan'
                  AND excluded.floorplan_origin = 'source_declared')
              OR (property_images.image_type = 'floorplan'
                  AND property_images.floorplan_origin = 'unknown'
                  AND excluded.image_type = 'gallery')""",
        [
            (unique_id, img.source.value, str(img.url), img.image_type, img.floorplan_origin)
            for img in images
        ],
    )
