"""Tests for image cache utilities."""

import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from pydantic import HttpUrl

from home_finder.utils.image_cache import (
    backfill_thumbnails,
    clear_image_cache,
    copy_cached_images,
    find_cached_file,
    find_thumbnail,
    gallery_cache_coverage,
    generate_thumbnail,
    get_cache_dir,
    get_cached_image_path,
    is_property_cached,
    is_valid_image_bytes,
    is_valid_image_url,
    read_image_bytes,
    safe_dir_name,
    save_image_bytes,
    url_to_filename,
)


class TestSafeDirName:
    def test_colon_replaced(self) -> None:
        assert safe_dir_name("openrent:12345") == "openrent_12345"

    def test_no_special_chars(self) -> None:
        assert safe_dir_name("simple_name") == "simple_name"

    def test_multiple_special_chars(self) -> None:
        assert safe_dir_name("a:b/c\\d") == "a_b_c_d"


class TestGetCacheDir:
    def test_returns_expected_path(self) -> None:
        result = get_cache_dir("/data", "openrent:12345")
        assert result == Path("/data/image_cache/openrent_12345")


class TestUrlToFilename:
    def test_gallery_with_jpg(self) -> None:
        name = url_to_filename("https://example.com/img.jpg", "gallery", 3)
        assert name.startswith("gallery_003_")
        assert name.endswith(".jpg")

    def test_floorplan_with_png(self) -> None:
        name = url_to_filename("https://example.com/floor.png", "floorplan", 0)
        assert name.startswith("floorplan_000_")
        assert name.endswith(".png")

    def test_webp_extension(self) -> None:
        name = url_to_filename("https://example.com/photo.webp", "gallery", 1)
        assert name.endswith(".webp")

    def test_no_extension_defaults_to_jpg(self) -> None:
        name = url_to_filename("https://example.com/image", "gallery", 0)
        assert name.endswith(".jpg")

    def test_deterministic(self) -> None:
        url = "https://example.com/img.jpg"
        assert url_to_filename(url, "gallery", 0) == url_to_filename(url, "gallery", 0)

    def test_different_urls_different_names(self) -> None:
        name1 = url_to_filename("https://example.com/a.jpg", "gallery", 0)
        name2 = url_to_filename("https://example.com/b.jpg", "gallery", 0)
        assert name1 != name2

    def test_query_params_ignored_for_extension(self) -> None:
        name = url_to_filename("https://example.com/img.png?w=100", "gallery", 0)
        assert name.endswith(".png")


class TestIsPropertyCached:
    def test_false_when_no_dir(self, tmp_path: Path) -> None:
        assert not is_property_cached(str(tmp_path), "openrent:999")

    def test_false_when_dir_empty(self, tmp_path: Path) -> None:
        cache_dir = get_cache_dir(str(tmp_path), "openrent:999")
        cache_dir.mkdir(parents=True)
        assert not is_property_cached(str(tmp_path), "openrent:999")

    def test_true_when_files_present(self, tmp_path: Path) -> None:
        cache_dir = get_cache_dir(str(tmp_path), "openrent:999")
        cache_dir.mkdir(parents=True)
        (cache_dir / "gallery_000_abc12345.jpg").write_bytes(b"fake image")
        assert is_property_cached(str(tmp_path), "openrent:999")

    def test_partial_and_thumbnail_files_cannot_skip_enrichment(self, tmp_path: Path) -> None:
        cache = get_cache_dir(str(tmp_path), "openrent:999")
        cache.mkdir(parents=True)
        (cache / "gallery_000_12345678.jpg.part").write_bytes(b"partial")
        (cache / "thumb_gallery_000_12345678.jpg").write_bytes(b"thumbnail")
        assert not is_property_cached(str(tmp_path), "openrent:999")
        assert copy_cached_images(str(tmp_path), "openrent:999", "zoopla:1") == 1
        assert not is_property_cached(str(tmp_path), "zoopla:1")


