"""Publish a website manifest from the verified R2 library."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
from pathlib import Path
import tempfile
from urllib.parse import quote, urlsplit

from r2_inventory import eligible_video_keys, list_etags, read_inventory, read_json
from stage_reel_posters import poster_key
from sync_tiktok import HERE, r2, r2_config, upload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--preview', type=Path, help='Write a local inventory preview without publishing')
    modes.add_argument('--check-only', action='store_true', help='Verify publication prerequisites without writing to R2')
    args = parser.parse_args()
    config = r2_config()
    origin = os.environ.get('REELS_MEDIA_BASE_URL', '').rstrip('/')
    if not origin and args.preview is None:
        parser.error('REELS_MEDIA_BASE_URL is required for publication')
    parsed = urlsplit(origin)
    if origin and (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.query or parsed.fragment):
        raise SystemExit('REELS_MEDIA_BASE_URL must be a public HTTPS media base URL')
    protection = json.loads((HERE / 'protected_reels.json').read_text())
    prefix = protection['r2_prefix']
    keys, records = read_inventory(config, prefix)
    etags = list_etags(config, prefix) if origin and args.preview is None else {}
    required = {prefix + row['filename'] for row in protection['protected']}
    if missing := required - keys:
        raise SystemExit(f'Missing protected reels: {sorted(missing)}')
    legacy = json.loads((HERE / 'legacy_reels.json').read_text())
    archived = {prefix + name for name in legacy['filenames']}
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=365)).timestamp()
    videos = []
    for key in eligible_video_keys(keys, records, prefix, required, now, archived=archived):
        name = key.removeprefix(prefix)
        record = records.get(key)
        reel = {'filename': name, 'protected': key in required}
        if args.preview is not None:
            reel['r2_key'] = key
            if record:
                reel.update(post_id=record['id'], posted_at=record['timestamp'],
                            poster_key=record['poster_key'])
        if origin:
            reel['url'] = f'{origin}/{quote(key, safe="/")}'
            if args.preview is None:
                jpeg = f'{prefix}posters/{Path(name).stem}.jpg'
                poster = record['poster_key'] if record else (jpeg if jpeg in keys else poster_key(key, etags[key]))
                if poster not in keys:
                    raise SystemExit(f'Missing poster for {key}. Run stage_reel_posters.py first.')
                reel['poster_url'] = f'{origin}/{quote(poster, safe="/")}?width=480'
        videos.append(reel)

    if args.preview is not None:
        args.preview.write_text(json.dumps({
            'schema_version': 2, 'generated_at': now.isoformat(),
            'eligible_count': len(videos), 'protected_count': len(required),
            'archived_legacy_count': len((archived & keys) - required),
            'unknown_date_keys': sorted(
                key for key in keys - archived - required - records.keys()
                if key.startswith(prefix) and '/' not in key.removeprefix(prefix)
                and key.lower().endswith('.mp4')
            ),
            'videos': videos,
        }, indent=2) + '\n')
        print(f'Previewed {len(videos)} eligible reels, including {len(required)} protected.')
        return

    stable_key = 'website_reels/manifests/website.json'
    if stable_key in keys:
        previous = read_json(config, stable_key)
        current_urls = {row['url'] for row in videos}
        expired_urls = {f'{origin}/{quote(key, safe="/")}' for key, row in records.items()
                        if row['timestamp'] < cutoff and key not in required}
        expired_urls.update(f'{origin}/{quote(key, safe="/")}' for key in archived - required)
        previous_paths = {urlsplit(row['url']).path for row in previous['videos']}
        retained_paths = {urlsplit(url).path for url in current_urls | expired_urls}
        if previous_paths - retained_paths:
            raise SystemExit('Unexpected loss from the previous manifest. Publication stopped.')
    if not videos:
        raise SystemExit('Refusing to publish an empty reel library.')
    sample = next((row for row in videos if row.get('poster_url')), videos[0])
    # Verify the public route serves media with byte ranges before switching
    # the manifest. A private or misrouted origin should leave it untouched.
    result = subprocess.run(
        ['curl', '-sS', '--max-time', '15', '--max-filesize', '1048576',
         '--range', '0-0', '--output', '/dev/null', '--write-out', '%{http_code} %{content_type}',
         sample['url']], capture_output=True, text=True, check=True)
    if not result.stdout.startswith('206 video/mp4'):
        raise SystemExit(f'Public media origin failed the MP4 range check: {result.stdout}')
    if sample.get('poster_url'):
        result = subprocess.run(
            ['curl', '-sS', '--fail', '--head', '--max-time', '15', '--output', '/dev/null',
             '--write-out', '%{content_type}', sample['poster_url']],
            capture_output=True, text=True, check=True)
        if not result.stdout.startswith('image/'):
            raise SystemExit(f'Public poster route returned {result.stdout}')
    with tempfile.TemporaryDirectory(prefix='ce-reels-manifest-') as directory:
        payload = Path(directory) / 'website.json'
        payload.write_text(json.dumps({'schema_version': 2, 'generated_at': now.isoformat(),
                                       'videos': videos}) + '\n')
        if args.check_only:
            print(f'Validated manifest for {len(videos)} reels, including {len(required)} protected.')
            return
        stamp = now.strftime('%Y%m%dT%H%M%S%fZ')
        upload(config, f'website_reels/manifests/history/{stamp}.json', payload, 'application/json')
        status = r2(config, stable_key, '--upload-file', str(payload),
                    '-H', 'Content-Type: application/json', '-H', 'Cache-Control: max-age=60')
        if status not in (200, 201) or read_json(config, stable_key)['generated_at'] != now.isoformat():
            raise SystemExit('Could not verify website manifest publication')
    print(f'Published {len(videos)} reels, including {len(required)} protected reels.')


if __name__ == '__main__':
    main()
