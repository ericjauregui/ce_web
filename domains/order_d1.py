"""Order storage over the storefront container's private Cloudflare D1 binding."""
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection, HTTPException
import json
import os
import secrets

from domains.orders import (
    CreateOrderResult, DatabaseConfigurationError, IdempotencyConflictError, OrderItemRecord,
    OrderPersistenceError, OrderRecord, OrderRepository, OrderValidationError, VALID_EMAIL_STATUSES,
    _clean_string, _saved_order,
)


def timestamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _batch(*statements):
    """One D1 transaction. Never retry a write with an unknown result here."""
    client = HTTPConnection("orders.internal", timeout=12)
    try:
        body = json.dumps(statements, ensure_ascii=False, allow_nan=False).encode()
        client.request("POST", "/", body, {"Content-Type": "application/json"})
        response = client.getresponse()
        if response.status != 200:
            raise OrderPersistenceError("Order storage unavailable")
        result = json.loads(response.read())
        if not isinstance(result, list) or len(result) != len(statements) or not all(
            isinstance(rows, list) for rows in result
        ):
            raise OrderPersistenceError("Incomplete storage response")
        return result
    except (OSError, HTTPException, ValueError):
        raise OrderPersistenceError("Order storage unavailable") from None
    finally:
        client.close()


def _lookup(column, value):
    return [
        (f"SELECT * FROM orders WHERE {column}=?", [value]),
        (f"SELECT * FROM order_items WHERE order_id=(SELECT internal_id FROM orders WHERE {column}=?) "
         "ORDER BY position", [value]),
    ]


def _snapshot(rows, items):
    if len(rows) != 1 or len(items) != rows[0]["total_distinct_items"]:
        raise OrderPersistenceError("Incomplete order snapshot")
    row = rows[0]
    for field in ("created_at", "submitted_at", "email_attempted_at", "email_sent_at"):
        if row[field]:
            row[field] = datetime.fromisoformat(row[field])
    row["order_metadata"] = json.loads(row["order_metadata"])
    record = OrderRecord(**row)
    for item in items:
        item["item_metadata"] = json.loads(item["item_metadata"])
        record.items.append(OrderItemRecord(**item))
    if sum(item.quantity for item in record.items) != record.total_quantity:
        raise OrderPersistenceError("Order quantity mismatch")
    return _saved_order(record)


def check_order_storage():
    """Exercise the private container path without selecting any customer data."""
    if os.getenv("ORDERS_D1") != "1":
        raise DatabaseConfigurationError("Order binding unavailable")
    _batch(
        ("SELECT 1 FROM orders WHERE internal_id > 0 LIMIT 1", []),
        ("SELECT 1 FROM order_items WHERE order_id > 0 LIMIT 1", []),
        ("SELECT 1 FROM order_email_jobs WHERE state='pending' LIMIT 1", []),
    )


