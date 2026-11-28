"""Upload and verify the authoritative storefront background files in private R2."""

import argparse
from hashlib import sha256
import json
from mimetypes import guess_type
from pathlib import Path
import subprocess
import sys
from urllib.parse import quote

from r2_inventory import CURL
from sync_tiktok import HERE, R2, r2_config, upload

ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from scripts.optimize_images import HEROES


def main():
    events = json.loads((ROOT / "catalog/trade_shows.json").read_text())["events"]
    backgrounds = set(HEROES)
    backgrounds.update(event[field] for event in events.values()
                       for field in ("hero_image", "mobile_hero_image") if event.get(field))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=ROOT / "static")
    args = parser.parse_args()
    static_root = args.source_root
    manifest_path = ROOT / "catalog/artwork_sources.json"
    archive = json.loads(manifest_path.read_text())
    archived = archive.copy()
    config = r2_config()
    for filename in sorted(backgrounds):
        original = static_root / filename
        if not original.is_file():
            original = ROOT / "static" / filename
        if original.is_file():
            digest = sha256(original.read_bytes()).hexdigest()
            key = f"site_images/{digest[:16]}/{original.name}"
            upload(config, key, original, guess_type(filename)[0])
        elif filename in archive:
            key, digest = archive[filename]["key"], archive[filename]["sha256"]
        else:
            raise FileNotFoundError(original)
        downloaded = subprocess.run(CURL + [f"{R2}/{quote(key, safe='/')}"],
                                    input=config.encode(), capture_output=True, check=True).stdout
        if sha256(downloaded).hexdigest() != digest:
            raise RuntimeError(f"R2 object differs from original: {key}")
        if filename in archive:
            archived[filename] = {"key": key, "sha256": digest}
        print(f"Verified {key} ({len(downloaded):,} bytes)")
    if archived != archive:
        temporary = manifest_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(archived, indent=2, sort_keys=True) + "\n")
        temporary.replace(manifest_path)


if __name__ == "__main__":
    main()
