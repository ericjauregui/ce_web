"""Exercise synthetic checkout on the local Worker and container, never production."""
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
import subprocess
from pathlib import Path

from playwright.sync_api import sync_playwright


BASE = "http://127.0.0.1:8798"
OUT = Path(".test-artifacts/orders-d1")


def local_sql(sql):
    # Use the same isolated local Wrangler state as the browser server.
    out = subprocess.check_output([
        "npx", "--offline", "wrangler", "d1", "execute", "test-orders", "--local",
        "--persist-to", os.environ["CE_TEST_D1_STATE"], "--config",
        "workers/ce-storefront/orders/local.toml", "--json", "--command", sql,
    ], env={**os.environ, "CLOUDFLARE_LOAD_DEV_VARS_FROM_DOT_ENV": "false"})
    return json.loads(out)[-1]["results"]


def callback(action, body=None):
    client = HTTPConnection("127.0.0.1", 8798, timeout=30)
    try:
        client.request("GET" if action == "status" else "POST", "/internal/order-email/" + action,
                       None if action == "status" else json.dumps(body or {}), {"Content-Type": "application/json",
                       "Authorization": "Bearer synthetic-worker-credential"})
        response = client.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if raw and response.status == 200 else None
    finally:
        client.close()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    assert local_sql("SELECT count(*) AS n FROM orders") == [{"n": 0}], "Use fresh synthetic D1 state"
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(BASE + "/") else r.abort())
        request = page.context.request
        health = request.get(BASE + "/_health?orders=1")
        assert health.status == 204 and health.headers.get("x-order-storage") == "d1"
        assert callback("status")[1]["enabled"]
        assert page.goto(BASE + "/cart").status == 200
        for count, sku in enumerate(["101SB", "102SB"], 1):
            result = page.evaluate("""async code => {
                const r = await fetch('/api/cart/add', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({code, qty: 2})
                });
                return r.json();
            }""", sku)
            assert result["total_items"] == 2 * count
        assert page.goto(BASE + "/checkout").status == 200
        form = page.locator("#checkoutForm")
        for name, value in dict(name="Synthetic Buyer", company="Wholesale Test", email="buyer@example.test",
                                phone="555-0101", address_line_1="100 Test St", postal_code="90014",
                                city="Los Angeles", notes="Synthetic local D1 order").items():
            form.locator(f'[name="{name}"]').fill(value)
        for key, value in [("PhoneCountry", "uni"), ("Country", "uni"), ("State", "California")]:
            page.locator("#checkout" + key).fill(value)
            page.locator("#checkout" + key + "Combobox .checkout-combobox__option").first.click()
        fields = form.evaluate("f => Object.fromEntries(new FormData(f))")
        # Abort after the header insert. The same cart and form must remain usable.
        local_sql("CREATE TRIGGER reject_line BEFORE INSERT ON order_items BEGIN "
                  "SELECT RAISE(ABORT,'synthetic rollback'); END;")
        try:
            with page.expect_response(lambda r: r.url == BASE + "/checkout" and r.request.method == "POST") as failed:
                form.locator("button[type=submit]").click()
            assert failed.value.status == 503
            assert "couldn't save your order" in page.get_by_role("alert").inner_text()
            assert local_sql("SELECT count(*) AS n FROM orders") == [{"n": 0}]
            assert callback("status")[1]["jobs"] == {}
            assert form.locator('[name="idempotency_key"]').input_value() == fields["idempotency_key"]
        finally:
            local_sql("DROP TRIGGER reject_line")
        pre_submit = page.context.cookies()
        with page.expect_response(lambda r: r.url == BASE + "/checkout" and r.request.method == "POST") as sent:
            form.locator("button[type=submit]").click()
        assert sent.value.status == 200, sent.value.status
        card = page.locator(".order-submitted-card")
        number = card.locator("strong").first.inner_text().split()[-1]
        assert number.startswith("#CE")
        card.screenshot(path=OUT / "confirmation.png")
        for kind in ("CSV", "PDF"):
            path = page.get_by_role("link", name="Download " + kind).get_attribute("href")
            assert path.startswith("/download/order/")
            result = page.evaluate("""async path => {
                const r = await fetch(path);
                return [r.status, r.headers.get('Cache-Control'), (await r.text()).slice(0, 500)];
            }""", path)
            assert result[0] == 200 and "no-store" in result[1], result[0]
            assert number in result[2] if kind == "CSV" else result[2].startswith("%PDF")
            assert browser.new_context().request.get(BASE + path).status == 404

        def resubmit(data):
            return page.evaluate("""async data => {
                const r = await fetch('/checkout', {method: 'POST', body: new URLSearchParams(data)});
                return [r.status, await r.text()];
            }""", data)

        # Lose the confirmation response including the updated session cookie.
        # The server must identify the retry from the durable key alone.
        page.context.clear_cookies()
        page.context.add_cookies(pre_submit)
        status, html = resubmit(fields)
        assert status == 200 and number in html, status
        page.context.clear_cookies()
        page.context.add_cookies(pre_submit)
        assert resubmit({**fields, "name": "Changed"})[0] == 409
        assert callback("status")[1]["jobs"] == {"pending": 1}
        with ThreadPoolExecutor(2) as pool:
            claims = list(pool.map(callback, ["claim", "claim"]))
            assert sorted(status for status, _ in claims) == [200, 204]
            job = next(data for status, data in claims if status == 200)
            mail = BytesParser(policy=policy.default).parsebytes(b64decode(job["mime"]))
            assert any(part.get_content_type() == "application/pdf" for part in mail.walk())
            lease = {"id": job["id"], "lease": job["lease"]}
            assert callback("finish", {**lease, "outcome": "retry", "before_send": True})[0] == 204
            assert callback("claim")[0] == 204
            local_sql("UPDATE order_email_jobs SET available_at='2000-01-01' WHERE state='pending'")
            next_job = callback("claim")[1]
            old = {"id": next_job["id"], "lease": next_job["lease"]}
            local_sql("UPDATE order_email_jobs SET lease_until='2000-01-01' WHERE state='preparing'")
            recovered = callback("claim")[1]
            assert callback("start", old)[0] == 409
            lease = {"id": recovered["id"], "lease": recovered["lease"]}
            starts = list(pool.map(lambda _: callback("start", lease)[0], range(2)))
            assert sorted(starts) == [204, 409]
        assert callback("finish", {**lease, "outcome": "accepted"})[0] == 204
        assert callback("finish", {**lease, "outcome": "retry"})[0] == 409
        assert callback("claim")[0] == 204
        state = callback("status")[1]["jobs"]
        assert state == {"accepted": 1}
        assert local_sql("SELECT email_status,total_quantity FROM orders") == [
            {"email_status": "sent", "total_quantity": 4}]
        # Simulate a crash after a send began. Recovery must quarantine the job.
        local_sql("UPDATE order_email_jobs SET state='sending',lease_until='2000-01-01'")
        assert callback("claim")[0] == 204
        assert callback("status")[1]["jobs"] == {"review": 1}
        evidence = {"number": number, "jobs": state, "starts": starts,
                    "confirmation_sha256": sha256((OUT / "confirmation.png").read_bytes()).hexdigest()}
        (OUT / "result.json").write_text(json.dumps(evidence, indent=2))
        print(evidence)
        browser.close()


if __name__ == "__main__":
    main()
