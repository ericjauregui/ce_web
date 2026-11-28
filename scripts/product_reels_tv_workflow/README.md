# California Earrings product reels TV workflow

Create an offline 1080 × 1920 portrait MP4 with a 120-pixel branded footer. The product area keeps the entire image visible with black padding. The program uses Python's standard library and FFmpeg; it does not upload footage or need an internet connection after installation.

## Setup

Install Python 3 and an FFmpeg build with `ffprobe`, the `libx264` and AAC encoders, and the `loudnorm` and `adenorm` filters. Verify `python3 --version`, `ffmpeg -version`, and `ffprobe -version` in a new terminal.

- **macOS:** install [Homebrew](https://brew.sh/) if needed, then run `brew install ffmpeg`.
- **Windows:** install an FFmpeg build from [ffmpeg.org](https://ffmpeg.org/download.html) and add its `bin` folder to PATH. Install Python from [python.org](https://www.python.org/downloads/) and enable the PATH option. Use `py` instead of `python3` in the commands below.

## Make a loop

1. The default input is `static/reels/`; add MP4 files directly to that folder. Files with `.mp4` in any letter case are included. Source files are never changed. The output path is excluded from input discovery.
2. From the repository root, run:

   ```sh
   python3 scripts/product_reels_tv_workflow/build_loop.py
   ```

3. Find the result at `scripts/product_reels_tv_workflow/output/california_earrings_tv.mp4`. The program reports the order, clip count, duration, and full output path. A corrupted or unprocessable file is reported and skipped; check warnings before using the result.

The program shuffles clips on each run. An order can happen to repeat; use `--seed 42` to reproduce a particular order for the same input filenames. Existing output is replaced only after successful processing. Allow enough free disk space for encoded temporary clips plus the final video. Very long or numerous clips can take considerable time; each is fully decoded for validation before encoding. No video is held entirely in memory.

Use different paths or settings if needed:

```sh
python3 scripts/product_reels_tv_workflow/build_loop.py \
  --input static/reels \
  --output scripts/product_reels_tv_workflow/output/california_earrings_tv.mp4 \
  --logo static/assets/ce_logo_full.png \
  --seed 42 --resolution 1080x1920 --footer-height 120 \
  --audio-target -16 --preset medium --crf 21
```

The logo defaults to the official transparent repository image `static/assets/ce_logo_full.png`. To update branding, pass `--logo` with the path to a transparent PNG. The website address is a bundled transparent image (`website.png`); replace that image if the address changes. Use a light or gold logo suitable for black. The footer scales to the requested height. Resolution dimensions and footer height must be even. The default audio target is -16 LUFS; loudnorm is applied per clip, with silent audio inserted when no audio stream exists. Short or silent clips cannot always achieve the target. Encoding uses H.264 yuv420p, 30 fps and stereo AAC, then stream-copies the clips into the final MP4; small AAC frame-boundary padding may remain between clips.

## USB and TV checklist

- Check the TV manual for supported USB filesystems, H.264/AAC profiles, file sizes, and portrait support. Format a spare drive accordingly; exFAT handles files over 4 GB but some TVs only support FAT32, which does not. Formatting erases the drive.
- Copy the MP4 to the drive, safely eject it, and connect it directly to the TV. Open it using the TV's USB media player.
- Mount the TV in the intended orientation and play the file. Confirm the footer is at the bottom, the jewelry is upright and undistorted, the full frame is visible, and the logo and website are readable from the intended viewing distance. Some televisions rotate their interface but do not rotate USB video: test the actual player and its orientation setting.
- Raise the TV volume and confirm audio on multiple clips, including clip joins. Choose **Repeat One** (or equivalent), watch at least one complete loop and its restart, and confirm it continues with the network disconnected. TV repeat and autoplay behavior vary; the MP4 cannot enable those settings itself.

## Troubleshooting

- **Missing FFmpeg, ffprobe, filters or encoder:** install a complete FFmpeg build and reopen the terminal. Ensure both executables are on PATH. Builds without `libx264`, AAC, `loudnorm` or `adenorm` cannot run this tool.
- **Skipped clip:** inspect the warning and open the original in a player. Try exporting a fresh MP4 using a supported video/audio codec. A clip with no audio is supported; a damaged audio track may need repair.
- **Missing audio:** confirm the original has audio, the clip wasn't skipped, and the TV isn't muted or routing sound elsewhere. Check the actual TV supports AAC audio in MP4.
- **Sideways video:** verify the source is upright in a player and inspect the TV's physical orientation and USB player settings. FFmpeg normally applies source rotation metadata automatically, but some devices ignore portrait video orientation.
- **USB cannot play the file:** confirm the TV's supported filesystem, maximum file size and MP4/H.264/AAC support. Try another drive and a shorter sample.

## Repeatable synthetic sample

This local end-to-end check produces two synthetic clips, one with audio and one silent, plus a broken file. It never sends email or uses real customer footage:

```sh
mkdir -p /tmp/ce-tv-example
ffmpeg -y -f lavfi -i 'testsrc2=size=640x360:rate=24:duration=2' -f lavfi -i 'sine=frequency=440:sample_rate=48000:duration=2' -c:v libx264 -pix_fmt yuv420p -c:a aac /tmp/ce-tv-example/landscape.mp4
ffmpeg -y -f lavfi -i 'testsrc2=size=360x640:rate=25:duration=2' -c:v libx264 -pix_fmt yuv420p /tmp/ce-tv-example/portrait_silent.mp4
printf 'broken video' > /tmp/ce-tv-example/corrupt.mp4
python3 scripts/product_reels_tv_workflow/build_loop.py --input /tmp/ce-tv-example --output scripts/product_reels_tv_workflow/output/sample.mp4 --seed 42 --preset ultrafast
ffprobe -v error -show_streams -show_format scripts/product_reels_tv_workflow/output/sample.mp4
ffmpeg -v warning -i scripts/product_reels_tv_workflow/output/sample.mp4 -f null -
```

The example expects two clips and a warning for the broken file. Inspect the output visually and listen around the join. The commands use macOS/Linux shell syntax; on Windows, use equivalent shell commands and paths.

The default build requires the reels in `protected_reels.json` marked `always_include_in_tv`, and keeps their positions randomized. If any required reel is missing or cannot be processed, the build stops before replacing the output. For a custom input folder, pass `--protected-reels` to apply the same list. The list identifies existing R2 objects by prefix and filename until their canonical TikTok IDs are verified.

Run the live incremental TikTok import from the repository root with
`uv run python scripts/product_reels_tv_workflow/sync_tiktok.py`. It scans the
latest 10 entries and attempts up to two downloads per run by default. Set
`--scan` and `--downloads` to any positive batch sizes. Use `--backfill` to omit
the scan count limit. Run only one import at a time.
It uses public requests without account cookies, with five seconds between
extractor requests and a 15-second pause before each download. A failed individual TikTok post is logged and skipped for that run.
A profile scan failure, rate limit, or access challenge stops the run.
A resume retries the skipped IDs while skipping verified R2 objects. R2 credentials from the repo's `.env` are sent only to R2.

New MP4s use `website_reels/<post-id>.mp4`, posters use
`website_reels/posters/<post-id>.jpg`, and metadata uses
`website_reels/metadata/<post-id>.json`. The import verifies the protected
objects before requesting TikTok. This command is an incremental import, not
a full-year reconciliation or website manifest publisher.

Two GitHub Actions workflows are available for manual dispatch after merging the
workflow files to the default branch:

- **Import California Earrings reels** runs the bounded TikTok import on a GitHub
  hosted runner and stores the new files in private R2.
- **Build California Earrings TV loop** reads the MP4s directly from private
  R2, enforces the protected list, and returns the portrait build as a GitHub
  Actions artifact. The optional seed reproduces the shuffle for the same inputs.

Both use repository secrets `CLOUDFLARE_R2_CE_REELS_ACCESS_KEY` and
`CLOUDFLARE_R2_CE_REELS_SECRET`. Neither workflow has a recurring trigger.

For a historical pass, run `sync_tiktok.py --backfill`. It enumerates the public
profile and reports the next pending post ID when its download budget is reached.
Re-run the same command to skip posts already checked against R2.
Backfill does not prove TikTok exposed every post. The legacy website eligibility
policy is described below.

The import action can publish the website manifest using `publish_website` and
the `REELS_MEDIA_BASE_URL` Actions variable. Set the website's
`REELS_WEBSITE_MANIFEST_URL` to the HTTPS manifest URL on that same origin.
Route only the public media objects and stable manifest on that origin. Keep
TV builds, metadata, and historical snapshots behind authenticated access.
Unconfigured sites render local reels. A temporary manifest failure preserves
the last good result in the running server process, or uses local reels on cold start.

### Public media origin

The current deployment uses `https://ce-media.eric-jauregui.workers.dev`.
Use that origin in the variables below until the site's Cloudflare DNS zone
is available to the Worker account. The branded hostname steps are optional.

1. In Cloudflare **Workers & Pages**, create a Worker and deploy the contents
   of `media_worker.mjs`. Add an **R2 bucket** binding named `REELS_BUCKET`
   pointing to `ce-assets`. Keep the bucket's own public access disabled.
2. In the Worker's **Domains** settings, add the custom domain
   `media.californiaearrings.com`. The domain's DNS zone must be in the
   same Cloudflare account.
3. Set `REELS_MEDIA_BASE_URL=https://media.californiaearrings.com` in the
   local `.env` and run
   `uv run python scripts/product_reels_tv_workflow/publish_manifest.py`.
   The publisher checks that a public MP4 returns HTTP 206 and that a
   referenced poster is reachable before writing the stable manifest.
4. Set the website deployment's environment variable
   `REELS_WEBSITE_MANIFEST_URL=https://media.californiaearrings.com/website_reels/manifests/website.json`
   and restart the site. Check that a reel plays and seeks. Request a
   known TV build through the media domain and verify it returns 404.

Direct-child MP4s in `website_reels/`, its JPG posters, and the stable JSON
manifest are publicly reachable through this Worker. The manifest controls
which reels appear on the site. Keep private video files outside those
public media paths.

The TV action can curate with OpenAI Decisions when its repository secret
`OPENAI_API_KEY` is configured. It writes a versioned TV MP4 to private R2
and includes a build report for curated runs. The website import never uses this key.

The R2 TV build scans the full `website_reels/` library, regardless of the
website manifest's age cutoff. It classifies each candidate once for all three
mixes when curation is enabled. It reuses classifications from private R2
at `tv_reels/metadata/classification-v1.json` when the source ETag matches.
Curated builds with `--upload` save new classifications there. A fully cached
build downloads only reels selected for the mixes.
A source reel can appear in only one mix per batch. Identical R2 object ETags
are deduplicated across filenames, preferring the protected filename.
The three mixes collectively
include every required reel exactly once. Required
reels are distributed by duration. Curated mixes target 50% earring closeups
and trays, 30% showroom, booth, and trade-show footage, and 20% speaking by
runtime. Protected clips count toward their category's target. Clips outside
these categories are included when protected and reduce the time available
for the three targets. The selector prefers older-male speaking clips within
the speaking group. Run `build_r2_tv.py --curate --target-minutes 20` under
`uv run python` to build locally. Add `--upload` to publish to private R2.

Each MP4 is capped at 1,000,000,000 bytes. Oversized renders are re-encoded
and checked before upload. The three files and their playlist report share
one date folder, `tv_reels/YYYY-MM-DD/`, in R2. The date uses Pacific time.
Standard builds use `showroom_reel_mix_X_YYYY-MM-DD.mp4`. To build with
event artwork, pass `--trade-show jis_spring --event-logo /path/to/logo.png`.
Use `jis_fall` or `jck_summer` for the other shows. The supplied artwork
replaces the standard logo and the website remains in the footer. Event
files use `trade_show_<event>_mix_X_YYYY-MM-DD.mp4`. Uploads stop if the
same build name already exists on that date.

The import action exposes a read-only dry run and historical scan controls.
It attaches a JSON report with enumerated IDs, protected count, results,
uploaded bytes, and the next pending post ID when it reaches the batch limit.
The report explicitly records that profile coverage has not been proven.

To roll back website delivery immediately, unset `REELS_WEBSITE_MANIFEST_URL`
and restart the website service. To restore a prior R2 manifest, retrieve its
snapshot from `website_reels/manifests/history/`, verify that its referenced
objects still exist, then replace `website_reels/manifests/website.json` with
that snapshot through the authenticated S3 API.

The 61 legacy files in `legacy_reels.json` are archived for website eligibility
based on the owner's confirmation that they predate the window. All 17
protected entries remain eligible. Other files without verified date metadata
are excluded from new website manifests. TV still draws from the full library.
No canonical TikTok IDs were assigned to those legacy filenames.

Live backfill checkpoints completed imports by their numeric MP4 key and
out-of-window results under `website_reels/checkpoints/outside-window/`.
Re-running the same scan skips those IDs, even when the profile order changes.
The report's `next_pending_id` identifies where the download budget ran out.
Keep checkpoint paths private alongside import metadata.

To inspect website eligibility locally without a public media domain or an R2
write, run `uv run python scripts/product_reels_tv_workflow/publish_manifest.py --preview /tmp/ce-reels-preview.json`.
The preview reports eligible objects, protected entries, archived legacy count,
and any remaining objects with unknown dates. Protected legacy clips can use
their existing local posters while their video plays from R2.

To continue a historical batch without fetching the profile listing again,
pass `--resume-from-report /path/to/previous.json --report /path/to/next.json`.
Existing video objects and verified age checkpoints are skipped by ID. An
audio-only response is reported as an acquisition gap and excluded from an MP4
batch. Start a fresh listing to recheck posts that exposed no video format.

The downloader selects formats that include video and verifies a real video
stream before import. An accompanying audio stream is permitted for a
split-stream video, but an audio-only post has no MP4 to import.

The R2 TV builds encode the finished portrait canvas 90° clockwise into
1920 × 1080 pixels for a screen mounted with its original bottom edge facing
right. The footer is on the left in a normal landscape player and at the
bottom on the mounted TV. Standalone builds can use `--tv-bottom-right`
for the same output.

### Full production media delivery

Stage all catalog originals with `uv run python scripts/product_reels_tv_workflow/stage_catalog_media.py`.
Use `uv run --with pillow python scripts/product_reels_tv_workflow/stage_reel_posters.py`
to backfill missing poster sources. Both scripts skip previously staged objects.
Rerun catalog staging before deploying whenever product image bytes change.
If originals are stored outside the checkout, pass `--source-root /path/to/static`
with the same asset directory layout. Keep the responsive manifest in the app:
it provides source fingerprints and widths when originals are absent.
Order emails and PDFs use the same Cloudflare catalog origin for thumbnails.
The checkout no longer bundles catalog originals or reel videos. For local
website development, use the public media environment variables below.
For offline TV builds, supply a local media directory with `--input`.

Deploy `wrangler.toml` with an account credential authorized to edit Workers
and attach a domain in the California Earrings zone. The Worker uses the
private R2 bucket and the Cloudflare Images binding. It caches a bounded set
of WebP widths for fingerprinted catalog images and reel posters. The R2
bucket itself stays private.

After the media domain is live, verify a product WebP variant, a reel poster,
and an MP4 byte-range request. Run `publish_manifest.py` with
`REELS_MEDIA_BASE_URL=https://media.californiaearrings.com`. In the web service
set `CATALOG_MEDIA_BASE_URL=https://media.californiaearrings.com` and
`REELS_WEBSITE_MANIFEST_URL=https://media.californiaearrings.com/website_reels/manifests/website.json`.

Storefront backgrounds use the same media origin on Render. Run
`uv run python scripts/product_reels_tv_workflow/stage_site_backgrounds.py`
before releasing changes to a homepage crop or a trade-show background.
The staging command verifies the original bytes in R2. Set
`SITE_IMAGE_MEDIA_BASE_URL` to a media origin for a local preview, or to an
empty value on Render to use the bundled fallback.
To roll back to bundled media, deploy a prior release that includes those
files and unset the two media variables. Existing website eligibility rules
still apply to the public reel feed.

### Scheduled Cloudflare import

`wrangler.sync.toml` defines the private `ce-reels-sync` Worker and
its job container. It runs at 11:00 UTC on the first day of each month.
The separate `ce-media` Worker continues to serve public media.

The container uses the pinned yt-dlp dependency with the existing request
pacing and FFmpeg validation. Production allows 60 minutes for acquisition and
3.5 minutes for manifest publication. The scheduled Worker starts the container,
which can finish after the cron invocation returns. The first successful run
scans the full profile to establish a checkpoint. Later runs start with the
first 30 entries and expand the window until they find three descending post
IDs in the previous published checkpoint, beyond the first few entries where
pinned posts may appear. They fall back to a full scan if overlap is missing.
A post with a confirmed missing video format is recorded and skipped. Request
failures and incomplete scans or imports leave the public manifest in place.
Each run reaching audit finalization writes a private audit under
`website_reels/audits/`. Only a verified publication advances the checkpoint.

After verified publication and a cache grace period, the sync deletes dated
source videos older than 365 days, their posters, and their live inventory
metadata. Those shared source videos also leave the input pool for future TV
builds. Protected reels and reels still referenced by the current manifest are
excluded. Private retirement records let interrupted deletes resume and prevent
reacquisition. The cleanup script previews by default. Use
`prune_expired_reels.py --apply` for an authorized cleanup against the current
published manifest.

Cloudflare Containers requires Workers Paid. Cloudflare Workers Builds can
build the image from Git without local Docker. Connect the repository to the
separate `ce-reels-sync` Worker with production branch `main`, root directory
`scripts/product_reels_tv_workflow`, and deploy command
`npx wrangler@4.168.0 deploy --config wrangler.sync.toml`.
Set the two existing R2 S3 credentials as runtime Worker secrets, scoped to
`ce-assets`. Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, and `SMTP_PASS` as
runtime Worker secrets from the existing SMTP relay. The container sends
failure alerts to `REELS_ALERT_EMAIL` using TLS. Worker failures before the
Python process starts are visible in Cloudflare Observability.
The media Worker's `wrangler.toml` is a separate deployment.
