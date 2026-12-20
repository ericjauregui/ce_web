"""Local browser journey against an empty Wrangler D1 instance. See analytics/README.md."""
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server


def main():
    os.environ.update(ANALYTICS_D1="1", DATABASE_URL="disabled", SESSION_COOKIE_SECURE="false",
                      SECRET_KEY="synthetic", SITE_STATUS_QUEUE_TOKEN="")
    import app
    from domains import analytics_db
    from domains.site_analytics import SiteAnalytics, PACIFIC_TIME
    from domains.connect_analytics import ConnectAnalytics
    from domains.conversions import publish_confirmations

    def local(host, timeout):
        assert host == "analytics.internal"
        return http.client.HTTPConnection("127.0.0.1", 8796, timeout=timeout)

    root = Path(".test-artifacts/d1-browser")
    root.mkdir(parents=True, exist_ok=True)
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    day = yesterday.astimezone(PACIFIC_TIME).date()
    context = "checkout-funnel-" + "a"*64
    with patch.object(analytics_db, "HTTPConnection", local):
        store = SiteAnalytics()
        events = {str(uuid4()): (day, "/synthetic-missing", 404) for _ in range(100)}
        store.record_queued_request_statuses(events)
        store.record_queued_request_statuses(events)
        ConnectAnalytics().record(action="visit", event={})
        store.record_checkout_steps("a"*64, context, {"start", "details", "submit"})
        order = SimpleNamespace(id="synthetic", submitted_at=yesterday,
                                metadata={"checkout_analytics_context": context})
        publish_confirmations(order=order)
        publish_confirmations(order=order)
        with make_server("127.0.0.1", 0, app.app, threaded=True) as server, sync_playwright() as p:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_port}"
            browser = p.chromium.launch()
            page = browser.new_page()
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/")
                       else route.abort())
            with page.expect_response(lambda r: r.url == base + "/api/analytics/event") as beacon:
                page.goto(base + "/")
            assert beacon.value.status == 204
            # Dashboard intentionally excludes the current Pacific day.
            with store.engine.begin() as conn:
                conn.exec_driver_sql("UPDATE site_analytics_events SET occurred_at=?", (yesterday,))
                conn.exec_driver_sql("UPDATE connect_event_counts SET event_date=?", (day,))
                conn.exec_driver_sql("INSERT INTO legacy_site_request_status_daily_counts VALUES (?,?,?,?)",
                                     (day, "/historic", 200, 23))
            assert page.goto(base + "/admin/analytics").status == 200
            assert page.locator("[data-all-requests]").get_attribute("data-all-requests") == "123"
            assert page.locator("strong[data-funnel-count]").all_text_contents() == ["1", "1", "1"]
            assert "Page views\n1" in page.locator("body").inner_text()
            page.screenshot(path=root / "dashboard.png", full_page=True)
            (root / "dashboard.html").write_text(page.content())
            (root / "evidence.json").write_text(json.dumps({
                name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                for name in ("dashboard.png", "dashboard.html")
            }, indent=2))
            browser.close()
            server.shutdown()


if __name__ == "__main__":
    main()
