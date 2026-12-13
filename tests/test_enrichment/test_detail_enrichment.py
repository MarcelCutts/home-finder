"""Detail enrichment: acquiring detail text and media, and screening gallery images.

enrich_merged_properties partitions its results into with_usable_media (gallery
images or a floorplan) and without_usable_media; either group may hold text.
"""

import functools
import random
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

import pytest
from PIL import Image, ImageChops, ImageDraw
from pydantic import HttpUrl

from home_finder.enrichment.details import (
    _detect_epc_in_gallery,
    _generate_gallery_thumbnails,
    _load_cached_property,
    enrich_merged_properties,
)
from home_finder.filters.media import filter_by_floorplan
from home_finder.models import (
    MergedProperty,
    Property,
    PropertyImage,
    PropertySource,
)
from home_finder.scrapers.detail_fetcher import DetailFetcher, DetailPageData
from home_finder.utils.image_cache import (
    find_cached_file,
    get_cache_dir,
    get_cached_image_path,
    save_image_bytes,
)


class TestEnrichMergedProperties:
    """Tests for enrich_merged_properties()."""

    async def test_malformed_gallery_url_keeps_later_photos_and_declared_floorplan(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        merged = make_merged_property(sources=(PropertySource.RIGHTMOVE,))
        first = "https://example.com/kitchen.jpg"
        last = "https://example.com/living.jpg"
        plan = "https://example.com/plan.jpg"
        detail = DetailPageData(
            gallery_urls=[first, "not a URL", last],
            floorplan_url=plan,
        )
        fetcher = DetailFetcher()
        with (
            patch.object(fetcher, "fetch_detail_page", return_value=detail),
            patch.object(fetcher, "download_image_bytes", return_value=_make_photo_bytes()) as get,
        ):
            result = await enrich_merged_properties([merged], fetcher, data_dir=str(tmp_path))

        [enriched] = result.with_usable_media
        assert [str(image.url) for image in enriched.images] == [first, last]
        assert enriched.floorplan is not None and enriched.floorplan.is_source_floorplan
        assert str(enriched.floorplan.url) == plan
        assert get.await_args_list == [call(first), call(last), call(plan)]
        assert get_cached_image_path(str(tmp_path), merged.unique_id, last, "gallery", 2).is_file()

    async def test_malformed_floorplan_preserves_details_without_usable_media(
        self, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        merged = make_merged_property(
            sources=(PropertySource.RIGHTMOVE,), postcode="E8", latitude=None, longitude=None
        )
        detail = DetailPageData(
            floorplan_url="not a URL",
            description="Bright corner flat",
            latitude=51.5465,
            longitude=0.0,  # A coordinate on the meridian is valid.
            postcode="E8 3RH",
            floor_area_sqm=56.0,
            floor_area_source="rightmove",
        )
        fetcher = DetailFetcher()
        with patch.object(fetcher, "fetch_detail_page", return_value=detail):
            result = await enrich_merged_properties([merged], fetcher)

        [enriched] = result.without_usable_media
        assert enriched.floorplan is None
        assert enriched.canonical.description == detail.description
        assert enriched.canonical.latitude == detail.latitude
        assert enriched.canonical.longitude == detail.longitude
        assert enriched.canonical.postcode == detail.postcode
        assert enriched.floor_area_sqm == detail.floor_area_sqm
        assert enriched.floor_area_source == detail.floor_area_source

    async def test_image_failure_retains_received_source_text(self, tmp_path, make_merged_property):
        merged = make_merged_property()
        detail = DetailPageData(
            description="Retain this evidence",
            features=["Gas hob"],
            gallery_urls=["https://example.com/fixture.jpg"],
            floor_area_sqm=52.0,
        )
        async with DetailFetcher() as fetcher:
            with (
                patch.object(
                    fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail
                ),
                patch.object(
                    fetcher,
                    "download_image_bytes",
                    new_callable=AsyncMock,
                    side_effect=RuntimeError("image transport failed"),
                ),
            ):
                result = await enrich_merged_properties([merged], fetcher, data_dir=str(tmp_path))
        assert len(result.without_usable_media) == 1
        failed = result.without_usable_media[0]
        assert failed.descriptions[merged.canonical.source] == detail.description
        assert failed.source_text[merged.canonical.source].features == ("Gas hob",)
        assert failed.floor_area_sqm == detail.floor_area_sqm

    async def test_populates_images_and_floorplan(
        self, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Should populate images and floorplan from detail page."""
        merged = make_merged_property()
        detail_data = DetailPageData(
            floorplan_url="https://example.com/floor.jpg",
            gallery_urls=["https://example.com/img1.jpg", "https://example.com/img2.jpg"],
            description="Nice flat",
            features=["Gas hob", "Garden"],
        )

        fetcher = DetailFetcher()
        with patch.object(
            fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
        ):
            result = await enrich_merged_properties([merged], fetcher)

        assert len(result.with_usable_media) == 1
        assert len(result.without_usable_media) == 0
        enriched = result.with_usable_media[0]
        assert enriched.floorplan is not None
        assert enriched.floorplan.image_type == "floorplan"
        assert len(enriched.images) == 2
        assert all(img.image_type == "gallery" for img in enriched.images)
        assert enriched.descriptions[merged.canonical.source] == "Nice flat"
        assert enriched.source_text[merged.canonical.source].features == ("Gas hob", "Garden")
        assert enriched.canonical.description == "Nice flat"

    async def test_multi_source_collects_from_all(
        self, make_property: Callable[..., Property]
    ) -> None:
        """Should collect images from all source URLs."""
        rm_prop = make_property(source=PropertySource.RIGHTMOVE, source_id="rm1")
        zp_url = HttpUrl("https://zoopla.co.uk/to-rent/details/zp1")
        merged = MergedProperty(
            canonical=rm_prop,
            sources=(PropertySource.RIGHTMOVE, PropertySource.ZOOPLA),
            source_urls={PropertySource.RIGHTMOVE: rm_prop.url, PropertySource.ZOOPLA: zp_url},
            images=(),
            floorplan=None,
            min_price=rm_prop.price_pcm,
            max_price=rm_prop.price_pcm,
        )

        rm_detail = DetailPageData(gallery_urls=["https://example.com/rm1.jpg"])
        zp_detail = DetailPageData(
            gallery_urls=["https://example.com/zp1.jpg"],
            floorplan_url="https://example.com/zp_floor.jpg",
        )

        call_count = 0

        async def mock_fetch(prop: Property) -> DetailPageData:
            nonlocal call_count
            call_count += 1
            if prop.source == PropertySource.RIGHTMOVE:
                return rm_detail
            return zp_detail

        fetcher = DetailFetcher()
        with patch.object(fetcher, "fetch_detail_page", side_effect=mock_fetch):
            result = await enrich_merged_properties([merged], fetcher)

        assert call_count == 2
        enriched = result.with_usable_media[0]
        assert len(enriched.images) == 2
        assert enriched.floorplan is not None
        assert enriched.floorplan.source == PropertySource.ZOOPLA

    async def test_skips_pdf_floorplan_keeps_image_floorplan(
        self, make_property: Callable[..., Property]
    ) -> None:
        """Should skip PDF floorplans and keep image-format ones."""
        rm_prop = make_property(source=PropertySource.RIGHTMOVE, source_id="rm1")
        zp_url = HttpUrl("https://zoopla.co.uk/to-rent/details/zp1")
        merged = MergedProperty(
            canonical=rm_prop,
            sources=(PropertySource.RIGHTMOVE, PropertySource.ZOOPLA),
            source_urls={PropertySource.RIGHTMOVE: rm_prop.url, PropertySource.ZOOPLA: zp_url},
            images=(),
            floorplan=None,
            min_price=rm_prop.price_pcm,
            max_price=rm_prop.price_pcm,
        )

        rm_detail = DetailPageData(floorplan_url="https://example.com/floor.pdf")
        zp_detail = DetailPageData(floorplan_url="https://example.com/floor.jpg")

        async def mock_fetch(prop: Property) -> DetailPageData:
            if prop.source == PropertySource.RIGHTMOVE:
                return rm_detail
            return zp_detail

        fetcher = DetailFetcher()
        with patch.object(fetcher, "fetch_detail_page", side_effect=mock_fetch):
            result = await enrich_merged_properties([merged], fetcher)

        enriched = result.with_usable_media[0]
        assert enriched.floorplan is not None
        assert str(enriched.floorplan.url).endswith(".jpg")

    async def test_failed_fetch_leaves_no_usable_media(
        self, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """A failed detail fetch leaves the home without usable media."""
        merged = make_merged_property()
        fetcher = DetailFetcher()
        with patch.object(fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=None):
            result = await enrich_merged_properties([merged], fetcher)

        assert len(result.with_usable_media) == 0
        assert len(result.without_usable_media) == 1
        failed = result.without_usable_media[0]
        assert failed.floorplan is None
        assert len(failed.images) == 0

    async def test_skips_cached_property(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Should skip enrichment for properties with cached images on disk."""
        merged = make_merged_property()
        data_dir = str(tmp_path)

        # Pre-populate cache
        cache_dir = get_cache_dir(data_dir, merged.unique_id)
        cache_dir.mkdir(parents=True)
        save_image_bytes(cache_dir / "gallery_000_abc12345.jpg", b"fake")

        # Mock storage to return images and property row from DB
        gallery_img = PropertyImage(
            url=HttpUrl("https://example.com/img1.jpg"),
            source=PropertySource.RIGHTMOVE,
            image_type="gallery",
        )
        floorplan_img = PropertyImage(
            url=HttpUrl("https://example.com/floor.jpg"),
            source=PropertySource.RIGHTMOVE,
            image_type="floorplan",
            floorplan_origin="source_declared",
        )
        mock_storage = AsyncMock()
        mock_storage.get_property_images_and_row = AsyncMock(
            return_value=([gallery_img, floorplan_img], merged.canonical, {})
        )

        fetcher = DetailFetcher()
        mock_fetch = AsyncMock()
        with patch.object(fetcher, "fetch_detail_page", mock_fetch):
            result = await enrich_merged_properties(
                [merged], fetcher, data_dir=data_dir, storage=mock_storage
            )

        # Should NOT have called fetch_detail_page
        mock_fetch.assert_not_called()
        # Should have loaded images from storage (into enriched)
        assert len(result.with_usable_media) == 1
        assert len(result.with_usable_media[0].images) == 1
        assert result.with_usable_media[0].floorplan is not None

    async def test_cache_without_stored_images_is_cleared_and_fetched_again(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """A cache with no stored image rows is cleared and the detail page is fetched again."""
        merged = make_merged_property()
        data_dir = str(tmp_path)

        # Pre-populate disk cache (simulates a previous run that cached but didn't save to DB)
        cache_dir = get_cache_dir(data_dir, merged.unique_id)
        cache_dir.mkdir(parents=True)
        save_image_bytes(cache_dir / "gallery_000_abc12345.jpg", b"fake")

        # Mock storage returns NO images (property never saved to DB)
        mock_storage = AsyncMock()
        mock_storage.get_property_images_and_row = AsyncMock(return_value=([], None, {}))

        # Detail fetcher should be called after cache is cleared
        detail_data = DetailPageData(
            floorplan_url="https://example.com/floor.jpg",
            gallery_urls=["https://example.com/img1.jpg"],
        )
        fetcher = DetailFetcher()
        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch.object(
                fetcher, "download_image_bytes", new_callable=AsyncMock, return_value=b"fake"
            ),
        ):
            result = await enrich_merged_properties(
                [merged], fetcher, data_dir=data_dir, storage=mock_storage
            )

        assert len(result.with_usable_media) == 1
        assert result.with_usable_media[0].floorplan is not None
        assert len(result.with_usable_media[0].images) == 1

    async def test_backfills_coordinates_from_detail_page(
        self, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Should update canonical with lat/lon when missing and detail page has them."""
        merged = make_merged_property(postcode="E8", latitude=None, longitude=None)
        detail_data = DetailPageData(
            gallery_urls=["https://example.com/img1.jpg"],
            latitude=51.5465,
            longitude=-0.0553,
            postcode="E8 3RH",
        )

        fetcher = DetailFetcher()
        with patch.object(
            fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
        ):
            result = await enrich_merged_properties([merged], fetcher)

        enriched = result.with_usable_media[0]
        assert enriched.canonical.latitude == 51.5465
        assert enriched.canonical.longitude == -0.0553
        assert enriched.canonical.postcode == "E8 3RH"

    async def test_does_not_overwrite_existing_coordinates(
        self, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Should keep existing canonical coordinates if present."""
        merged = make_merged_property(latitude=51.0, longitude=-0.1)
        detail_data = DetailPageData(
            gallery_urls=["https://example.com/img1.jpg"],
            latitude=51.9999,
            longitude=-0.9999,
        )

        fetcher = DetailFetcher()
        with patch.object(
            fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
        ):
            result = await enrich_merged_properties([merged], fetcher)

        enriched = result.with_usable_media[0]
        assert enriched.canonical.latitude == 51.0
        assert enriched.canonical.longitude == -0.1

    async def test_does_not_overwrite_full_postcode_with_another(
        self, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Should not replace an existing full postcode."""
        merged = make_merged_property(postcode="E8 3RH")
        detail_data = DetailPageData(
            gallery_urls=["https://example.com/img1.jpg"],
            postcode="E8 9ZZ",
        )

        fetcher = DetailFetcher()
        with patch.object(
            fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
        ):
            result = await enrich_merged_properties([merged], fetcher)

        enriched = result.with_usable_media[0]
        assert enriched.canonical.postcode == "E8 3RH"

    async def test_caches_downloaded_images(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Should download and cache images when data_dir is set."""
        merged = make_merged_property()
        data_dir = str(tmp_path)

        detail_data = DetailPageData(
            gallery_urls=["https://example.com/img1.jpg"],
            floorplan_url="https://example.com/floor.jpg",
        )

        fetcher = DetailFetcher()
        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch.object(
                fetcher, "download_image_bytes", new_callable=AsyncMock, return_value=b"fake"
            ),
        ):
            result = await enrich_merged_properties([merged], fetcher, data_dir=data_dir)

        assert len(result.with_usable_media) == 1
        # Verify images were cached to disk
        cache_dir = get_cache_dir(data_dir, merged.unique_id)
        cached_files = list(cache_dir.iterdir())
        assert len(cached_files) == 2  # 1 gallery + 1 floorplan

    async def test_failed_gallery_download_excludes_image(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Gallery image whose download fails should not appear in merged.images."""
        merged = make_merged_property()
        data_dir = str(tmp_path)

        detail_data = DetailPageData(
            gallery_urls=[
                "https://example.com/img1.jpg",
                "https://example.com/img2.jpg",
                "https://example.com/img3.jpg",
            ],
        )

        call_count = 0

        async def mock_download(url: str) -> bytes | None:
            nonlocal call_count
            call_count += 1
            if "img2" in url:
                return None  # simulate 403 / timeout
            return b"imgdata"

        fetcher = DetailFetcher()
        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch.object(fetcher, "download_image_bytes", side_effect=mock_download),
        ):
            result = await enrich_merged_properties([merged], fetcher, data_dir=data_dir)

        assert len(result.with_usable_media) == 1
        enriched = result.with_usable_media[0]
        # Only 2 of 3 images should be present (img2 download failed)
        assert len(enriched.images) == 2
        image_urls = {str(img.url) for img in enriched.images}
        assert "https://example.com/img2.jpg" not in image_urls
        assert "https://example.com/img1.jpg" in image_urls
        assert "https://example.com/img3.jpg" in image_urls

    async def test_failed_floorplan_download_leaves_none(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Floorplan whose download fails should leave merged.floorplan as None."""
        merged = make_merged_property()
        data_dir = str(tmp_path)

        detail_data = DetailPageData(
            gallery_urls=["https://example.com/img1.jpg"],
            floorplan_url="https://example.com/floor.jpg",
        )

        async def mock_download(url: str) -> bytes | None:
            if "floor" in url:
                return None  # floorplan download fails
            return b"imgdata"

        fetcher = DetailFetcher()
        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch.object(fetcher, "download_image_bytes", side_effect=mock_download),
        ):
            result = await enrich_merged_properties([merged], fetcher, data_dir=data_dir)

        assert len(result.with_usable_media) == 1
        enriched = result.with_usable_media[0]
        assert enriched.floorplan is None
        assert len(enriched.images) == 1  # gallery image still present

    async def test_all_downloads_failing_leaves_no_usable_media(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """When every image download fails, the home has no usable media."""
        merged = make_merged_property()
        data_dir = str(tmp_path)

        detail_data = DetailPageData(
            gallery_urls=["https://example.com/img1.jpg"],
            floorplan_url="https://example.com/floor.jpg",
        )

        fetcher = DetailFetcher()
        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch.object(
                fetcher, "download_image_bytes", new_callable=AsyncMock, return_value=None
            ),
        ):
            result = await enrich_merged_properties([merged], fetcher, data_dir=data_dir)

        assert len(result.with_usable_media) == 0
        assert len(result.without_usable_media) == 1

    async def test_one_successful_download_is_usable_media(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """One of three downloads succeeding still gives the home usable media."""
        merged = make_merged_property()
        data_dir = str(tmp_path)

        detail_data = DetailPageData(
            gallery_urls=[
                "https://example.com/img1.jpg",
                "https://example.com/img2.jpg",
                "https://example.com/img3.jpg",
            ],
        )

        async def mock_download(url: str) -> bytes | None:
            if "img1" in url:
                return b"imgdata"
            return None  # img2 and img3 fail

        fetcher = DetailFetcher()
        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch.object(fetcher, "download_image_bytes", side_effect=mock_download),
        ):
            result = await enrich_merged_properties([merged], fetcher, data_dir=data_dir)

        assert len(result.with_usable_media) == 1
        enriched = result.with_usable_media[0]
        assert len(enriched.images) == 1
        assert "img1" in str(enriched.images[0].url)


class TestUsableMediaPartition:
    """with_usable_media needs a gallery image or a floorplan; text alone is not enough."""

    @pytest.mark.parametrize(
        "detail",
        [
            pytest.param(
                DetailPageData(gallery_urls=["https://example.com/img.jpg"]), id="gallery_only"
            ),
            pytest.param(
                DetailPageData(floorplan_url="https://example.com/floor.jpg"), id="floorplan_only"
            ),
        ],
    )
    async def test_either_kind_of_image_is_usable_media(self, make_merged_property, detail):
        merged = make_merged_property()
        fetcher = DetailFetcher()
        with patch.object(
            fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail
        ):
            result = await enrich_merged_properties([merged], fetcher)

        assert [m.unique_id for m in result.with_usable_media] == [merged.unique_id]
        assert result.without_usable_media == []

    async def test_description_without_images_is_not_usable_media(self, make_merged_property):
        merged = make_merged_property()
        detail = DetailPageData(gallery_urls=[], description="Some desc")
        fetcher = DetailFetcher()
        with patch.object(
            fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail
        ):
            result = await enrich_merged_properties([merged], fetcher)

        assert result.with_usable_media == []
        [without_media] = result.without_usable_media
        assert without_media.descriptions[merged.canonical.source] == "Some desc"

    async def test_mixed_batch_is_partitioned_per_home(self, make_merged_property):
        with_media = make_merged_property(source_id="success-1")
        without_media = make_merged_property(source_id="fail-1")

        async def fetch(prop):
            if prop.source_id == "success-1":
                return DetailPageData(gallery_urls=["https://example.com/img.jpg"])
            return None

        fetcher = DetailFetcher()
        with patch.object(fetcher, "fetch_detail_page", side_effect=fetch):
            result = await enrich_merged_properties([with_media, without_media], fetcher)

        assert [m.unique_id for m in result.with_usable_media] == [with_media.unique_id]
        assert [m.unique_id for m in result.without_usable_media] == [without_media.unique_id]


@functools.cache
def _make_floorplan_bytes() -> bytes:
    """Create synthetic floorplan image bytes (black lines on white)."""
    img = Image.new("RGB", (400, 300), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, 380, 280], outline="black", width=3)
    draw.line([(200, 20), (200, 280)], fill="black", width=2)
    draw.line([(20, 150), (200, 150)], fill="black", width=2)
    buf = BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


@functools.cache
def _make_photo_bytes(size: int = 400) -> bytes:
    """Create synthetic room photo image bytes (colourful, with noise for high entropy).

    Seeded noise (one value per pixel, added to every channel) is applied in a
    single image operation. Cached because the bytes never change.

    Args:
        size: Width of the image in pixels. Height is 75% of width.
    """
    height = int(size * 0.75)
    img = Image.new("RGB", (size, height), (135, 206, 235))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, height // 2, size, height], fill=(34, 139, 34))
    draw.rectangle([50, 100, 150, 200], fill=(139, 69, 19))
    draw.rectangle([200, 120, 250, 160], fill=(220, 20, 60))
    # Noise of -20..20 per pixel pushes entropy above 5.5, like real photos.
    # ImageChops.add computes image + noise - 128, so noise is centred on 128.
    raw = random.Random(42).randbytes(size * height)
    noise = Image.frombytes("L", (size, height), raw).point(lambda v: 108 + v * 41 // 256)
    img = ImageChops.add(img, Image.merge("RGB", (noise, noise, noise)), offset=-128)
    buf = BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class TestGalleryRolePreservation:
    """Gallery appearance never grants source floorplan provenance."""

    async def test_keeps_floorplan_like_gallery_image_in_gallery(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """A diagram in the gallery remains gallery evidence unless the source declares its role."""
        merged = make_merged_property(sources=(PropertySource.OPENRENT,), source_id="or1")
        data_dir = str(tmp_path)

        # Detail page returns 3 gallery images, no floorplan
        detail_data = DetailPageData(
            gallery_urls=[
                "https://example.com/photo1.jpg",
                "https://example.com/photo2.jpg",
                "https://example.com/floorplan.jpg",  # actually a floorplan image
            ],
        )

        fetcher = DetailFetcher()

        # download_image_bytes returns photo for first two, floorplan for third
        async def mock_download(url: str) -> bytes:
            if "floorplan" in url:
                return _make_floorplan_bytes()
            return _make_photo_bytes()

        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch.object(fetcher, "download_image_bytes", side_effect=mock_download),
        ):
            result = await enrich_merged_properties([merged], fetcher, data_dir=data_dir)

        assert len(result.with_usable_media) == 1
        enriched = result.with_usable_media[0]

        assert enriched.floorplan is None
        assert len(enriched.images) == 3
        assert all(img.image_type == "gallery" for img in enriched.images)
        assert "floorplan.jpg" in str(enriched.images[-1].url)

    async def test_does_not_create_floorplan_cache_from_gallery(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """A classifier-like image must not create a floorplan cache or satisfy the gate."""
        merged = make_merged_property(sources=(PropertySource.RIGHTMOVE,), source_id="rm2")
        data_dir = str(tmp_path)

        floorplan_bytes = _make_floorplan_bytes()
        detail_data = DetailPageData(
            gallery_urls=["https://example.com/img0.jpg"],
        )

        fetcher = DetailFetcher()
        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch.object(
                fetcher,
                "download_image_bytes",
                new_callable=AsyncMock,
                return_value=floorplan_bytes,
            ),
        ):
            result = await enrich_merged_properties([merged], fetcher, data_dir=data_dir)

        enriched = result.with_usable_media[0]
        assert enriched.floorplan is None
        assert len(enriched.images) == 1
        assert filter_by_floorplan([enriched]) == []
        assert find_cached_file(data_dir, merged.unique_id, detail_data.gallery_urls[0], "gallery")
        assert (
            find_cached_file(data_dir, merged.unique_id, detail_data.gallery_urls[0], "floorplan")
            is None
        )

    async def test_records_structurally_declared_floorplan(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Record the source designation without claiming readable dimensions."""
        merged = make_merged_property(sources=(PropertySource.OPENRENT,), source_id="or3")
        data_dir = str(tmp_path)

        # Detail page returns both gallery images and a dedicated floorplan
        detail_data = DetailPageData(
            gallery_urls=["https://example.com/photo.jpg"],
            floorplan_url="https://example.com/real_floor.jpg",
        )

        fetcher = DetailFetcher()
        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch.object(
                fetcher,
                "download_image_bytes",
                new_callable=AsyncMock,
                return_value=_make_floorplan_bytes(),
            ),
        ):
            result = await enrich_merged_properties([merged], fetcher, data_dir=data_dir)

        enriched = result.with_usable_media[0]
        assert enriched.floorplan is not None
        assert "real_floor.jpg" in str(enriched.floorplan.url)
        assert enriched.floorplan.floorplan_origin == "source_declared"
        assert len(enriched.images) == 1


class TestLoadCachedPropertyBackfillsCoords:
    """Tests for _load_cached_property coordinate backfill from DB."""

    async def test_backfills_coords_from_db(
        self, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Should backfill coordinates from DB when in-memory canonical lacks them."""
        merged = make_merged_property(latitude=None, longitude=None, postcode="E8")

        # DB has a row with coordinates (from a previous enrichment)
        db_prop = merged.canonical.model_copy(
            update={"latitude": 51.5465, "longitude": -0.0553, "postcode": "E8 3RH"}
        )

        gallery_img = PropertyImage(
            url=HttpUrl("https://example.com/img1.jpg"),
            source=PropertySource.RIGHTMOVE,
            image_type="gallery",
        )
        mock_storage = AsyncMock()
        mock_storage.get_property_images_and_row = AsyncMock(
            return_value=([gallery_img], db_prop, {})
        )

        result = await _load_cached_property(merged, mock_storage)

        assert result.canonical.latitude == 51.5465
        assert result.canonical.longitude == -0.0553
        assert result.canonical.postcode == "E8 3RH"

    async def test_does_not_overwrite_existing_coords(
        self, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Should not overwrite coordinates that already exist in canonical."""
        merged = make_merged_property(latitude=51.0, longitude=-0.1, postcode="E8 3RH")

        # DB has different coordinates
        db_prop = merged.canonical.model_copy(update={"latitude": 99.0, "longitude": -99.0})

        mock_storage = AsyncMock()
        mock_storage.get_property_images_and_row = AsyncMock(return_value=([], db_prop, {}))

        result = await _load_cached_property(merged, mock_storage)

        assert result.canonical.latitude == 51.0
        assert result.canonical.longitude == -0.1

    async def test_backfills_full_postcode_over_outcode(
        self, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Should backfill full postcode from DB when canonical only has outcode."""
        merged = make_merged_property(latitude=51.5465, longitude=-0.0553, postcode="E8")

        db_prop = merged.canonical.model_copy(update={"postcode": "E8 3RH"})

        mock_storage = AsyncMock()
        mock_storage.get_property_images_and_row = AsyncMock(return_value=([], db_prop, {}))

        result = await _load_cached_property(merged, mock_storage)

        assert result.canonical.postcode == "E8 3RH"

    async def test_handles_no_db_row(
        self, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Should work when DB has no row for the property."""
        merged = make_merged_property(latitude=None, longitude=None)

        mock_storage = AsyncMock()
        mock_storage.get_property_images_and_row = AsyncMock(return_value=([], None, {}))

        result = await _load_cached_property(merged, mock_storage)

        assert result.canonical.latitude is None
        assert result.canonical.longitude is None


@functools.cache
def _make_epc_bytes() -> bytes:
    """Create synthetic EPC chart image bytes (coloured bands on white)."""
    img = Image.new("RGB", (400, 300), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    band_colors = [
        (0, 128, 0),
        (50, 180, 50),
        (140, 200, 60),
        (255, 255, 0),
        (255, 165, 0),
        (255, 100, 0),
        (255, 0, 0),
    ]
    band_height = 25
    for i, color in enumerate(band_colors):
        y = 50 + i * 29
        band_width = 120 + 30 * i
        draw.rectangle([40, y, 40 + band_width, y + band_height], fill=color)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@functools.cache
def _make_env_impact_bytes() -> bytes:
    """Create synthetic Environmental Impact (CO₂) chart image bytes.

    Grey graduated bands (A-G) on white background with a blue header —
    mimics the monochrome Environmental Impact Rating charts on EPC certificates.
    """
    img = Image.new("RGB", (400, 300), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Blue header band
    draw.rectangle([0, 0, 400, 50], fill=(41, 100, 180))
    # Grey graduated bands
    band_greys = [200, 180, 160, 140, 120, 100, 80]
    for i, g in enumerate(band_greys):
        y = 60 + i * 29
        band_width = 120 + 30 * i
        draw.rectangle([40, y, 40 + band_width, y + 25], fill=(g, g, g))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestDetectEpcInGallery:
    """Tests for _detect_epc_in_gallery()."""

    def test_detects_epc_in_gallery(self, tmp_path: Path) -> None:
        """Should detect and remove EPC chart from gallery images."""
        unique_id = "zoopla:99999"
        data_dir = str(tmp_path)

        images = [
            PropertyImage(
                url=HttpUrl(f"https://example.com/img{i}.jpg"),
                source=PropertySource.ZOOPLA,
                image_type="gallery",
            )
            for i in range(3)
        ]

        # First image is EPC, rest are photos
        paths = []
        for idx, img in enumerate(images):
            path = get_cached_image_path(data_dir, unique_id, str(img.url), "gallery", idx)
            paths.append(path)
            if idx == 0:
                save_image_bytes(path, _make_epc_bytes())
            else:
                save_image_bytes(path, _make_photo_bytes())

        remaining = _detect_epc_in_gallery(images, unique_id, data_dir)

        assert len(remaining) == 2

        # EPC file should be renamed on disk; photo files unchanged
        epc_path = paths[0]
        assert not epc_path.exists()
        epc_name = epc_path.name.replace("gallery_", "epc_", 1)
        assert (epc_path.parent / epc_name).exists()
        assert paths[1].exists()
        assert paths[2].exists()

    def test_no_epc_in_gallery(self, tmp_path: Path) -> None:
        """Should return None when no EPC detected."""
        unique_id = "zoopla:88888"
        data_dir = str(tmp_path)

        images = [
            PropertyImage(
                url=HttpUrl(f"https://example.com/img{i}.jpg"),
                source=PropertySource.ZOOPLA,
                image_type="gallery",
            )
            for i in range(2)
        ]

        for idx, img in enumerate(images):
            path = get_cached_image_path(data_dir, unique_id, str(img.url), "gallery", idx)
            save_image_bytes(path, _make_photo_bytes())

        remaining = _detect_epc_in_gallery(images, unique_id, data_dir)

        assert len(remaining) == 2

    def test_removes_multiple_epcs(self, tmp_path: Path) -> None:
        """Should remove ALL EPC charts and rename all to epc_* on disk."""
        unique_id = "zoopla:77777"
        data_dir = str(tmp_path)

        images = [
            PropertyImage(
                url=HttpUrl(f"https://example.com/img{i}.jpg"),
                source=PropertySource.ZOOPLA,
                image_type="gallery",
            )
            for i in range(4)
        ]

        # Images 0 and 2 are EPCs, 1 and 3 are photos
        paths = []
        for idx, img in enumerate(images):
            path = get_cached_image_path(data_dir, unique_id, str(img.url), "gallery", idx)
            paths.append(path)
            if idx in (0, 2):
                save_image_bytes(path, _make_epc_bytes())
            else:
                save_image_bytes(path, _make_photo_bytes())

        remaining = _detect_epc_in_gallery(images, unique_id, data_dir)

        assert len(remaining) == 2  # both EPCs removed

        # Both EPC files should be renamed on disk
        for idx in (0, 2):
            assert not paths[idx].exists()
            epc_name = paths[idx].name.replace("gallery_", "epc_", 1)
            assert (paths[idx].parent / epc_name).exists()

    def test_detects_env_impact_chart_in_gallery(self, tmp_path: Path) -> None:
        """Should detect Environmental Impact (CO₂) chart and rename to epc_*."""
        unique_id = "zoopla:66666"
        data_dir = str(tmp_path)

        images = [
            PropertyImage(
                url=HttpUrl(f"https://example.com/img{i}.jpg"),
                source=PropertySource.ZOOPLA,
                image_type="gallery",
            )
            for i in range(3)
        ]

        # First image is env impact chart, rest are photos
        paths = []
        for idx, img in enumerate(images):
            path = get_cached_image_path(data_dir, unique_id, str(img.url), "gallery", idx)
            paths.append(path)
            if idx == 0:
                save_image_bytes(path, _make_env_impact_bytes())
            else:
                save_image_bytes(path, _make_photo_bytes())

        remaining = _detect_epc_in_gallery(images, unique_id, data_dir)

        assert len(remaining) == 2

        # Env impact file should be renamed to epc_* on disk
        epc_path = paths[0]
        assert not epc_path.exists()
        epc_name = epc_path.name.replace("gallery_", "epc_", 1)
        assert (epc_path.parent / epc_name).exists()
        assert paths[1].exists()
        assert paths[2].exists()


class TestDetectWithMismatchedIndex:
    """Tests that detection works when file index doesn't match enumerate position."""

    def test_detects_epc_with_mismatched_index(self, tmp_path: Path) -> None:
        """EPC file saved at index 5 should still be detected at enumerate position 0."""
        unique_id = "zoopla:44444"
        data_dir = str(tmp_path)

        img_url = "https://example.com/epc_chart.png"
        images = [
            PropertyImage(
                url=HttpUrl(img_url),
                source=PropertySource.ZOOPLA,
                image_type="gallery",
            )
        ]

        # Save with index 5 (not 0 as enumerate would produce)
        path = get_cached_image_path(data_dir, unique_id, img_url, "gallery", 5)
        save_image_bytes(path, _make_epc_bytes())

        remaining = _detect_epc_in_gallery(images, unique_id, data_dir)

        # Should still find and remove the EPC despite index mismatch
        assert len(remaining) == 0

        # File should be renamed from gallery_* to epc_* on disk
        assert not path.exists()
        epc_name = path.name.replace("gallery_", "epc_", 1)
        assert (path.parent / epc_name).exists()


class TestEnrichSingleEpcDetection:
    """Integration tests: _enrich_single detects EPC charts via PIL heuristic."""

    async def test_detects_epc_and_removes_from_gallery(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """EPC chart in gallery should be detected and removed."""
        merged = make_merged_property(sources=(PropertySource.ZOOPLA,), source_id="zp1")
        data_dir = str(tmp_path)

        detail_data = DetailPageData(
            gallery_urls=[
                "https://example.com/epc.png",
                "https://example.com/photo1.jpg",
                "https://example.com/photo2.jpg",
            ],
        )

        fetcher = DetailFetcher()

        async def mock_download(url: str) -> bytes:
            if "epc" in url:
                return _make_epc_bytes()
            return _make_photo_bytes()

        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch.object(fetcher, "download_image_bytes", side_effect=mock_download),
        ):
            result = await enrich_merged_properties([merged], fetcher, data_dir=data_dir)

        assert len(result.with_usable_media) == 1
        enriched = result.with_usable_media[0]

        # Gallery should have only the 2 photos remaining (EPC removed)
        assert len(enriched.images) == 2
        assert all(img.image_type == "gallery" for img in enriched.images)


class TestEpcThumbnailInteraction:
    """Integration: EPC reclassification must not leave orphaned thumbnails."""

    async def test_no_orphaned_thumbnails_for_epc_images(
        self, tmp_path: Path, make_merged_property: Callable[..., MergedProperty]
    ) -> None:
        """Thumbnails should only exist for surviving gallery images, not EPCs.

        This verifies the key invariant: thumbnails are generated *after*
        EPC detection, so images reclassified to epc_* never get a thumb_gallery_* file.
        """
        merged = make_merged_property(sources=(PropertySource.ZOOPLA,), source_id="zp_epc")
        data_dir = str(tmp_path)

        detail_data = DetailPageData(
            gallery_urls=[
                "https://example.com/epc.png",
                "https://example.com/photo1.jpg",
                "https://example.com/photo2.jpg",
            ],
        )

        fetcher = DetailFetcher()

        # Images must be > 480px (THUMBNAIL_MAX_DIM) for thumbnail generation
        async def mock_download(url: str) -> bytes:
            if "epc" in url:
                return _make_epc_bytes()
            return _make_photo_bytes(size=800)

        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch.object(fetcher, "download_image_bytes", side_effect=mock_download),
        ):
            result = await enrich_merged_properties([merged], fetcher, data_dir=data_dir)

        assert len(result.with_usable_media) == 1
        enriched = result.with_usable_media[0]
        assert len(enriched.images) == 2  # EPC removed from gallery

        # Check disk state: thumbnails should exist for surviving gallery images
        cache_dir = get_cache_dir(data_dir, merged.unique_id)
        all_files = {f.name for f in cache_dir.iterdir()}

        # There should be thumb_ files for the two surviving gallery images
        thumb_files = {f for f in all_files if f.startswith("thumb_")}
        assert len(thumb_files) == 2

        # No thumb_ file should reference an EPC image (thumb_gallery_000_*)
        # The EPC was gallery index 0 → its original file was gallery_000_*
        epc_files = {f for f in all_files if f.startswith("epc_")}
        assert len(epc_files) == 1  # the renamed EPC

        # Critical invariant: no thumbnail for the EPC image
        thumb_epc_files = {f for f in all_files if f.startswith("thumb_epc_")}
        assert len(thumb_epc_files) == 0

        # Also verify: no thumb_ file corresponds to the EPC's original gallery index
        # The EPC URL's cache file was gallery_000_*, so any thumb_gallery_000_* would be orphaned
        epc_url = "https://example.com/epc.png"
        epc_cached = find_cached_file(data_dir, merged.unique_id, epc_url, "gallery")
        assert epc_cached is None  # was renamed to epc_*, so gallery lookup returns None

    def test_generate_gallery_thumbnails_skips_missing_cache(self, tmp_path: Path) -> None:
        """_generate_gallery_thumbnails should skip images with no cached file."""
        images = [
            PropertyImage(
                url=HttpUrl("https://example.com/missing.jpg"),
                source=PropertySource.ZOOPLA,
                image_type="gallery",
            )
        ]
        # Don't create any cache files
        count = _generate_gallery_thumbnails(images, "test:1", str(tmp_path))
        assert count == 0


class TestFloorplanUrlRejectedLogging:
    """Test that rejected floorplan URLs are logged."""

    async def test_floorplan_url_rejected_logs_warning(
        self,
        make_merged_property: Callable[..., MergedProperty],
    ) -> None:
        """When is_valid_image_url rejects a floorplan, verify warning is logged."""
        merged = make_merged_property()
        detail_data = DetailPageData(
            floorplan_url="https://example.com/floor.svg",
            gallery_urls=["https://example.com/img1.jpg"],
        )

        fetcher = DetailFetcher()
        with (
            patch.object(
                fetcher, "fetch_detail_page", new_callable=AsyncMock, return_value=detail_data
            ),
            patch("home_finder.enrichment.details.logger") as mock_logger,
        ):
            result = await enrich_merged_properties([merged], fetcher)

        # Floorplan should be rejected
        enriched = result.with_usable_media[0]
        assert enriched.floorplan is None

        # Warning should be logged via structlog
        mock_logger.warning.assert_any_call(
            "floorplan_url_rejected",
            property_id=merged.unique_id,
            url="https://example.com/floor.svg",
            reason="failed_image_url_validation",
        )