class TestSaveAndReadImageBytes:
    def test_interruption_preserves_previous_bytes(self, tmp_path: Path) -> None:
        path = tmp_path / "gallery_000_12345678.jpg"
        path.write_bytes(b"original")
        with (
            patch.object(Path, "replace", side_effect=OSError("interrupted")),
            pytest.raises(OSError, match="interrupted"),
        ):
            save_image_bytes(path, b"new")
        assert list(tmp_path.iterdir()) == [path]
        assert path.read_bytes() == b"original"

    def test_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "sub" / "image.jpg"
        data = b"fake image data"
        save_image_bytes(path, data)
        assert read_image_bytes(path) == data

    def test_read_nonexistent_returns_none(self, tmp_path: Path) -> None:
        assert read_image_bytes(tmp_path / "missing.jpg") is None


class TestClearImageCache:
    def test_removes_cache_directory(self, tmp_path: Path) -> None:
        cache_dir = get_cache_dir(str(tmp_path), "zoopla:123")
        cache_dir.mkdir(parents=True)
        (cache_dir / "gallery_000_abc12345.jpg").write_bytes(b"fake")
        assert is_property_cached(str(tmp_path), "zoopla:123")

        clear_image_cache(str(tmp_path), "zoopla:123")
        assert not is_property_cached(str(tmp_path), "zoopla:123")
        assert not cache_dir.exists()

    def test_noop_when_no_cache(self, tmp_path: Path) -> None:
        """Should not raise when cache directory doesn't exist."""
        clear_image_cache(str(tmp_path), "nonexistent:999")


class TestGetCachedImagePath:
    def test_returns_expected_path(self) -> None:
        path = get_cached_image_path("/data", "zoopla:xyz", "https://cdn.com/img.jpg", "gallery", 2)
        assert path.parent == Path("/data/image_cache/zoopla_xyz")
        assert path.name.startswith("gallery_002_")
        assert path.name.endswith(".jpg")


class TestFindCachedFile:
    def test_finds_file_by_url_hash(self, tmp_path: Path) -> None:
        """Should find a cached file regardless of the index in the filename."""
        url = "https://example.com/photo.jpg"
        uid = "openrent:100"
        # Save with index 3
        fname = url_to_filename(url, "gallery", 3)
        cache_dir = get_cache_dir(str(tmp_path), uid)
        cache_dir.mkdir(parents=True)
        (cache_dir / fname).write_bytes(b"image data")

        # find_cached_file should locate it without knowing the index
        result = find_cached_file(str(tmp_path), uid, url, "gallery")
        assert result is not None
        assert result.name == fname

    def test_returns_none_when_not_found(self, tmp_path: Path) -> None:
        result = find_cached_file(
            str(tmp_path), "openrent:999", "https://example.com/x.jpg", "gallery"
        )
        assert result is None

    def test_returns_none_when_dir_exists_but_no_match(self, tmp_path: Path) -> None:
        uid = "openrent:100"
        cache_dir = get_cache_dir(str(tmp_path), uid)
        cache_dir.mkdir(parents=True)
        (cache_dir / "gallery_000_ffffffff.jpg").write_bytes(b"other")

        result = find_cached_file(
            str(tmp_path), uid, "https://example.com/different.jpg", "gallery"
        )
        assert result is None

    def test_matches_correct_image_type(self, tmp_path: Path) -> None:
        """Should not match a floorplan file when looking for gallery."""
        url = "https://example.com/photo.jpg"
        uid = "openrent:100"
        # Save as floorplan
        fname = url_to_filename(url, "floorplan", 0)
        cache_dir = get_cache_dir(str(tmp_path), uid)
        cache_dir.mkdir(parents=True)
        (cache_dir / fname).write_bytes(b"data")

        # Looking for gallery should not find it
        result = find_cached_file(str(tmp_path), uid, url, "gallery")
        assert result is None

        # Looking for floorplan should find it
        result = find_cached_file(str(tmp_path), uid, url, "floorplan")
        assert result is not None


