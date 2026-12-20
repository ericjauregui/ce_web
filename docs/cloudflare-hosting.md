# Cloudflare storefront hosting

`ce-storefront` routes `californiaearrings.com` and `www.californiaearrings.com` to Flask in a Cloudflare Container. Its [Wrangler config](../workers/ce-storefront/wrangler.production.toml) sets the production routes and bindings. The authenticated `workers.dev` address is read-only. Keep the Flask `SECRET_KEY` stable across releases to preserve sessions and signed downloads.

## Database and order email

The private `ORDERS` binding connects the container to `ce-storefront-orders` via an outbound intercept on `orders.internal`. Provision and verify the database using the [order storage guide](../workers/ce-storefront/orders/README.md). No database URL is required. Standard health probes avoid storage. After deployment, request `/_health?orders=1` and require 204 with `X-Order-Storage: d1`.

Checkout commits the order and line items to D1 before sending any receipt. The production outbox saves email jobs with the order and signals `ce-order-email` after commit. `ce-email-delivery` claims jobs through its `ORDER_SITE` service binding, sends them via Microsoft Graph, retries confirmed transient errors, and polls hourly for missed wakes. Review uncertain sends before resending so customers receive one confirmation. The authenticated `/callback-health` route reads outbox status without sending mail.

## Storefront analytics

The storefront container reaches the private `ANALYTICS` D1 binding through an outbound HTTP intercept on `analytics.internal`. There is no public SQL route. The dashboard, browser events, QR counters and HTML status queue use D1. The order and email paths publish a hashed order reference, UTC submission time and optional checkout correlation hash for confirmed conversions. The existing email recovery poll repairs missed confirmations. See the [migration and verification guide](../workers/ce-storefront/analytics/README.md).

## Public assets and analytics

Public CSS, JavaScript, fonts, and images use the Workers asset binding and the storefront's content fingerprints. The owner video and website reels use a dedicated cached entrypoint in `ce-media` backed by private R2. Cloudflare serves byte ranges from the cached file. The media Worker checks each object's current R2 ETag before lookup so replacements and retirements take effect on the next request. The public owner video URL stays the same and the bundled copy is available as a fallback.

If the owner video changes, publish its new content fingerprint before deploying the updated storefront:

```sh
owner_video=static/assets/trade-shows/owner-welcome.mp4
owner_version=$(shasum -a 256 "$owner_video" | cut -c1-16)
npx --yes wrangler@4.170.0 r2 object put "ce-assets/site_videos/$owner_version/owner-welcome.mp4" \
  --remote --content-type video/mp4 --file "$owner_video"
```

Checkout, cart, analytics, and private downloads retain the application's cache policy. The Worker enqueues HTML status observations via `waitUntil`, and the consumer batches and deduplicates D1 writes. Browser analytics still posts separately from navigation. The zone configuration rule **Keep storefront analytics on the manual beacon** disables automatic RUM injection on `californiaearrings.com`. The Flask template's manual beacon feeds the historical Web Analytics site.

HTML 404s omit both browser analytics scripts. The storefront drops recognized scanner and routine discovery 404s before queueing. The consumer applies the same filters on replay. Successful HTML responses remain reviewable. Once per Pacific day the existing five-minute cron runs [request retention](../workers/ce-storefront/analytics/README.md#request-retention-checks).

In Cloudflare **Observability → Logs**, use the **Containers** dataset for the storefront and filter stdout for `site_analytics_event`. Count rows by `outcome` and chart p50 and p95 of `duration_ms`. The `stored` outcome follows the committed database write. Compare these totals with Cloudflare edge responses for `/api/analytics/event` over the same window. An edge `499` cannot establish the write outcome for an individual request.

## Automatic production releases

Cloudflare Workers Builds connects all four production Workers to `ericjauregui/ce_web` on `main`. Preview builds are disabled. Keep testing and pushing `dev` before fast-forwarding `main`. Configure watch paths relative to the repository root in each Worker's Builds settings.

| Worker | Paths that trigger a build |
| --- | --- |
| `ce-storefront` | `workers/ce-storefront/*`, `Dockerfile*`, `app.py`, `alembic.ini`, `pyproject.toml`, `uv.lock`, `catalog/*`, `domains/*`, `migrations/*`, `templates/*`, `static/*`, and `scripts/database.py`. |
| `ce-media` | `media_worker.mjs` and `wrangler.toml` under `scripts/product_reels_tv_workflow/`. |
| `ce-reels-sync` | `reels-sync-worker.mjs`, `wrangler.sync.toml`, `Dockerfile.sync*`, and the Python and JSON files copied by `Dockerfile.sync`, all under `scripts/product_reels_tv_workflow/`. Add new container inputs to the watch paths when updating the Dockerfile. |
| `ce-email-delivery` | `workers/ce-email-delivery/*`. |

The storefront build runs this Deploy command from the repository root:

```sh
CLOUDFLARE_LOAD_DEV_VARS_FROM_DOT_ENV=false npx --yes wrangler@4.170.0 deploy --strict --config workers/ce-storefront/wrangler.production.toml --tag "$WORKERS_CI_COMMIT_SHA" && curl -fsS --retry 5 --retry-all-errors --max-time 45 -o /dev/null https://californiaearrings.com/cart
```

Media and email builds run the same pinned `wrangler deploy --strict` command with their respective configs and the Git commit tag. Reel-sync uses the existing deploy command from `scripts/product_reels_tv_workflow/`. Worker builds run independently, so keep changes to service bindings and endpoints compatible with the previously deployed version during rollout.

Apply required database migrations and publish any replacement owner video before pushing `main`. Builds deploy the Worker code using the existing Cloudflare runtime secrets, including the container image for the storefront and reel-sync. Confirm matching Workers built successfully and check live behavior after the rollout.

Successful browser navigations update a timestamp in Cloudflare Durable Object storage. For 24 hours after the latest recorded visit, the Worker checks the Flask container's internal health endpoint every five minutes. When checks stop, the container can sleep after 15 minutes of inactivity and wakes on the next storefront request.

## Roll back a production release

1. In **Workers & Pages → ce-storefront → Deployments**, select the last healthy version and roll back to it. Confirm its image supports both current D1 bindings and schemas. Do not switch back to a release using a retired order store. If the schema or bindings are incompatible, deploy a compatible fix forward.
2. Verify that the selected version is active, `/_health` returns 204, the homepage, cart, and checkout respond, and private responses still use `no-store`. Check the public video range and, when email is affected, the authenticated order-email callback and outbox status.
3. Revert or fix the offending changes on `dev` and fast-forward `main` through the normal release workflow. This reconciles future automatic builds with the live fix. If a Worker rollback cannot be applied, use the same Git release process to redeploy compatible code and assets.

See [Workers rollbacks](https://developers.cloudflare.com/workers/versions-and-deployments/rollbacks/) and [Container image retention](https://developers.cloudflare.com/containers/guides/image-management/#registry-limits).
