from __future__ import annotations

from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from tests.e2e.common import BaseE2ETest, webapp


class CatalogJourneyE2ETests(BaseE2ETest):
    """Exercise the catalog a buyer actually sees in a live browser."""

    browser_name = "chromium"

    def search_for(self, query: str) -> None:
        trigger = self.page.locator(".nav-search-trigger")
        trigger.click()
        search = self.page.locator("#navSearchForm .nav-search-input")
        search.fill(query)
        search.press("Enter")
        self.page.wait_for_url(f"**/?q={query}")

    def test_old_product_links_and_null_recover_without_masking_unknown_products(self):
        from domains.legacy_products import LEGACY_PRODUCT_SLUGS

        client = self.page.request
        self.assertEqual(len(LEGACY_PRODUCT_SLUGS), 86)
        for slug in sorted(LEGACY_PRODUCT_SLUGS):
            response = client.get(self.base_url + "/product/" + slug, max_redirects=0)
            self.assertEqual(response.status, 301, slug)
            self.assertEqual(response.headers["location"], "/product/" + slug.split("-")[0].upper())
        missing = client.get(self.base_url + "/product/101sb-unrecognized-slug", max_redirects=0)
        self.assertEqual(missing.status, 404)
        fallback = client.get(self.base_url + "/product/null?private=discard", max_redirects=0)
        self.assertEqual(fallback.status, 302)
        self.assertEqual(fallback.headers["location"], "/")
        self.goto("/product/null")
        self.assertEqual(urlparse(self.page.url).path, "/")
        self.goto("/product/101sb-petite-double-round-cz-screwback-stud")
        self.assertEqual(urlparse(self.page.url).path, "/product/101SB")
        self.assertTrue(self.page.locator('link[rel="canonical"]').get_attribute("href").endswith("/product/101SB"))

    def test_collection_expands_in_place_with_saved_cart_and_retry(self) -> None:
        requests = []

        def load_collection(route):
            requests.append(route.request.url)
            if len(requests) == 1:
                route.fulfill(status=503)
            else:
                route.continue_()

        self.page.route("**/api/catalog/collection?*", load_collection)
        self.goto("/#section-studs")
        initial_url = self.page.url
        section = self.page.locator("#section-studs")
        cards = section.locator(".product-card")
        sections = self.page.locator(".catalog-collection-section").count()
        self.assertEqual(cards.count(), 10)
        self.assertEqual(requests, [])

        first = cards.first
        first.locator(".add-to-cart-btn").click()
        self.page.wait_for_function("document.querySelector('#section-studs .product-card').dataset.qty === '1'")
        expand = section.get_by_role("button", name="Show all Classic Studs")
        expand.click()
        section.get_by_text("Couldn’t load the rest of this collection. Try again.").wait_for()
        self.assertEqual(cards.count(), 10)
        expand.click()
        expand.wait_for(state="hidden")
        self.assertGreater(cards.count(), 10)
        self.assertEqual(first.get_attribute("data-qty"), "1")
        self.assertEqual(self.page.url, initial_url)
        self.assertEqual(self.page.locator(".catalog-collection-section").count(), sections)
        self.assertEqual(len(requests), 2)

        newest = cards.nth(10)
        image = newest.locator("img.product-img")
        image.scroll_into_view_if_needed()
        self.page.wait_for_function("img => img.complete && img.naturalWidth > 0", arg=image.element_handle())
        newest.locator(".add-to-cart-btn").click()
        self.page.wait_for_function("card => card.dataset.qty === '1'", arg=newest.element_handle())

    def test_search_recovers_real_products_and_clears_back_to_catalog(self) -> None:
        self.goto("/")
        self.assertGreater(self.page.locator(".catalog-collection-section").count(), 1)

        self.search_for("tortuga")
        results = self.page.locator("#section-search-results .product-card")
        self.assertGreater(results.count(), 0)
        self.assertEqual(self.page.locator(".catalog-collection-section").count(), 1)
        self.assertTrue(all("Turtle" in text for text in results.all_inner_texts()))
        self.assertEqual(self.page.locator(".product-card [data-tags]").count(), 0)

        self.page.locator(".nav-search-trigger").click()
        self.page.locator("#navSearchForm .nav-search-input").fill("")
        self.page.wait_for_url(self.base_url + "/")
        self.page.wait_for_function(
            "() => document.querySelectorAll('.catalog-collection-section').length > 1"
        )
        self.assertEqual(self.page.locator("#section-search-results").count(), 0)

        self.search_for("buterfly")
        self.assertGreater(self.page.locator("#section-search-results .product-card").count(), 0)
        self.assertIn(
            "Butterfly",
            self.page.locator("#section-search-results .product-card").first.inner_text(),
        )

        self.search_for("1072lsb")
        first = self.page.locator("#section-search-results .product-card").first
        self.assertEqual(first.locator(".product-detail-link").inner_text().strip(), "1072LSB")
        first.locator(".product-detail-link").click()
        self.page.wait_for_url("**/product/1072LSB?q=1072lsb")
        self.assertIn("Turtle", self.page.locator("h1.product-detail-title").inner_text())

        response = self.page.goto(
            self.base_url + "/product/does-not-exist", wait_until="domcontentloaded"
        )
        self.assertEqual(response.status, 404)
        self.assertIn("404", self.page.locator("main").inner_text())
        self.page.get_by_role("link", name="Browse Our Catalog").click()
        self.assertEqual(urlparse(self.page.url).path, "/")
        self.assertGreater(self.page.locator(".catalog-collection-section").count(), 1)

    def test_product_detail_and_order_flow_keep_real_product_image(self) -> None:
        origin = "https://catalog-media.test"
        self.enterContext(patch.dict("os.environ", {"CATALOG_MEDIA_BASE_URL": origin}))
        photo = webapp.BASE_DIR / "static/assets/trade-shows/owner-poster.jpg"
        self.page.route(f"{origin}/catalog_images/**", lambda route: route.fulfill(path=photo))
        self.goto("/")
        images = self.page.locator("img.product-img")
        self.assertGreater(images.count(), 0)
        self.assertEqual(self.page.locator('img.product-img[loading="lazy"][decoding="async"]').count(), images.count())
        self.page.wait_for_function(
            "() => [...document.querySelectorAll('.hero-logo, .brand-logo')].every(image => image.complete && image.naturalWidth > 0)"
        )
        card = self.page.locator(".product-card:has(.product-detail-link:text-is('101SB'))")
        self.assertEqual(card.count(), 1)
        thumbnail = card.locator("img.product-img").first
        thumbnail.scroll_into_view_if_needed()
        self.page.wait_for_function(
            "() => { const image = document.querySelector('.product-card img.product-img'); return image?.complete && image.naturalWidth > 0; }"
        )
        self.assertTrue(thumbnail.get_attribute("alt"))
        thumbnail_url = urlparse(thumbnail.evaluate("image => image.currentSrc"))
        self.assertEqual(thumbnail_url.netloc, "catalog-media.test")
        self.assertRegex(thumbnail_url.path, r"^/catalog_images/[a-f0-9]+/101SB[.]jpg$")
        self.assertIn(parse_qs(thumbnail_url.query)["width"][0], {"160", "320", "480", "640", "960"})

        card.locator(".product-detail-link").click()
        self.page.wait_for_url("**/product/101SB")
        self.assertIn("Micro Round CZ", self.page.locator("h1.product-detail-title").inner_text())
        self.page.wait_for_function(
            "() => { const image = document.querySelector('.product-detail-image'); return image?.complete && image.naturalWidth > 0; }"
        )
        detail_image = self.page.locator(".product-detail-image")
        detail_url = urlparse(detail_image.get_attribute("src"))
        self.assertEqual(detail_url.netloc, "catalog-media.test")
        self.assertEqual(detail_url.path, thumbnail_url.path)
        self.assertIn("320w", detail_image.get_attribute("srcset"))
        schema_types = self.page.locator('script[type="application/ld+json"]').evaluate_all(
            "scripts => scripts.map(script => JSON.parse(script.textContent)['@type'])"
        )
        self.assertNotIn("Product", schema_types)
        self.assertIn("LocalBusiness", schema_types)
        self.assertIn("WebSite", schema_types)
        self.assertEqual(self.page.locator('meta[property="og:type"]').get_attribute("content"), "product")
        self.assertTrue(self.page.locator('link[rel="canonical"]').get_attribute("href").endswith("/product/101SB"))

        self.page.locator(".product-detail-top-add-btn").click()
        self.page.wait_for_function(
            "() => Number(document.getElementById('cartCountBadge')?.textContent || 0) === 1"
        )
        self.goto("/cart")
        self.assertIn("101SB", self.page.locator("main").inner_text())
        self.assertEqual(self.page.locator(".minimal-items-table tbody tr").count(), 1)
