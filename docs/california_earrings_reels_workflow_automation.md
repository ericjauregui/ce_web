# California Earrings — 365-Day TikTok Archive, R2 Website Reels & AI-Curated TV Compilation

**Agent handoff · revised November 24, 2026 · Status: specification, not deployed**  
**Repo:** existing `californiaearrings.com` website repo (inspect implementation before changes)  
**TikTok:** `@californiaearrings` (verify actual canonical URL and authorized account access)  
**Sync:** monthly + manual GitHub Actions run  
**Website:** all eligible reels, shuffled afresh on each page load; no popularity cap, no AI selection  
**TV:** offline, portrait USB MP4 with audio, California Earrings logo and website in a permanent black footer  
**AI:** **OpenAI Decisions API** (`POST /v1/decisions`, `gpt-6-luna`); **only for composing the longer-form TV reels mix**. No Gemini.

## 0. Non-negotiable changes from previous spec

1. **Remove `active_slots: 30`, “top 30,” view-count ranking, category quotas for publication, oldest-30 replacement, and AI-based website curation.** No cap on published website reels except legitimate operational constraints (pagination/virtualization for performance).
2. Monthly ingestion includes **every available video posted in the rolling previous 365 days** (not merely the newest 30 or 150) **plus every protected video regardless of age**. Use UTC cutoff `now_utc - timedelta(days=365)`; document boundary inclusivity and recalculate each sync.
3. **All eligible ingested reels appear in the site's reel collection, including speaker-focused and visually similar videos.** No popularity or AI filters. Shuffle their display order independently **on each website refresh**; randomization must not alter the published manifest or delete assets.
4. The **Decisions API is called only when generating a long-form TV compilation** (manual `build-tv` trigger or expressly scheduled TV build). The routine TikTok sync and public website must make **zero Decisions calls**.
5. Preserve protected TikTok IDs even beyond 365 days. Never overwrite/delete the protected originals or their metadata/posters. Protected videos are automatically included in the **website library**, but are **not necessarily required in every single TV mix** unless explicitly marked `always_include_in_tv`.
6. Website stream source: Cloudflare R2 behind production custom domain. TV playback: a **local MP4 copied to USB**, not a live stream. Preserve audio, normalize perceived loudness, and use portrait video with branded black footer.
7. Maintain the six existing performance workstreams: optimized product image delivery, Cloudflare CDN caching, lazy loading, incremental image migration to R2, poster thumbnails, and caching of CSS/JS/logos/fonts.

## 1. Architecture / explicit boundaries

```text
                         MONTHLY / MANUAL INGEST
Owned TikTok account ──> paginated post metadata ──> 365-day cutoff
                                     │                    + protected ID lookup
                                     ▼
                         authorized MP4 acquisition
                                     ▼
                         validate AV, poster, SHA256
                                     ▼
                         R2 immutable video + poster
                                     ▼
                         publish all-eligible manifest
                                     ▼
              Website reel gallery: ALL eligible, client-side random order
              (no OpenAI; no rank/selection; lazy-load media)

                         SEPARATE TV BUILD TRIGGER
              Eligible R2 archive + TV-specific config
                                     ▼
                       sample video frames (FFmpeg)
                                     ▼
                       OpenAI Decisions classification
                                     ▼
                       diversity-balanced TV playlist
                                     ▼
                 FFmpeg portrait 1080x1920 compilation
                   audio + logo/website black footer
                                     ▼
              R2 private/export download -> copy to USB
```

**Boundaries:** Ingestion eligibility is deterministic: (valid source AND published within rolling 365 days) OR explicitly protected. Never let Decisions/API outcomes change ingestion, R2 preservation, or website visibility. If an AI request fails, **only TV generation is affected**, never the website. TV selection may sample a configured subset because one combined MP4 cannot be arbitrarily large, but the website must not have a 30-reel limit.

## 2. Source acquisition and completeness

**TikTok caveat:** Official Display API can return authorized recent post metadata but is **not guaranteed to enumerate an entire year of history in every account/API situation**, nor is it a general original MP4 download endpoint. The agent must verify `video.list` pagination/permissions and video ID lookup with this account, handle OAuth refresh, and source owned MP4 files through a permitted creator export/original asset store/authorized integration. Any `yt-dlp` fallback is explicitly optional, must respect applicable rules, and may break. Do **not** claim the full year was ingested unless the inventory is reconciled.