class TestCopyCachedImages:
    def test_copies_files(self, tmp_path: Path) -> None:
        src_id = "openrent:100"
        dst_id = "rightmove:200"
        src_dir = get_cache_dir(str(tmp_path), src_id)
        src_dir.mkdir(parents=True)
        (src_dir / "gallery_000_aaa.jpg").write_bytes(b"img1")
        (src_dir / "gallery_001_bbb.jpg").write_bytes(b"img2")

        copied = copy_cached_images(str(tmp_path), src_id, dst_id)
        assert copied == 2

        dst_dir = get_cache_dir(str(tmp_path), dst_id)
        assert (dst_dir / "gallery_000_aaa.jpg").read_bytes() == b"img1"
        assert (dst_dir / "gallery_001_bbb.jpg").read_bytes() == b"img2"

    def test_skips_existing_files(self, tmp_path: Path) -> None:
        src_id = "openrent:100"
        dst_id = "rightmove:200"
        src_dir = get_cache_dir(str(tmp_path), src_id)
        dst_dir = get_cache_dir(str(tmp_path), dst_id)
        src_dir.mkdir(parents=True)
        dst_dir.mkdir(parents=True)

        (src_dir / "gallery_000_aaa.jpg").write_bytes(b"new data")
        (dst_dir / "gallery_000_aaa.jpg").write_bytes(b"existing data")

        copied = copy_cached_images(str(tmp_path), src_id, dst_id)
        assert copied == 0
        # Existing file should not be overwritten
        assert (dst_dir / "gallery_000_aaa.jpg").read_bytes() == b"existing data"

    def test_empty_source_dir(self, tmp_path: Path) -> None:
        copied = copy_cached_images(str(tmp_path), "nonexistent:999", "rightmove:200")
        assert copied == 0

    def test_interrupted_copy_publishes_no_partial_asset(self, tmp_path, monkeypatch):
        import shutil

        source_dir = get_cache_dir(str(tmp_path), "openrent:100")
        target_dir = get_cache_dir(str(tmp_path), "rightmove:200")
        source_dir.mkdir(parents=True)
        name = "gallery_000_abcdef12.jpg"
        (source_dir / name).write_bytes(b"complete source bytes")
        original = shutil.copyfileobj

        def interrupted(source, target):
            target.write(b"partial")
            raise OSError("interrupted copy")

        monkeypatch.setattr(shutil, "copyfileobj", interrupted)
        with pytest.raises(OSError, match="interrupted copy"):
            copy_cached_images(str(tmp_path), "openrent:100", "rightmove:200")
        assert not (target_dir / name).exists()
        assert not list(target_dir.iterdir())
        monkeypatch.setattr(shutil, "copyfileobj", original)
        assert copy_cached_images(str(tmp_path), "openrent:100", "rightmove:200") == 1
        assert (target_dir / name).read_bytes() == b"complete source bytes"

    def test_orphan_temporary_copy_is_not_an_asset(self, tmp_path):
        source_dir = get_cache_dir(str(tmp_path), "openrent:100")
        source_dir.mkdir(parents=True)
        (source_dir / ".cache-copy-interrupted").write_bytes(b"partial")
        assert not is_property_cached(str(tmp_path), "openrent:100")
        assert copy_cached_images(str(tmp_path), "openrent:100", "rightmove:200") == 0


class TestIsValidImageUrl:
    def test_extensionless_url_allowed(self) -> None:
        """CDN URL without extension -> True."""
        assert is_valid_image_url("https://lc.zoocdn.com/u/floor/abc123") is True

    def test_pdf_rejected(self) -> None:
        """.pdf -> False."""
        assert is_valid_image_url("https://example.com/floorplan.pdf") is False

    def test_svg_rejected(self) -> None:
        """.svg -> False."""
        assert is_valid_image_url("https://example.com/icon.svg") is False

    def test_jpg_allowed(self) -> None:
        """.jpg -> True (regression)."""
        assert is_valid_image_url("https://example.com/photo.jpg") is True

    def test_query_params_ignored(self) -> None:
        """Extension check strips query params."""
        assert is_valid_image_url("https://example.com/img.pdf?v=1") is False
        assert is_valid_image_url("https://example.com/img.jpg?v=1") is True

    def test_non_image_extensions_rejected(self) -> None:
        """Non-image web extensions -> False."""
        assert is_valid_image_url("https://example.com/page.html") is False
        assert is_valid_image_url("https://example.com/script.js") is False
        assert is_valid_image_url("https://example.com/style.css") is False
        assert is_valid_image_url("https://example.com/data.json") is False
        assert is_valid_image_url("https://example.com/feed.xml") is False


