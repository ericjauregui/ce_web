"""Retire dated source media that a verified website manifest no longer uses."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time
from urllib.parse import unquote, urlsplit

from r2_inventory import read_inventory, read_json
from sync_tiktok import HERE, RETIRED_PREFIX, r2, r2_config, upload


MANIFEST_KEY = 'website_reels/manifests/website.json'


def manifest_keys(manifest):
    if manifest.get('schema_version') != 2 or not manifest['videos']:
        raise RuntimeError('Invalid published reel manifest')
    return {unquote(urlsplit(row[field]).path).lstrip('/')
            for row in manifest['videos'] for field in ('url', 'poster_url') if field in row}


def prune(config, *, apply=False):
    policy = json.loads((HERE / 'protected_reels.json').read_text())
    prefix = policy['r2_prefix']
    protected = {prefix + row['filename'] for row in policy['protected']}
    published = read_json(config, MANIFEST_KEY)
    live = manifest_keys(published)
    keys, records = read_inventory(config, prefix)
    if not protected <= (keys & live):
        raise RuntimeError('Protected reel missing from storage or the public manifest')

    cutoff = (datetime.now(timezone.utc) - timedelta(days=365)).timestamp()
    candidates = {row['id']: row for video, row in records.items()
                  if video not in protected and row['timestamp'] < cutoff}
    for marker in sorted(key for key in keys if key.startswith(RETIRED_PREFIX)):
        post_id = marker.removeprefix(RETIRED_PREFIX).removesuffix('.json')
        if keys.intersection(object_keys(prefix, post_id)):
            record = read_json(config, marker)
            if post_id in candidates and candidates[post_id] != record:
                raise RuntimeError(f'Live inventory and retirement record differ for {post_id}')
            candidates[post_id] = record

    planned = {}
    for post_id, record in sorted(candidates.items()):
        metadata, video, poster = object_keys(prefix, post_id)
        if (record['id'] != post_id or not math.isfinite(record['timestamp'])
                or record['timestamp'] >= cutoff
                or record['video_key'] != video or record['poster_key'] != poster):
            raise RuntimeError(f'Invalid source retirement record for {post_id}')
        if video in protected or live.intersection((video, poster)):
            continue
        if any(other_video != video and row['poster_key'] == poster
               for other_video, row in records.items()):
            raise RuntimeError(f'Poster is shared with another reel: {poster}')
        planned[post_id] = (record, (metadata, video, poster))

    if not apply or not planned:
        return {post_id: [key for key in items if key in keys]
                for post_id, (_, items) in planned.items()}

    # The public manifest and the storefront each cache the playlist for a minute.
    published_at = datetime.fromisoformat(published['generated_at'])
    remaining = 125 - (datetime.now(timezone.utc) - published_at).total_seconds()
    if remaining > 125:
        raise RuntimeError('Published timestamp is in the future')
    if remaining > 0:
        time.sleep(remaining)
    removed = {}
    with TemporaryDirectory() as directory:
        payload = Path(directory) / 'retired.json'
        for post_id, (record, items) in planned.items():
            marker = f'{RETIRED_PREFIX}{post_id}.json'
            if marker not in keys:
                payload.write_text(json.dumps(record, sort_keys=True) + '\n')
                upload(config, marker, payload, 'application/json')
            if read_json(config, marker) != record:
                raise RuntimeError(f'Retirement record changed for {post_id}')
            if read_json(config, MANIFEST_KEY) != published:
                raise RuntimeError('Published reel manifest changed during cleanup')
            # Retire the inventory record first so a partial delete cannot break
            # manifest validation. The private marker makes the rest retryable.
            for key in items:
                if key not in keys:
                    continue
                if r2(config, key, '-X', 'DELETE') != 204 or r2(config, key, '--head') != 404:
                    raise RuntimeError(f'Could not verify retirement of {key}')
            removed[post_id] = list(items)
            print(f'Retired source reel {post_id}', flush=True)
    return removed


def object_keys(prefix, post_id):
    if not re.fullmatch(r'[0-9]{15,25}', post_id):
        raise RuntimeError('Invalid retirement post ID')
    return (f'{prefix}metadata/{post_id}.json', f'{prefix}{post_id}.mp4',
            f'{prefix}posters/{post_id}.jpg')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Delete eligible objects after verification')
    args = parser.parse_args()
    print(json.dumps(prune(r2_config(), apply=args.apply), indent=2))