Ingestion algorithm:

1. Obtain authorized account identity and paginate recent posts **until a reliable cutoff** or pagination exhausted; do **not** impose a small count-based stopping rule. Maintain cursors, checkpoints, API request/backoff limits.
2. Record TikTok ID, created timestamp (UTC), canonical post URL, caption, duration, source metadata and audio/licensing status. View counts may be stored if available **for reporting only**; they must never affect collection membership or website order.
3. Load **protected IDs** separately from version-controlled YAML (and resolve individually against owned originals/R2 inventory); protection survives age cutoff and API disappearance. Prevent unprotected status from being silently applied to previously protected items.
4. For newly eligible posts without R2 media, locate/acquire the authorized MP4 with original audio; inspect with `ffprobe`, download to scratch storage, validate video/audio streams, record checksum, and derive representative poster WebP. Videos without audio are allowed; encode silence in TV compilation to maintain consistent audio streams.
5. Upload with immutable R2 keys (`reels/original/<id>/<hash>.mp4`, `reels/posters/<id>/<hash>.webp`), proper MIME and Cache-Control. Skip unchanged objects. Never delete/overwrite a protected version.
6. Build public website manifest from **every verified eligible** record: all published within 365 days + every protected record, de-duplicated by ID. A failed new download must not disappear from the manifest if an already verified R2 asset exists; flag truly missing videos and report incomplete acquisition.
7. **Completeness guard:** If metadata pagination/auth fails or eligible video count drops abnormally relative to the previous run, do not publish a diminished manifest. Keep last known good; alert with missing ID list. A real age-based expiration is allowed after successful full inventory comparison.
8. Publish validated manifest atomically (versioned snapshot plus stable pointer) with concurrency protection and rollback. Website should continue rendering last known good on fetch failure.
9. Age-out policy: videos older than 365 days and not protected are **removed from website eligibility**, **not immediately deleted**. Keep originals/posters in R2 archive for audit/TV regeneration and recovery; optionally lifecycle-delete only **unprotected** aged assets after a configurable retention period (default `archive_retention_days: 90`) and explicit audit. Protect all referenced TV exports and rollback snapshots from accidental cleanup. No “replace oldest until count=30” logic.

### Configuration example (`config/reels.yaml`)

```yaml
account: californiaearrings
schedule_utc: '0 10 1 * *'   # monthly on day 1; manual dispatch too
lookback_days: 365
metadata_page_limit: null   # paginate to cutoff; not a count cap
public_manifest_key: reels/manifests/website.json
archive_retention_days: 90
protected:
  # Real IDs inserted by owner; never invent IDs
  # - id: '1234567890123456789'
  #   reason: 'evergreen founder introduction'
  #   always_include_in_tv: true
website:
  show_all_eligible: true
  shuffle_on_each_page_load: true
  initial_render_count: 12   # viewport performance only, NOT inventory filter
  increment: 12
  videos_autoplay_muted: true
  allow_tap_to_unmute: true
  max_simultaneously_playing: 1
tv:
  default_event: evergreen
  target_mix_minutes: 20
  max_output_fat32_bytes: 4294967295
  output_size: [1080, 1920]
  footer_height: 120
  fps: 30
  include_original_audio: true
  audio_target_lufs: -16
  seed: null  # random by default; save seed in each build report
  visual_category_max_share: 0.40  # TV ONLY, soft
  min_distinct_categories: 3       # TV ONLY, if supply exists
```

### Recommended R2 keys

```text
reels/original/<id>/<sha256>.mp4       # immutable; source audio
reels/posters/<id>/<sha256>.webp
reels/manifests/website.json          # short-cache stable pointer
reels/manifests/history/<timestamp>.json
reels/inventory/private/<timestamp>.json  # not public
reels/tv-builds/<event>/<timestamp>/loop.mp4
reels/tv-builds/<event>/<timestamp>/playlist.json
reels/tv-builds/<event>/<timestamp>/build-report.json
products/original/<sku>/<hash>.<ext>
```

