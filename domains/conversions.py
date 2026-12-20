"""Publish only anonymous confirmations from committed web orders."""
import hashlib
import logging
import os
import re

from sqlalchemy import Column, DateTime, MetaData, String, Table, select
from sqlalchemy.dialects.sqlite import insert

from domains.analytics_db import analytics_engine
from domains.orders import OrderRecord

confirmations = Table(
    "checkout_confirmations", MetaData(),
    Column("fingerprint", String, primary_key=True),
    Column("submitted_at", DateTime, nullable=False, index=True),
    Column("checkout", String, index=True),
)


def confirmation(order_id, submitted_at, context):
    return {
        "fingerprint": hashlib.sha256(("confirmation:" + order_id).encode()).hexdigest(),
        "submitted_at": submitted_at,
        "checkout": context if re.fullmatch(r"checkout-funnel-[0-9a-f]{64}", context or "") else None,
    }


def publish_confirmations(*, order=None, repository=None):
    if os.getenv("ANALYTICS_D1") != "1":
        return
    try:
        if order is not None:
            rows = [confirmation(order.id, order.submitted_at, order.metadata.get("checkout_analytics_context"))]
        else:
            # Reconcile during the existing outbox wake, including missed or delayed writes.
            with repository.engine.connect() as source:
                rows = [confirmation(*row) for row in source.execute(select(
                    OrderRecord.id, OrderRecord.submitted_at,
                    OrderRecord.order_metadata["checkout_analytics_context"].as_string(),
                ).where(OrderRecord.order_metadata["source"].as_string() == "web_checkout"))]
        with analytics_engine().begin() as target:
            for offset in range(0, len(rows), 30):
                target.execute(insert(confirmations).values(rows[offset:offset+30])
                               .on_conflict_do_nothing(index_elements=["fingerprint"]))
    except Exception:
        logging.getLogger(__name__).warning("Confirmation sync deferred to email recovery")
