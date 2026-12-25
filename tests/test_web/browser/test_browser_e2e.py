"""Browser-based E2E tests using Playwright against a live FastAPI server.

These tests spin up a real server with pre-populated data and use Chromium
to verify the dashboard, detail pages, map, and responsive behavior.

Requires: pytest-playwright, `uv run playwright install chromium`
"""

import asyncio
import os
import re
import socket
import threading
import time
from datetime import datetime

import pytest
from playwright.sync_api import expect
from pydantic import HttpUrl, SecretStr

from home_finder.config import Settings
from home_finder.db import PropertyStorage
from home_finder.models import (
    BedroomAnalysis,
    ConditionAnalysis,
    FlooringNoiseAnalysis,
    KitchenAnalysis,
    LightSpaceAnalysis,
    ListingExtraction,
    MergedProperty,
    OutdoorSpaceAnalysis,
    Property,
    PropertyImage,
    PropertyQualityAnalysis,
    PropertySource,
    PropertyType,
    SpaceAnalysis,
    TransportMode,
    ValueAnalysis,
)

_OWNER_PASSWORD = "browser-test-owner-password-32-characters"


def _find_free_port() -> int:
    """Find an available port by binding to port 0."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def _make_test_property(
    source_id: str,
    price: int,
    bedrooms: int,
    postcode: str,
    lat: float,
    lon: float,
    area: str = "E8",
    title: str | None = None,
) -> tuple[MergedProperty, PropertyQualityAnalysis | None]:
    """Create a test property with optional quality analysis."""
    prop = Property(
        source=PropertySource.OPENRENT,
        source_id=source_id,
        url=HttpUrl(f"https://www.openrent.com/property/{source_id}"),
        title=title or f"{bedrooms} bed flat in {area}",
        price_pcm=price,
        bedrooms=bedrooms,
        address=f"{source_id} Test Street, London",
        postcode=postcode,
        latitude=lat,
        longitude=lon,
        image_url=HttpUrl(f"https://lid.zoocdn.com/preview-{source_id}.jpg"),
        description=f"A lovely {bedrooms} bed flat in {area}.",
        first_seen=datetime(2025, 1, 15, 10, 30),
    )

    merged = MergedProperty(
        canonical=prop,
        sources=(PropertySource.OPENRENT,),
        source_urls={PropertySource.OPENRENT: prop.url},
        images=(
            PropertyImage(
                url=HttpUrl("https://lid.zoocdn.com/u/1024/768/test1.jpg"),
                source=PropertySource.OPENRENT,
                image_type="gallery",
            ),
        ),
        min_price=price,
        max_price=price,
        descriptions={PropertySource.OPENRENT: prop.description or ""},
    )

    return merged, None


def _make_analyzed_property(
    source_id: str,
    price: int,
    bedrooms: int,
    postcode: str,
    lat: float,
    lon: float,
    rating: int,
) -> tuple[MergedProperty, PropertyQualityAnalysis]:
    """Create a test property with quality analysis."""
    merged, _ = _make_test_property(
        source_id,
        price,
        bedrooms,
        postcode,
        lat,
        lon,
        title=f"Analyzed {bedrooms} bed flat",
    )

    analysis = PropertyQualityAnalysis(
        kitchen=KitchenAnalysis(overall_quality="modern", hob_type="gas", notes="Good kitchen"),
        condition=ConditionAnalysis(
            overall_condition="good",
            has_visible_damp="no",
            has_visible_mold="no",
            has_worn_fixtures="no",
            maintenance_concerns=[],
            confidence="high",
        ),
        light_space=LightSpaceAnalysis(
            natural_light="good",
            feels_spacious=True,
            notes="Bright",
            ceiling_height="high",
            floor_level="upper",
        ),
        space=SpaceAnalysis(
            living_room_sqm=20.0,
            is_spacious_enough=True,
            hosting_layout="good",
        ),
        bedroom=BedroomAnalysis(
            primary_is_double="yes",
            can_fit_desk="yes",
            office_separation="separate_area",
        ),
        outdoor_space=OutdoorSpaceAnalysis(
            has_balcony=True,
            has_garden=False,
            has_terrace=False,
            has_shared_garden=False,
        ),
        flooring_noise=FlooringNoiseAnalysis(
            building_construction="solid_brick",
            has_double_glazing="yes",
            hosting_noise_risk="low",
        ),
        condition_concerns=False,
        value=ValueAnalysis(
            area_average=2200,
            difference=price - 2200,
            rating="good",
            note=f"£{abs(price - 2200)} {'below' if price < 2200 else 'above'} average",
        ),
        overall_rating=rating,
        summary=f"Well-maintained {bedrooms}-bed flat with modern kitchen and good light.",
        highlights=["Gas hob", "Solid brick"],
        listing_extraction=ListingExtraction(property_type=PropertyType.VICTORIAN),
    )

    return merged, analysis


async def _populate_db(db_path: str):
    """Pre-populate the database with 5 test properties."""
    storage = PropertyStorage(db_path)
    await storage.initialize()

    test_data = [
        _make_test_property("1001", 1800, 1, "E8 3RH", 51.5465, -0.0553),
        _make_test_property("1002", 2200, 2, "E8 4AB", 51.5470, -0.0560),
        _make_analyzed_property("1003", 1900, 1, "E5 9NL", 51.5580, -0.0530, rating=4),
        _make_analyzed_property("1004", 2100, 2, "N16 7EF", 51.5600, -0.0800, rating=3),
        _make_test_property("1005", 1700, 1, "E9 5LH", 51.5420, -0.0430),
    ]

    for merged, analysis in test_data:
        await storage.save_merged_property(
            merged,
            commute_minutes=15,
            transport_mode=TransportMode.CYCLING,
        )
        if merged.images:
            images = list(merged.images)
            if merged.canonical.source_id == "1003":
                images.extend(
                    PropertyImage(
                        url=HttpUrl(f"https://lid.zoocdn.com/plan-{source.value}.png"),
                        source=source,
                        image_type="floorplan",
                        floorplan_origin="source_declared",
                    )
                    for source in [PropertySource.OPENRENT, PropertySource.ZOOPLA]
                )
            await storage.save_property_images(merged.unique_id, images)
        if analysis:
            await storage.save_quality_analysis(merged.unique_id, analysis)

    await storage.close()


@pytest.fixture(scope="session")
def server_settings(tmp_path_factory):
    """Isolated data and settings for the browser fixture server."""
    # Create temp DB and populate it
    tmp_dir = tmp_path_factory.mktemp("browser_e2e")
    db_path = str(tmp_dir / "test.db")

    # Run async population in a separate thread (pytest-asyncio already owns
    # the main event loop, so asyncio.run() would fail here)
    exc: list[BaseException] = []

    def _populate():
        try:
            asyncio.run(_populate_db(db_path))
        except BaseException as e:
            exc.append(e)

    t = threading.Thread(target=_populate)
    t.start()
    t.join()
    if exc:
        raise exc[0]

    # Session fixtures run before the function-scoped isolation fixture in
    # tests/conftest.py, so keep the developer's .env and exported settings out here.
    with pytest.MonkeyPatch.context() as env:
        for name in [name for name in os.environ if name.upper().startswith("HOME_FINDER_")]:
            env.delenv(name)
        settings = _browser_server_settings(db_path)
    return settings


def _browser_server_settings(db_path: str) -> Settings:
    return Settings(
        _env_file=None,
        telegram_bot_token=SecretStr("fake:test-token"),
        telegram_chat_id=0,
        database_path=db_path,
        web_owner_password=SecretStr(_OWNER_PASSWORD),
        carto_basemap_api_key=SecretStr("browser-fixture-key"),
        search_areas="e5,e8,e9,n16",
        min_price=1500,
        max_price=2500,
        min_bedrooms=1,
        max_bedrooms=2,
        enable_quality_filter=False,
        require_floorplan=False,
        pipeline_interval_minutes=9999,  # Don't run pipeline during tests
    )


@pytest.fixture(scope="session")
def server_url(server_settings):
    """Start a test server with pre-populated data (session-scoped)."""
    import uvicorn

    from home_finder.web.app import create_app

    app = create_app(server_settings, run_pipeline=False)

    port = _find_free_port()
    base = f"http://127.0.0.1:{port}"

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
    )
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    # Wait for server to be ready
    import httpx

    for _ in range(50):
        try:
            resp = httpx.get(f"{base}/health", timeout=1)
            if resp.status_code == 200:
                break
        except Exception:
            pass
        time.sleep(0.2)
    else:
        pytest.fail("Test server did not start")

    yield base

    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(scope="session")
def base_url(server_url):
    """Override pytest-playwright's base_url so tests can use relative paths."""
    return server_url


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args, server_url):
    return {
        **browser_context_args,
        "http_credentials": {
            "username": "owner",
            "password": _OWNER_PASSWORD,
            "origin": server_url,
        },
    }


