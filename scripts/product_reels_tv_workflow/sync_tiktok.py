"""Import a small batch of public California Earrings posts into R2."""
import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from fcntl import LOCK_EX, LOCK_NB, flock
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import quote

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
PROFILE = 'https://www.tiktok.com/@californiaearrings'
R2 = 'https://dc50378b9381cea2a0022687c7e3e45a.r2.cloudflarestorage.com/ce-assets'
RECENT_SCAN_SIZE = 30
RETIRED_PREFIX = 'website_reels/checkpoints/retired/'


def execute(command, **kwargs):
    return subprocess.run(command, check=True, text=True, **kwargs)


def r2(config, key, *options):
    result = execute(
        ['curl', '-sS', '--max-time', '180', '--config', '-', '-o', '/dev/null',
         '-w', '%{http_code}', *options, f'{R2}/{quote(key, safe="/")}'],
        input=config, capture_output=True)
    return int(result.stdout)


def upload(config, key, path, content_type, *, cache_control=None):
    headers = ['-H', 'If-None-Match: *', '-H', f'Content-Type: {content_type}']
    if cache_control:
        headers.extend(['-H', f'Cache-Control: {cache_control}'])
    status = r2(config, key, '--retry', '2', '--retry-all-errors', '--retry-delay', '3',
                '--upload-file', str(path), *headers)
    if status not in (200, 201, 412):
        raise RuntimeError(f'R2 upload failed for {key} (HTTP {status})')
    result = execute(
        ['curl', '-sS', '--fail', '--max-time', '30', '--config', '-', '--head',
         f'{R2}/{quote(key, safe="/")}'], input=config, capture_output=True)
    lengths = [line.partition(':')[2].strip() for line in result.stdout.splitlines()
               if line.lower().startswith('content-length:')]
    if not lengths or lengths[-1] != str(path.stat().st_size):
        raise RuntimeError(f'R2 object length differs from local file: {key}')


def r2_config():
    load_dotenv(HERE.parents[1] / '.env')
    credentials = ':'.join(os.environ[f'CLOUDFLARE_R2_CE_REELS_{name}']
                           for name in ('ACCESS_KEY', 'SECRET'))
    return f'user = {json.dumps(credentials)}\naws-sigv4 = "aws:amz:auto:s3"\n'


def write_report(path, audit):
    if path is None:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8',
                                     delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(json.dumps(audit, indent=2) + '\n')
            stream.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def scan_profile(ytdlp, start, end, timeout, audit=None):
    window = ['--playlist-end', str(end)] if end is not None else []
    command = ytdlp + ['--flat-playlist', '--lazy-playlist',
                       '--playlist-start', str(start), *window,
                       '--print', '%(id)s %(timestamp)s', PROFILE]
    failure = None
    try:
        output = execute(command, stdout=subprocess.PIPE, timeout=timeout).stdout
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        failure = exc
        output = exc.stdout or ''
        if isinstance(output, bytes):
            output = output.decode(errors='replace')
    ids = {}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) != 2 or not re.fullmatch(r'[0-9]{15,25}', fields[0]):
            raise RuntimeError('TikTok returned an invalid listing entry')
        post_id, timestamp = fields
        ids[post_id] = int(timestamp) if timestamp.isascii() and timestamp.isdecimal() else None
    timestamps = {post_id: date for post_id, date in ids.items() if date is not None}
    if audit is not None:
        audit['enumerated_ids'] = list(ids)
        audit['profile_timestamps'] = timestamps
    if failure is not None:
        raise failure
    if not ids:
        raise RuntimeError('TikTok returned an empty listing')
    return list(ids), timestamps


def scan_recent(ytdlp, anchors, audit):
    for size in (RECENT_SCAN_SIZE, RECENT_SCAN_SIZE * 2, RECENT_SCAN_SIZE * 4):
        ids, timestamps = scan_profile(ytdlp, 1, size, 300, audit)
        # Ignore overlap inside the first few entries, where pinned posts may appear.
        for end in range(10, len(ids) + 1):
            overlap = ids[end - 3:end]
            if all(post_id in anchors for post_id in overlap) and overlap == sorted(overlap, reverse=True):
                return ids, timestamps, overlap
        if len(ids) < size:
            break
    return (*scan_profile(ytdlp, 1, None, 900, audit), [])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scan', type=int, default=10, metavar='COUNT')
    parser.add_argument('--downloads', type=int, default=2, metavar='COUNT')
    scan_mode = parser.add_mutually_exclusive_group()
    scan_mode.add_argument('--backfill', action='store_true', help='Enumerate the full public profile')
    scan_mode.add_argument('--recent-from', type=Path, help='Scan to overlap with a previously published checkpoint')
    parser.add_argument('--start', type=int, default=1, help='First profile entry to inspect')
    parser.add_argument('--dry-run', action='store_true', help='List candidates without downloading or writing')
    parser.add_argument('--resume-from-report', type=Path,
                        help='Reuse the post IDs recorded by an earlier scan')
    parser.add_argument('--report', type=Path, help='Write a JSON run report')
    args = parser.parse_args()
    if args.recent_from and (args.start != 1 or args.resume_from_report):
        parser.error('--recent-from requires a scan starting at the top of the profile')
    audit = {'dry_run': args.dry_run, 'full_profile_scan': args.backfill and args.start == 1 and args.resume_from_report is None,
             'protected_count': 0, 'enumerated_ids': [], 'results': [], 'bytes_uploaded': 0,
             'coverage_verified': False, 'status': 'failed'}
    audit['status'] = 'running'
    try:
        sync(args, audit, parser)
        audit['status'] = 'batch_limit_reached' if audit.get('batch_limited') else 'complete'
        if audit['status'] == 'complete' and any(
            row['status'] == 'tiktok_request_failed' for row in audit['results']
        ):
            audit['status'] = 'complete_with_errors'
    except BaseException:
        audit['status'] = 'failed'
        raise
    finally:
        write_report(args.report, audit)


