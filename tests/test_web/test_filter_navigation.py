"""Real query/HTTP regressions for exact tags and complete dashboard URLs."""

import json
from datetime import UTC, datetime
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from bs4 import BeautifulSoup

from home_finder.models import UserStatus
from home_finder.utils.image_cache import get_cache_dir, save_image_bytes
from home_finder.web import routes
from home_finder.web.filters import PropertyFilter


@pytest.mark.parametrize("headers", [{}, {"HX-Request": "true"}])
async def test_map_markers_share_rendered_card_lookups(
    storage, client, make_merged_property, tmp_path, monkeypatch, headers
):
    """A second page of markers needs no cache reads until a card is pinned."""
    client.app.state.settings.database_path = str(tmp_path / "fixture.db")
    ids = []
    for i in range(26):
        home = make_merged_property(price_pcm=1700 + i, image_url=f"https://example.org/{i}.jpg")
        await storage.save_merged_property(home)
        ids.append(home.unique_id)
    cache = get_cache_dir(str(tmp_path), ids[-1])
    save_image_bytes(cache / "gallery_000_aabbccdd.jpg", b"original")
    save_image_bytes(cache / "thumb_gallery_000_aabbccdd.jpg", b"thumbnail")

    lookups = []
    resolve = routes._resolve_cached_thumbnail

    def record_lookup(unique_id, image_url, data_dir):
        lookups.append(unique_id)
        if unique_id == ids[0]:
            raise FileNotFoundError("cache cleared during lookup")
        return resolve(unique_id, image_url, data_dir)

    monkeypatch.setattr(routes, "_resolve_cached_thumbnail", record_lookup)
    response = client.get("/?sort=price_asc", headers=headers)
    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    assert page.select_one("img.card-image")["src"] == "https://example.org/0.jpg"
    markers = json.loads(page.select_one("#properties-map-data").get_text())
    assert {row["id"] for row in markers} == set(ids)
    assert lookups == ids[:24]

    pinned = client.get(f"/property/{ids[-1]}/card")
    assert pinned.status_code == 200
    image = BeautifulSoup(pinned.text, "html.parser").select_one("img.card-image")
    assert client.get(image["src"]).content == b"thumbnail"
    assert lookups == [*ids[:24], ids[-1]]


async def test_area_matches_whole_outcodes_and_configured_boroughs(storage, make_merged_property):
    for name, postcode in [
        ("partial", "N1"),
        ("full", " n1 4aa "),
        ("different", "N10 1AA"),
        ("hackney", "E8"),
        ("unknown", None),
    ]:
        await storage.save_merged_property(make_merged_property(source_id=name, postcode=postcode))

    for area, expected in [
        ("n1", {"partial", "full"}),
        ("HACKNEY", {"partial", "full", "hackney"}),
        ("N%", set()),
    ]:
        filters = PropertyFilter(area=area)
        rows, total = await storage.web.get_properties_paginated(filters)
        ids = {f"openrent:{name}" for name in expected}
        assert {row["unique_id"] for row in rows} == ids
        assert {row["id"] for row in await storage.web.get_map_markers(filters)} == ids
        assert total == await storage.web.get_filter_count(filters) == len(ids)


async def test_value_filter_and_markers_follow_the_card_rating(
    storage, make_merged_property, make_quality_analysis
):
    for name, adjusted in [("adjusted", "poor"), ("comparison", None)]:
        home = make_merged_property(source_id=name)
        await storage.save_merged_property(home)
        await storage.save_quality_analysis(
            home.unique_id,
            make_quality_analysis(
                value={"rating": "excellent", "quality_adjusted_rating": adjusted}
            ),
        )
    for rating, name in [("poor", "adjusted"), ("excellent", "comparison")]:
        filters = PropertyFilter(value_rating=rating)
        rows, total = await storage.web.get_properties_paginated(filters)
        markers = await storage.web.get_map_markers(filters)
        assert total == await storage.web.get_filter_count(filters) == len(markers) == 1
        assert rows[0]["unique_id"] == markers[0]["id"] == f"openrent:{name}"
        assert rows[0]["value_rating"] == markers[0]["value_rating"] == rating


