# Cloudflare storefront hosting

The `ce-storefront-preview` Worker starts the existing Flask app in a Cloudflare Container. Its Wrangler configuration has no routes for the production domain. The Worker requires HTTP Basic preview credentials and sends preview responses with `private, no-store` and `noindex`.

## Preview deployment

Use a schema-only Neon branch with a fresh database named `storefront_preview`. The cloned schema has tables but no Alembic revision row, so initialize the fresh database with `scripts.database migrate` over its direct endpoint. The image checks the schema on startup. It uses the repository's locked Python dependencies and includes the same templates and static files as Render.

Put these variables in a private JSON file outside the repository for `--secrets-file`:

| Name | Value |
| --- | --- |
| `PREVIEW_DATABASE_URL` | Direct PostgreSQL URL for the disposable Neon branch |
| `PREVIEW_SESSION_KEY` | Random Flask signing key dedicated to the preview |
| `PREVIEW_AUTHORIZATION` | `Basic ` followed by the base64-encoded preview username and password |
| `SITE_STATUS_QUEUE_TOKEN` | Random token for authenticated queue writes, distinct from production |
| `CATALOG_MEDIA_BASE_URL` | Existing public catalog media origin |
| `REELS_WEBSITE_MANIFEST_URL` | Existing public reels manifest URL |

The preview gets no email credentials. Use synthetic customer information for test orders. Keep the configuration and assets in sync with the storefront release branch before creating the production Worker.

```sh
docker build --platform linux/amd64 --tag ce-storefront-preview:local .
CLOUDFLARE_LOAD_DEV_VARS_FROM_DOT_ENV=false npx --yes wrangler@4.170.0 deploy \
  --config workers/ce-storefront/wrangler.toml --secrets-file "$CE_PREVIEW_SECRETS_FILE"
```

## Production cutover checks

Review preview startup and request latency against the live Render origin, including a cold container. Durable Object scheduling chooses placement at startup. Record the observed container region from the authenticated `/_health` response and verify the checkout response times with Neon in Ohio.

The production Worker uses `wrangler.production.toml`. Before deploying, migrate the production Neon database and carry over the live Flask signing key, canonical URL, direct Neon database URL, media URLs, and email transport configuration. The protected production `workers.dev` address accepts reads only. The email delivery Worker reaches the storefront through its `ORDER_SITE` service binding. Validate that binding through its authenticated `/callback-health` route, which reads the outbox status without sending mail.

Public CSS, JavaScript, fonts, and images use the Workers asset binding and the storefront's content fingerprints. The owner video and website reels use a dedicated cached entrypoint in `ce-media` backed by private R2. Cloudflare serves byte ranges from the cached file. The media Worker checks each object's current R2 ETag before lookup so replacements and retirements take effect on the next request. The public owner video URL stays the same and the bundled copy is available as a fallback.

If the owner video changes, publish its new content fingerprint before deploying the updated storefront:

```sh
owner_video=static/assets/trade-shows/owner-welcome.mp4
owner_version=$(shasum -a 256 "$owner_video" | cut -c1-16)
npx --yes wrangler@4.170.0 r2 object put "ce-assets/site_videos/$owner_version/owner-welcome.mp4" \
  --remote --content-type video/mp4 --file "$owner_video"
```

Checkout, cart, analytics, and private downloads retain the application's cache policy. The Worker enqueues HTML status observations via `waitUntil`, and the consumer batches and deduplicates PostgreSQL writes. Browser analytics still posts separately from navigation. The zone configuration rule **Keep storefront analytics on the manual beacon** disables automatic RUM injection on `californiaearrings.com`. The Flask template's manual beacon feeds the historical Web Analytics site.

Follow the repository's `dev` to `main` release procedure before attaching the storefront routes. For initial staging, deploy with a temporary copy of the production configuration in the same directory and set `routes = []`. After staging checks pass, attach the apex and `www` routes with `wrangler triggers deploy --config workers/ce-storefront/wrangler.production.toml`. Move the existing proxied address records away from Render's targets so Cloudflare routes traffic through the storefront's zone. Use proxied address records for both hosts and keep mail and media records in place. Subsequent production deployments use the same configuration.

## Automatic production releases

Cloudflare Workers Builds connects all four production Workers to `ericjauregui/ce_web` on `main`. Preview builds are disabled. Keep testing and pushing `dev` before fast-forwarding `main`. Configure watch paths relative to the repository root in each Worker's Builds settings.

| Worker | Paths that trigger a build |
| --- | --- |
| `ce-storefront` | `workers/ce-storefront/*` excluding the retired preview config `workers/ce-storefront/wrangler.toml`, plus `Dockerfile*`, `app.py`, `alembic.ini`, `pyproject.toml`, `uv.lock`, `catalog/*`, `domains/*`, `migrations/*`, `templates/*`, `static/*`, and `scripts/database.py`. |
| `ce-media` | `media_worker.mjs` and `wrangler.toml` under `scripts/product_reels_tv_workflow/`. |
| `ce-reels-sync` | `reels-sync-worker.mjs`, `wrangler.sync.toml`, `Dockerfile.sync*`, and the Python and JSON files copied by `Dockerfile.sync`, all under `scripts/product_reels_tv_workflow/`. Add new container inputs to the watch paths when updating the Dockerfile. |
| `ce-email-delivery` | `workers/ce-email-delivery/*`. |

The storefront build runs this Deploy command from the repository root:

```sh
CLOUDFLARE_LOAD_DEV_VARS_FROM_DOT_ENV=false npx --yes wrangler@4.170.0 deploy --strict --config workers/ce-storefront/wrangler.production.toml --tag "$WORKERS_CI_COMMIT_SHA" && curl -fsS --retry 5 --retry-all-errors --max-time 45 -o /dev/null https://californiaearrings.com/cart
```

Media and email builds run the same pinned `wrangler deploy --strict` command with their respective configs and the Git commit tag. Reel-sync uses the existing deploy command from `scripts/product_reels_tv_workflow/`. Worker builds run independently, so keep changes to service bindings and endpoints compatible with the previously deployed version during rollout.

Apply required database migrations and publish any replacement owner video before pushing `main`. Builds deploy the Worker code using the existing Cloudflare runtime secrets, including the container image for the storefront and reel-sync. Confirm matching Workers built successfully and check live behavior after the rollout.

Successful browser navigations on the production storefront update a timestamp in Cloudflare Durable Object storage. It persists across releases. For 24 hours after the latest recorded visit, the production Worker checks the Flask container's internal health endpoint every five minutes. Each check uses the same instance as storefront requests and bypasses page analytics and application database queries. When checks stop, the container can sleep after 15 minutes of inactivity and wakes on the next storefront request. Preview keeps its five-minute timeout without scheduled checks.

To roll back storefront traffic to Render, restore the proxied apex A record `216.24.57.1` and `www` CNAME `ce-web.onrender.com`, then remove the two storefront Worker routes. The Render service connects to the same Neon primary. If the storefront Worker itself is unavailable, roll back the email delivery Worker to its preceding deployment to restore its Render callback path.