@pytest.fixture(autouse=True)
def fixture_tiles(page):
    """Exercise the tile contract without sending fake keys or traffic to CARTO."""
    requests = []

    def serve(route):
        if route.request.url.startswith("https://basemaps.cartocdn.com/"):
            requests.append(route.request.url)
        route.fulfill(
            content_type="image/svg+xml",
            body=(
                '<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256">'
                '<rect width="256" height="256" fill="#1c2230"/>'
                '<path d="M0 128H256M128 0V256" stroke="#353f50"/>'
                '<text x="12" y="24" fill="#bcc4d0">Fixture tile</text></svg>'
            ),
        )

    page.route("https://basemaps.cartocdn.com/**", serve)
    page.route("https://lid.zoocdn.com/**", serve)
    return requests


@pytest.mark.browser
class TestMapProvider:
    def test_both_maps_use_key_and_attribution(self, page, fixture_tiles):
        from urllib.parse import parse_qs, urlsplit

        page.goto("/")
        page.get_by_role("button", name="Map view", exact=True).click()
        expect(page.locator("#dashboard-map .leaflet-tile-loaded").first).to_be_visible()
        expect(page.locator("#dashboard-map").get_by_role("link", name="CARTO")).to_be_visible()
        expect(
            page.locator("#dashboard-map").get_by_role(
                "link",
                name="OpenStreetMap contributors",
            )
        ).to_be_visible()
        dashboard_count = len(fixture_tiles)
        assert dashboard_count > 0

        page.goto("/property/openrent:1001")
        page.locator("#map").scroll_into_view_if_needed()
        expect(page.locator("#map .leaflet-tile-loaded").first).to_be_visible()
        assert len(fixture_tiles) > dashboard_count
        assert all(
            parse_qs(urlsplit(url).query)["key"] == ["browser-fixture-key"] for url in fixture_tiles
        )

    def test_missing_key_preserves_grid_and_location_link(
        self,
        page,
        server_settings,
        fixture_tiles,
    ):
        configured = server_settings.carto_basemap_api_key
        server_settings.carto_basemap_api_key = SecretStr("")
        try:
            page.goto("/")
            expect(page.get_by_role("button", name="Map view", exact=True)).to_be_disabled()
            expect(page.locator("article.property-card").first).to_be_visible()
            expect(page.locator("#map-status")).to_be_visible()
            page.goto("/property/openrent:1001")
            expect(page.locator("#map")).to_have_count(0)
            expect(page.get_by_role("link", name="View this location in Maps")).to_be_visible()
            assert fixture_tiles == []
        finally:
            server_settings.carto_basemap_api_key = configured

    def test_one_missing_tile_does_not_disable_a_usable_map(self, page):
        requests = 0

        def serve(route):
            nonlocal requests
            requests += 1
            if requests == 1:
                route.fulfill(status=404)
            else:
                route.fallback()

        page.route("https://basemaps.cartocdn.com/**", serve)
        page.goto("/")
        page.get_by_role("button", name="Map view", exact=True).click()
        expect(page.locator("#dashboard-map .leaflet-tile-loaded").first).to_be_visible()
        expect(page.get_by_role("button", name="Map view", exact=True)).to_have_attribute(
            "aria-pressed", "true"
        )
        expect(page.locator("#map-status")).not_to_be_visible()
        assert requests > 1

    def test_provider_rejection_falls_back_to_listings(self, page):
        page.route("https://basemaps.cartocdn.com/**", lambda route: route.fulfill(status=403))
        page.goto("/")
        page.get_by_role("button", name="Map view", exact=True).click()
        expect(page.locator("#map-status")).to_be_visible()
        expect(page.get_by_role("button", name="Grid view", exact=True)).to_have_attribute(
            "aria-pressed",
            "true",
        )
        expect(page.locator("article.property-card").first).to_be_visible()
        page.goto("/property/openrent:1001")
        expect(page.locator("#map-status")).to_be_visible()
        expect(page.get_by_role("link", name="View this location in Maps")).to_be_visible()


@pytest.mark.browser
class TestDashboardBrowser:
    """Test dashboard page in real browser."""

    def test_owner_can_change_status_from_the_queue_and_it_survives_a_reload(self, page):
        """The queue's star button sets a status; the listing page has no status control."""
        page.goto("/")
        card = page.locator('article.property-card[data-property-id="openrent:1001"]')
        try:
            with page.expect_response(
                lambda response: response.request.method == "PATCH" and "/status" in response.url
            ) as changed:
                card.get_by_role("button", name="Mark interested", exact=True).click()
            assert changed.value.status == 200
            expect(card).to_have_attribute("data-status", "interested")
            page.reload()
            expect(card).to_have_attribute("data-status", "interested")

            page.goto("/property/openrent:1001")
            expect(page.locator("h1")).to_be_visible()
            expect(page.locator(".status-selector")).to_have_count(0)
        finally:
            # Restore the shared fixture so other browser scenarios keep their baseline.
            _set_status(page, "openrent:1001", "new")

    def test_loads_property_cards(self, page):
        page.goto("/")
        cards = page.locator("article.property-card")
        expect(cards.first).to_be_visible()

    def test_filter_by_bedrooms(self, page):
        # Navigate directly with filter param to test server-side filtering
        page.goto("/?bedrooms=1")
        # Radio button should reflect the filter (auto-retries until checked)
        expect(page.locator("input[name='bedrooms'][value='1']")).to_be_checked()
        cards = page.locator("article.property-card")
        expect(cards).to_have_count(3)
        assert set(cards.evaluate_all("cards => cards.map(c => c.dataset.propertyId)")) == {
            "openrent:1001",
            "openrent:1003",
            "openrent:1005",
        }

    def test_filter_by_area(self, page):
        page.goto("/?area=E8")
        expect(page.locator("select[name='area']")).to_have_value("E8")
        cards = page.locator("article.property-card")
        expect(cards).to_have_count(2)
        assert set(cards.evaluate_all("cards => cards.map(c => c.dataset.propertyId)")) == {
            "openrent:1001",
            "openrent:1002",
        }

    def test_sort_options(self, page):
        page.goto("/?sort=price_asc")
        expect(page.locator("select[name='sort']")).to_have_value("price_asc")
        cards = page.locator("article.property-card")
        expect(cards).to_have_count(5)
        assert cards.evaluate_all("cards => cards.map(c => c.dataset.propertyId)") == [
            "openrent:1005",
            "openrent:1001",
            "openrent:1003",
            "openrent:1004",
            "openrent:1002",
        ]

    def test_htmx_partial_rendering(self, page):
        page.goto("/")
        # Wait for initial content to render
        expect(page.locator("article.property-card").first).to_be_visible()
        page.evaluate("window.__testDocumentIdentity = 'original'")

        # Filtering must replace results while retaining the same browser document.
        page.locator("label[for='beds-1']").click()
        page.click("button[type='submit']")
        expect(page.locator("article.property-card")).to_have_count(3)

        title = page.title()
        assert "I Hate Moving" in title
        assert page.evaluate("window.__testDocumentIdentity") == "original"


