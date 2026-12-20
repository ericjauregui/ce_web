"""Authenticated internal handoff from the order outbox to the email Worker."""

import hashlib
import os
import re
import secrets
from http.client import HTTPException, HTTPSConnection

from domains.conversions import publish_confirmations
from flask import abort, current_app, jsonify, request

from domains.emailing import _load_email_settings, make_order_email_payload


def worker_token_digest() -> str:
    digest = os.getenv("ORDER_EMAIL_WORKER_TOKEN_SHA256", "")
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else ""


def email_worker_enabled() -> bool:
    return bool(worker_token_digest()) and os.getenv("ORDER_EMAIL_WORKER_ENABLED") == "1"


def wake_order_email_worker() -> None:
    token = os.getenv("ORDER_EMAIL_QUEUE_API_TOKEN")
    account_id = os.getenv("ORDER_EMAIL_QUEUE_ACCOUNT_ID", "")
    queue_id = os.getenv("ORDER_EMAIL_QUEUE_ID", "")
    if not token or not all(re.fullmatch(r"[a-f0-9]{32}", value) for value in (account_id, queue_id)):
        return
    connection = HTTPSConnection("api.cloudflare.com", timeout=2)
    try:
        connection.request(
            "POST", f"/client/v4/accounts/{account_id}/queues/{queue_id}/messages",
            body=b'{"body":{"wake":true}}',
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        status = connection.getresponse().status
        if status != 200:
            current_app.logger.warning("Order email queue publish returned HTTP %s.", status)
    except (OSError, HTTPException):
        current_app.logger.warning("Order email queue publish failed. The outbox retains the job.")
    finally:
        connection.close()


def register_order_email_delivery(app, get_repository):
    def authenticate():
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        expected = worker_token_digest()
        if not expected or not token or not secrets.compare_digest(
            expected, hashlib.sha256(token.encode()).hexdigest()
        ):
            abort(404)

    def lease_payload():
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or type(body.get("id")) is not int or not 1 <= body["id"] <= 2**31 - 1:
            abort(400)
        if not isinstance(body.get("lease"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", body["lease"]):
            abort(400)
        return body

    @app.post("/internal/order-email/claim")
    def order_email_claim():
        authenticate()
        repository = get_repository()
        claimed = repository.claim_email_job()
        if claimed is None:
            publish_confirmations(repository=repository)
            return "", 204
        job_id, lease, order = claimed
        try:
            sender, mime = make_order_email_payload(order)
        except Exception:
            repository.finish_email_job(job_id, lease, "retry", preparing=True)
            return "", 503
        return jsonify(id=job_id, lease=lease, mime=mime, sender=sender)

    @app.post("/internal/order-email/start")
    def order_email_start():
        authenticate()
        job = lease_payload()
        return "", 204 if get_repository().start_email_job(job["id"], job["lease"]) else 409

    @app.post("/internal/order-email/finish")
    def order_email_finish():
        authenticate()
        job = lease_payload()
        outcome = job.get("outcome")
        if not isinstance(outcome, str) or outcome not in {"accepted", "failed", "retry", "review"}:
            abort(400)
        preparing = job.get("before_send") is True
        if preparing and outcome != "retry":
            abort(400)
        retry_delay = get_repository().finish_email_job(job["id"], job["lease"], outcome, preparing=preparing)
        if retry_delay is None:
            return "", 409
        return "", 204, {"X-Order-Email-Retry-Seconds": str(retry_delay)}

    @app.get("/internal/order-email/status")
    def order_email_status():
        authenticate()
        return jsonify(enabled=email_worker_enabled(), jobs=get_repository().email_job_counts(),
                       sender=_load_email_settings().graph_sender_upn)