Use `media.californiaearrings.com` for public website media. If the R2 bucket is public through a custom domain, do **not** put private audits, credentials, or internal notes under publicly accessible keys; use a separate private bucket/prefix with enforced access restrictions. TV exports may be published on a controlled path or stored privately and downloaded with signed access.

### Website manifest minimal example

```json
{
  "schema_version": 2,
  "generated_at": "2026-11-24T00:00:00Z",
  "lookback_days": 365,
  "videos": [
    {
      "id": "REPLACE_WITH_REAL_TIKTOK_ID",
      "created_at": "2026-10-21T12:00:00Z",
      "protected": false,
      "mp4_url": "https://media.californiaearrings.com/reels/original/ID/HASH.mp4",
      "poster_url": "https://media.californiaearrings.com/reels/posters/ID/HASH.webp",
      "source_url": "https://www.tiktok.com/@californiaearrings/video/ID",
      "duration_seconds": 18.2
    }
  ]
}
```

The sample is illustrative; substitute genuine verified IDs/URLs only. Preserve optional provenance and license statuses in private inventory. Public manifest should not expose sensitive information.

## 3. Website reel experience — no AI / no curation

**Requirement:** **Each page refresh creates a new randomized display order of the entire eligible manifest.** Changing the order must not alter which videos are eligible. The manifest may be cached; randomness happens client-side on each load. Do not seed a stable order by day, TikTok view counts, AI category or prior order. Do not issue a Decisions call from JS, web backend or sync job.

Example browser-side shuffle (language-agnostic implementation concept, adapt to repo):

```javascript
function shuffleReels(reels) {
  const result = [...reels];
  // Fisher-Yates; Math.random is adequate for presentation order.
  for (let i = result.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [result[i], result[j]] = [result[j], result[i]];
  }
  return result;
}

async function getReels() {
  const response = await fetch(
    'https://media.californiaearrings.com/reels/manifests/website.json'
  );
  if (!response.ok) throw new Error(`Reels manifest HTTP ${response.status}`);
  const manifest = await response.json();
  // Validate schema, dedupe IDs, and use ALL eligible records.
  return shuffleReels(manifest.videos);
}
```

Implementation specifics:

- Shuffle once per full page load/refresh; keep that order stable during scroll, filtering and pagination in that page session.
- Render first 12 cards, progressively render more in this **same shuffled order** (not “show only 12”). Provide infinite scroll/load-more as appropriate. Do not append a duplicate when loading later batches.
- Poster initially, `preload="none"`; attach `src` on interaction or sufficiently near viewport; use IntersectionObserver to pause offscreen videos, at most one actively playing. Include `playsinline`, accessible play/pause + sound control, touch-friendly UI, and consistent aspect ratios to prevent layout shift.
- Original audio retained; autoplay muted by default per browser restrictions; visitor can unmute. On pause or scroll, preserve sensible audio state.
- Add cache and network error fallback using last known good (local asset snapshot or existing server-side manifest, not a forever-stale browser storage claim). Allow retry.
- SEO/crawlability: page HTML/product content should remain usable if reels JS fails; do not eagerly fetch all MP4s or degrade hero LCP. Keep existing dark site visual style and catalog UI.
- No website selection based on views, age within the allowed 365-day window, content format, or decision score. Only source/rights/availability/365-day/protected checks can affect eligibility.

## 4. TV-only OpenAI Decisions workflow

**Invoked only by:** `workflow_dispatch` TV build, `python -m scripts.reels.build_tv`, or an expressly configured TV export schedule. **NOT** by the monthly sync and **NOT** by website requests. TV runs against the complete verified R2 library eligible for TV, normally the 365-day + protected set.

