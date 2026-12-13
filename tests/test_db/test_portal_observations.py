"""Portal identity, observed prices and selected rent across restarts."""

import json
from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest

from home_finder.db import PropertyStorage
from home_finder.db.migrations import MIGRATIONS
from home_finder.matching.deduplication import Deduplicator
from home_finder.models import PropertySource
from home_finder.pipeline.matching import consolidate_candidates


@pytest.mark.parametrize("older_retry", [False, True])
async def test_declared_portal_without_a_link_survives_matching(
    tmp_path, make_merged_property, older_retry
):
    path = str(tmp_path / "legacy.db")
    now = datetime.now(UTC)
    anchor = make_merged_property(
        sources=(PropertySource.OPENRENT, PropertySource.RIGHTMOVE),
        first_seen=now - timedelta(days=10),
        max_price=2200,
    )
    pending = make_merged_property(
        sources=(PropertySource.ZOOPLA,),
        first_seen=now - timedelta(days=15 if older_retry else 5),
    )
    async with PropertyStorage(path) as db:
        await db.save_merged_property(anchor)
        await db.processing.save_unenriched_property(pending, attempted=False)
        async with db._transaction() as conn:
            await conn.execute(
                "UPDATE properties SET source_urls=? WHERE unique_id=?",
                (json.dumps({"openrent": str(anchor.canonical.url)}), anchor.unique_id),
            )

    async with PropertyStorage(path) as db:
        (retry,) = await db.processing.get_unenriched_properties()
        result = await consolidate_candidates(
            Deduplicator(enable_cross_platform=True), [retry], db, {retry.unique_id}
        )
        assert result.anchors_updated == 1
        (home,) = await db.get_recent_properties_for_dedup()
        assert set(home.sources) == set(anchor.sources + pending.sources)
        assert PropertySource.RIGHTMOVE not in home.source_urls
        assert home.max_price == 2200


@pytest.mark.parametrize("invalid", ["", "relative/path", None])
async def test_bad_secondary_url_preserves_valid_links_and_unrelated_homes(
    tmp_path, make_merged_property, invalid
):
    path = str(tmp_path / "blank.db")
    home = make_merged_property()
    peer = make_merged_property()
    urls = {"openrent": str(home.canonical.url), "rightmove": invalid}
    async with PropertyStorage(path) as db:
        await db.save_merged_property(home)
        await db.save_merged_property(peer)
        async with db._transaction() as conn:
            await conn.execute(
                "UPDATE properties SET source_urls=? WHERE unique_id=?",
                (json.dumps(urls), home.unique_id),
            )
    async with PropertyStorage(path) as db:
        homes = {p.unique_id: p for p in await db.get_recent_properties_for_dedup()}
        assert set(homes) == {home.unique_id, peer.unique_id}
        assert homes[home.unique_id].source_urls == home.source_urls
        assert PropertySource.RIGHTMOVE in homes[home.unique_id].sources
        assert (await db.web.get_property_card(home.unique_id))["source_urls_dict"] == urls


@pytest.mark.parametrize("primary_quote", [2000, 1950, 1900])
async def test_changed_slug_then_replayed_or_changed_primary_quote(
    tmp_path, make_merged_property, primary_quote
):
    path = str(tmp_path / "receipts.db")
    anchor = make_merged_property(sources=(PropertySource.ZOOPLA,), price_pcm=2000)
    url = "https://www.openrent.co.uk/property-to-rent/london/flat-mare-street/42"
    earlier = make_merged_property(source_id="42", price_pcm=1950, url=url)
    current = make_merged_property(
        source_id="42", price_pcm=1950, url=url.replace("street/", "street-e8/")
    )
    async with PropertyStorage(path) as db:
        await db.save_merged_property(anchor)
        await db.mark_notified(anchor.unique_id)
        # A previous search retained the receipt but did not select this home.
        await db.record_search_observations([earlier.canonical])

    async with PropertyStorage(path) as db:
        await db.record_search_observations([current.canonical])
        (candidate,) = await db.filter_new_merged([current])
        await db.processing.save_unenriched_property(candidate, attempted=False)
        result = await consolidate_candidates(
            Deduplicator(enable_cross_platform=True), [candidate], db, set()
        )
        assert result.anchors_updated == 1 and not result.unmatched_candidates
        (key,) = await db.deliveries.pending()

    async with PropertyStorage(path) as db:
        quote = anchor.canonical.model_copy(update={"price_pcm": primary_quote})
        await db.record_search_observations([quote, quote])
        card = await db.web.get_property_card(anchor.unique_id)
        assert card["source_urls_dict"]["openrent"] == str(current.canonical.url)
        assert card["price_pcm"] == min(1950, primary_quote)
        assert card["max_price"] == max(1950, primary_quote)
        changed = primary_quote < 1950
        assert len(await db.get_price_history(anchor.unique_id)) == (2 if changed else 1)
        (pending,) = await db.deliveries.pending()
        assert (pending != key) == changed


async def test_backfilled_alias_and_synthetic_member_need_real_quotes(tmp_path, make_property):
    path = str(tmp_path / "migrated.db")
    primary = make_property(price_pcm=2000)
    second = make_property(source=PropertySource.ZOOPLA, price_pcm=1950)
    third = make_property(source=PropertySource.RIGHTMOVE, price_pcm=2100)
    urls = {p.source.value: str(p.url) for p in [primary, second, third]}
    async with aiosqlite.connect(path) as conn:
        conn.row_factory = aiosqlite.Row
        for i, migrate in enumerate(MIGRATIONS[:3], 1):
            await migrate(conn)
            await conn.execute(f"PRAGMA user_version={i}")
            await conn.commit()
        await conn.execute(
            """INSERT INTO properties (unique_id,source,source_id,url,title,price_pcm,bedrooms,
               address,postcode,first_seen,sources,source_urls,min_price,max_price)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1950,2200)""",
            (
                primary.unique_id,
                primary.source.value,
                primary.source_id,
                str(primary.url),
                primary.title,
                primary.price_pcm,
                primary.bedrooms,
                primary.address,
                primary.postcode,
                primary.first_seen.isoformat(),
                json.dumps(list(urls)),
                json.dumps(urls),
            ),
        )
        await conn.execute(
            "INSERT INTO source_aliases (unique_id,source,source_id,anchor_id) VALUES (?,?,?,?)",
            (second.unique_id, second.source.value, second.source_id, primary.unique_id),
        )
        await conn.commit()
    async with PropertyStorage(path) as db:
        await db.record_search_observations([second])
    async with PropertyStorage(path) as db:
        (home,) = await db.get_recent_properties_for_dedup()
        assert home.max_price == 2200
        assert (await db.web.get_property_card(primary.unique_id))["max_price"] == 2200
        await db.record_search_observations([third])
        await db.absorb_staging_properties(
            primary.unique_id, home, absorbed_ids=[third.unique_id], select_new_source_price=True
        )
        card = await db.web.get_property_card(primary.unique_id)
        assert (card["min_price"], card["max_price"]) == (1950, 2100)
        assert await db.get_price_history(primary.unique_id) == []