@pytest.mark.browser
class TestDialogVisibility:
    """Regression tests for dialog hidden/visible state.

    Catches the CSS ``display: flex`` bug that overrode ``<dialog>`` hidden
    state, and CORS/JS errors that shipped silently.
    """

    def test_filter_dialog_hidden_on_page_load(self, page):
        """Regression: dialog must not be visible on initial load."""
        page.goto("/")
        expect(page.locator("#filter-modal")).not_to_be_visible()

    def test_properties_visible_on_page_load(self, page):
        """Properties should be visible and not obscured by overlays."""
        page.goto("/")
        cards = page.locator("article.property-card")
        expect(cards.first).to_be_visible()

    def test_filter_dialog_full_lifecycle(self, page):
        """Hidden -> open -> close -> hidden (full round-trip)."""
        page.goto("/")
        dialog = page.locator("#filter-modal")
        expect(dialog).not_to_be_visible()

        page.get_by_role("button", name="Filters").click()
        expect(dialog).to_be_visible()

        page.get_by_role("button", name="Close filters").click()
        expect(dialog).not_to_be_visible()

    def test_no_console_errors_on_dashboard(self, page, console_errors):
        """No JS/CORS errors on dashboard load."""
        page.goto("/")
        # Wait for page content to render (catches errors from JS execution)
        expect(page.locator("article.property-card").first).to_be_visible()
        assert not console_errors, f"Console errors: {console_errors}"

    def test_no_console_errors_on_detail(self, page, console_errors):
        """No JS/CORS errors on detail page load."""
        page.goto("/property/openrent:1003")
        expect(page.locator("h1")).to_be_visible()
        assert not console_errors, f"Console errors: {console_errors}"


@pytest.mark.browser
class TestPropertyDetailBrowser:
    """Test property detail page in real browser."""

    def test_detail_page_loads(self, page):
        page.goto("/")
        # Click the first property card link
        first_card_link = page.locator("article.property-card a").first
        first_card_link.click()

        # h1 should be visible on detail page
        expect(page.locator("h1")).to_be_visible()

    def test_gallery_lightbox(self, page):
        # Navigate to a property with images (analyzed property 1003)
        page.goto("/property/openrent:1003")
        expect(page.locator("h1")).to_be_visible()

        # fixture_tiles serves the seeded image URL; an absent trigger is a regression.
        gallery_trigger = page.locator("[data-lightbox]").first
        expect(gallery_trigger).to_be_visible()
        gallery_trigger.click()
        gallery_view = page.locator("#gallery-view")
        expect(gallery_view).to_be_visible()
        # Press Escape to close
        page.keyboard.press("Escape")
        expect(gallery_view).not_to_be_visible()

    def test_additional_floorplan_opens_selected_version_with_keyboard(self, page):
        page.goto("/property/openrent:1003")
        page.get_by_text("Additional floorplan versions (1)", exact=True).click()
        extra_plan = page.locator(".floorplan-repeats a[data-lightbox]")
        selected_src = extra_plan.locator("img").get_attribute("src")
        extra_plan.focus()
        extra_plan.press("Enter")
        gallery = page.locator("#gallery-view")
        expect(gallery).to_be_visible()
        expect(page.locator("#gallery-tab-floorplan")).to_have_text("Floorplan 2")
        expect(page.locator(".gallery-floorplan-img")).to_have_count(2)
        selected = gallery.locator(f'img[src="{selected_src}"]')
        expect(selected).to_be_in_viewport()
        page.keyboard.press("Escape")
        expect(gallery).not_to_be_visible()
        expect(extra_plan).to_be_focused()

    def test_quality_analysis_section(self, page):
        # Property 1003 has quality analysis
        page.goto("/property/openrent:1003")
        # Quality analysis card should be visible
        quality_section = page.locator(".quality-section")
        expect(quality_section.first).to_be_visible()

    def test_map_rendered(self, page):
        # Property 1003 has coordinates
        page.goto("/property/openrent:1003")
        # Leaflet map container should exist and be visible
        map_container = page.locator(".leaflet-container")
        expect(map_container.first).to_be_visible()


