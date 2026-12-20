"""Aggregate checkout activity against durable web orders."""

from collections import Counter, defaultdict
from hashlib import sha256
import re

from sqlalchemy import func, inspect, select

from domains.orders import OrderRecord
from domains.conversions import confirmations


TARGET_PREFIX = "action:checkout-funnel-"
ORDER_CONTEXT_KEY = "checkout_analytics_context"
BLOCKERS = {
    "client-required": "Required fields missing",
    "client-phone": "Phone or dialing code rejected",
    "client-email": "Email rejected",
    "client-location": "City, state or country rejected",
    "server-expired": "Checkout form expired",
    "server-details": "Order details rejected",
    "server-cart": "Cart or items rejected",
    "server-conflict": "Submission conflicted with an earlier attempt",
    "server-unavailable": "Order service unavailable",
}
STEPS = {"start", "details", "submit", *BLOCKERS}


def checkout_context(key: object) -> str | None:
    if isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}", key):
        return f"checkout-funnel-{sha256(key.encode('ascii')).hexdigest()}"
    return None


def summarize_checkout_funnel(connection, events, start_at, end_at):
    start_target = TARGET_PREFIX + "start"
    starts = (
        select(events.c.page_context.label("checkout"), func.min(events.c.occurred_at).label("started"))
        .where(events.c.click_target == start_target, events.c.occurred_at < end_at)
        .group_by(events.c.page_context)
        .having(func.min(events.c.occurred_at) >= start_at)
        .cte("checkout_starts")
    )
    activity = defaultdict(set)
    for checkout, target in connection.execute(
        select(starts.c.checkout, events.c.click_target)
        .select_from(starts.join(events, events.c.page_context == starts.c.checkout))
        .where(events.c.click_target.startswith(TARGET_PREFIX))
        .distinct()
    ):
        activity[checkout].add(target.removeprefix(TARGET_PREFIX))

    orders_in_range = 0
    converted = set()
    # Some synthetic analytics fixtures own only the analytics schema.
    if getattr(connection.dialect, "is_d1", False):
        orders_in_range = connection.scalar(select(func.count()).select_from(confirmations).where(
            confirmations.c.submitted_at >= start_at, confirmations.c.submitted_at < end_at
        ))
        if activity:
            converted = set(connection.scalars(select(starts.c.checkout).select_from(
                starts.join(confirmations, starts.c.checkout == confirmations.c.checkout)
            ).distinct()))
    elif connection.dialect.name != "sqlite" or inspect(connection).has_table("orders"):
        source = OrderRecord.order_metadata["source"].as_string() == "web_checkout"
        order_checkout = OrderRecord.order_metadata[ORDER_CONTEXT_KEY].as_string()
        orders_in_range = connection.scalar(select(func.count()).select_from(OrderRecord).where(
            source, OrderRecord.submitted_at >= start_at, OrderRecord.submitted_at < end_at
        ))
        if activity:
            converted = set(connection.scalars(
                select(starts.c.checkout)
                .select_from(starts.join(OrderRecord.__table__, starts.c.checkout == order_checkout))
                .where(source)
                .distinct()
            ))

    stages = Counter()
    blockers = Counter()
    for checkout, steps in activity.items():
        if checkout in converted:
            continue
        observed_blockers = steps & BLOCKERS.keys()
        if "submit" in steps or observed_blockers:
            stages["attempted"] += 1
            if not observed_blockers:
                stages["attempted_without_reason"] += 1
        elif "details" in steps:
            stages["details"] += 1
        else:
            stages["start"] += 1
        blockers.update(observed_blockers)

    return {
        "starts": len(activity),
        "converted": len(converted),
        "orders_in_range": orders_in_range,
        "dropoffs": [
            ("No details or submit observed", stages["start"]),
            ("Details entered, no submit observed", stages["details"]),
            ("Submit attempted, no order", stages["attempted"]),
        ],
        "blockers": [(label, blockers[key]) for key, label in BLOCKERS.items() if blockers[key]],
        "attempted_without_reason": stages["attempted_without_reason"],
    }
