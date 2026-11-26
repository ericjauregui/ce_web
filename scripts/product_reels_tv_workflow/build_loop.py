#!/usr/bin/env python3
"""Build an offline portrait product reels loop from local MP4 files."""
import argparse
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent


def run(command, **kwargs):
    return subprocess.run(command, check=True, **kwargs)


def error_detail(exc):
    value = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else None
    return (value.decode(errors='replace') if isinstance(value, bytes) else value).strip() if value else str(exc)


def probe(path):
    result = run(['ffprobe', '-v', 'error', '-show_entries',
                  'format=duration:stream=codec_type,duration', '-of', 'json', str(path)],
                 capture_output=True, text=True)
    data = json.loads(result.stdout)
    videos = [s for s in data.get('streams', []) if s.get('codec_type') == 'video']
    if not videos:
        raise ValueError('no video stream')
    duration = float(videos[0].get('duration') or data.get('format', {}).get('duration') or 0)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('video duration is missing or invalid')
    return duration, any(s.get('codec_type') == 'audio' for s in data.get('streams', []))


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, default=ROOT / 'static/reels')
    parser.add_argument('--output', type=Path, default=HERE / 'output/california_earrings_tv.mp4')
    parser.add_argument('--logo', type=Path, default=ROOT / 'static/assets/ce_logo_full.png')
    parser.add_argument('--seed', type=int)
    parser.add_argument('--resolution', default='1080x1920', help='even WIDTHxHEIGHT (default: 1080x1920)')
    parser.add_argument('--footer-height', type=int, default=120)
    parser.add_argument('--audio-target', type=float, default=-16, help='integrated loudness in LUFS (-70 to -5)')
    parser.add_argument('--preset', default='medium')
    parser.add_argument('--crf', type=int, default=21)
    parser.add_argument('--protected-reels', type=Path, help='Protection list for a custom input folder')
    parser.add_argument('--tv-bottom-right', action='store_true',
                        help='Encode the finished canvas 90 degrees clockwise for a TV mounted bottom-right')
    parser.add_argument('--playlist', type=Path, help='JSON array of filenames in playback order')
    args = parser.parse_args()
    try:
        w, h = map(int, args.resolution.lower().split('x'))
        if w < 16 or h < 16 or w % 2 or h % 2 or args.footer_height < 48 or args.footer_height >= h or args.footer_height % 2:
            raise ValueError
    except ValueError:
        parser.error('resolution must have even dimensions; footer height must be even, at least 48, and less than height')
    if not -70 <= args.audio_target <= -5 or not 0 <= args.crf <= 51:
        parser.error('audio target must be -70 to -5 LUFS and CRF must be 0 to 51')
    if args.preset not in ('ultrafast', 'superfast', 'veryfast', 'faster', 'fast', 'medium', 'slow', 'slower', 'veryslow'):
        parser.error('invalid x264 preset')
    args.width, args.height = w, h
    return args


