# Orders, exports, and caching

## Source map and permanent constraints

`domains/cart.py` handles cart shaping and exports. `cart_routes.py` orchestrates checkout and downloads. `orders.py` validates snapshots. `order_d1.py` owns durable D1 batches, idempotency and email leases. `emailing.py` prepares receipts, and `ce-email-delivery` processes the order-email outbox. See `workers/ce-storefront/orders/README.md` for D1 provisioning and synthetic verification.

Orders never record prices, currency, unit prices, amounts, or line totals, including nested metadata. Historical migrations may contain removed columns; retain migration history and add proper revisions.

Keep internal identity/UUID separate from readable numbers such as `#CE00000001`. Store address components individually. Distinct-item counts differ from total quantities.

## Durability and retry behavior

- Commit order and all line-item snapshots atomically before email.
- Persistence failure retains the cart and returns a retryable error, not success.
- Matching retries on the same idempotency key return the saved order without duplicate writes/email. Reusing an accepted key with changed payload conflicts.
- Email failure leaves the order committed. Persisted transport acceptance does not guarantee inbox delivery.
- Downloads use saved snapshots and private access checks. Do not reconstruct historical orders from mutable catalog data or put customer records in signed client cookies.
- Production requires the private ORDERS binding. Local SQLite is for tests only.

## Exports

Country helpers in `domains/cart.py` abbreviate countries in CSV/PDF as ISO alpha-3, e.g. `USA`, `MEX`. Preserve friendly input labels; abbreviation is an export concern.

ReportLab PDFs include the company logo, centered Order Summary, customer summary, item images/table, and counts/quantities. Render a temporary synthetic export for layout changes; extraction alone cannot prove no clipping/wrapping. Never place private exports in `static/`.

## Cache policy

`domains/cache_control.py` is the authority:

| Response | Policy |
| --- | --- |
| Static asset with matching current content fingerprint | Public, one year, immutable |
| Unversioned or mismatched static version | Public, five minutes, must revalidate |
| Cart-aware HTML, APIs, checkout, confirmations, private exports, errors | Private, no-store |
| Explicit public metadata/staff contact routes | Endpoint-specific public lifetimes |

Arbitrary `?v=` does not justify immutable caching. Check cache headers for nested CSS images and fonts and direct reel URLs. Keep private exports outside public asset directories.

## Operational pointers

See `docs/cloudflare-hosting.md` for migrations, production verification, and rollback. Container startup checks the Neon schema before Gunicorn serves traffic. Check the order-email outbox before resending an ambiguous delivery.
