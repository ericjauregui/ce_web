"""Build full-resolution fallbacks and smaller hero WebPs.

Run: uv run python -m scripts.optimize_heroes
Delivery sizes retain each source crop and the existing responsive breakpoints.
"""
from io import BytesIO
from pathlib import Path
import subprocess
import tempfile
from PIL import Image, ImageChops, ImageStat
from scripts.optimize_images import HEROES, STATIC, fingerprint, write_manifest

QUALITY = 98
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
    manifest = {}
    with tempfile.TemporaryDirectory() as directory:
        for filename in HEROES:
            source = STATIC / filename
            output = Path(directory) / (source.name + '.webp')
            subprocess.run(['cwebp', '-quiet', '-q', str(QUALITY), '-m', '6',
                            '-sharp_yuv', '-metadata', 'all', str(source), '-o', str(output)], check=True)
            with Image.open(source) as original, Image.open(output) as decoded:
                if original.size != decoded.size:
                    raise ValueError(f'Hero dimensions changed: {filename}')
                for key in ('icc_profile', 'exif'):
                    if original.info.get(key) != decoded.info.get(key):
                        raise ValueError(f'Hero metadata changed: {filename}: {key}')
                difference = ImageStat.Stat(ImageChops.difference(original.convert('RGB'), decoded.convert('RGB')))
                error = sum(difference.mean) / 3
                # An asset-integrity guard, not a substitute for visual review.
                if error > 2:
                    raise ValueError(f'Hero requires visual review/new encoding settings: {filename}')
                width, height = original.size
            data = output.read_bytes()
            if len(data) >= source.stat().st_size:
                raise ValueError(f'No size improvement: {filename}')
            destination = f'optimized/heroes/{source.name}.webp'
            target = STATIC / destination
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            manifest[filename] = {'source_version': fingerprint(source.read_bytes()),
                                  'path': destination, 'version': fingerprint(data),
                                  'width': width, 'height': height, 'quality': QUALITY,
                                  'sharp_yuv': True, 'mean_channel_error': error}
            manifest[filename]['delivery'] = build_delivery(filename, source, manifest[filename]['source_version'])
            print(f'{filename}: {width}x{height}, {len(data):,} bytes, mean channel error {error:.3f}/255')
    write_manifest('hero-manifest.json', manifest)


if __name__ == '__main__':
    main()
