from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import os
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from domains.file_cache import get_path_version, load_json_cached


# `auto` uses the measured slot for lazy images. Fallbacks cover browsers without
# auto-sizes; catalog values follow Bootstrap's container/column/gutter widths.
PRODUCT_IMAGE_SIZES = {
    "detail": "(min-width: 992px) 720px, calc(100vw - 2rem)",
    "catalog": "auto, (min-width: 1400px) calc(330px - 1.5rem), "
               "(min-width: 1200px) calc(285px - 1.5rem), "
               "(min-width: 992px) calc(320px - 1.5rem), "
               "(min-width: 768px) calc(240px - 1.5rem), "
               "(min-width: 576px) calc(270px - 1.5rem), calc(50vw - 1.5rem)",
    "collection": "auto, (max-width: 767.98px) 50px, 58px",
    "cart": "auto, 56px",
    "trade": "auto, (min-width: 992px) 220px, (min-width: 768px) 240px, calc(50vw - 24px)",
}


def optimized_image_path(static_root: Path, filename: str) -> str:
    """Use a smaller lossless copy only while it matches the current original."""
    manifest = load_json_cached(static_root / "optimized" / "manifest.json", {})
    entry = manifest.get(filename)
    if not entry or entry["source_version"] != get_path_version(static_root / filename):
        return filename
    optimized = entry["path"]
    if get_path_version(static_root / optimized) != entry["version"]:
        return filename
    return optimized


def responsive_image_candidates(static_root: Path, filename: str) -> list[dict]:
    """Return current proportional sizes plus a full-resolution fallback."""
    manifest = load_json_cached(static_root / "optimized" / "responsive-manifest.json", {})
    entry = manifest.get(filename)
    if not entry or entry["source_version"] != get_path_version(static_root / filename):
        return []
    candidates = [candidate for candidate in entry["candidates"]
                  if get_path_version(static_root / candidate["path"]) == candidate["version"]]
    if not candidates:
        return []
    full_path = optimized_image_path(static_root, filename)
    candidates.append({"path": full_path, "width": entry["width"], "height": entry["height"],
                       "version": get_path_version(static_root / full_path)})
    return candidates


def archived_artwork(static_root: Path, filename: str) -> dict:
    return load_json_cached(static_root.parent / "catalog/artwork_sources.json", {}).get(filename, {})


def artwork_source_version(static_root: Path, filename: str) -> str | None:
    if local := get_path_version(static_root / filename):
        return local
    archived_hash = archived_artwork(static_root, filename).get("sha256", "")
    return archived_hash[:16] or None


def hero_image_path(static_root: Path, filename: str) -> str:
    """Select a verified bundled hero derivative, including archived originals."""
    manifest = load_json_cached(static_root / 'optimized/hero-manifest.json', {})
    entry = manifest.get(filename, {})
    delivery = entry.get('delivery', entry)
    if (delivery and delivery['source_version'] == artwork_source_version(static_root, filename)
            and get_path_version(static_root / delivery['path']) == delivery['version']):
        return delivery['path']
    return optimized_image_path(static_root, filename)


def site_image_key(static_root: Path, filename: str) -> str | None:
    version = artwork_source_version(static_root, filename)
    if version is None:
        return None
    return f"site_images/{version}/{Path(filename).name}"


def site_image_url(static_root: Path, filename: str, width: int) -> str | None:
    default_origin = os.getenv("CATALOG_MEDIA_BASE_URL", "") if os.getenv("RENDER") == "true" else ""
    origin = os.getenv("SITE_IMAGE_MEDIA_BASE_URL", default_origin).rstrip("/")
    parsed = urlsplit(origin)
    if not (parsed.scheme == "https" and parsed.hostname and not parsed.username
            and not parsed.path and not parsed.query and not parsed.fragment):
        return None
    key = site_image_key(static_root, filename)
    return f"{origin}/{quote(key, safe='/')}?width={width}" if key else None


def catalog_media_url_prefix(static_root: Path, filename: str) -> str | None:
    origin = os.getenv("CATALOG_MEDIA_BASE_URL", "").rstrip("/")
    parsed = urlsplit(origin)
    if not (parsed.scheme == "https" and parsed.hostname and not parsed.username
            and not parsed.path and not parsed.query and not parsed.fragment
            and (filename.startswith("product_images/")
                 or filename.startswith("assets/trade-shows/product-"))):
        return None
    name = Path(filename).name
    if filename not in (f"product_images/{name}", f"assets/trade-shows/{name}"):
        return None
    if not name.lower().endswith((".jpg", ".webp")):
        return None
    manifest = load_json_cached(static_root / "optimized/responsive-manifest.json", {})
    version = (get_path_version(static_root / filename)
               or manifest.get(filename, {}).get("source_version"))
    if not version:
        return None
    return f"{origin}/catalog_images/{version}/{quote(name, safe='')}?width="


def catalog_media_url(static_root: Path, filename: str, width: int) -> str | None:
    prefix = catalog_media_url_prefix(static_root, filename)
    return f"{prefix}{width}" if prefix else None



@lru_cache(maxsize=512)
def _download_thumbnail(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "CaliforniaEarrings-Media/1.0",
                                    "Accept": "image/webp"})
    with urlopen(request, timeout=8) as response:
        if response.geturl() != url or response.headers.get_content_type() != "image/webp":
            raise ValueError("Unexpected catalog image response")
        data = response.read(256_001)
    if len(data) > 256_000:
        raise ValueError("Catalog thumbnail exceeds size limit")
    return data


def catalog_thumbnail_sources(directory: Path, filenames) -> dict[str, bytes | Path]:
    """Resolve each order image once, preferring CDN thumbnails when configured."""
    root = directory.resolve()
    safe = {name for name in filenames if name and Path(name).name == name
            and Path(name).suffix.lower() in {".jpg", ".jpeg", ".png", ".gif", ".webp"}}

    def resolve(name):
        if url := catalog_media_url(root.parent, f"product_images/{name}", 160):
            try:
                return _download_thumbnail(url)
            except (OSError, ValueError):
                pass
        local = root / name
        if local.is_file() and local.resolve().parent == root:
            return local
        return None

    names = sorted(safe)
    with ThreadPoolExecutor(max_workers=8) as pool:
        return {name: source for name, source in zip(names, pool.map(resolve, names))
                if source is not None}
