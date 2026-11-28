"""Retrieve exact source artwork from private R2 into a working directory."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from urllib.parse import quote

from r2_inventory import CURL
from sync_tiktok import HERE, R2, r2_config

ROOT = HERE.parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("files", nargs="*", help="Paths relative to static/; default: all archived sources")
    args = parser.parse_args()
    manifest = json.loads((ROOT / "catalog/artwork_sources.json").read_text())
    names = args.files or sorted(manifest)
    unknown = set(names).difference(manifest)
    if unknown:
        parser.error(f"Unknown artwork: {', '.join(sorted(unknown))}")

    config = r2_config()
    for name in names:
        entry = manifest[name]
        url = f"{R2}/{quote(entry['key'], safe='/')}"
        result = subprocess.run(CURL + [url], input=config.encode(), capture_output=True, check=True)
        if sha256(result.stdout).hexdigest() != entry["sha256"]:
            raise RuntimeError(f"R2 artwork failed SHA-256 verification: {name}")
        target = args.output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes(result.stdout)
        elif target.read_bytes() != result.stdout:
            raise FileExistsError(f"Destination has different artwork: {target}")
        print(name)


if __name__ == "__main__":
    main()