@pytest.mark.browser
class TestHomeFirstLayout:
    """The listing page opens on the home: photos on the first screen, the take beside them."""

    LISTING = "/property/openrent:1003"

    @pytest.mark.parametrize(
        ("width", "height"),
        [(1280, 800), (1440, 900), (1920, 1080), (2560, 1440), (375, 812)],
    )
    def test_first_photo_and_rent_are_on_the_first_screen(self, page, width, height):
        page.set_viewport_size({"width": width, "height": height})
        page.goto(self.LISTING)
        _wait_for_webfonts(page)
        photo = page.locator("#section-photos img").first.bounding_box()
        # Only the site bar is above the first photo.
        assert 0 < photo["y"] < 120
        rent = page.locator(".listing-rent").bounding_box()
        assert rent["y"] + rent["height"] <= height
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    def test_take_sits_beside_the_photos_and_matches_their_height(self, page):
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(self.LISTING)
        _wait_for_webfonts(page)
        photos = page.locator("#section-photos").bounding_box()
        take = page.locator(".take").bounding_box()
        assert take["x"] >= photos["x"] + photos["width"]
        # Same top and same height: neither leaves an empty block beside the other.
        assert abs(take["y"] - photos["y"]) <= 1
        assert abs(take["height"] - photos["height"]) <= 1
        # The title and rent run under both.
        title = page.locator("h1").bounding_box()
        assert title["y"] >= photos["y"] + photos["height"]

    def test_take_follows_the_title_and_rent_on_a_phone(self, page):
        page.set_viewport_size({"width": 375, "height": 812})
        page.goto(self.LISTING)
        _wait_for_webfonts(page)
        tops = [
            page.locator(selector).first.bounding_box()["y"]
            for selector in ("#section-photos", "h1", ".listing-rent", ".take", "#section-overview")
        ]
        assert tops == sorted(tops)
        # The photos are a swipe strip: each photo a full-width slide.
        strip = page.locator(".hero-gallery")
        assert strip.evaluate("el => getComputedStyle(el).scrollSnapType") == "x mandatory"
        assert strip.evaluate("el => el.scrollWidth > el.clientWidth")

    def test_listing_is_a_centred_column_and_the_queue_stays_fluid(self, page):
        page.set_viewport_size({"width": 1920, "height": 1080})
        page.goto(self.LISTING)
        main = page.locator("main").bounding_box()
        viewport = page.evaluate("document.documentElement.clientWidth")
        assert main["width"] == 1240
        assert abs(main["x"] - (viewport - 1240) / 2) <= 1
        # The site bar's contents line up with the column.
        logo = page.locator(".nav-logo").bounding_box()
        assert main["x"] <= logo["x"] <= main["x"] + 32

        page.goto("/")
        assert page.locator("main").bounding_box()["width"] == viewport

    def test_score_working_opens_from_its_summary_with_the_keyboard(self, page):
        page.goto(self.LISTING)
        table = page.locator("#fit-working .fit-working")
        expect(table).not_to_be_visible()
        summary = page.locator("#fit-working summary")
        summary.focus()
        assert summary.evaluate("el => getComputedStyle(el).outlineStyle") == "solid"
        page.keyboard.press("Enter")
        expect(table).to_be_visible()
        page.keyboard.press("Enter")
        expect(table).not_to_be_visible()

    def test_take_link_opens_the_score_working(self, page):
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(self.LISTING)
        link = page.locator(".take a[href='#fit-working']")
        expect(link).to_be_visible()
        link.click()
        expect(page.locator("#fit-working .fit-working")).to_be_visible()
        expect(page.locator("#fit-working summary")).to_be_in_viewport()

    def test_malformed_fragment_does_not_stop_the_page_scripts(self, page):
        """The fragment is read at load; a stray "%" in it must not abort sections.js."""
        errors: list[str] = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(self.LISTING + "#100%")
        expect(page.locator("h1")).to_be_visible()
        # The section bar's scroll handler is set up after the fragment is read.
        page.evaluate("window.scrollTo(0, 600)")
        expect(page.locator("#section-nav")).to_have_class(re.compile(r"\bsticky\b"))
        assert errors == []

    def test_floorplan_tile_opens_the_floorplan_with_the_keyboard(self, page):
        page.goto(self.LISTING)
        tile = page.locator(".hero-plan a")
        tile.focus()
        page.keyboard.press("Enter")
        gallery = page.locator("#gallery-view")
        expect(gallery).to_be_visible()
        expect(page.locator("#gallery-tab-floorplan")).to_have_attribute("aria-selected", "true")
        page.keyboard.press("Escape")
        expect(gallery).not_to_be_visible()
        expect(tile).to_be_focused()

    @pytest.mark.parametrize("theme", ["light", "dark"])
    def test_take_text_keeps_contrast_on_its_panel(self, page, theme):
        page.emulate_media(color_scheme=theme)
        page.goto(self.LISTING)
        take = page.locator(".take")
        panel = take.evaluate("el => getComputedStyle(el).backgroundColor")
        for selector in (
            ".detail-lead-kicker",
            ".detail-lead-title",
            ".detail-lead-detail",
            ".take-label",
            ".take-fit-lowest",
            ".take-link",
            ".provenance-note",
        ):
            colour = take.locator(selector).first.evaluate("el => getComputedStyle(el).color")
            assert _contrast(colour, [_page_paper(page), panel]) >= 4.5, selector
        # The fixture's lead is all clear. The other leads colour their kicker red (a
        # broken limit), ink (a risk) or muted (needs checking); measure those tokens too.
        for token in ("--red", "--ink", "--muted", "--green"):
            colour = page.evaluate(
                "(token) => { const probe = document.createElement('span');"
                " probe.style.color = `var(${token})`; document.body.append(probe);"
                " const colour = getComputedStyle(probe).color; probe.remove(); return colour; }",
                token,
            )
            assert _contrast(colour, [_page_paper(page), panel]) >= 4.5, token


@pytest.mark.browser
class TestMapViewBrowser:
    """Test dashboard map view."""

    @pytest.mark.parametrize("off_page", [False, True])
    def test_popup_uses_card_image_only_when_opened(self, page, off_page):
        requests = []
        page.on("request", lambda req: requests.append(req.url))
        page.goto("/?area=E5")
        card = page.locator(".property-card")
        card_src = card.locator("img.card-image").get_attribute("src")
        if off_page:
            # Keep the marker but simulate a card on a different page.
            card.evaluate("el => el.remove()")
        page.get_by_role("button", name="Map view", exact=True).click()
        marker = page.locator('.price-pill[data-property-id="openrent:1003"]')
        expect(marker).to_be_visible()
        assert not any(url.endswith("/card") for url in requests)
        marker.click()
        expect(page.locator(".map-popup-img")).to_have_attribute("src", card_src)
        assert sum(url.endswith("/card") for url in requests) == int(off_page)
        assert "https://lid.zoocdn.com/preview-1003.jpg" not in requests

    def test_popup_falls_back_if_the_cached_thumbnail_disappeared(self, page):
        page.goto("/?area=E5")
        page.locator("img.card-image").evaluate("el => el.src = '/images/openrent_1003/gone.jpg'")
        page.get_by_role("button", name="Map view", exact=True).click()
        page.locator('.price-pill[data-property-id="openrent:1003"]').click()
        expect(page.locator(".map-popup-img")).to_have_attribute(
            "src", "https://lid.zoocdn.com/preview-1003.jpg"
        )

    @pytest.mark.parametrize("view", ["map", "split"])
    def test_dismissed_pin_ignores_late_card_failure(self, page, view):
        page.goto("/?area=E5")
        page.locator(".property-card").evaluate("el => el.remove()")
        page.locator(f'button[data-view="{view}"]').click()

        # Dismiss the pin while its request is outstanding. A late error
        # must not redirect the owner away from the dashboard.
        def fail_after_dismissal(route):
            if view == "map":
                page.locator(".leaflet-popup-close-button").click()
            else:
                page.locator(".pinned-card-dismiss").click()
            route.fulfill(status=404)

        page.route("**/card", fail_after_dismissal)
        with page.expect_response("**/card", timeout=5000) as response:
            page.locator('.price-pill[data-property-id="openrent:1003"]').click()
        assert response.value.status == 404
        expect(page.locator(".pinned-card")).to_have_count(0)
        expect(page).to_have_url(re.compile(r"/\?area=E5$"))

    def test_pinned_card_updates_interest_once(self, page):
        page.goto("/?area=E5")
        page.locator(".property-card").evaluate("el => el.remove()")
        page.locator("button[data-view='split']").click()
        page.locator('.price-pill[data-property-id="openrent:1003"]').click()
        card = page.locator(".pinned-card article")
        requests = []
        page.on("request", lambda r: requests.append(r.url) if r.method == "PATCH" else None)
        try:
            card.get_by_role("button", name="Mark interested", exact=True).click(timeout=5000)
            expect(card).to_have_attribute("data-status", "interested")
            assert len(requests) == 1
        finally:
            _set_status(page, "openrent:1003", "new")

    def test_map_toggle(self, page):
        page.goto("/")
        # Map toggle button should exist on the dashboard
        map_btn = page.locator("button[data-view='map']")
        expect(map_btn).to_be_visible()
        map_btn.click()
        # Dashboard map should become visible
        expect(page.locator("#dashboard-map")).to_be_visible()

    def test_map_markers(self, page):
        page.goto("/")
        map_btn = page.locator("button[data-view='map']")
        expect(map_btn).to_be_visible()
        map_btn.click()
        markers = page.locator(".leaflet-marker-icon")
        # Wait for map + markers to render
        expect(markers.first).to_be_visible()


@pytest.mark.browser
@pytest.mark.parametrize("width", [375, 768, 1440])
class TestResponsiveBrowser:
    """Test responsive layout at different widths."""

    def test_responsive(self, page, width):
        page.set_viewport_size({"width": width, "height": 900})
        page.goto("/")
        # Wait for layout to render before measuring scroll dimensions
        expect(page.locator("article.property-card").first).to_be_visible()

        # Check for no horizontal overflow
        body_scroll_width = page.evaluate("document.body.scrollWidth")
        viewport_width = page.evaluate("window.innerWidth")
        assert body_scroll_width <= viewport_width + 5  # 5px tolerance


