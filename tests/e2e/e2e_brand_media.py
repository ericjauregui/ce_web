import json
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZipFile

from PIL import Image
from tests.e2e.common import BaseE2ETest


class BrandingTests(BaseE2ETest):
    def test_single_mobile_export(self):
        page = self.page
        page.set_viewport_size({"width": 375, "height": 667})
        page.add_init_script(
            """(() => {
            Object.defineProperty(navigator, 'userAgent', {value: 'Desktop'});
            Object.defineProperty(navigator, 'canShare', {value: () => true});
            Object.defineProperty(navigator, 'share', {value: async ({files}) => {
                window.sharedName = files[0].name;
            }});
        })()"""
        )
        self.goto("/tools/brand-media")
        self.assertEqual(page.locator("summary").inner_text(), "Add to Home Screen")
        self.assertNotIn("Temporary files expire", page.locator("body").inner_text())
        for kind in ("image", "video"):
            self.assertEqual(
                int(page.locator("body").get_attribute("data-" + kind)), 1024**3
            )
            for length, expected in [(1024**3, 201), (1024**3 + 1, 413)]:
                response = self.context.request.post(
                    self.base_url + "/api/brand-media/jobs",
                    data={
                        "name": "boundary",
                        "bytes": length,
                        "video": kind == "video",
                        "intensity": 1,
                        "scale": 1,
                    },
                )
                self.assertEqual(response.status, expected)
                if expected == 201:
                    self.context.request.delete(
                        self.base_url + "/api/brand-media/jobs",
                        headers={"X-Job": response.json()["key"]},
                    )
        with tempfile.TemporaryDirectory() as folder:
            sample = Path(folder) / "ring.png"
            Image.new("RGB", (540, 960), "#746459").save(sample)
            page.locator("#files").set_input_files(sample)
            self.assertGreaterEqual(
                page.locator("#run.nudge").evaluate(
                    "el => parseFloat(getComputedStyle(el).animationDelay)"
                ),
                0.5,
            )
            page.locator("#run").click()
            download = page.locator("#actions a")
            download.wait_for()
            self.assertEqual(page.locator("#share, .row-share").count(), 0)
            self.assertEqual(page.locator("#actions a.nudge").count(), 1)
            self.assertFalse(page.locator("#zip").is_visible())
            self.assertTrue(
                page.evaluate(
                    """() => {
                const box = document.querySelector('#actions').getBoundingClientRect();
                return box.bottom + scrollY <= innerHeight &&
                    box.bottom <= document.querySelector('#frame').getBoundingClientRect().top &&
                    document.documentElement.scrollWidth <= innerWidth;
            }"""
                )
            )
            with page.expect_download() as saved:
                download.click()
            page.locator('#actions a[data-progress="100%"]').wait_for()
            self.assertEqual(saved.value.suggested_filename, "ring_branded.png")
            with Image.open(saved.value.path()) as out:
                self.assertEqual(out.size, (540, 960))
            page.evaluate("window.scrollTo(0,0)")

    def test_phone_save_sheet(self):
        page = self.page
        page.set_viewport_size({"width": 375, "height": 667})
        page.add_init_script(
            """(() => {
                Object.defineProperty(navigator, 'userAgent', {value: location.search.slice(1)});
                Object.defineProperty(navigator, 'canShare', {value: () => true});
                Object.defineProperty(navigator, 'share', {value: async ({files}) => {
                    window.sharedName = files[0].name;
                }});
            })()"""
        )
        with tempfile.TemporaryDirectory() as folder:
            sample = Path(folder) / "ring.png"
            Image.new("RGB", (360, 640), "white").save(sample)
            for phone in ("iPhone", "Android"):
                self.goto("/tools/brand-media?" + phone)
                page.locator("#files").set_input_files(sample)
                page.locator("#run").click()
                page.locator("#save-help").wait_for()
                self.assertEqual(page.locator("#actions > *").count(), 1)
                delay = page.locator("#actions a").evaluate(
                    "el => parseFloat(getComputedStyle(el).animationDelay)"
                )
                self.assertGreaterEqual(delay, 0.5)
                page.locator("#actions a").click()
                self.assertEqual(page.evaluate("window.sharedName"), "ring_branded.png")
                with page.expect_download() as saved:
                    page.locator("#direct-file").click()
                self.assertEqual(saved.value.suggested_filename, "ring_branded.png")

    def test_phone_photo_row_download_and_scroll_hint(self):
        page = self.page
        page.set_viewport_size({"width": 390, "height": 844})
        self.goto("/tools/brand-media")
        hint = page.locator("#more-files")
        self.assertFalse(hint.is_visible())
        with tempfile.TemporaryDirectory() as folder:
            paths = [Path(folder) / f"phone-{index}.jpeg" for index in range(5)]
            Image.new("RGB", (8064, 6048), "white").save(paths[0], exif=orientation())
            Image.new("RGB", (480, 640), "white").save(
                paths[1],
                format="MPO",
                save_all=True,
                append_images=[Image.new("RGB", (120, 160), "gray")],
            )
            Image.new("RGB", (12000, 6000), "white").save(paths[2])
            for path in paths[3:]:
                Image.new("RGB", (360, 640), "white").save(path)
            page.locator("#files").set_input_files(paths)
            hint.wait_for()
            self.assertFalse(page.locator("#list .primary").first.is_visible())
            page.locator("#run").click()
            page.wait_for_function(
                "document.querySelectorAll('#list [data-state=ready]').length === 5"
            )
            self.assertEqual(page.locator("#list .row-share").count(), 0)
            self.assertEqual(page.locator('#list progress[value="100"]').count(), 5)
            self.assertEqual(page.locator("#list .primary.nudge").count(), 5)
            for index, size in [(1, (480, 640)), (2, (12000, 6000)), (0, (6048, 8064))]:
                with page.expect_download() as saved:
                    page.locator("#list .primary").nth(index).click()
                self.assertEqual(
                    saved.value.suggested_filename, f"phone-{index}_branded.jpg"
                )
                with Image.open(saved.value.path()) as out:
                    self.assertEqual(out.size, size)
                self.assertEqual(page.locator("#title").inner_text(), paths[0].name)
            page.locator("#list").evaluate("el => el.scrollTop = el.scrollHeight")
            hint.wait_for(state="hidden")
            page.locator("#list").evaluate("el => el.scrollTop = 0")
            hint.wait_for()
            page.locator("#clear").click()
            hint.wait_for(state="hidden")

    def test_mixed_mobile_batch(self):
        page = self.page
        page.set_viewport_size({"width": 390, "height": 844})
        response = self.goto("/tools/brand-media")
        self.assertIn("no-store", response.headers["cache-control"])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sizes = {
                "portrait.png": (1080, 1920),
                "square.png": (1080, 1080),
                "wide.png": (1920, 1080),
                "odd.webp": (401, 503),
                "tiny.png": (128, 96),
                "large.png": (3840, 2160),
            }
            for name, size in sizes.items():
                image = Image.new("RGBA", size, "white")
                image.putpixel((0, 0), (0, 0, 0, 0))
                image.save(root / name, lossless=True)
            Image.new("RGB", (640, 480), "white").save(
                root / "turn.jpg", exif=orientation()
            )
            (root / "broken.png").write_bytes(b"invalid")
            cmd = [
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=white:s=640x360:r=24:d=1",
            ]
            subprocess.run(cmd + ["-c:v", "libx264", root / "silent.mp4"], check=True)
            subprocess.run(
                cmd
                + [
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=duration=1",
                    "-c:a",
                    "pcm_s16le",
                    "-c:v",
                    "libx264",
                    root / "base.mov",
                ],
                check=True,
            )
            modern = b"display_rotation" in subprocess.check_output(
                ["ffmpeg", "-hide_banner", "-h", "full"], stderr=subprocess.DEVNULL
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-loglevel",
                    "error",
                    *(["-display_rotation", "90"] if modern else []),
                    "-i",
                    root / "base.mov",
                    "-c",
                    "copy",
                    *([] if modern else ["-metadata:s:v:0", "rotate=90"]),
                    root / "turned.mov",
                ],
                check=True,
            )
            (root / "base.mov").unlink()
            page.locator("#files").set_input_files(sorted(root.iterdir()))
            page.locator("#run").click()
            page.wait_for_function(
                "document.querySelectorAll('[data-state=ready]').length === 9"
            )
            page.locator("[data-state=failed] button", has_text="Retry").wait_for()
            self.assertTrue(
                page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            )
            page.get_by_text("portrait.png", exact=True).first.click()
            page.locator("#compare").click()
            page.locator("#compare").click()
            with page.expect_download() as download:
                page.locator("#zip").click()
            with ZipFile(download.value.path()) as archive:
                self.assertEqual(len(archive.namelist()), 9)
                archive.extractall(root)
            sizes["turn.jpg"] = (480, 640)
            for name, size in sizes.items():
                src = Path(name)
                with Image.open(root / (src.stem + "_branded" + src.suffix)) as out:
                    self.assertEqual(out.size, size)
                    if name != "turn.jpg":
                        self.assertEqual(out.getpixel((0, 0))[3], 0)
                        self.assertEqual(out.getpixel((1, 1))[0], 255)
                        self.assertLess(out.getpixel((1, size[1] - 1))[0], 110)
            for name, size in [("silent", (640, 360)), ("turned", (360, 640))]:
                streams = json.loads(
                    subprocess.check_output(
                        [
                            "ffprobe",
                            "-v",
                            "error",
                            "-show_streams",
                            "-of",
                            "json",
                            root / (name + "_branded.mp4"),
                        ]
                    )
                )["streams"]
                video = streams[0]
                self.assertEqual((video["width"], video["height"]), size)
                self.assertEqual(video["nb_frames"], "24")
                self.assertEqual(
                    [s["codec_name"] for s in streams],
                    ["h264"] + (["aac"] if name == "turned" else []),
                )
            self.assertFalse(self.page_errors)


def orientation():
    exif = Image.Exif()
    exif[274] = 6
    return exif
