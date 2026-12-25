"""Disk-based image cache for property images."""

import hashlib
import io
import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Final

from home_finder.logging import get_logger

logger = get_logger(__name__)

_IMAGE_CACHE_DIR: Final = "image_cache"
_CACHE_HASH = re.compile(r"_([0-9a-f]{8})\.")
_TEMP_SUFFIXES: Final = (".part", ".partial", ".tmp", ".temp")

THUMBNAIL_PREFIX: Final = "thumb_"
THUMBNAIL_MAX_DIM: Final = 480  # 2x retina for 240px cards / 240px map popups

VALID_IMAGE_EXTENSIONS: Final = (".jpg", ".jpeg", ".png", ".gif", ".webp")

_REJECTED_EXTENSIONS: Final = (".pdf", ".svg", ".html", ".js", ".css", ".json", ".xml")


def is_valid_image_bytes(data: bytes) -> bool:
    """Check if raw bytes look like a real image based on magic bytes.

    Supports JPEG, PNG, GIF, and WebP. Rejects anything shorter than 12 bytes
    (too small to be a real image) or with an unrecognised header.
    """
    if len(data) < 12:
        return False
    if data[:3] == b"\xff\xd8\xff":
        return True
    if data[:4] == b"\x89PNG":
        return True
    if data[:4] == b"GIF8":
        return True
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def is_valid_image_url(url: str) -> bool:
    """Check if URL points to a supported image format.

    Rejects known non-image extensions (.pdf, .svg). Extension-less URLs
    pass through since CDNs commonly serve images without extensions
    (e.g. ``https://lc.zoocdn.com/u/floor/abc123``).

    Args:
        url: Image URL to check.

    Returns:
        True if the URL is not a known non-image format.
    """
    path = url.split("?")[0].lower()
    return not path.endswith(_REJECTED_EXTENSIONS)


def safe_dir_name(unique_id: str) -> str:
    """Convert a property unique_id to a filesystem-safe directory name.

    E.g. "openrent:12345" -> "openrent_12345"
    """
    return re.sub(r"[^a-zA-Z0-9_-]", "_", unique_id)


def get_cache_dir(data_dir: str, unique_id: str) -> Path:
    """Return the cache directory for a property's images."""
    return Path(data_dir) / _IMAGE_CACHE_DIR / safe_dir_name(unique_id)


def _url_hash(url: str) -> str:
    return hashlib.md5(url.encode()).hexdigest()[:8]


def url_to_filename(url: str, image_type: str, index: int) -> str:
    """Deterministic filename from URL using MD5 hash prefix.

    E.g. "gallery_003_a1b2c3d4.jpg"
    """
    url_hash = _url_hash(url)
    # Guess extension from URL
    path = url.split("?")[0].lower()
    ext = "jpg"
    for candidate in (".png", ".webp", ".gif", ".jpeg", ".jpg"):
        if path.endswith(candidate):
            ext = candidate.lstrip(".")
            break
    return f"{image_type}_{index:03d}_{url_hash}.{ext}"


def is_cached_asset(entry: Path | os.DirEntry[str]) -> bool:
    """Only published files may be served, copied or used as image evidence."""
    if entry.name.startswith(".") or entry.name.lower().endswith(_TEMP_SUFFIXES):
        return False
    try:
        return entry.is_file()
    except OSError:
        return False


def _find_cached_files(cache_dir: Path, image_type: str, hashes: set[str]) -> dict[str, Path]:
    """Scan once for the requested hashes. A cache can change between calls.

    Match ``{image_type}_*_{url_hash}.*`` regardless of index or extension.
    Hidden staging files, incomplete downloads and other media types cannot
    satisfy a request for an original.
    """
    prefix = f"{image_type}_"
    found: dict[str, Path] = {}
    # A concurrent cache clear can remove the directory before or during the scan.
    with suppress(OSError), os.scandir(cache_dir) as entries:
        for entry in entries:
            name = entry.name
            if not name.startswith(prefix) or not is_cached_asset(entry):
                continue
            for key in _CACHE_HASH.findall(name, len(prefix)):
                if key in hashes:
                    found.setdefault(key, cache_dir / name)
            if len(found) == len(hashes):
                break
    return found


def find_cached_file(data_dir: str, unique_id: str, url: str, image_type: str) -> Path | None:
    """Find a cached image file by URL hash, regardless of index."""
    key = _url_hash(url)
    return _find_cached_files(get_cache_dir(data_dir, unique_id), image_type, {key}).get(key)


def copy_cached_images(data_dir: str, from_id: str, to_id: str) -> int:
    """Copy all cached image files from one property to another.

    Skips files that already exist in the target directory (by filename).
    Publish each complete copy atomically without replacing existing bytes.
    Retain source files so committed memberships can repair an interrupted copy.

    Args:
        data_dir: Base data directory.
        from_id: Source property unique_id.
        to_id: Target property unique_id.

    Returns:
        Number of files copied.
    """
    src_dir = get_cache_dir(data_dir, from_id)
    if not src_dir.is_dir():
        return 0
    dst_dir = get_cache_dir(data_dir, to_id)
    dst_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for src_file in src_dir.iterdir():
        if not is_cached_asset(src_file):
            continue
        dst_file = dst_dir / src_file.name
        if dst_file.exists():
            continue
        # A partial file must never be mistaken for an immutable finished asset.
        # The temporary file shares the destination filesystem; link publishes
        # it atomically and refuses to replace a concurrently created target.
        with tempfile.NamedTemporaryFile(dir=dst_dir, prefix=".cache-copy-", delete=False) as temp:
            temp_path = Path(temp.name)
            try:
                with src_file.open("rb") as source:
                    shutil.copyfileobj(source, temp)
                temp.flush()
                os.fsync(temp.fileno())
                try:
                    os.link(temp_path, dst_file)
                except FileExistsError:
                    pass
                else:
                    copied += 1
            finally:
                temp_path.unlink(missing_ok=True)
    if copied:
        logger.debug("cached_images_copied", from_id=from_id, to_id=to_id, count=copied)
    return copied