class TestIsValidImageBytes:
    def test_valid_jpeg(self) -> None:
        assert is_valid_image_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 20) is True

    def test_valid_png(self) -> None:
        assert is_valid_image_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20) is True

    def test_valid_gif(self) -> None:
        assert is_valid_image_bytes(b"GIF89a" + b"\x00" * 20) is True

    def test_valid_webp(self) -> None:
        assert is_valid_image_bytes(b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 20) is True

    def test_rejects_html(self) -> None:
        assert is_valid_image_bytes(b"<!DOCTYPE html><html>") is False

    def test_rejects_plaintext(self) -> None:
        assert is_valid_image_bytes(b"data something something") is False

    def test_rejects_empty(self) -> None:
        assert is_valid_image_bytes(b"") is False

    def test_rejects_short(self) -> None:
        assert is_valid_image_bytes(b"\xff\xd8\xff") is False


class TestUrlNormalizationConsistency:
    """Verify that Pydantic HttpUrl normalization produces consistent cache keys."""

    def test_standard_cdn_url_unchanged(self) -> None:
        """Standard CDN URLs should produce the same hash raw vs normalized."""
        urls = [
            "https://lc.zoocdn.com/u/2048/1024/abc123.jpg",
            "https://media.rightmove.co.uk/dir/12345_001.jpeg",
            "https://www.openrent.com/images/photo.png",
        ]
        for raw_url in urls:
            normalized = str(HttpUrl(raw_url))
            raw_name = url_to_filename(raw_url, "gallery", 0)
            norm_name = url_to_filename(normalized, "gallery", 0)
            assert raw_name == norm_name, (
                f"Hash mismatch for {raw_url}: raw={raw_name}, norm={norm_name}"
            )

    def test_port_normalization_demonstrates_mismatch(self) -> None:
        """Explicit :443 on HTTPS gets stripped by Pydantic — hashes would differ.

        This test documents why detail_enrichment normalizes URLs before
        passing them to get_cached_image_path: without normalization the
        save key and lookup key can differ.
        """
        raw_url = "https://cdn.example.com:443/img.jpg"
        normalized = str(HttpUrl(raw_url))
        # Pydantic strips the default port
        assert ":443" not in normalized
        # Therefore the hashes differ
        raw_name = url_to_filename(raw_url, "gallery", 0)
        norm_name = url_to_filename(normalized, "gallery", 0)
        assert raw_name != norm_name, "Expected different hashes for port-normalized URL"


