# Orders and receipt recovery

Failure cases for cutover and browser verification

- Missing columns, altered UTC dates, CSV line endings, item ordering, customer details, tokens or sequence gaps can break historical confirmations and exports.
- A checkout race, dropped response, duplicate retry, changed payload or failed item insert must never split a snapshot, consume an existing order, or queue a second receipt.
- Replayed queue messages, concurrent claims, stale leases and delayed callbacks must never authorize a second send. Recover expired preparation, quarantine ambiguous sends, and preserve retry limits.
- A missing binding, database outage, malformed response or broken container interception must not report success, clear the cart or fall back to another store.
- Private data must stay out of analytics, logs, build context, browser artifacts and public routes. Browser tests use synthetic addresses and mocked delivery.
- Check for new writes and pending jobs on the old store before and after deployment. Stop retirement on any mismatch.

## Storage and release checks

Use the private `ORDERS` binding for `ce-storefront-orders`. Keep the separate `ANALYTICS` binding out of the order transaction. Apply `schema.sql` only when provisioning a new orders database. Future schema changes must use ordered, reviewed D1 migrations. Existing order IDs, signed download credentials and outbox rows must survive upgrades.

A checkout inserts its header, assigns the readable number, stores all line items and queues its receipt in one D1 batch. A matching retry reads the original snapshot. Reusing the key for a different payload conflicts. The queue worker acquires a preparation lease and must atomically enter sending before delivery. Expired sends require review. Never replay accepted or ambiguous sends automatically.

Run from the repository root with Docker running, development dependencies installed and Playwright Chromium available. Use a fresh state directory for each run. The local config is exclusively for loopback testing. Never deploy it.

```sh
export CLOUDFLARE_LOAD_DEV_VARS_FROM_DOT_ENV=false
export CE_TEST_D1_STATE=$(mktemp -d)
config=workers/ce-storefront/orders/local.toml
npx wrangler d1 execute synthetic --local --persist-to "$CE_TEST_D1_STATE" -c "$config" --file workers/ce-storefront/analytics/schema.sql
npx wrangler d1 execute test-orders --local --persist-to "$CE_TEST_D1_STATE" -c "$config" --file workers/ce-storefront/orders/schema.sql
npx wrangler dev --local --persist-to "$CE_TEST_D1_STATE" -c "$config" --port 8798
```

In another terminal export the same `CE_TEST_D1_STATE` path and run `uv run python -m scripts.verify_orders_d1`. The test injects an item failure and exercises recovery on synthetic data. It builds a receipt without calling Graph. Check the screenshot and SHA-256 evidence in `.test-artifacts/orders-d1`.

Verify production with `GET /_health?orders=1` and require HTTP 204 with `X-Order-Storage: d1`. This checks the container connection and all three tables without selecting customer data. Check the authenticated email callback separately. Roll back only to an image that supports the current orders database. Preserve intervening orders and reconcile actual mail acceptance before any database restore.