1. Read active inventory and protected `always_include_in_tv` flags; accept event settings, target duration, optional requested categories, optional exclude IDs, desired mix and a random seed. Do not alter public manifest.
2. For candidate videos **only while producing the mix**, download from R2 (or cached local copies), sample 3–5 evenly distributed frames per clip using `ffprobe` + `ffmpeg`.
3. Call **OpenAI Decisions API `POST /v1/decisions` (`gpt-6-luna`)** with frame images. Determine dominant visual presentation and simple quality indicators. Cache results keyed by video checksum + classification schema/prompt version/model. Reuse cached classifications on subsequent TV builds without calling the API again; caching classifications must **never influence ingestion or website**.
4. Categories: `product_closeup`, `product_display`, `speaker_focused`, `person_wearing`, `hands_demo`, `mixed`, `other`. Save confidence and mark ambiguous frames `mixed`/`other`. Request a recheck for low-confidence clips if budget allows; do not fabricate categories.
5. TV playlist algorithm: include `always_include_in_tv` items first, then greedily select until target duration while balancing categories and avoiding consecutive same-type clips (soft category quotas). Vary order with seeded shuffle; allow duplicates only if explicitly configured. Preserve a mix of macro product shots, trays/inventory, hands demonstrating product, and speaker-centered footage. Never require a fixed count such as 30; choose by target **runtime and diversity**.
6. If Decisions unavailable: **fail the TV build without affecting website or media**, or use the last validated classifications as an explicit fallback with an alert. Do not call Gemini. Expose build report (playlist IDs, categories, durations, seed, model/version, relaxed quotas, failed clips).
7. Render one portrait 1080×1920 MP4 H.264/AAC; a centered 1080×1800 product area with aspect-preserving black padding, plus **120px black footer** containing official California Earrings transparent logo and `californiaearrings.com`, stacked and visible throughout. No overlays on jewelry. Preserve source audio, normalize loudness to approximately -16 LUFS, insert silent audio for clips without a track, and normalize 30 fps, audio sample rate and channel layout before concat. Favor reliable hard cuts rather than fragile transitions.
8. Keep branding dynamic from event config (optional booth number/date/event logo); **evergreen** shows only California Earrings logo + website. TV output must not contain stale booth info. Do not include kids/baby jewelry copy.
9. After render, use `ffprobe` to verify resolution, codecs, audio stream, duration, and no unexpectedly empty/black output; check final MP4 <4 GiB for FAT32-compatible USB. If too large, reduce quality/bitrate or create a clearly labeled segmented option; do not automatically overwrite a good previous output. Download final file to USB and enable Repeat One on TV. TV playback is fully offline.
10. Store full playlist/run report and output under event-and-timestamped R2 keys. Preserve older TV files per configured retention, while avoiding unbounded storage.

### TV event configuration (`config/tv_events.yaml`)

```yaml
events:
  evergreen:
    event_name: null
    booth: null
    show_event_branding: false
  jis-miami-fall-2026:
    event_name: 'JIS Miami Fall 2026'
    booth: '117'
    show_event_branding: true
    event_logo_path: 'assets/events/jis.png' # use licensed official asset
  jck-las-vegas-2026:
    event_name: 'JCK Las Vegas 2026'
    booth: '45038'
    show_event_branding: true
    event_logo_path: 'assets/events/jck.png'
```

Dates should be maintained in central trade-show config, not hardcoded in FFmpeg. If event-branded rendering requested, validate that configured booth/event/date is correct and approved; otherwise fail instead of emitting stale promo content.

### OpenAI Decisions request example for TV only

```python
# scripts/reels/tv_classify.py — do not import/call from the website or monthly sync.
# pip install requests
import base64, mimetypes, os
from pathlib import Path
import requests

CATEGORIES = [
    {"value": "product_closeup", "description": "Macro/close product jewelry footage"},
    {"value": "product_display", "description": "Trays, inventory, grouped jewelry display"},
    {"value": "speaker_focused", "description": "Person talking to camera"},
    {"value": "person_wearing", "description": "Jewelry modeled or visibly worn"},
    {"value": "hands_demo", "description": "Hands handling/presenting jewelry"},
    {"value": "mixed", "description": "Several substantial visual modes"},
    {"value": "other", "description": "Unclear, atypical, or none of the above"},
]

def classify_for_tv_only(frame_paths):
    content = [{
        "type": "input_text",
        "text": "Chronological frames sampled from ONE video. Classify its visual "
                "format for a visually varied trade-show TV playlist. Do not infer unseen frames."
    }]
    for filename in frame_paths:
        path = Path(filename)
        mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        content.append({"type": "input_image", "image_url": f"data:{mime};base64,{encoded}"})

    payload = {
        "model": "gpt-6-luna",
        "input": [{"role": "user", "content": content}],
        "questions": [
            {"type": "choice", "name": "visual_category",
             "instructions": "Which category best describes the sampled frames as a whole?",
             "choices": CATEGORIES},
            {"type": "predicate", "name": "jewelry_visible",
             "instructions": "Is jewelry clearly visible in at least one frame?"},
            {"type": "predicate", "name": "person_visible",
             "instructions": "Is a person clearly visible in at least one frame?"},
        ]
    }
    resp = requests.post(
        "https://api.openai.com/v1/decisions", json=payload,
        headers={"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
        timeout=120,
    )
    resp.raise_for_status()
    return resp.json()["answers"]
```