@pytest.mark.parametrize(
    ("broken", "cached_score"),
    [
        ("{", None),
        ("{", 99),
        ("[]", 99),
        ("null", 99),
        ('{"overall_rating":"4"}', 99),
        ('{"overall_rating":4,"summary":"Missing the observations"}', 99),
    ],
)
async def test_damaged_analysis_only_hides_that_homes_assessment(
    storage, client, make_merged_property, make_quality_analysis, broken, cached_score
):
    for name in ["healthy", "damaged"]:
        home = make_merged_property(source_id=name)
        await storage.save_merged_property(home)
        await storage.save_quality_analysis(
            home.unique_id,
            make_quality_analysis(
                highlights=["Gas hob"], value={"rating": "good"}, space={"total_area_sqm": 60}
            ),
        )
    async with storage._transaction() as conn:
        await conn.execute(
            "UPDATE quality_analyses SET analysis_json=?, fit_score=? "
            "WHERE property_unique_id='openrent:damaged'",
            (broken, cached_score),
        )

    response = client.get("/")
    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    markers = {row["id"]: row for row in json.loads(page.select_one("#properties-map-data").text)}
    assert markers["openrent:healthy"]["is_assessed"]
    damaged = markers["openrent:damaged"]
    assert not damaged["is_assessed"]
    assert damaged["fit_score"] is damaged["value_rating"] is damaged["one_line"] is None
    assert await storage.web.get_filter_count(PropertyFilter(processing="unassessed")) == 1
    detail = await storage.web.get_property_detail("openrent:damaged")
    assert not detail["is_assessed"] and detail["quality_analysis"] is None

    for filters in [
        PropertyFilter(min_fit_score=0),
        PropertyFilter(value_rating="good", tags=["Gas hob"]),
        PropertyFilter(min_floor_area_sqm=50),
    ]:
        rows, total = await storage.web.get_properties_paginated(filters)
        assert total == await storage.web.get_filter_count(filters) == 1
        assert [row["unique_id"] for row in rows] == ["openrent:healthy"]
        assert [row["id"] for row in await storage.web.get_map_markers(filters)] == [
            "openrent:healthy"
        ]


@pytest.mark.parametrize("trailing_comma", [False, True])
async def test_card_and_detail_decode_historical_stringified_sections(
    storage, client, make_merged_property, make_quality_analysis, trailing_comma
):
    home = make_merged_property()
    analysis = make_quality_analysis(
        space={"total_area_sqm": 65, "living_room_sqm": 21},
        value={"rating": "good", "quality_adjusted_rating": "poor"},
        kitchen={"hob_type": "gas"},
    )
    await storage.save_merged_property(home)
    await storage.save_quality_analysis(home.unique_id, analysis)
    historical = analysis.model_dump(mode="json")
    for section in ("space", "value", "kitchen"):
        historical[section] = json.dumps(historical[section])
        if trailing_comma:
            historical[section] = historical[section][:-1] + ",}"
    async with storage._transaction() as conn:
        await conn.execute("UPDATE quality_analyses SET analysis_json=?", (json.dumps(historical),))

    card = await storage.web.get_property_card(home.unique_id)
    detail = await storage.web.get_property_detail(home.unique_id)
    assert card["quality_analysis"] == detail["quality_analysis"]
    assert card["floor_area_sqm"] == 65
    assert card["floor_area_source"] == "estimated"
    filters = PropertyFilter(
        min_floor_area_sqm=60, min_living_room_sqm=20, value_rating="poor", hob_type="gas"
    )
    assert await storage.web.get_filter_count(filters) == 1
    (marker,) = await storage.web.get_map_markers(filters)
    assert marker["value_rating"] == card["value_rating"] == "poor"
    assert client.get("/").status_code == 200

    await storage.detect_and_record_price_change(home.unique_id, 1600)
    refreshed = await storage.get_quality_analysis(home.unique_id)
    assert refreshed.value.quality_adjusted_rating is None
    assert refreshed.space == analysis.space
    assert refreshed.kitchen == analysis.kitchen


