"""Single-process, bounded media spool for the studio container."""
import os
import secrets
import shutil
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from flask import Blueprint, Flask, Response, abort, render_template, request, send_file
from werkzeug.utils import secure_filename
from zipstream import ZipStream

from domains.brand_render import Unsupported, movie, photo
from domains.rate_limiting import client_address

studio = Blueprint("studio", __name__)
API = "/api/brand-media/jobs"
MIB = 1024**2


def setting(key, default):
    return max(1, int(os.getenv("BRAND_" + key, default)))


IMAGE = setting("IMAGE_MIB", 1024) * MIB
VIDEO = setting("VIDEO_MIB", 1024) * MIB
BATCH = setting("BATCH", 50)
TTL = min(86400, setting("TTL_SECONDS", 86400))
CAPACITY = setting("SPOOL_MIB", 12288) * MIB
CHUNK = 4 * MIB
WORKERS = min(4, setting("WORKERS", 4))
VIDEO_SLOTS = min(WORKERS, setting("VIDEOS_PER_IP", 3))
pool = ThreadPoolExecutor(max_workers=WORKERS)
lock = threading.RLock()
history = deque()
jobs = {}
spool = None


@dataclass
class Job:
    path: Path
    owner: str
    stem: str
    video: bool
    length: int
    intensity: int
    scale: int
    expires: float
    state: str = "uploading"
    result: dict = field(default_factory=dict)
    busy: bool = False
    cancelled: bool = False
    percent: int = 0
    frames: int = 0

    def report(self, percent, frames=0):
        with lock:
            self.percent = percent
            self.frames = frames

    def progress(self):
        if self.state == "ready":
            return 100
        if self.frames and self.state == "processing":
            # FFmpeg appends a record every half second. Read only the tail
            # and ignore an incomplete line or a file still being created.
            try:
                with (self.path / "progress.txt").open("rb") as stream:
                    stream.seek(max(0, stream.seek(0, 2) - 2048))
                    for line in stream.read().split(b"\n")[:-1]:
                        if line.startswith(b"frame=") and line[6:].isdigit():
                            value = 5 + 94 * int(line[6:]) // self.frames
                            self.percent = max(self.percent, min(99, value))
            except OSError:
                pass
        return self.percent

    @property
    def reservation(self):
        if self.state == "ready":
            return self.result["bytes"]
        return (
            0
            if self.state == "failed"
            else self.length + (VIDEO if self.video else 768 * MIB)
        )

    def remove(self):
        self.cancelled = True
        if not self.busy:
            shutil.rmtree(self.path, ignore_errors=True)


def sweep():
    now = time.monotonic()
    while history and history[0][0] <= now - 86400:
        history.popleft()
    for key, job in list(jobs.items()):
        if job.expires <= now or job.cancelled:
            job.remove()
            if not job.busy:
                del jobs[key]


def janitor():
    while True:
        time.sleep(5)
        with lock:
            sweep()


def process(job):
    with lock:
        if job.cancelled:
            return
        job.busy = True
        job.state = "processing"
    src = job.path / "source"
    output = job.path / "export"
    try:
        args = (src, output, job.intensity, job.scale)
        if job.video:
            ext, size = movie(*args, VIDEO, report=job.report)
        else:
            ext, size = photo(*args, report=job.report)
        file = output.with_suffix("." + ext)
        result = dict(
            name=job.stem + "_branded." + ext, size=size, bytes=file.stat().st_size
        )
    except Exception as exc:
        result = dict(
            error=str(exc)
            if isinstance(exc, Unsupported)
            else "Cannot decode or finish this file. Check the format and try again."
        )
        shutil.rmtree(job.path, ignore_errors=True)
    finally:
        src.unlink(missing_ok=True)
        (job.path / "layer.png").unlink(missing_ok=True)
        (job.path / "progress.txt").unlink(missing_ok=True)
    with lock:
        job.busy = False
        job.result = result
        job.state = "failed" if "error" in result else "ready"
        sweep()


@studio.after_request
def private(response):
    response.headers.update(
        {
            "Cache-Control": "private, no-store",
            "X-Robots-Tag": "noindex",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        }
    )
    return response


@studio.before_request
def same_site():
    if (
        request.headers.get("Sec-Fetch-Site") == "cross-site"
        and request.method != "GET"
    ):
        abort(403)
    if request.method == "PUT":
        request.max_content_length = CHUNK


@studio.get("/tools/brand-media")
def page():
    return render_template(
        "brand_media.html",
        batch=BATCH,
        image=IMAGE,
        video=VIDEO,
        chunk=CHUNK,
        workers=WORKERS,
        videos=VIDEO_SLOTS,
    )


