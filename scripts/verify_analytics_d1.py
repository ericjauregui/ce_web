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
    os.environ.update(ANALYTICS_D1="1", SESSION_COOKIE_SECURE="false",
                      SECRET_KEY="synthetic", SITE_STATUS_QUEUE_TOKEN="synthetic-queue")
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
        store.record_queued_request_statuses({str(uuid4()): (day, "/.env", 404)})
        store.record_queued_request_statuses({str(uuid4()): (day, "/ads.txt", 404),
                                              str(uuid4()): (day, "/.pgpass", 404)})
        today = day + timedelta(days=1)
        with store.engine.begin() as conn:
            assert conn.exec_driver_sql("SELECT count(*) FROM site_request_status_receipts").scalar() == 100
            conn.exec_driver_sql("INSERT INTO site_request_status_receipts VALUES (?,?,?,404)",
                                 (str(uuid4()), day, "/.env"))
            for table in ("site_request_status_daily_counts", "legacy_site_request_status_daily_counts"):
                for age, path, status in [(1, "/wp-login.php", 404), (1, "/wp-login.php", 200),
                        (1, "/apple-touch-icon.png", 404), (1, "/terraform.tfvars", 404),
                        (30, "/recent", 404), (31, "/old", 404), (31, "/other-old", 404),
                        (90, "/product/missing", 404), (91, "/team/former", 404)]:
                    conn.exec_driver_sql(f"INSERT INTO {table} VALUES (?,?,?,2)",
                                         (today - timedelta(days=age), path, status))
            # Span multiple pages and compact the same day in separate batches.
            conn.exec_driver_sql("""
                INSERT INTO legacy_site_request_status_daily_counts
                WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<60000)
                SELECT ?, CASE WHEN i%3=0 THEN '/missing-'||i ELSE '/'||i||'/wp-login.php' END,
                       404,1 FROM n
            """, (today - timedelta(days=31),))
        client = app.app.test_client()
        probe = client.get("/wp-login.php")
        assert probe.status_code == 404 and "X-Storefront-Status-Path" not in probe.headers
        assert client.get("/product/missing?private=1").headers["X-Storefront-Status-Path"] == "/product/missing"
        endpoint = "/internal/status-retention"
        assert client.post(endpoint).status_code == 404
        headers = {"Authorization": "Bearer synthetic-queue"}
        result = client.post(endpoint + "?initial=1", headers=headers).get_json()
        assert result == {"probes": 40009, "discovery": 4, "expired": 20012}, result
        assert client.post(endpoint, headers=headers).get_json() == {"probes": 0, "discovery": 0, "expired": 0}
        with store.engine.begin() as conn:
            assert conn.exec_driver_sql("SELECT count(*) FROM site_request_status_receipts").scalar() == 100
            assert dict(conn.exec_driver_sql("SELECT page_path,sum(request_count) FROM all_request_counts GROUP BY page_path").all()) == {
                "/synthetic-missing": 100, "/wp-login.php": 4, "/recent": 4, "/product/missing": 4,
                "@expired:other": 20008, "@expired:team": 4}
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
            assert page.locator("[data-all-requests]").get_attribute("data-all-requests") == "131"
            assert page.locator("[data-probe-requests]").get_attribute("data-probe-requests") == "4"
            assert "@expired:" not in page.content()
            assert page.locator("strong[data-funnel-count]").all_text_contents() == ["1", "1", "1"]
            assert "Page views\n1" in page.locator("body").inner_text()
            history = base + f"/admin/analytics?unit=custom&date_from={today - timedelta(days=91)}&date_to={day}"
            assert page.goto(history + "&page_filter=team").status == 200
            assert page.locator("[data-all-requests]").get_attribute("data-all-requests") == "4"
            assert page.goto(history).status == 200
            assert page.locator("[data-all-requests]").get_attribute("data-all-requests") == "20147"
            assert "@expired:" not in page.content()
            page.locator("#request-status-card > summary").click()
            assert "20,012 missing requests" in page.locator("#request-status-card").inner_text()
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
