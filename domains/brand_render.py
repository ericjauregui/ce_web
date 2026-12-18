"""Render upright originals in a private directory. Never resize the source."""
import json
import math
import subprocess
from functools import lru_cache
from io import BytesIO
from pathlib import Path

import resvg_py
from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw, ImageFont, ImageOps

STATIC = Path(__file__).resolve().parents[1] / "static"


class Unsupported(ValueError):
    pass


@lru_cache(maxsize=1)
def typeface():
    font = TTFont(STATIC / "vendor/fonts/lato-700-latin.woff2")
    font.flavor = None
    data = BytesIO()
    font.save(data)
    return data.getvalue()


def overlay(size, intensity, scale, *, band_only=False):
    w, h = size
    if min(size) < 96:
        raise Unsupported("Use media at least 96 pixels on each side.")
    stacked = w < h * 0.9 or w < 150
    factor = [0.83, 1, 1.18][scale]
    unit = max(
        5, round(min(w / (28 if stacked else 32), h / (36 if stacked else 30)) * factor)
    )
    unit = min(unit, w // (15 if stacked else 28))
    font = ImageFont.truetype(BytesIO(typeface()), unit)
    logo = Image.open(STATIC / "assets/ce_logo_full.png").convert("RGBA")
    logo = logo.resize(
        (12 * unit, round(12 * unit * 84 / 350)), Image.Resampling.LANCZOS
    )
    icon = Image.open(
        BytesIO(
            resvg_py.svg_to_bytes(
                svg_path=str(STATIC / "studio/instagram.svg"),
                width=unit + 2,
                height=unit + 2,
            )
        )
    )
    bottom = h - round(unit * 1.4)
    top = bottom - (6 if stacked else 3) * unit
    depth = min(h, round(h - top + unit * 4))
    # Still photos only need the gradient band. Avoid a second full-size
    # RGBA canvas for high-resolution phone images.
    if band_only:
        bottom -= h - depth
        top -= h - depth
        h = depth
    out = Image.new("RGBA", (w, h))
    fade = Image.new("L", (1, depth))
    fade.putdata(
        [
            round([140, 179, 219][intensity] * (i / (depth - 1)) ** 0.7)
            for i in range(depth)
        ]
    )
    out.paste((0, 0, 0, 255), (0, h - depth, w, h), fade.resize((w, depth)))
    center = w // 2
    logo_x = center if stacked else center - 7 * unit
    text_x = center if stacked else center + 7 * unit
    out.alpha_composite(logo, (logo_x - logo.width // 2, top))
    pen = ImageDraw.Draw(out)
    for label, y, pad in [
        ("californiaearrings.com", bottom - 2 * unit, 0),
        ("@california_earrings", bottom - round(0.6 * unit), icon.width + unit // 5),
    ]:
        x = round(text_x - (font.getlength(label) + pad) / 2)
        if pad:
            out.alpha_composite(icon, (x, y - icon.height // 2))
        pen.text(
            (x + pad, y),
            label,
            font=font,
            anchor="lm",
            fill="white",
            stroke_width=max(1, unit // 25),
            stroke_fill=(0, 0, 0, 125),
        )
    return out


def photo(src, dest, intensity, scale, report=lambda percent: None):
    with Image.open(src, formats=["JPEG", "PNG", "WEBP"]) as original:
        # Photos can deliver a JPEG with an auxiliary gain map or depth frame.
        # Use the primary SDR image, never the smaller auxiliary frame.
        jpeg = original.format in ("JPEG", "MPO")
        if not jpeg and getattr(original, "n_frames", 1) > 1:
            raise Unsupported("Animated image. Choose a still photo or upload a video.")
        if original.mode not in ("RGB", "RGBA", "P", "L", "LA"):
            raise Unsupported("Export a standard SDR RGB image first.")
        ext = "jpg" if jpeg else original.format.lower()
        profile = (
            original.info.get("icc_profile")
            if original.mode.startswith("RGB")
            else None
        )
        report(10)
        ImageOps.exif_transpose(original, in_place=True)
        mode = "RGB" if jpeg else "RGBA"
        image = original if original.mode == mode else original.convert(mode)
        report(40)
        layer = overlay(image.size, intensity, scale, band_only=True)
        offset = (0, image.height - layer.height)
        if jpeg:
            image.paste(layer, offset, layer)
        else:
            image.alpha_composite(layer, dest=offset)
        layer.close()
        image.info.clear()
        report(70)
        image.save(
            dest.with_suffix("." + ext),
            quality=96,
            subsampling=0,
            lossless=True,
            icc_profile=profile,
        )
        return ext, image.size


def probe(path):
    data = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-f",
            "mov",
            "-show_entries",
            "stream=codec_name,codec_type,width,height,duration,nb_frames,color_transfer,pix_fmt,sample_aspect_ratio:stream_side_data=rotation",
            "-of",
            "json",
            path,
        ],
        timeout=15,
        stderr=subprocess.DEVNULL,
    )
    streams = json.loads(data)["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    audio = next((s for s in streams if s["codec_type"] == "audio"), None)
    return video, audio


def movie(src, dest, intensity, scale, limit, report=lambda percent, frames: None):
    with src.open("rb") as f:
        if f.read(8)[4:] not in (b"ftyp", b"moov", b"mdat", b"wide"):
            raise Unsupported("Choose an MP4 or MOV video.")
    video, audio = probe(src)
    size = video["width"], video["height"]
    if video["codec_name"] not in ("h264", "hevc") or video.get(
        "sample_aspect_ratio", "1:1"
    ) not in ("1:1", "N/A"):
        raise Unsupported("Use a square-pixel H.264 or HEVC video.")
    if video.get("color_transfer") in ("smpte2084", "arib-std-b67") or video[
        "pix_fmt"
    ] not in ("yuv420p", "yuvj420p"):
        raise Unsupported("Export as 8-bit SDR video first. HDR is unsupported.")
    if any(x % 2 for x in size):
        raise Unsupported(
            "H.264 needs even dimensions. No padding or resizing was applied."
        )
    if (
        math.prod(size) > 9_000_000
        or not 0 < float(video["duration"]) <= 300
        or not 0 < int(video["nb_frames"]) <= 18000
    ):
        raise Unsupported("Use up to 9 megapixels, 5 minutes and 18,000 frames.")
    rotation = next(
        (s["rotation"] for s in video.get("side_data_list", []) if "rotation" in s), 0
    )
    if rotation % 90:
        raise Unsupported("Use a right-angle video orientation.")
    if rotation % 180:
        size = size[::-1]
    report(5, int(video["nb_frames"]))
    layer = src.parent / "layer.png"
    overlay(size, intensity, scale).save(layer)
    output = dest.with_suffix(".mp4")
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-progress",
            src.parent / "progress.txt",
            "-v",
            "error",
            "-xerror",
            "-threads",
            "2",
            "-protocol_whitelist",
            "file",
            "-f",
            "mov",
            "-i",
            src,
            "-i",
            layer,
            "-filter_complex_threads",
            "1",
            "-filter_complex",
            "[0:v:0][1:v]overlay=repeatlast=1[v]",
            "-map",
            "[v]",
            "-map",
            "0:a:0?",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-c:v",
            "libx264",
            "-crf",
            "18",
            "-preset",
            "fast",
            "-threads",
            "2",
            "-pix_fmt",
            "yuv420p",
            "-fps_mode",
            "passthrough",
            "-c:a",
            "copy" if audio and audio["codec_name"] == "aac" else "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            "-fs",
            str(limit),
            output,
        ],
        check=True,
        timeout=600,
        stderr=subprocess.DEVNULL,
    )
    result, sound = probe(output)
    if (
        (result["width"], result["height"]) != size
        or result["nb_frames"] != video["nb_frames"]
        or abs(float(result["duration"]) - float(video["duration"])) > 0.1
        or any(s.get("rotation") for s in result.get("side_data_list", []))
        or bool(sound) != bool(audio)
        or output.stat().st_size >= limit
    ):
        raise Unsupported(
            "Export exceeded its size limit or changed timing or orientation."
        )
    return "mp4", size