async def test_retained_scores_and_value_filters_follow_the_validated_model(
    storage, make_merged_property, make_quality_analysis
):
    home = make_merged_property()
    await storage.save_merged_property(home)
    analysis = make_quality_analysis(value={"rating": "good", "quality_adjusted_rating": "poor"})
    await storage.save_quality_analysis(home.unique_id, analysis)
    good = PropertyFilter(value_rating="good")
    assert await storage.web.get_filter_count(good) == 0
    data = analysis.model_dump(mode="json")
    data["value"]["quality_adjusted_rating"] = "unknown"

    async def replace_evidence():
        async with storage._transaction() as conn:
            await conn.execute("UPDATE quality_analyses SET analysis_json=?", (json.dumps(data),))

    await replace_evidence()
    assert await storage.web.get_filter_count(good) == 1
    (marker,) = await storage.web.get_map_markers(good)
    card = await storage.web.get_property_card(home.unique_id)
    assert card["value_rating"] == marker["value_rating"] == "good"
    for damaged in ("[]", {"notes": ["wrong type"]}):
        data["kitchen"] = damaged
        await replace_evidence()
        assert await storage.web.get_filter_count(PropertyFilter(processing="assessed")) == 0
        assert await storage.web.get_filter_count(good) == 0
        (marker,) = await storage.web.get_map_markers(PropertyFilter())
        assert not marker["is_assessed"] and marker["fit_score"] is None
        assert not (await storage.web.get_property_card(home.unique_id))["is_assessed"]
        assert not (await storage.web.get_property_detail(home.unique_id))["is_assessed"]


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        (["Washing machine"], {"positive", "positive_without_gas"}),
        (["No washing machine"], {"negative"}),
        (["Washing machine", "Gas hob"], {"positive"}),
        (["Washing machine", "No washing machine"], set()),
    ],
)
async def test_exact_tag_membership_agrees_in_grid_count_and_map(
    storage, client, make_merged_property, make_quality_analysis, tags, expected
):
    homes = {}
    for name, highlights, lowlights in [
        ("positive", ["Washing machine", "Gas hob"], []),
        ("negative", ["Gas hob"], ["No washing machine"]),
        ("positive_without_gas", ["Washing machine"], []),
    ]:
        home = make_merged_property(source_id=name)
        homes[name] = home.unique_id
        await storage.save_merged_property(home)
        await storage.save_quality_analysis(
            home.unique_id, make_quality_analysis(highlights=highlights, lowlights=lowlights)
        )
    filters = PropertyFilter(tags=tags)
    rows, total = await storage.web.get_properties_paginated(filters)
    expected_ids = {homes[name] for name in expected}
    assert {row["unique_id"] for row in rows} == expected_ids
    assert total == await storage.web.get_filter_count(filters) == len(expected_ids)
    assert {row["id"] for row in await storage.web.get_map_markers(filters)} == expected_ids
    response = client.get("/count", params=[("tag", tag) for tag in tags])
    assert response.status_code == 200
    assert response.text == str(len(expected_ids))


