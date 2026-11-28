import json
from pathlib import Path
import tempfile
import unittest
from PIL import Image
from domains.image_assets import hero_image_path, site_image_key
from domains.file_cache import get_path_version


class HeroAssetTests(unittest.TestCase):
    def test_archived_heroes_keep_verified_local_fallbacks(self):
        root = Path(__file__).resolve().parents[1] / 'static'
        manifest = json.loads((root / 'optimized/hero-manifest.json').read_text())
        self.assertEqual(len(manifest), 3)
        for filename, entry in manifest.items():
            with self.subTest(filename=filename):
                delivery = entry['delivery']
                self.assertFalse((root / filename).exists())
                self.assertEqual(site_image_key(root, filename),
                                 f"site_images/{entry['source_version']}/{Path(filename).name}")
                self.assertEqual(get_path_version(root / delivery['path']), delivery['version'])
                self.assertEqual(hero_image_path(root, filename), delivery['path'])
                with Image.open(root / delivery['path']) as image:
                    self.assertEqual(image.size, (delivery['width'], delivery['height']))
                self.assertLess((root / delivery['path']).stat().st_size, 160_000)

    def test_missing_corrupt_or_stale_hero_falls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'optimized').mkdir()
            source = root / 'hero.png'
            output = root / 'optimized/hero.webp'
            source.write_bytes(b'original image')
            output.write_bytes(b'compressed image')
            entry = {'source_version': get_path_version(source), 'path': 'optimized/hero.webp', 'version': get_path_version(output)}
            (root / 'optimized/hero-manifest.json').write_text(json.dumps({'hero.png': entry}))
            self.assertEqual(hero_image_path(root, 'hero.png'), 'optimized/hero.webp')
            output.unlink()
            self.assertEqual(hero_image_path(root, 'hero.png'), 'hero.png')
            output.write_bytes(b'corrupted image')
            self.assertEqual(hero_image_path(root, 'hero.png'), 'hero.png')
            output.write_bytes(b'compressed image')
            source.write_bytes(b'replacement original')
            self.assertEqual(hero_image_path(root, 'hero.png'), 'hero.png')