class TestGalleryCacheCoverage:
    """Tests for gallery_cache_coverage()."""

    def test_one_scan_counts_requested_slots_in_order(self, tmp_path: Path) -> None:
        data_dir, uid = str(tmp_path), "openrent:123"
        url = "https://example.org/photo.jpg?size=2"
        other = "https://example.org/photo.jpg?size=3"
        last = "https://example.org/last.jpg"
        for index in (7, 12):
            save_image_bytes(get_cached_image_path(data_dir, uid, url, "gallery", index), b"x")
        save_image_bytes(get_cached_image_path(data_dir, uid, last, "gallery", 0), b"x")
        save_image_bytes(get_cached_image_path(data_dir, "zoopla:123", other, "gallery", 0), b"x")

        with patch("os.scandir", wraps=os.scandir) as scan:
            # The floorplan reserves the final slot. Repeated URLs still occupy two.
            result = gallery_cache_coverage(
                data_dir, uid, [url, other, url, last], max_images=4, has_valid_floorplan=True
            )
            assert result == (2, 3)
            scan.assert_called_once_with(get_cache_dir(data_dir, uid))

    def test_only_finished_gallery_files_count(self, tmp_path: Path) -> None:
        data_dir, uid = str(tmp_path), "openrent:123"
        url = "https://example.org/photo.jpg"
        directory = get_cache_dir(data_dir, uid)
        name = url_to_filename(url, "gallery", 0)
        (directory / name).mkdir(parents=True)
        for other in (
            f".{name}",
            f".cache-copy-{name}",
            f"thumb_{name}",
            f"{name}.partial",
            f"{name}.part",
            f"{name}.TMP",
            f"{name}.temp",
            name.replace("000_", ""),
            name.removesuffix(".jpg"),
            url_to_filename(url, "floorplan", 0),
            url_to_filename(url, "epc", 0),
        ):
            (directory / other).write_bytes(b"x")
        assert find_cached_file(data_dir, uid, url, "gallery") is None
        assert gallery_cache_coverage(data_dir, uid, [url]) == (0, 1)

        # The original may have a different index and extension after a merge.
        original = directory / name.replace("000", "prior.12", 1).replace(".jpg", ".large.avif")
        original.write_bytes(b"x")
        assert find_cached_file(data_dir, uid, url, "gallery") == original
        assert gallery_cache_coverage(data_dir, uid, [url]) == (1, 1)
        original.unlink()
        assert gallery_cache_coverage(data_dir, uid, [url]) == (0, 1)

    def test_cache_can_disappear_during_a_scan(self, tmp_path: Path) -> None:
        data_dir, uid = str(tmp_path), "openrent:123"
        url = "https://example.org/photo.jpg"
        assert gallery_cache_coverage(data_dir, uid, [url]) == (0, 1)
        save_image_bytes(get_cached_image_path(data_dir, uid, url, "gallery", 0), b"x")
        with patch("os.scandir", side_effect=FileNotFoundError):
            assert gallery_cache_coverage(data_dir, uid, [url]) == (0, 1)
            assert find_cached_file(data_dir, uid, url, "gallery") is None
        assert gallery_cache_coverage(data_dir, uid, [url]) == (1, 1)

    def test_a_vanished_entry_does_not_hide_another_file(self, tmp_path: Path) -> None:
        data_dir, uid = str(tmp_path), "openrent:123"
        url = "https://example.org/photo.jpg"
        path = get_cached_image_path(data_dir, uid, url, "gallery", 1)
        save_image_bytes(path, b"x")
        vanished = Mock()
        vanished.name = url_to_filename(url, "gallery", 0)
        vanished.is_file.side_effect = FileNotFoundError
        with os.scandir(path.parent) as entries:
            remaining = next(entries)
        with patch("os.scandir") as scan:
            scan.return_value.__enter__.return_value = [vanished, remaining]
            assert find_cached_file(data_dir, uid, url, "gallery") == path
            assert gallery_cache_coverage(data_dir, uid, [url]) == (1, 1)

    @pytest.mark.parametrize(("maximum", "floorplan"), [(0, False), (0, True), (1, True)])
    def test_no_gallery_allowance_skips_disk(
        self, tmp_path: Path, maximum: int, floorplan: bool
    ) -> None:
        with patch("os.scandir") as scan:
            result = gallery_cache_coverage(
                str(tmp_path),
                "openrent:123",
                ["https://example.org/photo.jpg"],
                max_images=maximum,
                has_valid_floorplan=floorplan,
            )
            assert result == (0, 0)
            scan.assert_not_called()

    def test_all_cached(self, tmp_path: Path) -> None:
        """Returns (N, N) when all gallery images are cached."""
        uid = "openrent:cov1"
        data_dir = str(tmp_path)
        urls = [f"https://example.com/img{i}.jpg" for i in range(3)]

        cache_dir = get_cache_dir(data_dir, uid)
        for idx, url in enumerate(urls):
            save_image_bytes(cache_dir / url_to_filename(url, "gallery", idx), b"fake")

        cached, expected = gallery_cache_coverage(data_dir, uid, urls)
        assert cached == 3
        assert expected == 3

    def test_partial_cache(self, tmp_path: Path) -> None:
        """Returns (M, N) where M < N for partial cache."""
        uid = "zoopla:cov2"
        data_dir = str(tmp_path)
        urls = [f"https://example.com/img{i}.jpg" for i in range(4)]

        # Only cache first 2 of 4
        cache_dir = get_cache_dir(data_dir, uid)
        for idx in range(2):
            save_image_bytes(cache_dir / url_to_filename(urls[idx], "gallery", idx), b"fake")

        cached, expected = gallery_cache_coverage(data_dir, uid, urls)
        assert cached == 2
        assert expected == 4

    def test_with_floorplan_reduces_expected(self, tmp_path: Path) -> None:
        """has_valid_floorplan=True reduces expected by 1."""
        uid = "rightmove:cov3"
        data_dir = str(tmp_path)
        urls = [f"https://example.com/img{i}.jpg" for i in range(5)]

        # Cache all 5
        cache_dir = get_cache_dir(data_dir, uid)
        for idx, url in enumerate(urls):
            save_image_bytes(cache_dir / url_to_filename(url, "gallery", idx), b"fake")

        # max_images=5, floorplan=True → effective_max=4
        cached, expected = gallery_cache_coverage(
            data_dir, uid, urls, has_valid_floorplan=True, max_images=5
        )
        assert cached == 4
        assert expected == 4

    def test_empty_gallery(self, tmp_path: Path) -> None:
        """Returns (0, 0) when gallery is empty."""
        cached, expected = gallery_cache_coverage(str(tmp_path), "x:1", [])
        assert cached == 0
        assert expected == 0

    def test_max_images_caps_expected(self, tmp_path: Path) -> None:
        """Expected should not exceed max_images."""
        uid = "zoopla:cov4"
        data_dir = str(tmp_path)
        urls = [f"https://example.com/img{i}.jpg" for i in range(10)]

        # Cache all 10
        cache_dir = get_cache_dir(data_dir, uid)
        for idx, url in enumerate(urls):
            save_image_bytes(cache_dir / url_to_filename(url, "gallery", idx), b"fake")

        cached, expected = gallery_cache_coverage(data_dir, uid, urls, max_images=3)
        assert cached == 3
        assert expected == 3


