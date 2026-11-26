"""Build a TV loop from the private R2 reel library."""
import argparse
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from r2_inventory import CURL, list_etags, list_keys, read_json

from build_loop import probe
from tv_curate import deduplicate_by_etag, describe_reels, select_mixes
from sync_tiktok import HERE, R2, r2_config, r2, upload


MAX_BYTES = 1_000_000_000


# Bump the version when the classifier model, prompt, or labels change.
CLASSIFICATION_KEY = 'tv_reels/metadata/classification-v1.json'


def save_classifications(config, entries, folder):
    cache_path = Path(folder) / 'classification.json'
    cache_path.write_text(json.dumps(entries))
    status = r2(config, CLASSIFICATION_KEY, '--upload-file', str(cache_path),
                '-H', 'Content-Type: application/json')
    if status not in (200, 201):
        raise RuntimeError(f'Could not save classification cache (HTTP {status})')


def enforce_size(path):
    if path.stat().st_size <= MAX_BYTES:
        return
    duration, _ = probe(path)
    smaller = path.with_suffix('.smaller.mp4')
    try:
        for headroom in (.93, .85, .72):
            video_rate = int(MAX_BYTES * 8 * headroom / duration) - 192_000
            if video_rate <= 0:
                break
            subprocess.run(
                ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-y', '-i', str(path),
                 '-c:v', 'libx264', '-preset', 'fast', '-b:v', str(video_rate),
                 '-maxrate', str(video_rate), '-bufsize', str(video_rate * 2),
                 '-pix_fmt', 'yuv420p', '-c:a', 'copy', '-movflags', '+faststart', str(smaller)],
                check=True)
            if smaller.stat().st_size <= MAX_BYTES:
                smaller.replace(path)
                return
        raise RuntimeError(f'Could not fit {path.name} under the 1 GB limit')
    finally:
        smaller.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seed', type=int)
    parser.add_argument('--upload', action='store_true')
    parser.add_argument('--curate', action='store_true')
    parser.add_argument('--trade-show', choices=('jis_spring', 'jis_fall', 'jck_summer'))
    parser.add_argument('--event-logo', type=Path, help='Logo artwork with the trade-show branding')
    parser.add_argument('--target-minutes', type=float, default=20)
    args = parser.parse_args()
    if args.target_minutes <= 0:
        parser.error('--target-minutes must be positive')
    if bool(args.trade_show) != bool(args.event_logo):
        parser.error('--trade-show and --event-logo must be supplied together')
    if args.event_logo and not args.event_logo.is_file():
        parser.error('--event-logo must point to an existing file')
    protection = HERE / 'protected_reels.json'
    policy = json.loads(protection.read_text())
    prefix = policy['r2_prefix']
    required = {row['filename'] for row in policy['protected'] if row['always_include_in_tv']}
    seed = args.seed if args.seed is not None else secrets.randbits(63)
    config = r2_config()
    etags = list_etags(config, prefix)
    keys = set(etags)
    protected = {prefix + row['filename'] for row in policy['protected']}
    if missing := protected - keys:
        raise SystemExit(f'Missing protected reels: {sorted(missing)}')
    generated_at = datetime.now(timezone.utc)
    stamp = generated_at.strftime('%Y%m%dT%H%M%S%fZ')
    generation_date = generated_at.astimezone(ZoneInfo('America/Los_Angeles')).date()
    upload_prefix = f'tv_reels/{generation_date}/'
    name = f'trade_show_{args.trade_show}' if args.trade_show else 'showroom_reel'
    output_names = [f'{name}_mix_{index}_{generation_date}.mp4' for index in range(1, 4)]
    report_name = f'{name}_build_report_{generation_date}.json' if args.trade_show else 'build-report.json'
    upload_keys = {upload_prefix + filename for filename in [*output_names, report_name]}
    if args.upload and upload_keys.intersection(list_keys(config, upload_prefix)):
        parser.error(f'R2 already contains this build under {upload_prefix}')
    output_dir = HERE / 'output' / 'builds' / stamp
    logo_args = ['--logo', str(args.event_logo)] if args.event_logo else []
    with tempfile.TemporaryDirectory(prefix='ce-r2-tv-') as folder:
        video_keys = [
            key for key in sorted(keys)
            if key.startswith(prefix) and '/' not in key.removeprefix(prefix)
            and '\\' not in key and key.lower().endswith('.mp4')
        ]

        def download(key):
            name = key.removeprefix(prefix)
            subprocess.run(
                CURL + ['--retry', '2', '--retry-delay', '2',
                        '--output', str(Path(folder) / name), f'{R2}/{quote(key, safe="/")}'],
                input=config, text=True, check=True)

        cached = {}
        if args.curate and CLASSIFICATION_KEY in list_keys(config, CLASSIFICATION_KEY):
            cached = read_json(config, CLASSIFICATION_KEY)
        hits = {key: cached[key] for key in video_keys
                if key in cached and etags[key] and cached[key]['etag'] == etags[key]}
        missing = [key for key in video_keys if key not in hits]
        if missing and args.curate and not os.getenv('OPENAI_API_KEY'):
            parser.error('Configure OPENAI_API_KEY to classify new or changed reels')
        print(f'Reusing {len(hits)} classifications, downloading {len(missing)} source reels', flush=True)
        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(download, missing))
        candidates = [entry['clip'] for entry in hits.values()]
        fresh = describe_reels(Path(folder).iterdir(), use_ai=args.curate) if missing else []
        candidates.extend(fresh)
        if args.curate and args.upload and fresh:
            for clip in fresh:
                key = prefix + clip['filename']
                hits[key] = {'etag': etags[key], 'clip': clip}
            save_classifications(config, hits, folder)
        candidates = deduplicate_by_etag(candidates, required, etags, prefix)
        mixes = select_mixes(candidates, required, args.target_minutes * 60, seed)
        selected = {prefix + clip['filename'] for mix in mixes for clip in mix}
        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(download, sorted(selected.difference(missing))))
        outputs = []
        for filename, mix in zip(output_names, mixes):
            playlist = Path(folder) / 'playlist.json'
            playlist.write_text(json.dumps([item['filename'] for item in mix]))
            output = output_dir / filename
            subprocess.run(
                [sys.executable, str(HERE / 'build_loop.py'), '--input', folder,
                 '--playlist', str(playlist), '--tv-bottom-right',
                 '--output', str(output), *logo_args],
                check=True)
            enforce_size(output)
            outputs.append(output)
        report = output_dir / report_name
        report.write_text(json.dumps({
            'generation_date': generation_date.isoformat(),
            'seed': seed, 'target_minutes': args.target_minutes, 'max_bytes': MAX_BYTES,
            'curated': args.curate, 'rotation_degrees_clockwise': 90, 'mixes': [
                {'file': output.name, 'bytes': output.stat().st_size, 'playlist': mix}
                for output, mix in zip(outputs, mixes)
            ],
        }, indent=2) + '\n')
        if args.upload:
            for path in [*outputs, report]:
                key = upload_prefix + path.name
                content_type = 'video/mp4' if path.suffix == '.mp4' else 'application/json'
                upload(config, key, path, content_type)
                print(f'Uploaded {key}')


if __name__ == '__main__':
    main()
