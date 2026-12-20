"""Daily Pacific retention for the two analytics D1 response counters."""
import json
from datetime import date, timedelta

from domains.analytics_db import _request
from domains.site_analytics import is_discovery_path, discard_request_status


def _bucket(path):
    if path == "/":
        return "home"
    if path in ("/cart", "/checkout"):
        return "cart"
    if path == "/team" or path.startswith("/team/"):
        return "team"
    if path in ("/connect", "/trade-shows"):
        return "trade-shows"
    return "other"


def _site_link(path):
    return path.split("/", 2)[1] in {
        "", "about", "cart", "catalog", "checkout", "connect", "contact", "download",
        "faq", "faqs", "privacy", "product", "reels", "team", "trade-shows",
    }


def _compact(table, keys):
    # Exact day/path pairs. Re-read counts inside the transaction so a concurrent
    # retry sees only remaining originals. No incoming URL can start with @.
    pairs = json.dumps(keys, separators=(",", ":"))
    statements = []
    if any(key[2] for key in keys):
        statements.append([f"""
            INSERT INTO {table}(event_date,page_path,status_code,request_count)
            SELECT c.event_date,j.value->>2,404,sum(c.request_count)
            FROM json_each(?) AS j CROSS JOIN {table} AS c
            WHERE c.event_date=j.value->>0 AND c.page_path=j.value->>1
              AND c.status_code=404 AND j.value->>2 IS NOT NULL
            GROUP BY c.event_date,j.value->>2
            ON CONFLICT(event_date,page_path,status_code) DO UPDATE SET
                request_count=request_count+excluded.request_count
        """, [pairs]])
    statements.append([f"""
        DELETE FROM {table} WHERE status_code=404 AND (event_date,page_path) IN
            (SELECT value->>0,value->>1 FROM json_each(?))
    """, [pairs]])
    _request("retention", statements)


def prune_statuses(today: date, *, initial: bool):
    recent = (today - timedelta(days=30)).isoformat()
    site = (today - timedelta(days=90)).isoformat()
    end = (today + timedelta(days=1)).isoformat() if initial else recent
    totals = {"probes": 0, "discovery": 0, "expired": 0}
    for table in ("site_request_status_daily_counts", "legacy_site_request_status_daily_counts"):
        cursor = ("", "")
        while True:
            rows = _request(f"""
                SELECT event_date,page_path,request_count FROM {table}
                WHERE status_code=404 AND event_date<? AND page_path LIKE '/%'
                  AND (event_date,page_path) > (?,?)
                ORDER BY event_date,page_path LIMIT 2000
            """, [[end, *cursor]])["rows"]
            if not rows:
                break
            keys = []
            for day, path, count in rows:
                if discard_request_status(path, 404):
                    totals["discovery" if is_discovery_path(path) else "probes"] += count
                    keys.append([day, path, None])
                elif day < (site if _site_link(path) else recent):
                    totals["expired"] += count
                    keys.append([day, path, "@expired:" + _bucket(path)])
            for start in range(0, len(keys), 800):
                _compact(table, keys[start:start + 800])
            cursor = rows[-1][:2]
    if initial:
        receipts = _request("SELECT event_id,page_path FROM site_request_status_receipts WHERE status_code=404",
                            [[]])["rows"]
        ids = [key for key, path in receipts if path and discard_request_status(path, 404)]
        for start in range(0, len(ids), 800):
            _request("DELETE FROM site_request_status_receipts WHERE status_code=404 AND event_id IN "
                     "(SELECT value FROM json_each(?))", [[json.dumps(ids[start:start + 800])]])
    return totals