Production code must validate responses, retry transient errors with backoff, use real frames, pin dependency versions, and avoid logging base64 images or keys. Check allowed ownership/rights and model/account access. This code is an illustrative callable component, not a complete workflow by itself.

## 5. Monthly GitHub Actions vs separate TV build

**Use separate workflows / entrypoints** so a website sync can never inadvertently trigger AI charges or a TV render:

```yaml
# .github/workflows/monthly-reels-sync.yml
name: Sync all eligible TikTok reels to R2
on:
  schedule:
    - cron: '0 10 1 * *'
  workflow_dispatch:
    inputs:
      dry_run:
        type: boolean
        default: true
permissions:
  contents: read
concurrency:
  group: r2-reels-publication
  cancel-in-progress: false
jobs:
  sync:
    runs-on: ubuntu-latest
    timeout-minutes: 120
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      - name: Install dependencies
        run: |
          sudo apt-get update && sudo apt-get install -y ffmpeg
          pip install -r scripts/reels/requirements.txt
      - name: Ingest and publish (NO OpenAI call)
        env:
          TIKTOK_ACCESS_TOKEN: ${{ secrets.TIKTOK_ACCESS_TOKEN }}
          R2_ACCOUNT_ID: ${{ secrets.R2_ACCOUNT_ID }}
          R2_ACCESS_KEY_ID: ${{ secrets.R2_ACCESS_KEY_ID }}
          R2_SECRET_ACCESS_KEY: ${{ secrets.R2_SECRET_ACCESS_KEY }}
          R2_BUCKET: ${{ vars.R2_BUCKET }}
          R2_PUBLIC_BASE_URL: ${{ vars.R2_PUBLIC_BASE_URL }}
          DRY_RUN: ${{ inputs.dry_run || 'false' }}
        run: python -m scripts.reels.sync_all_eligible
```

**Important:** `OPENAI_API_KEY` must **not** be supplied to the ingestion workflow. GitHub Actions variable syntax is illustrative and must be tested for manual/scheduled runs. Configure separate workflow `build-trade-show-tv.yml` with event/seed/target-minutes inputs and the key. Protect production publication via environment approval if desired; monthly scheduled execution should publish only after all safety checks pass.

Suggested repo components:

```text
config/reels.yaml
config/tv_events.yaml
scripts/reels/source_tiktok.py
scripts/reels/acquire_owned_mp4.py
scripts/reels/sync_all_eligible.py
scripts/reels/build_manifest.py
scripts/reels/r2_storage.py
scripts/reels/create_posters.py
scripts/reels/tv_classify.py    # AI, only used by TV build
scripts/reels/tv_select.py      # diversity only for TV
scripts/reels/build_tv.py       # FFmpeg portrait + logo footer + sound
scripts/reels/requirements.txt
.github/workflows/monthly-reels-sync.yml
.github/workflows/build-trade-show-tv.yml
```

## 6. Cloudflare/site performance workstreams (retain all six)

### 6.1 Product image optimization (P1)

- Audit all current image sources, byte sizes, dimensions, above-fold LCP, product card sizing, image format and SKU mappings.
- Use Cloudflare Images transformations / supported resized delivery with correct widths (pilot 320/640/1200 where appropriate), WebP/AVIF `format=auto`, test gold color fidelity and jewelry detail.
- Add responsive `srcset`/`sizes` and explicit `width`/`height`; only below-fold images lazy-loaded. Prioritize the actual LCP asset with eager loading/fetch priority.
- Pilot 20–30 SKUs; compare Lighthouse mobile LCP, image bytes, and user-visible sharpness before global rollout.