def main():
    args = arguments()
    for name in ('ffmpeg', 'ffprobe'):
        if not shutil.which(name):
            raise RuntimeError(f'{name} was not found on PATH; install FFmpeg and ffprobe')
    for path in (args.logo, HERE / 'website.png'):
        if not path.is_file():
            raise RuntimeError(f'required image is missing: {path}')
    if not args.input.is_dir():
        raise RuntimeError(f'input folder does not exist: {args.input}')
    output = args.output.resolve()
    clips = sorted((p for p in args.input.iterdir() if p.is_file() and p.suffix.lower() == '.mp4' and p.resolve() != output), key=lambda p: p.name.lower())
    if not clips:
        raise RuntimeError(f'no input MP4 files found in {args.input}')
    protection_path = args.protected_reels
    if protection_path is None and args.input.resolve() == (ROOT / 'static/reels').resolve():
        protection_path = HERE / 'protected_reels.json'
    required = set()
    if protection_path is not None:
        try:
            entries = json.loads(protection_path.read_text(encoding='utf-8'))['protected']
            required = {entry['filename'] for entry in entries if entry['always_include_in_tv']}
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f'invalid protection list: {protection_path}') from exc
        missing = required - {clip.name for clip in clips}
        if missing:
            raise RuntimeError('required reels missing: ' + ', '.join(sorted(missing)))
    if args.seed is not None:
        random.seed(args.seed)
    if args.playlist:
        by_name = {clip.name: clip for clip in clips}
        order = json.loads(args.playlist.read_text())
        if len(set(order)) != len(order) or set(order) - by_name.keys() or required - set(order):
            raise RuntimeError('Playlist contains duplicate or unknown clips, or omits a required reel')
        required |= set(order)
        clips = [by_name[name] for name in order]
    else:
        random.shuffle(clips)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    valid = []
    # Temporary output is on the same filesystem so the final replacement is atomic.
    with tempfile.TemporaryDirectory(prefix='.product-reels-tv-', dir=args.output.parent) as temp:
        temp = Path(temp)
        for index, clip in enumerate(clips):
            print(f'Processing {index + 1}/{len(clips)}: {clip.name}', flush=True)
            try:
                duration, has_audio = probe(clip)
                # Decode the complete video before accepting it; truncated files can probe successfully.
                run(['ffmpeg', '-v', 'error', '-xerror', '-i', str(clip), '-map', '0:v:0', '-f', 'null', '-'],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                frames = max(1, round(duration * 30))
                length = frames / 30
                area = args.height - args.footer_height
                logo_h = max(2, int(args.footer_height * .56) // 2 * 2)
                text_h = max(2, int(args.footer_height * .26) // 2 * 2)
                logo_y = area + max(0, int(args.footer_height * .04))
                text_y = args.height - text_h - max(2, int(args.footer_height * .06))
                finish_video = ",transpose=clock" if args.tv_bottom_right else ""
                filters = (
                    f"[0:v:0]fps=30,scale=w='max(2,trunc(min({args.width},{area}*dar)/2)*2)':"
                    f"h='max(2,trunc(min({area},{args.width}/dar)/2)*2)',"
                    f'pad={args.width}:{args.height}:(ow-iw)/2:({area}-ih)/2:black,setsar=1,format=yuv420p[v];'
                    f'[1:v]scale={int(args.width * .9)}:{logo_h}:force_original_aspect_ratio=decrease[logo];'
                    f'[2:v]scale={int(args.width * .9)}:{text_h}:force_original_aspect_ratio=decrease[text];'
                    f'[v][logo]overlay=(W-w)/2:{logo_y}:shortest=1[v1];'
                    f'[v1][text]overlay=(W-w)/2:{text_y}:shortest=1{finish_video}[outv];'
                    f'[3:a:0]aresample=48000,apad,atrim=duration={length:.9f},'
                    f'adenorm=level=-90,loudnorm=I={args.audio_target}:TP=-1.5:LRA=11,aresample=48000,asetpts=PTS-STARTPTS[outa]'
                )
                audio_input = ['-i', str(clip)] if has_audio else ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo']
                part = temp / f'{index:06d}.mp4'
                cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(clip),
                       '-loop', '1', '-framerate', '30', '-i', str(args.logo),
                       '-loop', '1', '-framerate', '30', '-i', str(HERE / 'website.png'),
                       *audio_input, '-filter_complex', filters, '-map', '[outv]', '-map', '[outa]',
                       '-t', f'{length:.9f}', '-r', '30', '-c:v', 'libx264', '-preset', args.preset,
                       '-crf', str(args.crf), '-pix_fmt', 'yuv420p', '-profile:v', 'high', '-level:v', '4.1',
                       '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-ac', '2',
                       '-video_track_timescale', '90000', '-movflags', '+faststart', str(part)]
                run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                valid.append((clip, part))
            except (subprocess.CalledProcessError, ValueError, KeyError, json.JSONDecodeError) as exc:
                detail = error_detail(exc)
                if clip.name in required:
                    raise RuntimeError(f'required reel failed: {clip.name}: {detail}') from exc
                print(f'Warning: skipping {clip.name}: {detail}', file=sys.stderr)
        if not valid:
            raise RuntimeError('no playable clips could be processed')
        manifest = temp / 'concat.txt'
        # Generated names are safe and relative to the manifest; no user filenames enter concat syntax.
        manifest.write_text(''.join(f"file '{part.name}'\n" for _, part in valid), encoding='utf-8')
        result = temp / 'result.mp4'
        run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-f', 'concat', '-safe', '1',
             '-i', str(manifest), '-c', 'copy', '-movflags', '+faststart', str(result)], stderr=subprocess.PIPE)
        total, _ = probe(result)
        os.replace(result, output)
    print(f'\nFinished: {len(valid)} clips, {total:.2f} seconds')
    print('Order:')
    for i, (clip, _) in enumerate(valid, 1):
        print(f'  {i}. {clip.name}')
    print(f'Output: {output}')


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        detail = error_detail(exc)
        print(f'Error: {detail}', file=sys.stderr)
        sys.exit(1)
