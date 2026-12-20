# D1 cutover

Failure cases to check before switching traffic

- Missing binding, unsupported outbound intercept, broken SQL parameter ordering, duplicate column names, empty results, UTC boundaries and SQLite query limits can break dashboards. Exercise the browser against local D1 with synthetic events.
- Replayed queue batches, mixed old and new versions, partial imports and overlapping daily counters can duplicate or omit history. Separate legacy counters, reserve negative IDs for history and copy receipts. Reconcile after the old version drains.
- A missing projection can hide confirmed checkouts. Rebuild it from committed web orders during email recovery. Never send customer fields or raw order credentials.
- D1 failures must not roll back an order, block email delivery, expose SQL publicly or fall back to Neon.

## Local browser check

Use a fresh local state directory. Run from this folder and leave the local Worker running.

```sh
state=$(mktemp -d)
npx wrangler d1 execute synthetic --local -c local.toml --persist-to "$state" --file schema.sql
npx wrangler dev --local -c local.toml --persist-to "$state" --port 8796
```

In another shell from the repository root run `uv run python -m scripts.verify_analytics_d1`. Inspect the SHA-256 record, rendered HTML and screenshot under `.test-artifacts/d1-browser`. The local entrypoint is for loopback only. Never deploy it.

## Import and reconciliation

1. Apply `schema.sql` to the dedicated D1 database. Keep the Neon source intact. Verify the order schema with `uv run python -m scripts.database check`.
2. From the repository root use `uv run python -m scripts.analytics_history "$private_dir/snapshot"` with the direct, unpooled source configured. Use an empty private directory outside the checkout. Files contain pseudonymous data. Do not log, commit or publish them.
3. For each JSON batch POST the `sql` and `params` fields to the account's D1 database query API. Repeat using `verify` as the SQL with the same parameters. Require zero missing rows in every batch and compare aggregate totals before routing traffic. Negative IDs preserve historical event ordering without colliding with new events. Legacy daily totals are replaced on replay and combined with live totals in views. Imported queue receipts have no path and cannot increment a counter.
4. After all old instances drain, repeat with a new snapshot. Process snapshots in chronological order. Compare historical coverage and the dashboard for the same complete Pacific dates. Verify new events, queue receipts and aggregate totals in D1, then remove temporary batches. Leave historical tables in Neon dormant.
5. If a release fails, keep both databases intact. Prefer a compatible fix forward. Rolling the Worker back to the previous version temporarily restores Neon analytics and hides D1-only activity. Reconcile the newer Neon snapshot before resuming D1. Investigate any queue delivery crossing versions with the same UUID in both stores before accepting totals.
