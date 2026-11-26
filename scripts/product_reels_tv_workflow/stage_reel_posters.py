"""Backfill WebP poster sources for R2 reels without an existing poster."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
from PIL import Image
from tempfile import TemporaryDirectory
from urllib.parse import quote

from r2_inventory import CURL, list_etags
from sync_tiktok import R2, r2_config, upload


def poster_key(video_key, etag):
    filename = Path(video_key).stem
    return f'website_reels/posters/{filename}-{etag.strip(chr(34))}.webp'


def main():
    config = r2_config()
    objects = list_etags(config, 'website_reels/')
    videos = {key: etag for key, etag in objects.items() if key.count('/') == 1
              and key.lower().endswith('.mp4')}
    missing = [(key, poster_key(key, etag)) for key, etag in videos.items()
               if f'website_reels/posters/{Path(key).stem}.jpg' not in objects
               and poster_key(key, etag) not in objects]
    print(f'{len(videos)} reel sources, {len(missing)} need posters', flush=True)

    def stage(pair):
        key, target = pair
        with TemporaryDirectory() as directory:
            video = Path(directory) / 'video.mp4'
            poster = Path(directory) / 'poster.webp'
            subprocess.run(CURL + ['--retry', '2', '--output', str(video),
                                   f'{R2}/{quote(key)}'], input=config, text=True, check=True)
            frame = Path(directory) / 'frame.png'
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-ss', '0.5',
                            '-i', str(video), '-vf', 'thumbnail=12,scale=640:-2',
                            '-frames:v', '1', str(frame)],
                           check=True)
            with Image.open(frame) as image:
                image.save(poster, 'WEBP', quality=85)
            upload(config, target, poster, 'image/webp')

    with ThreadPoolExecutor(max_workers=6) as workers:
        list(workers.map(stage, missing))
    print(f'Verified {len(missing)} new posters')


if __name__ == '__main__':
    main()
