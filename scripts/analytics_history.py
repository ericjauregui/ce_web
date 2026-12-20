"""Build private, replayable D1 query batches from a single read-only Neon snapshot."""
import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from dotenv import dotenv_values
import psycopg

from domains.analytics_db import _encode
from domains.conversions import confirmation
from domains.site_analytics import site_analytics_events


def snapshot(db):
    columns = list(site_analytics_events.c.keys())
    rows = []
    for key, *fields in db.execute(f"SELECT {','.join(columns)} FROM site_analytics_events ORDER BY id"):
        if not 0 < key < 2**31:
            raise ValueError("Legacy event ID outside reserved range")
        rows.append([key - 2**31, *fields])
    yield "site_analytics_events", columns, rows

    counts = Counter()
    for day, path, status, count in db.execute(
        "SELECT event_date,page_path,status_code,request_count FROM site_request_status_daily_counts"
    ):
        path = re.sub(r"^/download/order/[^/]+[.](pdf|csv)$", r"/download/order/file.\1", path)
        counts[day, path, status] += count
    yield "legacy_site_request_status_daily_counts", ["event_date", "page_path", "status_code", "request_count"], [
        [*key, count] for key, count in sorted(counts.items())
    ]
    columns = "event_date,trade_show_key,trade_show_name,booth,action,count,updated_at"
    yield "legacy_connect_event_counts", columns.split(","), db.execute(
        f"SELECT {columns} FROM connect_event_counts ORDER BY 1,2,4,5"
    ).fetchall()
    yield "site_request_status_receipts", ["event_id", "event_date"], db.execute(
        "SELECT event_id,event_date FROM site_request_status_receipts ORDER BY 1"
    ).fetchall()
    yield "checkout_confirmations", ["fingerprint", "submitted_at", "checkout"], [
        list(confirmation(*row).values()) for row in db.execute(
            "SELECT id,submitted_at,order_metadata->>'checkout_analytics_context' FROM orders "
            "WHERE order_metadata->>'source'='web_checkout' ORDER BY id"
        )
    ]


def batches(table, columns, rows):
    fields = ",".join(columns)
    values = ",".join(f"value->>{i}" for i in range(len(columns)))
    source = f"SELECT {values} FROM json_each(?)"
    conflict = {
        "legacy_site_request_status_daily_counts": "DO UPDATE SET request_count=excluded.request_count",
        "legacy_connect_event_counts": "DO UPDATE SET count=excluded.count,updated_at=excluded.updated_at,"
                                        "trade_show_name=excluded.trade_show_name",
    }.get(table, "DO NOTHING")
    sql = f"INSERT INTO {table}({fields}) {source} WHERE true ON CONFLICT {conflict}"
    verify = f"SELECT count(*) AS missing FROM ({source} EXCEPT SELECT {fields} FROM {table})"
    for i in range(0, len(rows), 2000):
        data = json.dumps(rows[i:i+2000], default=_encode, separators=(",", ":"))
        yield {"sql": sql, "verify": verify, "params": [data]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    args.directory.mkdir(mode=0o700)
    url = os.environ.get("DATABASE_URL_UNPOOLED") or dotenv_values(".env")["DATABASE_URL_UNPOOLED"]
    with psycopg.connect(url, options="-c default_transaction_read_only=on") as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        for table, columns, rows in snapshot(db):
            digest = sha256()
            for i, batch in enumerate(batches(table, columns, rows)):
                content = json.dumps(batch).encode()
                digest.update(content)
                (args.directory / f"{table}-{i:04d}.json").write_bytes(content)
            print(table, len(rows), digest.hexdigest())


if __name__ == "__main__":
    main()