async def test_pagination_preserves_all_filters_and_fetches_the_clamped_page(
    storage, client, make_merged_property, make_quality_analysis
):
    analysis = make_quality_analysis(
        rating=5,
        kitchen={"overall_quality": "modern", "hob_type": "gas"},
        light_space={"natural_light": "good", "floor_level": "upper"},
        space={"living_room_sqm": 25, "total_area_sqm": 65, "hosting_layout": "good"},
        bedroom={"office_separation": "separate_area"},
        outdoor_space={"has_balcony": True},
        flooring_noise={"building_construction": "solid_brick", "hosting_noise_risk": "low"},
        listing_extraction={
            "property_type": "victorian",
            "pets_allowed": "yes",
            "broadband_type": "fttp",
        },
        value={"rating": "good"},
        highlights=["Washing machine", "Gas hob"],
    )
    ids = []
    for index in range(28):
        home = make_merged_property(
            source_id=f"page-{index}",
            price_pcm=1800 + index,
            bedrooms=0,
            postcode="E8 3RH",
            first_seen=datetime.now(UTC),
            floor_area_sqm=65,
        )
        await storage.save_merged_property(home)
        await storage.save_quality_analysis(home.unique_id, analysis)
        await storage.update_user_status(home.unique_id, UserStatus.INTERESTED)
        if index < 27:
            await storage.mark_off_market(home.unique_id)
            ids.append(home.unique_id)
    params = {
        "min_price": "0",
        "max_price": "2400",
        "bedrooms": "0",
        "min_fit_score": "0",
        "area": "E8",
        "property_type": "victorian",
        "outdoor_space": "yes",
        "natural_light": "good",
        "pets": "yes",
        "value_rating": "good",
        "hob_type": "gas",
        "floor_level": "upper",
        "building_construction": "solid_brick",
        "office_separation": "separate_area",
        "hosting_layout": "good",
        "hosting_noise_risk": "low",
        "broadband_type": "fttp",
        "min_living_room_sqm": "20",
        "min_floor_area_sqm": "60",
        "tag": ["Washing machine", "Gas hob"],
        "added": "7d",
        "status": "interested",
        "processing": "assessed",
        "off_market": "only",
        "sort": "price_asc",
    }
    response = client.get("/?" + urlencode(params, doseq=True))
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    assert len(soup.select(".property-card")) == 24
    next_link = soup.select_one(".pagination a")
    next_url = str(next_link["href"])
    expected_params = {
        key: value if isinstance(value, list) else [value] for key, value in params.items()
    }
    expected_params["page"] = ["2"]
    assert parse_qs(urlsplit(next_url).query) == expected_params

    for requested in [2, 999, 10**30]:
        query = next_url.replace("page=2", f"page={requested}")
        with patch.object(
            storage.web, "get_properties_paginated", wraps=storage.web.get_properties_paginated
        ) as fetch:
            response = client.get("/" + query, headers={"HX-Request": "true"})
        fetch.assert_awaited_once()
        assert response.status_code == 200
        page = BeautifulSoup(response.text, "html.parser")
        assert {card["data-property-id"] for card in page.select(".property-card")} == set(ids[24:])
        assert page.select_one(".pagination-info").get_text() == "Page 2 of 2"
        assert parse_qs(urlsplit(response.headers["HX-Push-Url"]).query) == expected_params
        map_data = json.loads(page.select_one("#properties-map-data").get_text())
        assert {home["id"] for home in map_data} == set(ids)


def test_partial_exposes_validated_state_and_history_restore_returns_a_full_page(client):
    query = "/?bedrooms=99&min_fit_score=999&sort=bogus&off_market=only&tag=Gas+hob&tag=bad"
    response = client.get(query, headers={"HX-Request": "true"})
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    assert soup.select_one(".filter-form") is None
    state = json.loads(soup.select_one("#applied-filters").get_text())
    assert state["values"]["bedrooms"] == 10
    assert state["values"]["min_fit_score"] == 100
    assert state["values"]["tags"] == ["Gas hob"]
    assert parse_qs(urlsplit(response.headers["HX-Push-Url"]).query) == {
        "page": ["1"],
        "sort": ["fit_desc"],
        "bedrooms": ["10"],
        "min_fit_score": ["100"],
        "off_market": ["only"],
        "tag": ["Gas hob"],
    }
    restored = client.get(
        query, headers={"HX-Request": "true", "HX-History-Restore-Request": "true"}
    )
    assert restored.status_code == 200
    assert BeautifulSoup(restored.text, "html.parser").select_one(".filter-form") is not None
    assert restored.text.lstrip().startswith("<!DOCTYPE html>")
    assert set(restored.headers["Vary"].split(", ")) == {"HX-Request", "HX-History-Restore-Request"}