### 6.2 CDN caching (P1)

- Serve public R2 objects from a verified custom domain such as `media.californiaearrings.com`, not production `r2.dev`. Validate DNS, TLS, CORS, byte Range requests, Content-Type, and `CF-Cache-Status`.
- Immutable content-hash MP4s, posters and images: long Cache-Control; `website.json`: short TTL/revalidation with versioned history and cache rule for JSON where relevant.
- Never publicly edge-cache carts, account/user data, pricing requiring authorization, orders, lead forms, or API responses with PII. Do not expose private R2 objects via public custom-domain paths.

### 6.3 Lazy-load reels and catalog (P1)

- Poster-first video cards; defer MP4 downloads until in or near viewport/interaction. Stop offscreen players and limit to one playback at a time.
- `preload=none`, `playsinline`, mobile sound toggle; original audio preserved but autoplay muted per browser behavior.
- Progressively **render** all randomized video entries in chunks. `initial_render_count` does not cap inventory; verify deep-scroll access to every ID.
- Avoid huge DOM trees with virtualization/infinite scroll if needed; no product content/layout regressions.

### 6.4 Incremental product image migration to R2 (P2)

- R2 as source of original product imagery where tests show operational value; use versioned keys and preserve backups; ensure SKU ID association stable.
- Stage batches, validate URL fetch, thumbnails, structured data/OpenGraph and cart listing integrations, and rollback through a config flag or legacy URLs.
- No broad backend rewrite solely to move image hosting.

### 6.5 Generate optimized reel posters (P1)

- Derive representative non-black/non-blurry WebP image at ~480–720px portrait per MP4 with FFmpeg; store keyed by video checksum.
- Use poster for initial card load. No MP4 network fetch at initial page load unless needed for above-fold user interaction.
- Validate posters render for protected and nonprotected reels alike.

### 6.6 Cache static site assets (P2)

- Fingerprinted CSS, JS, logos and permitted self-hosted fonts get immutable caching. HTML and live manifests use controlled shorter TTL.
- Reduce third-party JS and split noncritical reel player code. `font-display: swap` for licensed fonts; do not distribute font files.
- Verify caching doesn't stale new deploys or interfere with logged-in commerce flows.

## 7. Test plan / measurable acceptance criteria

### Monthly sync

- [ ] A complete real-source inventory covers the rolling past 365 days with no arbitrary candidate count cap (API coverage proven, or completeness gaps clearly reported and no false success).
- [ ] Every verified eligible post is present in `website.json`, regardless of views or content type.
- [ ] All configured protected IDs appear even when older than 365 days, and protected originals/posters are never removed/replaced.
- [ ] Expired nonprotected videos are removed from **published eligibility**, retained according to archival rules (not necessarily deleted from R2 immediately).
- [ ] No OpenAI API key or Decisions requests in the sync workflow.
- [ ] Sync is monthly plus manual; unknown/incomplete source inventory leaves last good manifest intact and raises alert.
- [ ] Original audio is retained in stored MP4s wherever source contains audio; rights checks/flags recorded.

### Website

- [ ] All manifest IDs are reachable through progressive rendering, with no fixed 30-video limit.
- [ ] Refresh changes order (non-deterministic; chance of repeating same order acknowledged), without changing membership.
- [ ] Page load triggers no Decisions requests and no ranking by popularity/category.
- [ ] Posters arrive first; initial MP4 bytes avoided; offscreen videos pause, audio requires user unmute.
- [ ] Dark existing styling/product/order workflows remain intact.

### TV export

- [ ] Only TV build invokes `POST /v1/decisions` / `gpt-6-luna`, and categories/seed are logged in build report.
- [ ] TV selection balances visual categories and length, not view ranking or “top 30.” Protected `always_include_in_tv` rules honored.
- [ ] One portrait 1080×1920 H.264/AAC MP4; 1080×1800 content + 120px black footer; California Earrings actual logo and website legible throughout.
- [ ] Aspect ratio preserved, no product crop, no overlay obscures earrings; source audio included, silence inserted where absent, loudness reasonably normalized.
- [ ] FAT32 USB output size <4 GiB; tested in portrait TV Repeat One mode with sound; can rerun locally and download export. The operator confirmed actual-TV USB playback.
- [ ] TV generation failure does not modify `website.json`, media library or production site.

