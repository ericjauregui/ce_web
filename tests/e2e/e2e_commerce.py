"""Customer-facing commerce journeys against a live local server.

Every order uses a fresh test-only SQLite database. Graph delivery is intercepted
at its transport boundary, and email files are redirected to a temporary folder.
The shared E2E runner writes screenshots, browser events, and a hash manifest.
"""

from __future__ import annotations

import base64
import hashlib
from email import policy
from email.parser import BytesParser
import io
import json
import logging
import re
import tempfile
from contextlib import ExitStack
from datetime import datetime, time, timedelta, timezone
from email.policy import SMTP
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from PIL import Image
from sqlalchemy import event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

import app as webapp
from domains import emailing
from domains.orders import OrderItemRecord, OrderPersistenceError, OrderRecord, OrderRepository
from tests.e2e.common import BaseE2ETest
from tests.e2e.page_title import TITLE_WIDTHS, assert_page_title_row, assert_page_top_gap


class CommerceE2ETests(BaseE2ETest):
    browser_name = "chromium"

    def setUp(self) -> None:
        super().setUp()
        self._temporary = tempfile.TemporaryDirectory(prefix="ce-commerce-e2e-")
        self._root = Path(self._temporary.name)
        self._stack = ExitStack()
        self._prior_repository = webapp.app.extensions.get("order_repository")
        self.repository = OrderRepository(
            f"sqlite+pysqlite:///{self._root / 'orders.sqlite3'}",
            allow_sqlite_for_tests=True,
        )
        self.repository.create_schema_for_tests()
        webapp.app.extensions["order_repository"] = self.repository
        self.sent_messages = []
        self.fail_delivery = False
        self.fail_first_delivery = False
        self._stack.enter_context(patch.dict(webapp.app.config, {
            "RATE_LIMIT_TESTING": False,
            "RATE_LIMIT_TRUST_PROXY": False,
        }))
        self._stack.enter_context(patch.dict("os.environ", {
            "EMAIL_TRANSPORT": "graph",
            "AZURE_TENANT_ID": "",
            "AZURE_CLIENT_ID": "",
            "AZURE_CLIENT_SECRET": "",
            "TENANT_ID": "local-e2e-tenant",
            "CLIENT_ID": "local-e2e-client",
            "CLIENT_SECRET": "local-e2e-secret",
            "GRAPH_SENDER_UPN": "orders@example.test",
            "SMTP_USER": "orders@example.test",
            "ORDER_BCC_EMAILS": "",
        }))
        email_dir = self._root / "email"
        for name, path in (
            ("ORDER_LOG_DIR", email_dir),
            ("ORDER_DB_PATH", email_dir / "legacy.db"),
            ("ORDER_CSV_DIR", email_dir / "csv"),
            ("ORDER_EVENT_LOG_DIR", email_dir / "events"),
        ):
            self._stack.enter_context(patch.object(emailing, name, path))
        self._stack.enter_context(patch.object(emailing, "graph_send", side_effect=self._capture_delivery))
        self._stack.enter_context(patch.object(emailing.time, "sleep", return_value=None))
        self._stack.enter_context(patch.object(emailing, "ORDER_EMAIL_MAX_RETRIES", 0))
        self._reset_email_logger()
        self.limiter = webapp.app.extensions["ce_rate_limiter"]
        self.limiter.reset()

    def tearDown(self) -> None:
        try:
            super().tearDown()
        finally:
            self.limiter.reset()
            self._reset_email_logger()
            self._stack.close()
            if self._prior_repository is None:
                webapp.app.extensions.pop("order_repository", None)
            else:
                webapp.app.extensions["order_repository"] = self._prior_repository
            self.repository.engine.dispose()
            self._temporary.cleanup()

    @staticmethod
    def _reset_email_logger() -> None:
        logger = logging.getLogger("order_email_events")
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        emailing._CURRENT_LOG_PATH = None

    def _capture_delivery(self, message, settings) -> None:
        self.sent_messages.append(message)
        if self.fail_delivery or (self.fail_first_delivery and len(self.sent_messages) == 1):
            raise OSError("local simulated Graph outage")

    def _post_json(self, path: str, body: dict):
        return self.context.request.post(
            f"{self.base_url}{path}",
            data=json.dumps(body),
            headers={"Content-Type": "application/json"},
        )

    def _add_item(self, code: str, quantity: int = 1) -> None:
        response = self._post_json("/api/cart/add", {"code": code, "qty": quantity})
        self.assertEqual(response.status, 200)

    def _fill_checkout(
        self, *, company: str = "Example Wholesale", name: str = "Synthetic Buyer",
        order_notes: str = "Please confirm availability",
    ) -> dict[str, str]:
        self.goto("/checkout")
        form = self.page.locator("#checkoutForm")
        self.assertEqual(form.count(), 1)
        form.locator('[name="name"]').fill(name)
        form.locator('[name="company"]').fill(company)
        form.locator('[name="email"]').fill("buyer@example.test")
        form.locator('[name="phone"]').fill("555-0101")
        form.locator('[name="address_line_1"]').fill("650 S Hill St")
        form.locator('[name="address_line_2"]').fill("Suite 518")
        form.locator('[name="postal_code"]').fill("90014")
        form.locator('[name="city"]').fill("Los Angeles")
        form.locator('[name="notes"]').fill(order_notes)

        self.page.locator("#checkoutPhoneCountry").fill("uni")
        self.assertIn("United States", self.page.locator("#checkoutPhoneCountryCombobox .checkout-combobox__option").first.inner_text())
        self.page.locator("#checkoutPhoneCountryCombobox .checkout-combobox__option").first.click()
        self.page.locator("#checkoutCountry").fill("uni")
        options = self.page.locator("#checkoutCountryCombobox .checkout-combobox__option")
        self.assertIn("United States", options.first.inner_text())
        option_texts = options.all_inner_texts()
        self.assertTrue(any("United Kingdom" in text for text in option_texts))
        self.assertTrue(any("United Arab Emirates" in text for text in option_texts))
        self.page.locator("#checkoutCountryCombobox .checkout-combobox__option").first.click()
        self.page.locator("#checkoutState").fill("California")
        self.page.locator("#checkoutStateCombobox .checkout-combobox__option").first.click()
        self.assertEqual(self.page.locator("#checkoutCountryKey").input_value(), "us")
        self.assertEqual(self.page.locator("#checkoutPhoneCountryCode").input_value(), "us")
        return form.evaluate("form => Object.fromEntries(new FormData(form))")

    def _submit_checkout(self) -> None:
        with self.page.expect_response(
            lambda response: urlsplit(response.url).path == "/checkout"
            and response.request.method == "POST"
        ) as sent:
            self.page.locator("#checkoutForm button[type='submit']").click()
        self.assertEqual(sent.value.status, 200)
        self.page.get_by_role("heading", name="Order Submitted", exact=True).wait_for()

    def test_checkout_funnel_reconciles_saved_orders_and_observed_blockers(self) -> None:
        from domains.site_analytics import PACIFIC_TIME, SiteAnalytics, site_analytics_events

        analytics = SiteAnalytics(self.repository.engine)
        analytics.create_schema_for_tests()
        self._stack.enter_context(patch.dict(webapp.app.extensions, {"site_analytics": analytics}))
        self.page.add_init_script("navigator.sendBeacon = () => false")
        checkout = self.page.locator("#checkoutForm")
        keys = []

        def is_funnel_beacon(response, step=None):
            if not response.url.endswith("/api/analytics/event"):
                return False
            event = response.request.post_data_json or {}
            return event.get("event_type") == "checkout_funnel" and (
                step is None or step in event.get("checkout_steps", [])
            )

        def open_checkout():
            self.context.clear_cookies()
            self._add_item(self.valid_code)
            with self.page.expect_response(lambda r: is_funnel_beacon(r, "start")) as beacon:
                self.goto("/checkout")
            self.assertEqual(beacon.value.status, 204)
            keys.append(checkout.locator('[name="idempotency_key"]').input_value())

        open_checkout()
        self.goto("/checkout")  # Reloading the same form does not create another start.
        open_checkout()
        with self.page.expect_response(lambda r: is_funnel_beacon(r, "details")):
            checkout.locator('[name="name"]').fill("Synthetic abandoned shopper")
        open_checkout()
        with self.page.expect_response(lambda r: is_funnel_beacon(r, "client-required")):
            checkout.locator('button[type="submit"]').click()
        open_checkout()
        payload = self._fill_checkout()
        self._submit_checkout()
        retry = self.context.request.post(f"{self.base_url}/checkout", form=payload)
        self.assertEqual(retry.status, 200)
        self.assertEqual(len(self.sent_messages), 1)
        open_checkout()
        self._fill_checkout()
        with patch.object(self.repository, "create_order", side_effect=OrderPersistenceError("offline")):
            with self.page.expect_response(lambda r: is_funnel_beacon(r, "server-unavailable")):
                checkout.locator('button[type="submit"]').click()

        yesterday = datetime.now(PACIFIC_TIME).date() - timedelta(days=1)
        fixture_time = datetime.combine(yesterday, time(hour=12), tzinfo=PACIFIC_TIME).astimezone(timezone.utc)
        with analytics.engine.begin() as connection:
            connection.execute(site_analytics_events.update().values(occurred_at=fixture_time))
            self.assertEqual(connection.scalar(select(func.count()).select_from(OrderRecord)), 1)
        self.goto(f"/admin/analytics?unit=custom&date_from={yesterday}&date_to={yesterday}")
        section = self.page.locator("#checkout-funnel")
        for label, value in (
            ("Checkout starts", 5), ("Starts that became orders", 1),
            ("Orders submitted in range", 0), ("No details or submit observed", 1),
            ("Details entered, no submit observed", 1), ("Submit attempted, no order", 2),
            ("Required fields missing", 1), ("Order service unavailable", 1),
        ):
            row = section.locator("[data-funnel-label]", has_text=label)
            self.assertEqual(row.locator("[data-funnel-count]").inner_text(), str(value), label)
        html = self.page.content()
        for private_value in (*keys, "Synthetic abandoned shopper", "buyer@example.test"):
            self.assertNotIn(private_value, html)

        card = self.page.get_by_role("region", name="Checkout progress")
        for width in (1280, 390):
            self.page.set_viewport_size({"width": width, "height": 900})
            with self.subTest(viewport=width):
                bounds = card.bounding_box()
                grid = card.locator("..").bounding_box()
                self.assertAlmostEqual(bounds["x"], grid["x"], delta=1)
                self.assertAlmostEqual(bounds["width"], grid["width"], delta=1)
                tiles = section.locator("div[data-funnel-label]")
                positions = [tiles.nth(index).bounding_box() for index in range(3)]
                if width == 1280:
                    self.assertAlmostEqual(positions[0]["y"], positions[2]["y"], delta=1)
                else:
                    self.assertLess(positions[0]["y"], positions[1]["y"])
                    self.assertLess(positions[1]["y"], positions[2]["y"])
                card.screenshot(path=str(self._artifact_dir() / f"checkout-progress-{width}.png"),
                                animations="disabled")

    def test_cart_controls_preserve_browser_isolation_and_notes(self) -> None:
        unknown = self._post_json("/api/cart/add", {"code": "NOT_A_PRODUCT", "qty": 1})
        self.assertEqual(unknown.status, 400)
        self.add_first_catalog_item_to_cart()
        cookie = next(cookie for cookie in self.context.cookies() if cookie["name"] == "session")
        self.assertTrue(cookie["httpOnly"])
        self.assertEqual(cookie["sameSite"], "Lax")
        self.assertGreater(cookie["expires"] - datetime.now(timezone.utc).timestamp(), 29 * 24 * 60 * 60)
        for path in ("/api/cart/count", "/api/cart/view", "/cart"):
            response = self.context.request.get(f"{self.base_url}{path}")
            self.assertEqual(response.status, 200)
            self.assertNotIn("set-cookie", response.headers, f"{path} rewrote the cart session")
        other_context = self._browser.new_context()
        try:
            other_count = other_context.request.get(f"{self.base_url}/api/cart/count")
            self.assertEqual(other_count.json()["total_items"], 0)
        finally:
            other_context.close()

        self.goto("/cart")
        self.page.locator(".qty-plus").click()
        self.page.wait_for_function(
            "() => document.querySelector('#cartTotalQty')?.textContent.trim() === '2'"
        )
        with self.page.expect_response(lambda response: "/api/cart/note" in response.url):
            self.page.locator(".item-note-input").fill("Matching pair requested")
        self.goto("/checkout")
        self.assertIn("Matching pair requested", self.page.locator(".checkout-items-table").inner_text())
        self.assertIn("2", self.page.locator(".checkout-summary-metrics").inner_text())
        self.goto("/cart")
        self.page.locator("#clearOrderBtn").click()
        self.page.get_by_role("button", name="Undo clear order").wait_for()
        self.assertEqual(self.context.request.get(f"{self.base_url}/api/cart/count").json()["total_items"], 0)
        rejected_note = self._post_json("/api/cart/note", {"code": self.valid_code, "note": "orphan"})
        self.assertEqual(rejected_note.status, 400)

    def test_checkout_queues_email_and_worker_accepts_once(self) -> None:
        token = "synthetic-worker-credential"
        self._stack.enter_context(patch.dict("os.environ", {
            "ORDER_EMAIL_WORKER_ENABLED": "1",
            "ORDER_EMAIL_QUEUE_API_TOKEN": "synthetic-queue-credential",
            "ORDER_EMAIL_QUEUE_ACCOUNT_ID": "a" * 32,
            "ORDER_EMAIL_QUEUE_ID": "b" * 32,
            "ORDER_EMAIL_WORKER_TOKEN_SHA256": hashlib.sha256(token.encode()).hexdigest(),
        }))
        self._add_item(self.valid_code)
        self._fill_checkout()
        wake_connection = self._stack.enter_context(patch("domains.order_email_delivery.HTTPSConnection"))

        def record_wake(*args, **kwargs):
            with Session(self.repository.engine) as db:
                self.assertEqual(db.scalar(select(OrderRecord)).email_status, "pending")

        wake_connection.return_value.request.side_effect = record_wake
        wake_connection.return_value.getresponse.return_value.status = 200
        self._submit_checkout()
        wake_connection.return_value.request.assert_called_once_with(
            "POST", f"/client/v4/accounts/{'a' * 32}/queues/{'b' * 32}/messages",
            body=b'{"body":{"wake":true}}',
            headers={"Authorization": "Bearer synthetic-queue-credential", "Content-Type": "application/json"},
        )
        self.assertIn("Order submitted successfully. Our sales team will be reaching out", self.page.locator("main").inner_text())
        self.assertIn("If you don't see our email, please check your spam or junk folder.", self.page.locator("main").inner_text())
        self.assertEqual(self.sent_messages, [])
        self.assertEqual(self.context.request.post(f"{self.base_url}/internal/order-email/claim").status, 404)

        def post(action, data=None):
            return self.context.request.post(f"{self.base_url}/internal/order-email/{action}",
                headers={"Authorization": f"Bearer {token}"}, data=data)

        claimed = post("claim")
        self.assertEqual(claimed.status, 200)
        self.assertEqual(claimed.headers["cache-control"], "private, no-store, max-age=0")
        job = claimed.json()
        message = BytesParser(policy=policy.default).parsebytes(base64.b64decode(job["mime"]))
        self.assertEqual(message["Subject"], "California Earrings | Wholesale Order")
        self.assertTrue(any(part.get_content_type() == "application/pdf" for part in message.walk()))
        self.assertEqual(post("claim").status, 204)
        lease = {"id": job["id"], "lease": job["lease"]}
        self.assertEqual(post("start", lease).status, 204)
        self.assertEqual(post("start", lease).status, 409)
        self.assertEqual(post("finish", {**lease, "outcome": "accepted"}).status, 204)
        self.assertEqual(post("claim").status, 204)
        with Session(self.repository.engine) as session:
            order = session.scalar(select(OrderRecord))
            self.assertEqual(order.email_status, "sent")
            self.assertEqual(self.sent_messages, [])

    def test_checkout_saves_snapshot_email_and_private_downloads(self) -> None:
        codes = [product["code"] for product in webapp.load_products()[:2]]
        self._add_item(codes[0], 2)
        self._add_item(codes[1], 3)
        note = self._post_json("/api/cart/note", {"code": codes[0], "note": "+keep paired"})
        self.assertEqual(note.status, 200)
        form_data = self._fill_checkout(
            company='=HYPERLINK("https://bad.example")',
            name="A & B <Buyer>",
            order_notes='Please confirm availability <script>alert("x")</script>',
        )
        self._submit_checkout()

        for width in TITLE_WIDTHS:
            with self.subTest(confirmation_title_width=width):
                self.page.set_viewport_size({"width": width, "height": 900})
                assert_page_title_row(self, f"order-submitted-{width}")
        self.page.set_viewport_size(self.viewport)

        order_number = self.page.locator(".order-submitted-card strong").first.inner_text().removeprefix("Order ID: ")
        self.assertRegex(order_number, r"^#CE\d{8}$")
        self.assertIn("TotalQuantity:5", re.sub(r"\s+", "", self.page.locator(".order-submitted-summary-bar").inner_text()))
        self.assertEqual(len(self.sent_messages), 1)
        message = self.sent_messages[0]
        self.assertEqual(str(message["Subject"]), "California Earrings | Wholesale Order")
        plain_receipt = message.get_body(preferencelist=("plain",)).get_content()
        html_receipt = message.get_body(preferencelist=("html",)).get_content()
        for receipt in (plain_receipt, html_receipt):
            for value in (
                "Order request received", order_number, "Pending confirmation",
                "2 unique items · Total quantity: 5", *codes,
                "+keep paired", "650 S Hill St Suite 518", "Please confirm availability",
            ):
                self.assertIn(value, receipt)
        self.assertIn("google.com/maps", html_receipt)
        self.assertIn('href="tel:+18183319292"', html_receipt)
        self.assertLess(html_receipt.index("Cell: +1 (818) 331-9292"), html_receipt.index("Office: +1 (213) 935-7272"))
        self.assertIn("A &amp; B &lt;Buyer&gt;", html_receipt)
        self.assertIn("&lt;script&gt;alert", html_receipt)
        self.assertNotIn('<script>alert("x")</script>', html_receipt)
        self.assertTrue(any(part.get_filename() == "ce_logo_full.png" for part in message.walk()))

        csv_url = self.page.get_by_role("link", name="Download CSV").get_attribute("href")
        pdf_url = self.page.get_by_role("link", name="Download PDF").get_attribute("href")
        self.assertIsNotNone(csv_url)
        self.assertIsNotNone(pdf_url)
        csv_response = self.context.request.get(f"{self.base_url}{csv_url}")
        pdf_response = self.context.request.get(f"{self.base_url}{pdf_url}")
        for response in (csv_response, pdf_response):
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["cache-control"], "private, no-store, max-age=0")
        csv_text = csv_response.text()
        self.assertIn(f"order_id,{order_number}", csv_text)
        self.assertIn("country,USA", csv_text)
        self.assertIn("'=HYPERLINK", csv_text)
        self.assertIn("'+keep paired", csv_text)
        self.assertTrue(all(code in csv_text for code in codes))
        self.assertTrue(pdf_response.body().startswith(b"%PDF"))
        self.assertGreater(len(pdf_response.body()), 1000)
        export_artifacts = self._artifact_dir()
        export_artifacts.mkdir(parents=True, exist_ok=True)
        (export_artifacts / "synthetic-order.csv").write_text(csv_text, encoding="utf-8")
        (export_artifacts / "synthetic-order.pdf").write_bytes(pdf_response.body())
        (export_artifacts / "intercepted-email.eml").write_bytes(message.as_bytes())

        other_context = self._browser.new_context()
        try:
            denied = other_context.request.get(f"{self.base_url}{csv_url}")
            self.assertEqual(denied.status, 404)
            self.assertEqual(denied.headers["cache-control"], "private, no-store, max-age=0")
        finally:
            other_context.close()

        with Session(self.repository.engine) as session:
            record = session.scalar(select(OrderRecord).where(OrderRecord.order_number == order_number))
            self.assertIsNotNone(record)
            self.assertEqual(session.scalar(select(func.count()).select_from(OrderItemRecord)), 2)
            self.assertEqual(record.email_status, "sent")
            self.assertEqual(record.total_quantity, 5)
            saved = self.repository.get_order(record.id)
            self.assertEqual(saved.customer["address_line_1"], "650 S Hill St")
            self.assertEqual(saved.customer["address_line_2"], "Suite 518")
            self.assertEqual(saved.customer["postal_code"], "90014")
            self.assertEqual(saved.customer["country_key"], "us")
            self.assertEqual([item.sku for item in saved.items], codes)
            self.assertEqual(saved.items[0].notes, "+keep paired")
            self.assertTrue({"total_amount", "currency"}.isdisjoint(OrderRecord.__table__.columns.keys()))
            self.assertTrue({"unit_price", "line_total"}.isdisjoint(OrderItemRecord.__table__.columns.keys()))

        retry = self.context.request.post(f"{self.base_url}/checkout", form=form_data)
        self.assertEqual(retry.status, 200)
        self.assertIn(order_number, retry.text())
        self.assertEqual(len(self.sent_messages), 1)
        changed = self.context.request.post(
            f"{self.base_url}/checkout", form={**form_data, "company": "Different Company"}
        )
        self.assertEqual(changed.status, 409)

    def test_large_order_email_is_compact_and_keeps_codes_on_one_line(self) -> None:
        catalog = webapp.load_products()
        longest = max(catalog, key=lambda product: len(product["code"]))
        products = [longest, *(product for product in catalog if product["code"] != longest["code"])][:67]
        # Keep full-size image input and thumbnail encoding real, using local synthetic pixels.
        source = io.BytesIO()
        Image.effect_noise((800, 800), 65).convert("RGB").save(source, format="JPEG", quality=95)
        source_bytes = source.getvalue()
        with_images = {product["image"]: source_bytes for product in products}
        self.enterContext(patch.object(emailing, "catalog_thumbnail_sources", return_value=with_images))
        self.assertEqual(len(products), 67)
        for index, product in enumerate(products):
            self._add_item(product["code"], 999 if index == 0 else 1)
        long_note = "Please keep these paired. " + "Long unbroken note " + "X" * 350
        for product, note in ((products[0], long_note), (products[1], "Pair these")):
            response = self._post_json("/api/cart/note", {"code": product["code"], "note": note})
            self.assertEqual(response.status, 200)
        self._fill_checkout()
        self._submit_checkout()
        self.assertEqual(len(self.sent_messages), 1)
        message = self.sent_messages[0]
        mime = message.as_bytes(policy=SMTP)
        html = message.get_body(preferencelist=("html",)).get_content()
        plain = message.get_body(preferencelist=("plain",)).get_content()
        for index, product in enumerate(products):
            quantity = 999 if index == 0 else 1
            self.assertIn(f"{product['code']} | Qty: {quantity}", plain)
        self.assertIn(long_note, plain)
        csv_url = self.page.get_by_role("link", name="Download CSV").get_attribute("href")
        self.assertIn(long_note, self.context.request.get(f"{self.base_url}{csv_url}").text())
        preview = html
        image_parts = [part for part in message.walk() if part.get_content_maintype() == "image"]
        thumbnail_names = {Path(product["image"]).with_suffix(".jpg").name for product in products}
        product_parts = [part for part in image_parts if part.get_filename() in thumbnail_names]
        for part in image_parts:
            cid = str(part["Content-ID"])[1:-1]
            encoded = base64.b64encode(part.get_payload(decode=True)).decode("ascii")
            preview = preview.replace(f"cid:{cid}", f"data:{part.get_content_type()};base64,{encoded}")
        artifacts = self._artifact_dir()
        artifacts.mkdir(parents=True, exist_ok=True)
        (artifacts / "intercepted-email.eml").write_bytes(mime)
        (artifacts / "email-size.json").write_text(json.dumps({
            "item_count": len(products), "mime_bytes": len(mime),
            "original_product_image_bytes": sum(len(data) for data in with_images.values()),
            "inline_product_image_bytes": sum(len(part.get_payload(decode=True)) for part in product_parts),
            "pdf_bytes": sum(len(part.get_payload(decode=True)) for part in message.iter_attachments()
                             if part.get_content_type() == "application/pdf"),
        }, indent=2) + "\n")
        self.page.set_content(preview, wait_until="load")
        (artifacts / "receipt-preview.html").write_text(preview, encoding="utf-8")
        for width in (320, 375, 600, 800):
            with self.subTest(email_width=width):
                self.page.set_viewport_size({"width": width, "height": 900})
                self.page.screenshot(path=str(artifacts / f"receipt-{width}.png"))
                self.assertTrue(self.page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth"
                ))
                quantity_header = self.page.get_by_role("columnheader", name="Qty", exact=True)
                self.assertTrue(quantity_header.evaluate("""header => {
                    const text = document.createRange();
                    text.selectNodeContents(header);
                    return text.getClientRects().length === 1
                        && text.getBoundingClientRect().width <= header.clientWidth;
                }"""))
                rows = self.page.locator("table:has(> thead) > tbody > tr")
                self.assertEqual(rows.count(), 67)
                rendered_codes = rows.locator("td strong").all_inner_texts()
                self.assertCountEqual(rendered_codes, [product["code"] for product in products])
                for index in range(rows.count()):
                    row = rows.nth(index)
                    self.assertTrue(row.locator("td strong").evaluate("""code => {
                        const range = document.createRange(); range.selectNodeContents(code);
                        const bounds = range.getBoundingClientRect();
                        const cell = code.closest('td').getBoundingClientRect();
                        return range.getClientRects().length === 1 && bounds.right <= cell.right;
                    }"""))
                rows_by_code = {code: rows.nth(index) for index, code in enumerate(rendered_codes)}
                first_row = rows_by_code[products[0]["code"]]
                second_row = rows_by_code[products[1]["code"]]
                third_row = rows_by_code[products[2]["code"]]
                note_cell = first_row.locator("td").nth(2)
                self.assertTrue(note_cell.text_content().endswith("…"))
                self.assertTrue(note_cell.evaluate("""cell => {
                    const text = cell.firstElementChild;
                    const style = getComputedStyle(text);
                    return style.textOverflow === 'ellipsis' && style.overflow === 'hidden'
                        && style.whiteSpace === 'nowrap' && text.scrollWidth > text.clientWidth;
                }"""))
                self.assertEqual(second_row.locator("td").nth(2).locator("div").text_content(), "Pair these")
                self.assertEqual(third_row.locator("td").nth(2).locator("div").text_content(), "")
                self.assertEqual(first_row.locator("td").last.inner_text(), "999")
        self.assertEqual(len(product_parts), 67)
        for part in product_parts:
            data = part.get_payload(decode=True)
            self.assertEqual(part.get_content_type(), "image/jpeg")
            self.assertLess(len(data), 12 * 1024)
            with Image.open(io.BytesIO(data)) as thumbnail:
                self.assertLessEqual(max(thumbnail.size), 112)
        self.assertLess(len(mime), 1024 * 1024, "A 67-item receipt must stay below 1 MiB including its PDF")

    def test_email_outage_keeps_durable_order_and_download(self) -> None:
        self.fail_delivery = True
        self._add_item(self.valid_code, 2)
        self._fill_checkout()
        self._submit_checkout()
        self.assertIn("order was saved", self.page.locator(".order-submitted-card").inner_text())
        self.assertGreaterEqual(len(self.sent_messages), 1)
        with Session(self.repository.engine) as session:
            record = session.scalar(select(OrderRecord))
            self.assertIsNotNone(record)
            self.assertEqual(record.email_status, "failed")
            self.assertEqual(record.total_quantity, 2)
        csv_url = self.page.get_by_role("link", name="Download CSV").get_attribute("href")
        self.assertEqual(self.context.request.get(f"{self.base_url}{csv_url}").status, 200)
        self.assertEqual(self.context.request.get(f"{self.base_url}/api/cart/count").json()["total_items"], 0)

    def test_transient_email_failure_uses_fallback_without_duplicate_order(self) -> None:
        self.fail_first_delivery = True
        self._add_item(self.valid_code)
        self._fill_checkout()
        self._submit_checkout()
        self.assertEqual(len(self.sent_messages), 2)
        with Session(self.repository.engine) as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(OrderRecord)), 1)
            record = session.scalar(select(OrderRecord))
            self.assertEqual(record.email_status, "sent")
        event_logs = list((self._root / "email" / "events").glob("*.log"))
        self.assertEqual(len(event_logs), 1)
        self.assertIn('"event_type": "fallback_email_success"', event_logs[0].read_text())

    def test_database_write_failure_keeps_cart_and_hides_driver_details(self) -> None:
        self._add_item(self.valid_code)
        self._fill_checkout()

        def fail_item_insert(connection, cursor, statement, parameters, context, executemany):
            if "INSERT INTO order_items" in statement:
                raise OperationalError(statement, parameters, RuntimeError("private driver detail"))

        event.listen(self.repository.engine, "before_cursor_execute", fail_item_insert)
        try:
            with self.page.expect_response(
                lambda response: urlsplit(response.url).path == "/checkout"
                and response.request.method == "POST"
            ) as sent:
                self.page.locator("#checkoutForm button[type='submit']").click()
            self.assertEqual(sent.value.status, 503)
            self.assertIn("couldn't save your order", self.page.get_by_role("alert").inner_text())
            self.assertNotIn("private driver detail", self.page.content())
            self.assertEqual(self.context.request.get(f"{self.base_url}/api/cart/count").json()["total_items"], 1)
            with Session(self.repository.engine) as session:
                self.assertEqual(session.scalar(select(func.count()).select_from(OrderRecord)), 0)
                self.assertEqual(session.scalar(select(func.count()).select_from(OrderItemRecord)), 0)
            self.assertEqual(self.sent_messages, [])
        finally:
            event.remove(self.repository.engine, "before_cursor_execute", fail_item_insert)

    def test_rate_limit_preserves_cart_and_public_cache_boundaries(self) -> None:
        with patch.dict(webapp.app.config, {
            "RATE_LIMIT_TESTING": True,
            "CART_RATE_LIMIT": "2 per minute",
            "CHECKOUT_RATE_LIMIT": "2 per minute",
        }):
            self._add_item(self.valid_code)
            self.assertEqual(self._post_json("/api/cart/note", {"code": self.valid_code, "note": "Keep"}).status, 200)
            blocked = self._post_json("/api/cart/clear", {})
            self.assertEqual(blocked.status, 429)
            self.assertGreater(int(blocked.headers["retry-after"]), 0)
            self.assertEqual(blocked.headers["cache-control"], "private, no-store, max-age=0")
            spoofed = self.context.request.post(
                f"{self.base_url}/api/cart/clear",
                data="{}",
                headers={"Content-Type": "application/json", "X-Forwarded-For": "198.51.100.99"},
            )
            self.assertEqual(spoofed.status, 429)
            self.assertEqual(self.context.request.get(f"{self.base_url}/api/cart/count").json()["total_items"], 1)
            self.goto("/checkout")
            self.assertEqual(self.page.locator("#checkoutForm").count(), 1)
            key = self.page.locator('[name="idempotency_key"]').input_value()
            for expected in (400, 400, 429):
                response = self.context.request.post(
                    f"{self.base_url}/checkout", form={"idempotency_key": key, "name": "Incomplete"}
                )
                self.assertEqual(response.status, expected)
            self.assertIn("Your cart is still saved", response.text())
            self.assertEqual(self.context.request.get(f"{self.base_url}/api/cart/count").json()["total_items"], 1)
            self._fill_checkout()
            with self.page.expect_response(
                lambda response: urlsplit(response.url).path == "/checkout"
                and response.request.method == "POST"
            ) as limited_submission:
                self.page.locator("#checkoutForm button[type='submit']").click()
            self.assertEqual(limited_submission.value.status, 429)
            self.page.get_by_role("heading", name="Please try again shortly").wait_for()
            assert_page_top_gap(self, 'main > section > .card', 'rate-limit-top-gap')

        home = self.goto("/")
        self.assertEqual(home.headers["cache-control"], "private, no-store, max-age=0")
        css_href = self.page.locator('link[href*="/static/css/styles/base.css?v="]').first.get_attribute("href")
        self.assertIsNotNone(css_href)
        current = self.context.request.get(f"{self.base_url}{css_href}")
        forged = self.context.request.get(f"{self.base_url}{urlsplit(css_href).path}?v=forged")
        self.assertEqual(current.headers["cache-control"], "public, max-age=31536000, immutable")
        self.assertEqual(forged.headers["cache-control"], "public, max-age=300, must-revalidate")
        self.assertNotIn("set-cookie", current.headers)
        missing = self.context.request.get(f"{self.base_url}/missing-page")
        self.assertEqual(missing.headers["cache-control"], "private, no-store, max-age=0")


    def test_confirmation_and_download_tracking_excludes_private_tokens(self) -> None:
        """A durable local order is a conversion; clicks must never store access tokens."""
        from domains.site_analytics import SiteAnalytics, site_analytics_events
        prior = webapp.app.extensions.get("site_analytics")
        analytics = SiteAnalytics(self.repository.engine)
        analytics.create_schema_for_tests()
        webapp.app.extensions["site_analytics"] = analytics
        events = []
        statuses = []
        self.page.expose_function("auditPayload", lambda payload: events.append(payload))
        self.page.add_init_script("""
          const beacon = navigator.sendBeacon.bind(navigator);
          navigator.sendBeacon = (url, body) => {
            const sent = beacon(url, body);
            if (sent && url === '/api/analytics/event') body.text().then(text => window.auditPayload(JSON.parse(text)));
            return sent;
          };
        """)
        self.page.on("response", lambda response: statuses.append(response.status)
            if response.url.endswith("/api/analytics/event") else None)
        try:
            self._add_item(self.valid_code)
            self._fill_checkout()
            self._submit_checkout()
            self.page.wait_for_timeout(300)
            self.assertTrue(any(event.get('page_path') == '/order-submitted' for event in events), events)
            # WebKit download navigation stalls the single-threaded local server.
            # Chromium verifies actual downloads; WebKit verifies the real click
            # and stored analytics while cancelling only the default navigation.
            if self.browser_name == 'webkit':
                self.page.evaluate("""() => document.addEventListener('click', event => {
                    if (event.target.closest('a[href^="/download/order/"]')) event.preventDefault();
                })""")
            for kind in ('csv', 'pdf'):
                link = self.page.get_by_role('link', name=f'Download {kind.upper()}', exact=True)
                if self.browser_name == 'webkit':
                    link.click(no_wait_after=True)
                else:
                    with self.page.expect_download():
                        link.click(no_wait_after=True)
                self.page.wait_for_timeout(200)
                self.assertTrue(any(event.get('click_target') == f'action:download-order-{kind}' for event in events), events)
            self.page.wait_for_timeout(1100)
            self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
            self.page.wait_for_timeout(100)
            self.assertFalse(any(item['event_type'] == 'page_duration'
                and item['page_path'] == '/order-submitted' for item in events))
            self.assertEqual(sum(item.get('click_target') == 'action:checkout-submit' for item in events), 1)
            self.assertTrue(statuses and all(status == 204 for status in statuses))
            pdf_path = self.page.get_by_role('link', name='Download PDF').get_attribute('href')
            token = pdf_path.split('/')[-1].removesuffix('.pdf')
            # Rejecting another browser's download also must not store its private URL.
            other = self._browser.new_context()
            try:
                self.assertEqual(other.request.get(f'{self.base_url}{pdf_path}').status, 404)
            finally:
                other.close()
            with analytics.engine.connect() as connection:
                stored = list(connection.execute(select(site_analytics_events)).mappings())
                from domains.site_analytics import site_request_status_daily_counts
                stored_statuses = list(connection.execute(select(site_request_status_daily_counts)).mappings())
            self.assertNotIn(token, str(stored))
            self.assertNotIn(token, str(stored_statuses))
            self.assertNotIn(token, json.dumps(events))
            self.assertTrue(any(row['page_path'] == '/order-submitted' for row in stored))
            self.assertNotIn('buyer@example.test', str(stored))
            root = self._artifact_dir()
            root.mkdir(parents=True, exist_ok=True)
            (root / 'analytics-network.json').write_text(json.dumps({'events': events, 'responses': statuses}, indent=2) + '\n')
        finally:
            if prior is None:
                webapp.app.extensions.pop('site_analytics', None)
            else:
                webapp.app.extensions['site_analytics'] = prior
