"""Upload and verify the authoritative storefront background files in private R2."""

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

from domains.image_assets import site_image_key
from scripts.optimize_images import HEROES


def main():
    events = json.loads((ROOT / "catalog/trade_shows.json").read_text())["events"]
    backgrounds = set(HEROES)
    backgrounds.update(event[field] for event in events.values()
                       for field in ("hero_image", "mobile_hero_image") if event.get(field))
    static_root = ROOT / "static"
    config = r2_config()
    for filename in sorted(backgrounds):
        original = static_root / filename
        key = site_image_key(static_root, filename)
        if not key:
            raise FileNotFoundError(original)
        upload(config, key, original, guess_type(filename)[0])
        downloaded = subprocess.run(CURL + [f"{R2}/{quote(key, safe='/')}"],
                                    input=config.encode(), capture_output=True, check=True).stdout
        if sha256(downloaded).digest() != sha256(original.read_bytes()).digest():
            raise RuntimeError(f"R2 object differs from original: {key}")
        print(f"Verified {key} ({original.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
