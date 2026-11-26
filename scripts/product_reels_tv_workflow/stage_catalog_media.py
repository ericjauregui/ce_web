"""Stage all versioned catalog image originals in private R2."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys

from r2_inventory import list_keys
from sync_tiktok import HERE, r2_config, upload

ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from domains.file_cache import get_path_version


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, default=ROOT / 'static',
                        help='Directory with product_images/ and optional assets/trade-shows/')
    args = parser.parse_args()
    config = r2_config()
    sources = sorted((args.source_root / 'product_images').glob('*.jpg'))
    sources.extend(sorted((args.source_root / 'assets/trade-shows').glob('product-*.webp')))
    if not sources:
        raise SystemExit('No catalog images found')
    existing = set(list_keys(config, 'catalog_images/'))

    def stage(path):
        key = f'catalog_images/{get_path_version(path)}/{path.name}'
        if key not in existing:
            upload(config, key, path, 'image/webp' if path.suffix == '.webp' else 'image/jpeg')
        return key

    with ThreadPoolExecutor(max_workers=12) as workers:
        keys = set(workers.map(stage, sources))
    if keys.difference(list_keys(config, 'catalog_images/')):
        raise RuntimeError('Catalog inventory is incomplete in R2')
    print(f'Verified {len(keys)} catalog image originals in R2')


if __name__ == '__main__':
    main()