# The paper token of each theme, as style.css declares it.
_PAPER = {"light": "#FBFAF7", "dark": "#141414"}
# Everything a theme sets in style.css; its two dark sets must agree on all of it.
_THEME_TOKENS = [
    "--paper",
    "--paper-shade",
    "--paper-raised",
    "--ink",
    "--ink-soft",
    "--muted",
    "--dim",
    "--rule",
    "--rule-strong",
    "--rule-control",
    "--red",
    "--green",
    "--focus",
    "--shadow-sm",
    "--shadow-md",
    "--shadow-lg",
    "--backdrop",
    "--glass",
]


def _rgba(css: str) -> tuple[float, float, float, float]:
    """Parse a computed colour into 0-255 channels and alpha.

    Chromium serialises plain colours as `rgb(...)` / `rgba(...)` and the result of a
    `color-mix()` with transparent as `color(srgb r g b / a)`, whose channels are 0-1.
    """
    parts = [float(n) for n in re.findall(r"[\d.]+", css)]
    scale = 255 if css.startswith("color(srgb") else 1
    r, g, b = (c * scale for c in parts[:3])
    return r, g, b, parts[3] if len(parts) > 3 else 1.0


def _contrast(text: str, grounds: list[str]) -> float:
    """WCAG contrast of `text` over `grounds` composited bottom-up (first is opaque)."""

    def luminance(r: float, g: float, b: float) -> float:
        def channel(c: float) -> float:
            c /= 255
            return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

        return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)

    r, g, b, _ = _rgba(grounds[0])
    for layer in grounds[1:]:
        lr, lg, lb, a = _rgba(layer)
        r, g, b = r + (lr - r) * a, g + (lg - g) * a, b + (lb - b) * a
    fg = luminance(*_rgba(text)[:3])
    bg = luminance(r, g, b)
    return (max(fg, bg) + 0.05) / (min(fg, bg) + 0.05)


def _set_status(page, property_id: str, status: str) -> None:
    """Set a home's status through the route, from the page so the request is same-origin.

    The listing page has no status control, and the queue's buttons only move a new home on.
    """
    code = page.evaluate(
        "([id, status]) => fetch(`/property/${id}/status`,"
        " {method: 'PATCH', body: new URLSearchParams({status})}).then(r => r.status)",
        [property_id, status],
    )
    assert code == 200


def _page_paper(page) -> str:
    """The page's ground colour. Pico paints it on the root element; the body is transparent."""
    return page.evaluate("getComputedStyle(document.documentElement).backgroundColor")


def _tokens(page) -> dict[str, str]:
    """The theme's tokens plus its color-scheme, which the map tiles read."""
    return page.evaluate(
        "(names) => { const cs = getComputedStyle(document.documentElement);"
        " const out = Object.fromEntries(names.map(n => [n, cs.getPropertyValue(n).trim()]));"
        " out['color-scheme'] = cs.colorScheme; return out; }",
        _THEME_TOKENS,
    )


def _wait_for_webfonts(page) -> None:
    """Load the three faces the look needs and fail if any is missing.

    `document.fonts.ready` settles even when every face failed, so a layout measured
    after it alone could be a fallback font's. `load()` resolves with the matching faces.
    """
    loaded = page.evaluate(
        "Promise.all(['1em \"Familjen Grotesk\"', '1em \"Martian Mono\"', '1em \"Newsreader\"']"
        ".map(f => document.fonts.load(f))).then(sets => sets.map(s => s.length))"
    )
    assert all(loaded), f"webfonts did not load (faces per family): {loaded}"


@pytest.mark.browser
class TestThemes:
    """Light is the default look; dark follows the system unless data-theme says otherwise."""

    @pytest.mark.parametrize(
        ("preference", "paper"),
        [("no-preference", _PAPER["light"]), ("light", _PAPER["light"]), ("dark", _PAPER["dark"])],
    )
    def test_system_preference_picks_the_theme(self, page, preference, paper):
        page.emulate_media(color_scheme=preference)
        page.goto("/")
        assert _tokens(page)["--paper"] == paper

    @pytest.mark.parametrize("theme", ["light", "dark"])
    def test_data_theme_overrides_the_system_preference(self, page, theme):
        page.emulate_media(color_scheme=theme)
        page.goto("/")
        by_preference = _tokens(page)
        assert by_preference["--paper"] == _PAPER[theme]

        page.emulate_media(color_scheme="dark" if theme == "light" else "light")
        page.evaluate(f"document.documentElement.dataset.theme = '{theme}'")
        assert _tokens(page) == by_preference

    @pytest.mark.parametrize("theme", ["light", "dark"])
    def test_queue_and_listing_fit_a_phone(self, page, theme):
        page.emulate_media(color_scheme=theme)
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto("/")
        expect(page.locator("article.property-card").first).to_be_visible()
        _wait_for_webfonts(page)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        page.goto("/property/openrent:1003")
        working = page.locator(".fit-working-wrap")
        expect(working).not_to_be_visible()
        page.locator(".take a[href='#fit-working']").click()
        expect(working).to_be_visible()
        _wait_for_webfonts(page)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        # The working table's four columns fit without its scroll box having to scroll,
        # because the phone rules at the end of style.css (0.78rem, tighter cells) apply.
        assert working.evaluate("el => el.scrollWidth <= el.clientWidth")
        cell = page.locator(".fit-working tbody td:not(:first-child)").first
        assert cell.evaluate("el => getComputedStyle(el).fontSize") == "12.48px"

    @pytest.mark.parametrize("theme", ["light", "dark"])
    def test_map_tiles_follow_the_theme(self, page, theme, fixture_tiles):
        page.emulate_media(color_scheme=theme)
        page.goto("/")
        page.get_by_role("button", name="Map view", exact=True).click()
        expect(page.locator("#dashboard-map .leaflet-tile-loaded").first).to_be_visible()
        assert fixture_tiles
        assert all(f"/{theme}_all/" in url for url in fixture_tiles)