def _create_test_image(width: int = 800, height: int = 600) -> bytes:
    """Create a minimal valid JPEG image of the given size."""
    import io

    from PIL import Image

    img = Image.new("RGB", (width, height), color=(100, 150, 200))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    return buf.getvalue()


class TestGenerateThumbnail:
    def test_creates_thumbnail(self, tmp_path: Path) -> None:
        """Should create a thumb_ prefixed JPEG next to the original."""
        original = tmp_path / "gallery_000_abc12345.jpg"
        original.write_bytes(_create_test_image(800, 600))

        result = generate_thumbnail(original)
        assert result is not None
        assert result.name == "thumb_gallery_000_abc12345.jpg"
        assert result.is_file()
        assert result.stat().st_size < original.stat().st_size

    def test_skips_small_image(self, tmp_path: Path) -> None:
        """Should return None if image is already <= max_dim."""
        original = tmp_path / "gallery_000_abc12345.jpg"
        original.write_bytes(_create_test_image(200, 150))

        result = generate_thumbnail(original)
        assert result is None

    def test_idempotent(self, tmp_path: Path) -> None:
        """Calling twice should return existing thumbnail."""
        original = tmp_path / "gallery_000_abc12345.jpg"
        original.write_bytes(_create_test_image(800, 600))

        result1 = generate_thumbnail(original)
        assert result1 is not None
        mtime1 = result1.stat().st_mtime

        result2 = generate_thumbnail(original)
        assert result2 is not None
        assert result2.stat().st_mtime == mtime1

    def test_maintains_aspect_ratio(self, tmp_path: Path) -> None:
        """Thumbnail should maintain aspect ratio."""
        from PIL import Image

        original = tmp_path / "gallery_000_abc12345.jpg"
        original.write_bytes(_create_test_image(1000, 500))

        result = generate_thumbnail(original)
        assert result is not None
        with Image.open(result) as img:
            w, h = img.size
            assert max(w, h) <= 480
            assert abs(w / h - 2.0) < 0.1  # ~2:1 ratio preserved

    def test_converts_rgba_to_rgb(self, tmp_path: Path) -> None:
        """Should convert RGBA images to RGB for JPEG output."""
        import io

        from PIL import Image

        img = Image.new("RGBA", (800, 600), color=(100, 150, 200, 128))
        buf = io.BytesIO()
        img.save(buf, "PNG")

        original = tmp_path / "gallery_000_abc12345.png"
        original.write_bytes(buf.getvalue())

        result = generate_thumbnail(original)
        assert result is not None
        assert result.suffix == ".jpg"

    def test_corrupt_image_returns_none(self, tmp_path: Path) -> None:
        """Should return None for corrupt image data."""
        original = tmp_path / "gallery_000_abc12345.jpg"
        original.write_bytes(b"not a real image")

        result = generate_thumbnail(original)
        assert result is None

    def test_custom_max_dim(self, tmp_path: Path) -> None:
        """Should respect custom max_dim parameter."""
        from PIL import Image

        original = tmp_path / "gallery_000_abc12345.jpg"
        original.write_bytes(_create_test_image(800, 600))

        result = generate_thumbnail(original, max_dim=200)
        assert result is not None
        with Image.open(result) as img:
            assert max(img.size) <= 200


