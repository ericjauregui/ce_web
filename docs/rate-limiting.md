# Request limits

Write limits are enabled automatically:

- Checkout POST: 30 attempts per rolling 10 minutes per IP address.
- Cart POST endpoints: 300 updates per rolling minute per IP address, shared across add, set, remove, clear, and note.
- Browsing, static assets, and cart-count reads are not limited.

Rejected requests return HTTP 429 and Retry-After. Checkout shows a branded message; cart APIs return JSON. Rejected writes do not change the cart or create orders. Failed form submissions also count.

Flask-Limiter uses process-local memory. The storefront container runs one Gunicorn worker with two threads. Counters reset when a container restarts and are independent across instances.

The Cloudflare Worker overwrites `X-Forwarded-For` with the Cloudflare client IP before proxying. Flask trusts that forwarded address only in Cloudflare proxy mode and uses the socket address for local requests.

Local verification: `uv run python -m tests.run e2e`, then `uv run python -m tests.verify_e2e_artifacts --check-source`. The commerce browser journey enables short local test limits, checks rejected writes and cart recovery, and resets counters between tests. It uses a synthetic local order database and intercepts email delivery.