class D1OrderRepository(OrderRepository):
    def __init__(self):
        if os.getenv("ORDERS_D1") != "1":
            raise DatabaseConfigurationError("Private order binding unavailable")

    def _persist(self, record, queue_email):
        # Only the winning UUID can populate children. The losing request reads
        # the winning snapshot by its unique retry key in the same transaction.
        columns = [c.name for c in OrderRecord.__table__.columns if c.name != "internal_id"]
        values = [getattr(record, key) for key in columns]
        values = [timestamp(v) if isinstance(v, datetime) else json.dumps(v) if isinstance(v, dict)
                  else v for v in values]
        statements = [
            (f"INSERT INTO orders ({','.join(columns)}) SELECT {','.join('?' for _ in columns)} "
             "WHERE NOT EXISTS (SELECT 1 FROM orders WHERE idempotency_key=?)",
             [*values, record.idempotency_key]),
            ("UPDATE orders SET order_number=printf('#CE%08d',internal_id) WHERE id=?", [record.id]),
        ]
        fields = [c.name for c in OrderItemRecord.__table__.columns if c.name not in {"id", "order_id"}]
        select = ",".join(f"value->>{i}" for i in range(len(fields)))
        # Keep each JSON bind well below D1's 2 MB value limit.
        for offset in range(0, len(record.items), 32):
            rows = [[json.dumps(item.item_metadata) if field == "item_metadata" else getattr(item, field)
                     for field in fields] for item in record.items[offset:offset+32]]
            statements.append((
                f"INSERT INTO order_items(order_id,{','.join(fields)}) "
                f"SELECT orders.internal_id,{select} FROM orders,json_each(?) WHERE orders.id=?",
                [json.dumps(rows, ensure_ascii=False), record.id],
            ))
        if queue_email:
            statements.append((
                "INSERT INTO order_email_jobs(id,state,available_at,attempts) "
                "SELECT internal_id,'pending',created_at,0 FROM orders WHERE id=?", [record.id],
            ))
        rows, items = _batch(*statements, *_lookup("idempotency_key", record.idempotency_key))[-2:]
        saved = _snapshot(rows, items)
        if rows[0]["payload_hash"] != record.payload_hash:
            raise IdempotencyConflictError("This submission key was already used for a different order.")
        return CreateOrderResult(saved, created=saved.id == record.id)

    def get_order(self, order_id):
        rows, items = _batch(*_lookup("id", str(order_id)))
        return _snapshot(rows, items) if rows else None

    def get_order_by_access_token(self, access_token):
        rows, items = _batch(*_lookup("access_token", str(access_token)))
        return _snapshot(rows, items) if rows else None

    def _update(self, order_id, fields):
        assignments = ",".join(f"{key}=?" for key in fields)
        _, rows, items = _batch(
            (f"UPDATE orders SET {assignments} WHERE id=?", [*fields.values(), order_id]),
            *_lookup("id", order_id),
        )
        return _snapshot(rows, items)

    def store_order_csv(self, order_id, csv_text, csv_filename):
        name = _clean_string(csv_filename, field="CSV filename", maximum=255, required=True)
        return self._update(order_id, {"csv_text": str(csv_text), "csv_filename": name})

    def record_email_delivery(self, order_id, status, *, error_message=None):
        status = str(status or "").strip().lower()
        if status not in VALID_EMAIL_STATUSES:
            raise OrderValidationError("Invalid email delivery status.")
        now = timestamp(datetime.now(timezone.utc))
        fields = {"email_status": status, "email_sent_at": now if status == "sent" else None,
                  "email_error": None}
        if status != "pending":
            fields["email_attempted_at"] = now
        if status == "failed":
            fields["email_error"] = _clean_string(error_message, field="email error", maximum=1000)
        return self._update(order_id, fields)

    def claim_email_job(self):
        now = datetime.now(timezone.utc)
        lease = secrets.token_urlsafe(24)
        _, claims = _batch(
            ("UPDATE order_email_jobs SET state='review' WHERE state='sending' AND lease_until<=?",
             [timestamp(now)]),
            ("""UPDATE order_email_jobs SET state='preparing',lease=?,lease_until=?
                WHERE id=(SELECT id FROM order_email_jobs
                    WHERE (state='pending' AND available_at<=?) OR (state='preparing' AND lease_until<=?)
                    ORDER BY available_at,id LIMIT 1) RETURNING id""",
             [lease, timestamp(now + timedelta(minutes=5)), timestamp(now), timestamp(now)]),
        )
        if not claims:
            return None
        key = claims[0]["id"]
        return key, lease, _snapshot(*_batch(*_lookup("internal_id", key)))

    def start_email_job(self, job_id, lease):
        now = datetime.now(timezone.utc)
        return bool(_batch((
            "UPDATE order_email_jobs SET state='sending',lease_until=? WHERE id=? AND lease=? "
            "AND state='preparing' AND lease_until>? RETURNING id",
            [timestamp(now + timedelta(minutes=5)), job_id, lease, timestamp(now)],
        ))[0])

    def finish_email_job(self, job_id, lease, outcome, *, preparing=False):
        # Authorize both changes with the same lease. A second callback cannot
        # match the previous state after this atomic batch commits.
        now = timestamp(datetime.now(timezone.utc))
        gate = "id=? AND lease=? AND state=?"
        keys = [job_id, lease, "preparing" if preparing else "sending"]
        updates = {
            "accepted": ("email_status='sent',email_sent_at=?,email_error=NULL", [now]),
            "failed": ("email_status='failed',email_error='Worker email delivery failed'", []),
            "review": ("email_error='Worker delivery requires reconciliation'", []),
        }
        final = "failed" if outcome == "retry" else outcome
        assignments, args = updates[final]
        terminal = " AND attempts>=4" if outcome == "retry" else ""
        retry = outcome == "retry"
        _, result = _batch(
            (f"UPDATE orders SET email_attempted_at=?,{assignments} WHERE internal_id IN "
             f"(SELECT id FROM order_email_jobs WHERE {gate}{terminal})", [now, *args, *keys]),
            (f"""UPDATE order_email_jobs SET attempts=attempts+1,lease_until=NULL,
                 state=CASE WHEN ? AND attempts<4 THEN 'pending' ELSE ? END,
                 available_at=CASE WHEN ? AND attempts<4 THEN
                    strftime('%Y-%m-%dT%H:%M:%f000+00:00',?,printf('+%d seconds',60 << attempts))
                    ELSE available_at END
                 WHERE {gate} RETURNING state,attempts""", [int(retry), final, int(retry), now, *keys]),
        )
        if not result:
            return None
        return 60 << (result[0]["attempts"] - 1) if result[0]["state"] == "pending" else 0

    def email_job_counts(self):
        rows = _batch(("SELECT state,count(*) AS n FROM order_email_jobs GROUP BY state", []))[0]
        return {row["state"]: row["n"] for row in rows}

    def web_confirmations(self):
        rows = _batch(("SELECT id,submitted_at,order_metadata->>'checkout_analytics_context' AS context "
                       "FROM orders WHERE order_metadata->>'source'='web_checkout'", []))[0]
        return [(r["id"], datetime.fromisoformat(r["submitted_at"]), r["context"]) for r in rows]
