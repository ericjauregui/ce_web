"""Authenticated internal handoff from the order outbox to the email Worker."""

import hashlib
import os
import re
import secrets

from flask import abort, jsonify, request

from domains.emailing import _load_email_settings, make_order_email_payload


def worker_token_digest() -> str:
    digest = os.getenv("ORDER_EMAIL_WORKER_TOKEN_SHA256", "")
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else ""


def email_worker_enabled() -> bool:
    return bool(worker_token_digest()) and os.getenv("ORDER_EMAIL_WORKER_ENABLED") == "1"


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
        saved = get_repository().finish_email_job(job["id"], job["lease"], outcome, preparing=preparing)
        return "", 204 if saved else 409

    @app.get("/internal/order-email/status")
    def order_email_status():
        authenticate()
        return jsonify(enabled=email_worker_enabled(), jobs=get_repository().email_job_counts(),
                       sender=_load_email_settings().graph_sender_upn)