@pytest.mark.browser
class TestFilterBehavior:
    """Test filter interaction: no auto-apply, modal lifecycle, chips."""

    def test_keyboard_focus_on_the_beds_toggle_is_visible(self, page):
        """The radio is hidden behind its label, so the label has to draw the focus ring."""
        page.goto("/")
        for _ in range(12):
            page.keyboard.press("Tab")
            if page.evaluate("document.activeElement.id") == "beds-any":
                break
        else:
            pytest.fail("Tab never reached the beds toggle")
        label = page.locator("label[for='beds-any']")
        assert label.evaluate("el => getComputedStyle(el).outlineStyle") == "solid"
        assert label.evaluate("el => getComputedStyle(el).outlineWidth") == "3px"

    def test_count_rebuilt_by_filters_js_keeps_its_figure_span(self, page):
        """filters.js rewrites the nav count on load and after an htmx swap; the span stays."""
        page.goto("/?bedrooms=1")
        expect(page.locator("nav #nav-count .figure")).to_have_text("3")
        page.locator("label[for='beds-any']").click()
        page.get_by_role("button", name="Apply").click()
        expect(page.locator("nav #nav-count .figure")).to_have_text("5")

    # -- Group 1: No Auto-Apply --

    def test_select_change_does_not_auto_apply(self, page):
        """Changing a select should NOT auto-submit the form."""
        page.goto("/")
        nav_count = page.locator("nav #nav-count")
        expect(nav_count).to_contain_text("5 properties")

        requests: list[str] = []
        page.on("request", lambda req: requests.append(req.url))

        page.get_by_label("Area", exact=True).select_option("E8")
        # Deliberate delay: verify no auto-submit fires within debounce window
        page.wait_for_timeout(800)

        # No main-page HTMX request should have fired
        htmx_requests = [r for r in requests if "127.0.0.1" in r and "/count" not in r]
        assert not htmx_requests, f"Unexpected requests: {htmx_requests}"
        expect(nav_count).to_contain_text("5 properties")

    def test_bedrooms_radio_does_not_auto_apply(self, page):
        """Clicking a bedrooms radio should NOT auto-submit."""
        page.goto("/")
        nav_count = page.locator("nav #nav-count")
        expect(nav_count).to_contain_text("5 properties")

        requests: list[str] = []
        page.on("request", lambda req: requests.append(req.url))

        page.locator("label[for='beds-2']").click()
        # Deliberate delay: verify no auto-submit fires within debounce window
        page.wait_for_timeout(800)

        htmx_requests = [r for r in requests if "127.0.0.1" in r and "/count" not in r]
        assert not htmx_requests, f"Unexpected requests: {htmx_requests}"
        expect(nav_count).to_contain_text("5 properties")

    def test_apply_button_submits_and_updates(self, page):
        """Clicking Apply submits filters and updates results."""
        page.goto("/")
        page.get_by_label("Area", exact=True).select_option("E5")

        with page.expect_response(lambda r: "127.0.0.1" in r.url and "area=E5" in r.url):
            page.get_by_role("button", name="Apply").click()

        expect(page.locator("nav #nav-count")).to_contain_text("1 propert")
        assert "area=E5" in page.url

    # -- Group 2: Filter Modal Lifecycle --

    def test_modal_opens(self, page):
        """Clicking Filters button opens the dialog."""
        page.goto("/")
        dialog = page.locator("#filter-modal")
        expect(dialog).not_to_be_visible()
        page.get_by_role("button", name="Filters").click()
        expect(dialog).to_be_visible()

    def test_modal_stays_open_on_filter_change(self, page):
        """Changing a filter inside the modal should NOT close it."""
        page.goto("/")
        dialog = page.locator("#filter-modal")
        expect(dialog).not_to_be_visible()
        page.get_by_role("button", name="Filters").click()
        expect(dialog).to_be_visible()

        page.get_by_label("Hob type").select_option("gas")
        expect(page.locator("#modal-count")).to_have_text("2")
        expect(dialog).to_be_visible()

    def test_modal_count_updates_on_filter_change(self, page):
        """Modal count updates live when filters change."""
        page.goto("/")
        dialog = page.locator("#filter-modal")
        expect(dialog).not_to_be_visible()
        page.get_by_role("button", name="Filters").click()
        expect(page.locator("#modal-count")).to_have_text("5")

        page.get_by_label("Hob type").select_option("gas")
        # Auto-retries until count updates via /count endpoint
        expect(page.locator("#modal-count")).to_have_text("2")

    def test_modal_apply_closes_and_filters(self, page):
        """Modal Apply closes dialog and applies filters."""
        page.goto("/")
        page.get_by_role("button", name="Filters").click()
        page.get_by_label("Hob type").select_option("gas")
        expect(page.locator("#modal-count")).to_have_text("2")

        page.get_by_role("button", name=re.compile(r"Show \d+ properties")).click()

        expect(page.locator("#filter-modal")).not_to_be_visible()
        expect(page.locator("nav #nav-count")).to_contain_text("2 propert")
        assert "hob_type=gas" in page.url

    def test_modal_close_without_applying(self, page):
        """Closing modal without Apply should not change results."""
        page.goto("/")
        nav_count = page.locator("nav #nav-count")
        expect(nav_count).to_contain_text("5 properties")

        page.get_by_role("button", name="Filters").click()
        page.get_by_label("Hob type").select_option("gas")
        expect(page.locator("#modal-count")).to_have_text("2")

        page.get_by_role("button", name="Close filters").click()

        expect(page.locator("#filter-modal")).not_to_be_visible()
        expect(nav_count).to_contain_text("5 properties")

    def test_modal_reset_all(self, page):
        """Reset all clears both modal and primary filters."""
        # Start with an active bedrooms filter
        page.goto("/?bedrooms=1")
        nav_count = page.locator("nav #nav-count")
        expect(nav_count).to_contain_text("3 propert")

        page.get_by_role("button", name="Filters").click()
        page.get_by_label("Hob type").select_option("gas")
        expect(page.locator("#modal-count")).to_have_text("1")

        page.get_by_role("button", name="Reset all").click()

        # Count should reflect all filters cleared (including bedrooms)
        expect(page.locator("#modal-count")).to_have_text("5")
        assert page.get_by_label("Hob type").input_value() == ""

    # -- Group 2b: Modal Count Accuracy --

    def test_modal_count_area_filter(self, page):
        """Modal count is accurate with area filter active."""
        # E8 has properties 1001, 1002
        page.goto("/?area=E8")
        page.get_by_role("button", name="Filters").click()
        expect(page.locator("#modal-count")).to_have_text("2")

    def test_modal_count_bedrooms_filter(self, page):
        """Modal count is accurate with bedrooms filter active."""
        # 2-bed: properties 1002, 1004
        page.goto("/?bedrooms=2")
        page.get_by_role("button", name="Filters").click()
        expect(page.locator("#modal-count")).to_have_text("2")

    def test_modal_count_combined_filters(self, page):
        """Modal count is accurate with primary + modal filters combined."""
        # bedrooms=1 + area=E8 = property 1001 only
        page.goto("/?bedrooms=1&area=E8")
        page.get_by_role("button", name="Filters").click()
        expect(page.locator("#modal-count")).to_have_text("1")

        # Adding hob_type=gas should narrow to 0 (1001 has no quality analysis)
        page.get_by_label("Hob type").select_option("gas")
        expect(page.locator("#modal-count")).to_have_text("0")

    def test_modal_reset_then_apply_delivers_all_results(self, page):
        """Reset all followed by Apply returns the full unfiltered result set."""
        page.goto("/?bedrooms=1&hob_type=gas")
        nav_count = page.locator("nav #nav-count")
        expect(nav_count).to_contain_text("1 propert")

        page.get_by_role("button", name="Filters").click()
        page.get_by_role("button", name="Reset all").click()
        expect(page.locator("#modal-count")).to_have_text("5")

        page.get_by_role("button", name=re.compile(r"Show \d+ properties")).click()

        expect(page.locator("#filter-modal")).not_to_be_visible()
        expect(nav_count).to_contain_text("5 properties")
        assert "bedrooms=" not in page.url
        assert "hob_type=" not in page.url

    def test_modal_reset_clears_primary_field_values(self, page):
        """Reset all clears select/radio values for primary filters."""
        page.goto("/?area=E8&bedrooms=1")
        page.get_by_role("button", name="Filters").click()

        # Verify the primary fields have filter values pre-selected
        assert page.get_by_label("Area", exact=True).input_value() == "E8"
        assert page.locator("input[name='bedrooms'][value='1']").is_checked()

        page.get_by_role("button", name="Reset all").click()

        # Primary fields should be cleared
        assert page.get_by_label("Area", exact=True).input_value() == ""
        assert page.locator("input[name='bedrooms'][value='']").is_checked()

    # -- Group 3: Empty State & Filter Chips --

    def test_empty_state_when_no_results(self, page):
        """Studio filter (0 beds) shows empty state."""
        page.goto("/")
        page.locator("label[for='beds-0']").click()

        with page.expect_response(lambda r: "127.0.0.1" in r.url and "bedrooms=0" in r.url):
            page.get_by_role("button", name="Apply").click()

        expect(page.locator(".empty-state")).to_be_visible()
        expect(page.locator(".empty-state")).to_contain_text("No properties found")
        expect(page.locator(".empty-state a")).to_be_visible()

    def test_empty_state_reset_link_works(self, page):
        """Reset filters link in empty state restores all results."""
        page.goto("/?bedrooms=0")
        expect(page.locator(".empty-state")).to_be_visible()

        page.locator(".empty-state a").click()

        expect(page.locator("nav #nav-count")).to_contain_text("5 properties")
        expect(page.locator(".empty-state")).not_to_be_visible()

    def test_filter_chips_appear_and_removal_works(self, page):
        """Filter chips appear for active filters and can be removed."""
        page.goto("/?area=E8")
        nav_count = page.locator("nav #nav-count")
        expect(nav_count).to_contain_text("2 propert")

        chip = page.locator(".filter-chip")
        expect(chip).to_be_visible()
        expect(chip).to_contain_text("E8")

        with page.expect_response(lambda r: "127.0.0.1" in r.url):
            page.locator(".filter-chip-remove").click()

        expect(nav_count).to_contain_text("5 properties")
        assert "area=E8" not in page.url