@studio.post(API)
def start():
    global spool
    data = request.get_json()
    if not isinstance(data, dict):
        abort(400)
    length = data.get("bytes")
    video = data.get("video") is True
    if (
        not isinstance(length, int)
        or isinstance(length, bool)
        or not 0 < length <= (VIDEO if video else IMAGE)
    ):
        return {"error": "Empty file or upload size limit exceeded."}, 413
    if any(
        not isinstance(data.get(k), int)
        or isinstance(data[k], bool)
        or data[k] not in range(3)
        for k in ("scale", "intensity")
    ):
        abort(400)
    name = secure_filename(str(data.get("name", "")))
    owner = client_address()
    now = time.monotonic()
    with lock:
        sweep()
        times = [t for t, ip in history if ip == owner]
        if (
            len(times) >= setting("DAY", 500)
            or sum(t > now - 3600 for t in times) >= setting("HOUR", 100)
            or len(history) >= setting("GLOBAL_DAY", 5000)
        ):
            return {"error": "Upload allowance reached. Try again later."}, 429
        active = [j for j in jobs.values() if j.state not in ("ready", "failed")]
        if len(active) >= setting("QUEUE", 50) or (
            video and sum(j.video and j.owner == owner for j in active) >= VIDEO_SLOTS
        ):
            return {"error": "Processing queue is full. Retry shortly."}, 429
        if spool is None:
            spool = tempfile.TemporaryDirectory(prefix="ce-studio-")
            threading.Thread(target=janitor, daemon=True).start()
        key = secrets.token_urlsafe(32)
        job = Job(
            Path(spool.name) / key,
            owner,
            Path(name).stem[:120] or "media",
            video,
            length,
            data["intensity"],
            data["scale"],
            now + min(1800, TTL),
        )
        if sum(j.reservation for j in jobs.values()) + job.reservation > CAPACITY:
            return {
                "error": "Temporary storage is full. Clear completed exports and retry."
            }, 503
        job.path.mkdir(mode=0o700)
        (job.path / "source").touch()
        history.append((now, owner))
        jobs[key] = job
        return {"key": key}, 201


def lookup(key):
    job = jobs.get(key)
    if not job or job.cancelled or job.expires <= time.monotonic():
        abort(404)
    return job


@studio.put(API)
def upload():
    with lock:
        job = lookup(request.headers.get("X-Job"))
        path = job.path / "source"
        if job.state != "uploading" or job.busy:
            abort(409)
        offset = path.stat().st_size
        expected = min(CHUNK, job.length - offset)
        if (
            request.headers.get("X-Offset") != str(offset)
            or request.content_length != expected
        ):
            abort(400)
        job.busy = True
    try:
        block = request.get_data(cache=False)
        if len(block) != expected:
            abort(400)
        with path.open("ab") as output:
            output.write(block)
        with lock:
            if not job.cancelled and offset + expected == job.length:
                job.state = "queued"
                job.expires = time.monotonic() + TTL
                job.busy = False
                pool.submit(process, job)
            return {"state": job.state}
    finally:
        with lock:
            if job.state == "uploading":
                job.busy = False
                if job.cancelled:
                    job.remove()


@studio.route(API, methods=["GET", "DELETE"])
def status():
    with lock:
        job = lookup(request.headers.get("X-Job"))
        if request.method == "DELETE":
            job.remove()
            sweep()
            return "", 204
        return {"state": job.state, "progress": job.progress(), **job.result}


def ready(key):
    job = lookup(key)
    if job.state != "ready":
        abort(409)
    name = job.result["name"]
    return job.path / ("export" + Path(name).suffix), name


@studio.route(API + "/file", methods=["GET", "POST"])
def download():
    # Row forms stream directly to the browser without buffering a second
    # video in memory or putting the job key in the URL.
    key = (
        request.form.get("key")
        if request.method == "POST"
        else request.headers.get("X-Job")
    )
    with lock:
        path, name = ready(key)
        return send_file(path, download_name=name, as_attachment=True, etag=False)


@studio.post(API + "/zip")
def bundle():
    keys = request.form.getlist("key")
    if not 1 <= len(keys) <= BATCH or len(set(keys)) != len(keys):
        abort(400)
    archive = ZipStream(sized=True)
    names = set()
    with lock:
        for key in keys:
            path, name = ready(key)
            if name.lower() in names:
                name = f"{len(names)}_{name}"
                while name.lower() in names:
                    name = "_" + name
            names.add(name.lower())
            archive.add_path(str(path), arcname=name)
    return Response(
        archive,
        mimetype="application/zip",
        headers={
            "Content-Disposition": "attachment; filename=California-Earrings.zip",
            "Content-Length": str(len(archive)),
        },
    )


def create_app():
    # Only the dedicated single-worker container owns this spool. A Gunicorn
    # worker restart invalidates every key, so remove any abandoned workspaces.
    if os.getenv("BRAND_STUDIO") == "1":
        for stale in Path(tempfile.gettempdir()).glob("ce-studio-*"):
            if stale.is_dir() and not stale.is_symlink():
                shutil.rmtree(stale, ignore_errors=True)
    app = Flask(__name__, template_folder="../templates", static_folder=None)
    app.config.update(
        RATE_LIMIT_TRUST_PROXY=os.getenv("STOREFRONT_PROXY") == "cloudflare",
        MAX_CONTENT_LENGTH=128 * 1024,
    )
    app.register_blueprint(studio)
    app.add_url_rule("/_health", view_func=lambda: "ok")
    return app
