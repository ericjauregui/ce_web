"""Build the bundled hero WebPs from restored or newly edited source artwork.

Run: uv run python -m scripts.optimize_heroes --source-root /path/to/artwork
Delivery sizes retain each source crop and the existing responsive breakpoints.
"""
import argparse
from io import BytesIO
from pathlib import Path
from PIL import Image
from scripts.optimize_images import HEROES, STATIC, fingerprint, write_manifest

DELIVERY_QUALITY = 78
DELIVERY_WIDTHS = {
    'assets/hero_bg.png': 1280,
    'assets/hero_bg_mobile_compact.png': 960,
    'assets/hero_bg_wide.png': 1920,
}


def build_delivery(filename: str, source: Path, source_version: str) -> dict:
    with Image.open(source) as image:
        width = min(image.width, DELIVERY_WIDTHS[filename])
        height = round(image.height * width / image.width)
        pixels = image.convert('RGB').resize((width, height), Image.Resampling.LANCZOS)
        output = BytesIO()
        metadata = {key: image.info[key] for key in ('icc_profile', 'exif') if image.info.get(key)}
        pixels.save(output, 'WEBP', quality=DELIVERY_QUALITY, method=6, **metadata)
    data = output.getvalue()
    destination = f'optimized/heroes/{source.name}.{width}.webp'
    (STATIC / destination).write_bytes(data)
    print(f'{filename} delivery: {width}x{height}, {len(data):,} bytes')
    return {'source_version': source_version, 'path': destination, 'version': fingerprint(data),
            'width': width, 'height': height, 'quality': DELIVERY_QUALITY}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, required=True)
    args = parser.parse_args()
    manifest = {}
    for filename in HEROES:
        source = args.source_root / filename
        version = fingerprint(source.read_bytes())
        manifest[filename] = {'source_version': version, 'delivery': build_delivery(filename, source, version)}
    write_manifest('hero-manifest.json', manifest)


if __name__ == '__main__':
    main()