@pytest.mark.browser
class TestFilterNavigation:
    def test_history_restores_applied_values_then_both_resets_clear_the_form(self, page):
        page.goto("/?area=E8&min_price=0")
        expect(page.locator("nav #nav-count")).to_contain_text("2 properties")
        expect(page.get_by_label("Min price", exact=True)).to_have_value("0")
        page.get_by_label("Area", exact=True).select_option("E5")
        page.get_by_role("button", name="Apply", exact=True).click()
        expect(page.locator("nav #nav-count")).to_contain_text("1 properties")
        # This unsaved draft must not replace the applied values in history.
        page.get_by_label("Area", exact=True).select_option("E9")
        # HTMX Back first changes the URL, then starts a full-page reload.
        # Wait for that document (including its scripts), not just the URL event.
        with page.expect_response(
            lambda response: response.request.is_navigation_request()
        ) as back:
            page.go_back()
        back.value.finished()
        page.wait_for_load_state("load")
        expect(page.get_by_label("Area", exact=True)).to_have_value("E8")
        expect(page.get_by_label("Min price", exact=True)).to_have_value("0")
        expect(page.locator("nav #nav-count")).to_contain_text("2 properties")
        with page.expect_response(
            lambda response: response.request.is_navigation_request()
        ) as forward:
            page.go_forward()
        forward.value.finished()
        page.wait_for_load_state("load")
        expect(page.get_by_label("Area", exact=True)).to_have_value("E5")
        expect(page.locator("nav #nav-count")).to_contain_text("1 properties")
        page.get_by_role("button", name="Map view", exact=True).click()
        expect(page.locator("#dashboard-map .leaflet-tile-loaded").first).to_be_visible()

        page.locator(".filter-reset").click()
        page.wait_for_load_state("load")
        expect(page.locator("nav #nav-count")).to_have_text("5 properties")
        expect(page.get_by_label("Area", exact=True)).to_have_value("")
        expect(page.get_by_label("Min price", exact=True)).to_have_value("")
        expect(page.locator(".filter-reset")).to_be_hidden()
        expect(page.locator(".filter-badge")).to_be_hidden()

        page.get_by_label("Max price", exact=True).fill("100")
        page.get_by_role("button", name="Apply", exact=True).click()
        expect(page.locator(".empty-state")).to_be_visible()
        page.get_by_role("button", name="Reset filters", exact=True).click()
        page.wait_for_load_state("load")
        expect(page.locator("nav #nav-count")).to_have_text("5 properties")
        expect(page.get_by_label("Max price", exact=True)).to_have_value("")
        expect(page.locator(".filter-reset")).to_be_hidden()

    def test_valid_bookmark_values_survive_apply_and_modal_reset(self, page):
        from urllib.parse import parse_qs, urlsplit

        page.goto(
            "/?bedrooms=3&min_fit_score=57&off_market=only&processing=assessed"
            "&status=interested&min_living_room_sqm=21&min_floor_area_sqm=61"
            "&tag=Gas+hob&tag=Washing+machine"
        )
        expect(page.locator('[name="bedrooms"]:checked')).to_have_value("3")
        expect(page.get_by_label("Min fit score", exact=True)).to_have_value("57")
        page.get_by_role("button", name="Apply", exact=True).click()
        expect(page).to_have_url(re.compile(r"page=1"))
        query = parse_qs(urlsplit(page.url).query)
        assert query["bedrooms"] == ["3"]
        assert query["min_fit_score"] == ["57"]
        assert query["off_market"] == ["only"]
        assert query["min_living_room_sqm"] == ["21"]
        assert query["min_floor_area_sqm"] == ["61"]
        assert set(query["tag"]) == {"Gas hob", "Washing machine"}

        page.locator("#open-filters-btn").click()
        expect(page.get_by_label("Market status", exact=True)).to_have_value("only")
        page.get_by_role("button", name="Reset all", exact=True).click()
        expect(page.locator("#modal-count")).to_have_text("5")
        expect(page.locator('[name="status"]')).to_have_value("")
        expect(page.locator(".status-filter-trigger")).to_have_text("Status")
        expect(page.get_by_label("Assessment", exact=True)).to_have_value("")
        expect(page.get_by_label("Market status", exact=True)).to_have_value("")
        expect(page.locator('[name="tag"]:checked')).to_have_count(0)
        page.get_by_role("button", name="Show 5 properties", exact=True).click()
        expect(page.locator("nav #nav-count")).to_have_text("5 properties")
        expect(page.locator('[name="bedrooms"]:checked')).to_have_value("")
        expect(page.locator(".filter-badge")).to_be_hidden()

    def test_card_status_morph_preserves_one_card_and_working_popover(self, page, console_errors):
        page.goto("/?area=E5")
        card = page.locator('[data-property-id="openrent:1003"]')
        expect(card).to_have_count(1)
        page.evaluate("window.originalCard = document.querySelector('.property-card')")
        try:
            card.get_by_role("button", name="Mark interested", exact=True).click()
            expect(card).to_have_attribute("data-status", "interested")
            expect(card).to_have_count(1)
            expect(card.locator("article")).to_have_count(0)
            expect(card.locator(".card-link")).to_have_count(1)
            assert page.evaluate("window.originalCard === document.querySelector('.property-card')")
            card.locator(".fit-badge").click()
            expect(card.locator(".fit-popover")).to_be_visible()
            assert not console_errors
        finally:
            _set_status(page, "openrent:1003", "new")


