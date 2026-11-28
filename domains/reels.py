from __future__ import annotations

import json
import os
import random
from threading import Lock, Thread
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from pathlib import Path

from domains.file_cache import get_path_version


def local_reel_posters(reels_dir: Path, filename: str) -> dict[str, str]:
    if Path(filename).name != filename:
        return {}
    version = get_path_version(reels_dir / filename)
    if version is None:
        return {}
    poster_name = f"{filename}.{version}.webp"
    if not (reels_dir / "posters" / poster_name).is_file():
        return {}
    posters = {"poster": f"reels/posters/{poster_name}"}
    for width in (160, 320):
        sized = poster_name.removesuffix(".webp") + f".{width}.webp"
        if (reels_dir / "posters" / sized).is_file():
            posters[f"poster_{width}"] = f"reels/posters/{sized}"
    return posters


def discover_reels(reels_dir: Path) -> list[dict[str, str]]:
    """Return deterministic reel metadata for non-hidden MP4 files."""
    if not reels_dir.exists() or not reels_dir.is_dir():
        return []

    reels: list[dict[str, str]] = []
    for entry in reels_dir.iterdir():
        name = entry.name
        if name.startswith("."):
            continue
        if not entry.is_file():
            continue
        if entry.suffix.lower() != ".mp4":
            continue

        reel = {"filename": name, "url": f"/static/reels/{name}"}
        reel.update(local_reel_posters(reels_dir, name))
        reels.append(reel)

    reels.sort(key=lambda reel: reel["filename"].lower())
    return reels


def shuffled_reels(reels: list[dict[str, str]]) -> list[dict[str, str]]:
    randomized = list(reels)
    random.shuffle(randomized)
    return randomized


def load_random_reels(reels_dir: Path, limit: int | None = None) -> list[dict[str, str]]:
    reels = shuffled_reels(discover_reels(reels_dir))
    if limit is None:
        return reels
    return reels[: max(0, limit)]


_manifest_lock = Lock()
_manifest_source = None
_manifest_reels = None
_manifest_refresh_at = 0.0


def _refresh_manifest(source: str, refresh_at: float) -> None:
    global _manifest_reels
    try:
        origin = urlsplit(source)
        if origin.scheme != "https" or not origin.hostname:
            raise ValueError("Expected an HTTPS manifest URL")
        media_request = Request(source, headers={"User-Agent": "CaliforniaEarrings-Media/1.0",
                                                 "Accept": "application/json"})
        with urlopen(media_request, timeout=5) as response:
            manifest = json.loads(response.read(2_000_000))
        rows = manifest["videos"]
        if manifest["schema_version"] != 2 or not isinstance(rows, list) or not rows:
            raise ValueError("Invalid reels manifest")
        verified = []
        seen = set()
        for row in rows:
            reel = {"filename": row["filename"], "url": row["url"]}
            if not isinstance(reel["filename"], str):
                raise ValueError("Invalid reel filename")
            if "poster_url" in row:
                reel["poster_url"] = row["poster_url"]
            for field in ("url", "poster_url"):
                if field in reel:
                    media = urlsplit(reel[field])
                    if media.scheme != "https" or media.netloc != origin.netloc:
                        raise ValueError("Reel media origin differs from manifest")
            if reel["url"] in seen:
                raise ValueError("Duplicate reel URL")
            seen.add(reel["url"])
            verified.append(reel)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return

    with _manifest_lock:
        if source == _manifest_source and refresh_at == _manifest_refresh_at:
            _manifest_reels = verified


def refresh_website_reels() -> list[dict[str, str]] | None:
    """Return the last-good snapshot while one background refresh runs."""
    source = os.getenv("REELS_WEBSITE_MANIFEST_URL")
    if not source:
        return None

    global _manifest_source, _manifest_reels, _manifest_refresh_at
    with _manifest_lock:
        if source != _manifest_source:
            _manifest_source, _manifest_reels, _manifest_refresh_at = source, None, 0.0
        now = monotonic()
        if now >= _manifest_refresh_at:
            _manifest_refresh_at = now + 60
            Thread(target=_refresh_manifest, args=(source, _manifest_refresh_at), daemon=True).start()
        return _manifest_reels


def load_website_reels(reels_dir: Path) -> list[dict[str, str]]:
    """Shuffle validated remote reels, with local assets as a fallback."""
    reels = refresh_website_reels()
    if reels is None:
        return load_random_reels(reels_dir)
    return shuffled_reels([
        reel if "poster_url" in reel else {
            **local_reel_posters(reels_dir, reel["filename"]), **reel,
        }
        for reel in reels
    ])
