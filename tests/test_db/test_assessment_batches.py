"""Queue caps apply before hydration, while counts include the entire backlog."""

from datetime import UTC, datetime

import pytest
from pydantic import HttpUrl

from home_finder.db import PropertyStorage
from home_finder.models import PropertyImage, PropertySource
from home_finder.models.notifications import NotificationPolicy


@pytest.fixture
async def storage():
    async with PropertyStorage(":memory:") as db:
        yield db


@pytest.fixture
async def image_reads(storage):
    queries = []
    conn = await storage._get_connection()

    def capture(sql):
        if "from property_images" in " ".join(sql.lower().split()):
            queries.append(sql)

    await conn.set_trace_callback(capture)
    try:
        yield queries
    finally:
        await conn.set_trace_callback(None)


def gallery(name):
    return PropertyImage(
        source=PropertySource.OPENRENT,
        url=HttpUrl(f"https://example.org/{name}.jpg"),
        image_type="gallery",
    )


async def test_chunked_images_stay_with_their_home_and_preserve_order(
    storage, make_merged_property, image_reads
):
    # Put gallery items in reverse lexical order and an inferred plan first.
    first = make_merged_property(
        images=(gallery("z"), gallery("a")),
        floorplan=gallery("old").model_copy(update={"image_type": "floorplan"}),
    )
    last = make_merged_property(images=(gallery("other"),))
    items = [first, *(make_merged_property() for _ in range(499)), last]
    await storage.processing.save_pre_analysis_properties(items, {})
    declared = gallery("plan").model_copy(
        update={"image_type": "floorplan", "floorplan_origin": "source_declared"}
    )
    await storage.save_property_images(first.unique_id, [declared])

    for read in (
        storage.get_recent_properties_for_dedup,
        storage.processing.get_pending_analysis_properties,
    ):
        image_reads.clear()
        homes = {home.unique_id: home for home in await read()}
        assert len(image_reads) == 2
        assert len(homes) == 501
        assert homes[first.unique_id].images == first.images
        assert homes[first.unique_id].floorplan == declared
        assert homes[last.unique_id].images == last.images
        assert sum(len(home.images) for home in homes.values()) == 3


@pytest.mark.parametrize("refresh", [False, True])
async def test_only_selected_homes_load_images_but_all_eligible_homes_count(
    storage, make_merged_property, make_quality_analysis, image_reads, refresh
):
    seen = datetime.now(UTC)
    items = [
        make_merged_property(
            source_id=name, first_seen=seen, images=(gallery(name),), postcode=postcode
        )
        for name, postcode in [("c", "E8 3RH"), ("b", "E8 3RH"), ("a", "E8 3RH"), ("x", "E9 7AD")]
    ]
    await storage.processing.save_pre_analysis_properties(items, {})
    if refresh:
        for home in items:
            await storage.processing.complete_analysis(home.unique_id, make_quality_analysis())
        await storage.processing.request_reanalysis([home.unique_id for home in items])

    # Damaged evidence outside the allowance cannot interrupt today's work.
    async with storage._transaction() as conn:
        await conn.execute(
            "UPDATE property_images SET url='invalid' WHERE property_unique_id=?",
            (items[0].unique_id,),
        )

    async def load(limit):
        if refresh:
            return await storage.processing.reanalysis_batch(limit=limit, outcode="e8")
        return await storage.processing.pending_analysis_batch(
            limit=limit, exclude_ids={items[-1].unique_id, *(f"missing-{i}" for i in range(1200))}
        )

    image_reads.clear()
    empty = await load(0)
    assert empty.total == 3
    assert empty.properties == []
    assert not image_reads

    batch = await load(2)
    assert batch.total == 3
    assert [home.unique_id for home in batch.properties] == [items[2].unique_id, items[1].unique_id]
    assert [home.images for home in batch.properties] == [items[2].images, items[1].images]
    assert len(image_reads) == 1


async def test_bad_stored_media_cannot_block_other_photos_or_homes(
    storage, make_merged_property, make_quality_analysis
):
    damaged = make_merged_property(images=(gallery("bad"), gallery("good")))
    intact = make_merged_property(images=(gallery("intact"),))
    await storage.processing.save_pre_analysis_properties([damaged, intact], {})
    for home in (damaged, intact):
        await storage.processing.complete_analysis(
            home.unique_id,
            make_quality_analysis(),
            notification_policy=NotificationPolicy(min_fit_score=0),
        )
    key = f"discovery:{damaged.unique_id}"
    delivery = await storage.deliveries.get(key)
    assert delivery is not None and delivery["snapshot_json"]
    await storage.processing.request_reanalysis([damaged.unique_id, intact.unique_id])

    async with storage._transaction() as conn:
        await conn.execute(
            "UPDATE property_images SET url='malformed' WHERE url=?",
            (str(damaged.images[0].url),),
        )
        await conn.execute(
            "UPDATE properties SET image_url='malformed' WHERE unique_id=?", (damaged.unique_id,)
        )

    for read in (storage.get_recent_properties_for_dedup, storage.processing.get_reanalysis_queue):
        homes = {home.unique_id: home for home in await read()}
        assert homes[damaged.unique_id].images == (gallery("good"),)
        assert homes[damaged.unique_id].canonical.image_url is None
        assert homes[intact.unique_id].images == intact.images
    assert await storage.deliveries.get(key) == delivery
    async with (
        storage._read_connection() as conn,
        conn.execute("SELECT COUNT(*) FROM property_images WHERE url='malformed'") as cur,
    ):
        assert (await cur.fetchone())[0] == 1