def sync(args, audit, parser):
    if min(args.start, args.scan, args.downloads) < 1:
        parser.error('--start, --scan, and --downloads must be positive')
    config = r2_config()
    ytdlp = ['yt-dlp'] if shutil.which('yt-dlp') else ['uvx', 'yt-dlp==2026.11.23']
    ytdlp += ['--ignore-config', '--no-cookies', '--no-cookies-from-browser', '--sleep-requests', '5',
              '--retries', '0', '--extractor-retries', '0', '--fragment-retries', '0',
              '--concurrent-fragments', '1', '--socket-timeout', '20']

    protected = json.loads((HERE / 'protected_reels.json').read_text())
    keys = [protected['r2_prefix'] + entry['filename'] for entry in protected['protected']]
    # Read a paginated inventory once so historical scans don't issue a
    # separate S3 HEAD request for every TikTok ID.
    from r2_inventory import list_keys

    existing = set(list_keys(config, protected['r2_prefix']))
    if missing := set(keys) - existing:
        raise RuntimeError(f'Protected objects missing: {sorted(missing)}')
    audit['protected_count'] = len(keys)
    print(f'Verified {len(keys)} protected R2 objects.', flush=True)

    unavailable = set()
    timestamps = {}
    if args.resume_from_report:
        previous = json.loads(args.resume_from_report.read_text())
        ids = list(dict.fromkeys(previous['enumerated_ids']))
        timestamps = previous.get('profile_timestamps', {})
        unavailable = {row['id'] for row in previous['results'] if row['status'] == 'no_video_format'}
    elif args.recent_from:
        anchors = set(json.loads(args.recent_from.read_text()))
        if len(anchors) < 3 or any(not re.fullmatch(r'[0-9]{15,25}', item) for item in anchors):
            raise RuntimeError('Invalid recent scan checkpoint')
        ids, timestamps, overlap = scan_recent(ytdlp, anchors, audit)
        audit['checkpoint_overlap'] = overlap
        audit['full_profile_scan'] = not overlap
    else:
        end = None if args.backfill else args.start + args.scan - 1
        ids, timestamps = scan_profile(ytdlp, args.start, end, 900 if args.backfill else 300, audit)
    audit['coverage_verified'] = audit['full_profile_scan'] or bool(audit.get('checkpoint_overlap'))
    print(f'TikTok returned {len(ids)} unique post IDs.', flush=True)
    if not ids or any(not re.fullmatch(r'[0-9]{15,25}', item) for item in ids):
        raise RuntimeError('TikTok returned an empty or invalid listing')
    audit['enumerated_ids'] = ids
    audit['profile_timestamps'] = timestamps
    cutoff = (datetime.now(timezone.utc) - timedelta(days=365)).timestamp()
    attempts = 0
    acquisition_ids = sorted(ids, reverse=True) if args.recent_from else ids
    for video_id in acquisition_ids:
        write_report(args.report, audit)
        if f'{RETIRED_PREFIX}{video_id}.json' in existing:
            audit['results'].append({'id': video_id, 'status': 'previously_verified_outside_365_days'})
            continue
        video_key = f'website_reels/{video_id}.mp4'
        if video_key in existing:
            audit['results'].append({'id': video_id, 'status': 'already_present'})
            print(f'Already present: {video_key}', flush=True)
            continue
        checkpoint_key = f'website_reels/checkpoints/outside-window/{video_id}.json'
        if checkpoint_key in existing:
            audit['results'].append({'id': video_id, 'status': 'previously_verified_outside_365_days'})
            continue
        if video_id in timestamps and timestamps[video_id] < cutoff:
            audit['results'].append({'id': video_id, 'status': 'outside_365_days_profile_date'})
            continue
        if video_id in unavailable:
            audit['results'].append({'id': video_id, 'status': 'no_video_format'})
            continue
        if args.dry_run:
            audit['results'].append({'id': video_id, 'status': 'needs_date_and_media_verification'})
            continue
        if attempts >= args.downloads:
            audit['next_pending_id'] = video_id
            audit['batch_limited'] = True
            print(f'Batch limit reached at {video_id}. Re-run to resume by post ID.')
            break
        time.sleep(15)
        attempts += 1
        with tempfile.TemporaryDirectory(prefix='ce-tiktok-') as folder:
            scratch = Path(folder)
            try:
                execute(ytdlp + ['--no-playlist', '--write-info-json', '--ignore-no-formats-error',
                             '-f', 'b[vcodec!=none][format_id!=audio][ext!=m4a]/'
                             'bv[vcodec!=none][format_id!=audio][ext!=m4a]+ba/'
                             'bv[vcodec!=none][format_id!=audio][ext!=m4a]', '-o',
                             str(scratch / 'source.%(ext)s'), f'{PROFILE}/video/{video_id}'],
                        stderr=subprocess.PIPE)
            except subprocess.CalledProcessError as exc:
                detail = (exc.stderr or '').strip()
                if re.search(r'\b429\b|too many requests|rate[ -]limit|captcha|access challenge',
                             detail, re.IGNORECASE):
                    raise
                error = next((line for line in reversed(detail.splitlines())
                              if line.startswith('ERROR:')), f'yt-dlp exited with {exc.returncode}')
                no_format = error == f'ERROR: [TikTok] {video_id}: No video formats found!'
                audit['results'].append({'id': video_id,
                                         'status': 'no_video_format' if no_format else 'tiktok_request_failed',
                                         'error': error})
                print(f'Skipping {video_id} for this run: {error}', flush=True)
                continue
            info = json.loads((scratch / 'source.info.json').read_text())
            if not info.get('timestamp'):
                raise RuntimeError(f'Timestamp unavailable for {video_id}')
            if info.get('id') != video_id:
                raise RuntimeError(f'TikTok post ID mismatch for {video_id}')
            if info['timestamp'] < cutoff:
                checkpoint = scratch / 'outside-window.json'
                checkpoint.write_text(json.dumps({'id': video_id, 'timestamp': info['timestamp']}) + '\n')
                upload(config, checkpoint_key, checkpoint, 'application/json')
                audit['results'].append({'id': video_id, 'status': 'outside_365_days'})
                continue
            if any(scratch.glob('source.*.part')):
                raise RuntimeError(f'Incomplete media download for {video_id}')
            sources = [path for path in scratch.glob('source.*')
                       if path.suffix not in ('.json', '.part')]
            if len(sources) > 1:
                raise RuntimeError(f'Unexpected multiple output files for {video_id}')
            video_stream = execute(
                ['ffprobe', '-v', 'error', '-select_streams', 'V:0',
                 '-show_entries', 'stream=index', '-of', 'csv=p=0', str(sources[0])],
                capture_output=True).stdout.strip() if sources else ''
            if not video_stream:
                audit['results'].append({'id': video_id, 'status': 'no_video_format'})
                print(f'No downloadable video format for {video_id}', flush=True)
                continue
            source = sources[0]
            video = scratch / 'video.mp4'
            poster = scratch / 'poster.jpg'
            ffmpeg = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror']
            execute(ffmpeg + ['-i', str(source), '-map', '0:V:0', '-map', '0:a:0?',
                              '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                              '-movflags', '+faststart', str(video)])
            execute(ffmpeg + ['-i', str(video), '-vf', 'scale=480:-2',
                              '-frames:v', '1', '-c:v', 'mjpeg', str(poster)])
            with video.open('rb') as stream:
                digest = sha256()
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
            metadata = scratch / 'metadata.json'
            metadata.write_text(json.dumps({
                'id': video_id, 'timestamp': info['timestamp'],
                'source_url': f'{PROFILE}/video/{video_id}', 'sha256': digest.hexdigest(),
                'video_key': video_key, 'poster_key': f'website_reels/posters/{video_id}.jpg',
            }) + '\n')
            upload(config, f'website_reels/posters/{video_id}.jpg', poster, 'image/jpeg',
                   cache_control='public, max-age=31536000, immutable')
            upload(config, f'website_reels/metadata/{video_id}.json', metadata, 'application/json')
            upload(config, video_key, video, 'video/mp4',
                   cache_control='public, max-age=31536000, immutable')
            audit['results'].append({'id': video_id, 'status': 'imported', 'key': video_key})
            audit['bytes_uploaded'] += sum(path.stat().st_size for path in (poster, metadata, video))
            print(f'Imported {video_key}', flush=True)


if __name__ == '__main__':
    try:
        lock_path = Path(tempfile.gettempdir()) / f'ce-reels-tiktok-{os.getuid()}.lock'
        with lock_path.open('a') as lock:
            try:
                flock(lock, LOCK_EX | LOCK_NB)
            except BlockingIOError:
                raise SystemExit('A TikTok reels import is already running.') from None
            main()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f'Sync stopped after a command failed (exit {exc.returncode}). '
                         f'{exc.stderr or ""}') from None
    except subprocess.TimeoutExpired:
        raise SystemExit('TikTok profile enumeration timed out. Coverage could not be verified.') from None
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        raise SystemExit(f'Sync stopped: {exc}') from None