@pytest.mark.browser
class TestFitScorePopover:
    """Phase 1: Fit score badge popover and detail breakdown."""

    def test_fit_badge_visible_on_analyzed_cards(self, page):
        """Fit badge appears on cards that have quality analysis."""
        page.goto("/")
        badges = page.locator(".fit-badge")
        expect(badges.first).to_be_visible()

    def test_fit_badge_not_on_unanalyzed_cards(self, page):
        """Unanalyzed cards (1001, 1002, 1005) should not have fit badge."""
        page.goto("/")
        card_1001 = page.locator('article[data-property-id="openrent:1001"]')
        expect(card_1001).to_be_visible()
        expect(card_1001.locator(".fit-badge")).to_have_count(0)

    def test_clicking_badge_opens_popover(self, page):
        """Clicking the fit badge opens a popover with dimension bars."""
        page.goto("/")
        wrap = page.locator(".fit-popover-wrap").first
        expect(wrap.locator(".fit-badge")).to_be_visible()
        wrap.locator(".fit-badge").click()
        popover = wrap.locator(".fit-popover")
        expect(popover).to_be_visible()
        # Should show 6 dimension rows within this popover
        expect(popover.locator(".fit-dim-row")).to_have_count(6)

    def test_clicking_badge_does_not_navigate(self, page):
        """Clicking the fit badge does NOT navigate to the detail page."""
        page.goto("/")
        badge = page.locator(".fit-badge").first
        expect(badge).to_be_visible()
        original_url = page.url
        badge.click()
        # Deliberate delay: verify no navigation occurs within a reasonable window
        page.wait_for_timeout(500)
        expect(page).to_have_url(original_url)

    def test_click_outside_closes_popover(self, page):
        """Clicking outside an open popover closes it (light-dismiss)."""
        page.goto("/")
        badge = page.locator(".fit-badge").first
        expect(badge).to_be_visible()
        badge.click()
        expect(page.locator(".fit-popover").first).to_be_visible()
        # Click on body (outside) — light-dismiss closes native popover
        page.locator("body").click(position={"x": 10, "y": 10})
        expect(page.locator(".fit-popover").first).not_to_be_visible()

    def test_detail_page_shows_fit_breakdown(self, page):
        """Detail page for analyzed property shows the brief card with the score's working."""
        page.goto("/property/openrent:1003")
        breakdown = page.locator(".fit-breakdown-card")
        expect(breakdown).to_be_visible()
        # Six dimension rows, behind the disclosure until it is opened
        expect(page.locator(".fit-working-row")).to_have_count(6)
        expect(page.locator(".fit-working-row").first).not_to_be_visible()

    def test_detail_breakdown_labels(self, page):
        """Detail breakdown shows correct dimension labels once its disclosure is open."""
        page.goto("/property/openrent:1003")
        page.locator("#fit-working summary").click()
        labels = page.locator(".fit-working-label")
        expect(labels.first).to_be_visible()
        label_texts = [labels.nth(i).text_content().strip() for i in range(labels.count())]
        assert "Workspace" in label_texts
        assert "Kitchen" in label_texts
        assert "Hosting" in label_texts
        assert "Sound" in label_texts
        assert "Vibe" in label_texts
        assert "Condition" in label_texts


@pytest.mark.browser
class TestMobileViewport:
    @pytest.mark.parametrize("width", [375, 1280])
    def test_commute_estimate_is_qualified_and_fits(self, page, width, tmp_path):
        page.set_viewport_size({"width": width, "height": 900})
        page.goto("/")
        card = page.locator("article.property-card").first
        expect(card.locator(".commute-pill")).to_contain_text("15 min · estimate")
        expect(card.locator(".commute-pill")).to_have_attribute(
            "class", "commute-pill commute-estimate"
        )
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        card.screenshot(path=str(tmp_path / f"commute-estimate-{width}.png"))
        page.goto("/property/openrent:1003")
        expect(page.locator(".commute-pill")).to_contain_text("estimate")

    @pytest.mark.parametrize("width", [375, 1280])
    def test_honest_budget_is_readable(self, page, width, tmp_path):
        page.set_viewport_size({"width": width, "height": 900})
        page.goto("/property/openrent:1003")
        budget = page.locator(".cost-breakdown-card")
        expect(budget).to_contain_text("Each month")
        expect(budget).to_contain_text("Upfront costs")
        expect(budget).to_contain_text("Listing EPC: not")
        budget.locator("summary").click()
        expect(budget).to_contain_text("England: private assured periodic tenancies")
        expect(budget.get_by_role("link", name="Rental bidding rules")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        # Leave room above the card so the sticky section nav does not obscure
        # its heading in the evidence screenshot.
        page.set_viewport_size({"width": width, "height": 1400})
        budget.scroll_into_view_if_needed()
        page.evaluate("window.scrollBy(0, -80)")
        budget.screenshot(path=str(tmp_path / f"rent-and-bills-{width}.png"))

    """Phase 2: Mobile viewport optimizations."""

    def test_filter_bar_not_sticky_on_mobile(self, page):
        """Filter bar should NOT be position:sticky on 375px viewport."""
        page.set_viewport_size({"width": 375, "height": 812})
        page.goto("/")
        filter_bar = page.locator(".filter-bar")
        expect(filter_bar).to_be_visible()
        position = filter_bar.evaluate("el => getComputedStyle(el).position")
        assert position != "sticky"

    def test_filter_bar_sticky_on_desktop(self, page):
        """Filter bar should be position:sticky on 1440px viewport."""
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto("/")
        filter_bar = page.locator(".filter-bar")
        expect(filter_bar).to_be_visible()
        position = filter_bar.evaluate("el => getComputedStyle(el).position")
        assert position == "sticky"

    def test_animation_delay_capped(self, page):
        """Card animation delay should be capped at index 8."""
        page.goto("/")
        cards = page.locator(".card-entrance")
        expect(cards.first).to_be_visible()
        count = cards.count()
        assert count > 1, "Expected multiple cards for animation delay test"
        for i in range(count):
            style = cards.nth(i).get_attribute("style")
            assert style is not None
            # Parse the --card-index value
            idx = int(style.split("--card-index:")[1].strip().rstrip(";").strip())
            assert idx <= 8

    def test_view_toggle_icons_only_on_mobile(self, page):
        """View toggle shows icons but no text labels on mobile."""
        page.set_viewport_size({"width": 375, "height": 812})
        page.goto("/")
        labels = page.locator(".view-toggle-label")
        # Labels exist in DOM but are hidden via CSS on mobile
        expect(labels.first).to_be_attached()
        visible = labels.first.evaluate("el => getComputedStyle(el).display")
        assert visible == "none"


@pytest.mark.browser
class TestSourceBadgeClickTarget:
    """Phase 3: Source badges inside card link."""

    def test_source_badges_inside_card_link(self, page):
        """Source badge elements are descendants of .card-link."""
        page.goto("/")
        badges_inside_link = page.locator(".card-link .card-sources")
        expect(badges_inside_link.first).to_be_visible()

    def test_clicking_source_badge_area_navigates(self, page):
        """Clicking the source badge area navigates to detail page."""
        page.goto("/")
        badge = page.locator(".card-sources .source-badge").first
        expect(badge).to_be_visible()
        badge.click()
        expect(page).to_have_url(re.compile(r"/property/"))


@pytest.mark.browser
class TestDetailPagePolish:
    """Phase 4: Detail page scroll-to-top link."""

    def test_section_nav_has_top_link(self, page):
        """Section nav contains a 'Top' link."""
        page.goto("/property/openrent:1003")
        top_link = page.locator(".section-nav-top a")
        expect(top_link).to_be_visible()
        expect(top_link).to_have_text("Top")

    def test_top_link_scrolls_to_top(self, page):
        """Clicking 'Top' scrolls page to top."""
        page.goto("/property/openrent:1003")
        top_link = page.locator(".section-nav-top a")
        expect(top_link).to_be_visible()
        # Scroll down first
        page.evaluate("window.scrollTo(0, 1000)")
        page.wait_for_timeout(300)  # Wait for scroll to complete
        scroll_before = page.evaluate("window.scrollY")
        assert scroll_before > 0

        top_link.click()
        # Poll via evaluate (wait_for_function blocked by CSP nonce policy)
        page.wait_for_timeout(800)  # Wait for smooth scroll animation
        scroll_after = page.evaluate("window.scrollY")
        assert scroll_after < scroll_before
