# D1 cutover

Failure cases to check before switching traffic

- Missing binding, unsupported outbound intercept, broken SQL parameter ordering, duplicate column names, empty results, UTC boundaries and SQLite query limits can break dashboards. Exercise the browser against local D1 with synthetic events.
- Replayed queue batches, mixed old and new versions, partial imports and overlapping daily counters can duplicate or omit history. Separate legacy counters, reserve negative IDs for history and copy receipts. Reconcile after the old version drains.
- A missing projection can hide confirmed checkouts. Rebuild it from committed web orders during email recovery. Never send customer fields or raw order credentials.
- D1 failures must not roll back an order, block email delivery, expose SQL publicly or use the retired database.

## Local browser check

Use a fresh local state directory. Run from this folder and leave the local Worker running.

```sh
state=$(mktemp -d)
npx wrangler d1 execute synthetic --local -c local.toml --persist-to "$state" --file schema.sql
npx wrangler dev --local -c local.toml --persist-to "$state" --port 8796
```

In another shell from the repository root run `uv run python -m scripts.verify_analytics_d1`. Inspect the SHA-256 record, rendered HTML and screenshot under `.test-artifacts/d1-browser`. The local entrypoint is for loopback only. Never deploy it.

## Historical data

The import is complete. Preserve the legacy counters, negative event IDs and live tables together. Dashboard queries use the combined views. Do not reimport retired data or switch an older release to a different source.

## Request retention checks

A failed or replayed cleanup could double-count a day, remove a successful probe,
lose a legitimate broken link early, leave legacy paths behind, or expose a
placeholder as a real link. Check both daily tables and receipt replay with
synthetic data, including both Pacific date boundaries. Verify dashboard totals
and path review separately. Public traffic must never trigger maintenance.

The first run of each retention policy scans both D1 daily tables and removes
recognized scanner and routine discovery 404s and their queue receipts. Only
rows with retained paths can be reclassified. A change to RETENTION_KEY in
the Worker triggers that scan. Check the probes and discovery counts in the
completion log. Later runs consider dates older than 30 complete
Pacific days. Storefront paths such as products and team links keep 90 days.
Each batch sums expired ordinary counts by day and dashboard group under
`@expired:<group>` and deletes the originals atomically. Exact path filters
cover retained details only. Successful responses, shopper events and orders
are outside this cleanup.

Check Worker logs for `Status retention completed`. Only success advances the
visitor activity object's day marker. An interrupted run retries on the next
cron tick. Never reset the marker to repair individual totals.

When changing filters, check for missed queue replays, stale container versions,
false positives on downloads, product links and unrelated assets, and retries
that change totals twice. Check discovery misses separately from successful
responses. A redirect must not shadow an active SKU or turn arbitrary missing
products into valid catalog pages.