def is_property_cached(data_dir: str, unique_id: str) -> bool:
    """Check if a property has cached images on disk."""
    cache_dir = get_cache_dir(data_dir, unique_id)
    if not cache_dir.is_dir():
        return False
    return any(
        path.name.startswith(("gallery_", "floorplan_")) and is_cached_asset(path)
        for path in cache_dir.iterdir()
    )


def get_cached_image_path(
    data_dir: str, unique_id: str, url: str, image_type: str, index: int
) -> Path:
    """Return where a specific image would live on disk."""
    return get_cache_dir(data_dir, unique_id) / url_to_filename(url, image_type, index)


def save_image_bytes(path: Path, data: bytes) -> None:
    """Publish the file only after writing and closing it on the same filesystem."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".download-", delete=False
        ) as temp:
            staged = Path(temp.name)
            temp.write(data)
        staged.replace(path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def clear_image_cache(data_dir: str, unique_id: str) -> None:
    """Remove all cached images for a property.

    Used before re-enrichment to clear partial downloads so
    is_property_cached() returns False.
    """
    cache_dir = get_cache_dir(data_dir, unique_id)
    if cache_dir.is_dir():
        shutil.rmtree(cache_dir)
        logger.debug("image_cache_cleared", unique_id=unique_id)


def gallery_cache_coverage(
    data_dir: str,
    unique_id: str,
    gallery_urls: Sequence[str],
    *,
    has_valid_floorplan: bool = False,
    max_images: int = 20,
) -> tuple[int, int]:
    """Count cached vs expected gallery images.

    Args:
        data_dir: Base data directory.
        unique_id: Property unique ID.
        gallery_urls: Gallery image URLs from the DB/model.
        has_valid_floorplan: Whether a valid floorplan exists (reduces max by 1).
        max_images: Maximum gallery images for quality analysis.

    Returns:
        Tuple of (cached_count, expected_count).
    """
    effective_max = max_images - (1 if has_valid_floorplan else 0)
    expected = min(len(gallery_urls), effective_max)
    if expected <= 0:
        return 0, 0
    keys = [_url_hash(url) for url in gallery_urls[:expected]]
    found = _find_cached_files(get_cache_dir(data_dir, unique_id), "gallery", set(keys))
    # A repeated URL occupies a slot each time, regardless of duplicate files on disk.
    return sum(key in found for key in keys), expected


def read_image_bytes(path: Path) -> bytes | None:
    """Read image bytes from disk, or None if not found."""
    if path.is_file():
        return path.read_bytes()
    return None


def generate_thumbnail(original_path: Path, max_dim: int = THUMBNAIL_MAX_DIM) -> Path | None:
    """Generate a JPEG thumbnail from an image file on disk.

    Uses Pillow's thumbnail() — maintains aspect ratio, only shrinks.
    Saves next to original with 'thumb_' prefix. Returns path or None on failure.
    Skips if original is already <= max_dim on longest edge.
    """
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = 50_000_000  # Guard against decompression bombs

    thumb_path = original_path.parent / f"{THUMBNAIL_PREFIX}{original_path.stem}.jpg"
    if thumb_path.is_file():
        return thumb_path

    try:
        with Image.open(original_path) as img:
            if max(img.size) <= max_dim:
                return None

            rgb = img.convert("RGB") if img.mode in ("RGBA", "P", "CMYK") else img

            rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            rgb.save(buffer, "JPEG", quality=80)
            save_image_bytes(thumb_path, buffer.getvalue())
            return thumb_path
    except Exception:
        logger.warning(
            "thumbnail_generation_failed",
            original=str(original_path),
            exc_info=True,
        )
        return None


def find_thumbnail(original_path: Path) -> Path | None:
    """Return the thumbnail path if it exists, else None."""
    thumb_path = original_path.parent / f"{THUMBNAIL_PREFIX}{original_path.stem}.jpg"
    return thumb_path if thumb_path.is_file() else None


def backfill_thumbnails(data_dir: str) -> tuple[int, int, int]:
    """Generate missing thumbnails for all cached gallery images.

    Detects and deletes corrupt files (HTML error pages, plaintext) that
    CDNs returned with HTTP 200 during enrichment.

    Returns (generated_count, skipped_count, deleted_count).
    """
    cache_root = Path(data_dir) / _IMAGE_CACHE_DIR
    if not cache_root.is_dir():
        return 0, 0, 0

    generated = 0
    skipped = 0
    deleted = 0

    for prop_dir in sorted(cache_root.iterdir()):
        if not prop_dir.is_dir():
            continue
        for img_file in sorted(prop_dir.iterdir()):
            if not img_file.name.startswith("gallery_") or not is_cached_asset(img_file):
                continue
            if find_thumbnail(img_file) is not None:
                skipped += 1
                continue
            with img_file.open("rb") as f:
                header = f.read(12)
            if not is_valid_image_bytes(header):
                logger.warning(
                    "backfill_deleted_corrupt_file",
                    path=str(img_file),
                    size=img_file.stat().st_size,
                    prefix=header,
                )
                img_file.unlink()
                deleted += 1
                continue
            result = generate_thumbnail(img_file)
            if result is not None:
                generated += 1
            else:
                skipped += 1

    return generated, skipped, deleted