### Site performance / operations

- [ ] Mobile Lighthouse and request waterfall before/after on homepage, catalog, PDP.
- [ ] 20–30 SKU image pilot with quality check; stable paths and rollback.
- [ ] Correct R2 caching/Range/CORS and no public caching of PII/cart/order data.
- [ ] Per-run audit: enumerated IDs, eligible counts, age-outs, protected count, skipped/failure reasons, bytes uploaded, R2 validation, manifest version, alert status.
- [ ] Documentation, `.env.example` (no credentials), dry-run, rollback, CI concurrency, and troubleshooting included.

## 8. Rollout plan

1. Inspect the existing web repo and existing R2 assets, naming, auth, frontend, current sync process and media manifest. Establish source-of-truth and baseline metrics.
2. Implement idempotent inventory/eligibility logic and protected-ID config; prove year-long pagination completeness and reconcile currently uploaded reels before modifying public manifests.
3. Enable post-validated public manifest of **all** eligible reels, with snapshot and rollback. Keep existing public page functional during migration.
4. Replace website gallery selection with **client-side shuffle + progressive rendering of all videos**, poster-first lazy playback, no OpenAI references in web path.
5. Implement separate TV classification/selection/FFmpeg build path, event config, reports, USB export, and dry-run validation. Reuse existing branded footer from prior script if present.
6. Implement image/CDN optimizations in stages, pilot 20–30 SKU images, preserve working cart and legacy image fallback.
7. Add monthly CI, manual triggers, alerts, logging, tests, performance comparison and rollback playbook. Ship only after production checks.

## 9. Official references

- OpenAI Decisions: https://developers.openai.com/api/docs/guides/decisions
- OpenAI decisions create endpoint: https://developers.openai.com/api/reference/resources/decisions/methods/create
- TikTok Display API overview: https://developers.tiktok.com/docs/en/display-api-overview
- TikTok video list/query: https://developers.tiktok.com/docs/en/tiktok-api-v2-video-query
- R2 custom-domain caching: https://developers.cloudflare.com/cache/interaction-cloudflare-products/r2/
- Cloudflare image transformations: https://developers.cloudflare.com/images/optimization/transformations/overview/

**Agent delivery requirement:** Submit production-ready changes inside the existing repo, tests and exact run commands, a before/after performance report, sample website manifest, sample TV playlist/report and generated TV MP4 test, and rollback documentation. Treat this spec as an implementation target; verify service permissions and real source coverage before claiming completion.

The 17 existing owner-selected reels are recorded by exact filename in `scripts/product_reels_tv_workflow/protected_reels.json`. Treat their `website_reels/` objects as protected and always eligible for both the website and TV. Preserve that mapping when canonical TikTok IDs are verified.

For automatic TikTok pulls, run a single worker with one profile scan at a time, wait at least 5 seconds between TikTok extraction requests and at least 15 seconds between downloads, and skip known post IDs before downloading. On a 429, honor Retry-After and defer to the next run if no retry interval is provided. Stop the run on a CAPTCHA or access challenge and retain the current published manifest.

## Current verification and rollout

- The TV build uses the entire R2 video prefix, produces three distinct mixes,
  splits the 17 required reels across the set, and caps every MP4 at
  1,000,000,000 bytes. The Actions workflows are manual.
- An R2 dry run can verify protection and report acquisition candidates without
  changing the bucket. An enumerated public profile is evidence of what TikTok
  returned, not proof of a complete year or a match to the legacy filenames.
- The website manifest publisher checks public MP4 byte-range delivery and
  poster response type before updating the stable object. The application
  retains its last valid manifest on transient fetch failures.
- See the workflow README for configuration, report fields and rollback.
  Validate the cloud run, private/public route separation, browser suite and
  product image pilot before enabling production publication or a schedule.