class TestFindThumbnail:
    def test_finds_existing_thumbnail(self, tmp_path: Path) -> None:
        original = tmp_path / "gallery_000_abc12345.jpg"
        original.write_bytes(b"original")
        thumb = tmp_path / "thumb_gallery_000_abc12345.jpg"
        thumb.write_bytes(b"thumbnail")

        result = find_thumbnail(original)
        assert result is not None
        assert result == thumb

    def test_returns_none_when_no_thumbnail(self, tmp_path: Path) -> None:
        original = tmp_path / "gallery_000_abc12345.jpg"
        original.write_bytes(b"original")

        result = find_thumbnail(original)
        assert result is None


class TestBackfillThumbnails:
    def test_generates_missing_thumbnails(self, tmp_path: Path) -> None:
        """Should generate thumbnails for gallery images without them."""
        data_dir = str(tmp_path)
        uid = "openrent:backfill1"
        cache_dir = get_cache_dir(data_dir, uid)
        cache_dir.mkdir(parents=True)

        (cache_dir / "gallery_000_aaa11111.jpg").write_bytes(_create_test_image(800, 600))
        (cache_dir / "gallery_001_bbb22222.jpg").write_bytes(_create_test_image(1000, 750))

        generated, skipped, deleted = backfill_thumbnails(data_dir)
        assert generated == 2
        assert skipped == 0
        assert deleted == 0
        assert (cache_dir / "thumb_gallery_000_aaa11111.jpg").is_file()
        assert (cache_dir / "thumb_gallery_001_bbb22222.jpg").is_file()

    def test_skips_existing_thumbnails(self, tmp_path: Path) -> None:
        """Should skip gallery images that already have thumbnails."""
        data_dir = str(tmp_path)
        uid = "openrent:backfill2"
        cache_dir = get_cache_dir(data_dir, uid)
        cache_dir.mkdir(parents=True)

        (cache_dir / "gallery_000_aaa11111.jpg").write_bytes(_create_test_image(800, 600))
        (cache_dir / "thumb_gallery_000_aaa11111.jpg").write_bytes(b"existing thumb")

        generated, skipped, deleted = backfill_thumbnails(data_dir)
        assert generated == 0
        assert skipped == 1
        assert deleted == 0

    def test_ignores_non_gallery_files(self, tmp_path: Path) -> None:
        """Should not generate thumbnails for epc_ or floorplan_ files."""
        data_dir = str(tmp_path)
        uid = "zoopla:backfill3"
        cache_dir = get_cache_dir(data_dir, uid)
        cache_dir.mkdir(parents=True)

        (cache_dir / "epc_000_aaa11111.jpg").write_bytes(_create_test_image(800, 600))
        (cache_dir / "floorplan_000_bbb22222.jpg").write_bytes(_create_test_image(800, 600))

        generated, skipped, deleted = backfill_thumbnails(data_dir)
        assert generated == 0
        assert skipped == 0
        assert deleted == 0

    def test_empty_cache_dir(self, tmp_path: Path) -> None:
        """Should return (0, 0, 0) for empty cache."""
        generated, skipped, deleted = backfill_thumbnails(str(tmp_path))
        assert generated == 0
        assert skipped == 0
        assert deleted == 0

    def test_multiple_properties(self, tmp_path: Path) -> None:
        """Should process all property directories."""
        data_dir = str(tmp_path)
        for uid in ["openrent_100", "rightmove_200"]:
            cache_dir = tmp_path / "image_cache" / uid
            cache_dir.mkdir(parents=True)
            (cache_dir / "gallery_000_aaa11111.jpg").write_bytes(_create_test_image(800, 600))

        generated, _skipped, deleted = backfill_thumbnails(data_dir)
        assert generated == 2
        assert deleted == 0

    def test_deletes_corrupt_files(self, tmp_path: Path) -> None:
        """Should detect and delete corrupt files (HTML error pages)."""
        data_dir = str(tmp_path)
        uid = "openrent:backfill_corrupt"
        cache_dir = get_cache_dir(data_dir, uid)
        cache_dir.mkdir(parents=True)

        valid_file = cache_dir / "gallery_000_aaa11111.jpg"
        valid_file.write_bytes(_create_test_image(800, 600))

        corrupt_file = cache_dir / "gallery_001_bbb22222.jpg"
        corrupt_file.write_bytes(b"<!DOCTYPE html><html><body>CDN Error</body></html>")

        generated, _skipped, deleted = backfill_thumbnails(data_dir)
        assert generated == 1
        assert deleted == 1
        assert not corrupt_file.exists()
        assert valid_file.exists()
