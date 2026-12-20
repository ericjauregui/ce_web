from __future__ import annotations

import json
import re
import time as clock

from datetime import datetime, time, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import QueuePool

import app as webapp
from domains.connect_analytics import ConnectAnalytics, connect_event_counts
from domains.site_analytics import (
    SiteAnalytics, resolve_dashboard_range, site_analytics_events, site_request_status_daily_counts,
)
from tests.e2e.common import BaseE2ETest
from tests.e2e.page_title import assert_page_top_gap


class SiteAnalyticsDashboardE2ETests(BaseE2ETest):
    def setUp(self) -> None:
        super().setUp()
        # Background media can monopolize the single-threaded local test server.
        # Playback is covered separately; these tests verify tracking and storage.
        self.page.route(re.compile(r'/static/reels/[^?]+\.mp4(?:\?.*)?$', re.I),
            lambda route: route.fulfill(status=204, body=''))
        self.prior_analytics = webapp.app.extensions.get("site_analytics")
        self.prior_connect_analytics = webapp.app.extensions.get("connect_analytics")
        engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            # Concurrent browser beacons must take turns using the single in-memory database.
            poolclass=QueuePool, pool_size=1, max_overflow=0,
        )
        self.analytics = SiteAnalytics(engine)
        self.analytics.create_schema_for_tests()
        self.connect_analytics = ConnectAnalytics(engine)
        self.connect_analytics.create_schema_for_tests()
        webapp.app.extensions["connect_analytics"] = self.connect_analytics
        webapp.app.extensions["site_analytics"] = self.analytics
        self.primary_session = "a" * 64
        self.secondary_session = "b" * 64
        self.long_session = "c" * 64
        self.analytics.record(
            session_hash=self.primary_session,
            event_type="page_view",
            page_path="/",
            referrer_host="newsletter.example",
            utm_source="newsletter",
            utm_medium="email",
            utm_campaign="fall-launch",
        )
        self.analytics.record(
            session_hash=self.primary_session,
            event_type="page_view",
            page_path="/connect",
            page_context="jis-fall-2026",
        )
        self.analytics.record(
            session_hash=self.primary_session,
            event_type="page_view",
            page_path="/checkout",
        )
        self.analytics.record(
            session_hash=self.primary_session,
            event_type="page_duration",
            page_path="/checkout",
            duration_seconds=75,
        )
        self.analytics.record(
            session_hash=self.primary_session,
            event_type="checkout_field",
            page_path="/checkout",
            field_key="name",
        )
        self.analytics.record(
            session_hash=self.primary_session,
            event_type="checkout_field",
            page_path="/checkout",
            field_key="email",
        )
        self.analytics.record(
            session_hash=self.primary_session,
            event_type="click",
            page_path="/connect",
            page_context="jis-fall-2026",
            click_target="external:whatsapp",
        )
        self.analytics.record(
            session_hash=self.secondary_session,
            event_type="page_view",
            page_path="/team",
            referrer_host="google.com",
        )
        for page_path in (
            "/", "/catalog", "/product/test", "/checkout", "/connect", "/team", "/trade-shows",
        ):
            self.analytics.record(
                session_hash=self.long_session,
                event_type="page_view",
                page_path=page_path,
            )
        self.connect_analytics.record(
            action="visit",
            event={"key": "jis-fall-2026", "name": "JIS Miami", "booth": "117"},
        )
        self.connect_analytics.record(
            action="whatsapp",
            event={"key": "jis-fall-2026", "name": "JIS Miami", "booth": "117"},
        )
        self.analytics.record(
            session_hash=self.primary_session,
            event_type="click",
            page_path="/catalog",
            click_target="action:add-to-order",
        )
        for click_target in (
            "action:toggle-navigation",
            "action:play-video-1",
            "action:turn-video-sound-on",
        ):
            self.analytics.record(
                session_hash=self.primary_session,
                event_type="click",
                page_path="/",
                click_target=click_target,
            )
        for _ in range(4):
            self.analytics.record_request_status(page_path="/", status_code=200)
        self.analytics.record_request_status(page_path="/missing-fixture", status_code=404)
        self.fixture_date = datetime.now(ZoneInfo("America/Los_Angeles")).date() - timedelta(days=1)
        fixture_time = datetime.combine(
            self.fixture_date,
            time(hour=18),
            tzinfo=ZoneInfo("America/Los_Angeles"),
        ).astimezone(timezone.utc)
        with engine.begin() as connection:
            connection.execute(site_analytics_events.update().values(occurred_at=fixture_time))
            connection.execute(connect_event_counts.update().values(event_date=self.fixture_date))
            connection.execute(
                site_request_status_daily_counts.update().values(event_date=self.fixture_date)
            )
        self.addCleanup(self._restore_analytics_state)

    def _restore_analytics_state(self) -> None:
        if self.prior_analytics is None:
            webapp.app.extensions.pop("site_analytics", None)
        else:
            webapp.app.extensions["site_analytics"] = self.prior_analytics
        if self.prior_connect_analytics is None:
            webapp.app.extensions.pop("connect_analytics", None)
        else:
            webapp.app.extensions["connect_analytics"] = self.prior_connect_analytics
        self.analytics.engine.dispose()

    def test_session_start_attribution_and_generic_connect_events(self) -> None:
        """Repeat views, changed tags, ties, older starts and click-only sessions
        must not inflate attribution. Direct and all tails must partition starts;
        displayed shares must total 100%, including collapsed Others.
        Removing booth must combine same-event/action counts without losing data.
        """
        from decimal import Decimal
        at = datetime.combine(self.fixture_date, time(hour=10),
            tzinfo=ZoneInfo('America/Los_Angeles')).astimezone(timezone.utc)
        with self.analytics.engine.begin() as connection:
            connection.execute(site_analytics_events.delete())
            connection.execute(connect_event_counts.delete())
            for index in range(13):
                session_hash = f'{index + 1:064x}'
                connection.execute(site_analytics_events.insert().values(
                    occurred_at=at, session_id_hash=session_hash, event_type='page_view',
                    page_path=f'/landing-{index:02}',
                    referrer_host=None if index == 0 else f'start-{index:02}.example',
                    utm_source=None if index == 0 else f'source-{index:02}',
                    utm_medium=None if index == 0 else 'email',
                    utm_campaign=None if index == 0 else f'campaign-{index:02}',
                ))
                connection.execute(site_analytics_events.insert().values(
                    occurred_at=at, session_id_hash=session_hash, event_type='page_view',
                    page_path='/return-path', referrer_host='later.example',
                    utm_source='later-source', utm_medium='social', utm_campaign='later-campaign',
                ))
            # Insert a returning view before its older start to test chronological ranking.
            for occurred_at, page_path in ((at, '/return-path'), (at-timedelta(days=1), '/prior-start')):
                connection.execute(site_analytics_events.insert().values(
                    occurred_at=occurred_at, session_id_hash='e'*64, event_type='page_view',
                    page_path=page_path, referrer_host='older.example', utm_source='older-source',
                ))
            connection.execute(site_analytics_events.insert().values(
                occurred_at=at, session_id_hash='f'*64, event_type='click',
                page_path='/return-path', click_target='action:add-to-order',
            ))
            for key, name, booth, count in (('', '', '', 2), ('', '', '117', 3),
                                           ('same-event', 'Same Event', '100', 4),
                                           ('same-event', 'Same Event', '200', 6)):
                connection.execute(connect_event_counts.insert().values(
                    event_date=self.fixture_date, trade_show_key=key, trade_show_name=name,
                    booth=booth, action='visit', count=count, updated_at=at,
                ))
        query = f'?range=custom&date_from={self.fixture_date}&date_to={self.fixture_date}'
        self.goto('/admin/analytics'+query)
        assert_page_top_gap(self, '.analytics-heading', 'analytics-top-gap')
        self.assertEqual(self.page.locator('.analytics-grid > .analytics-card').first.get_attribute('id'),
                         'connect-title-card')
        connect = self.page.locator('#connect-title-card')
        self.assertEqual(connect.locator('thead th').all_inner_texts(), ['Event', 'Action', 'Events', '% of events'])
        self.assertEqual(connect.locator('tbody tr').count(), 2)
        self.assertIn('Generic', connect.inner_text())
        self.assertIn('10', connect.inner_text())
        self.assertIn('5', connect.inner_text())
        for key in ('sources', 'campaigns'):
            card = self.page.locator(f'#{key}-table').locator('xpath=../..')
            self.assertEqual(card.get_attribute('data-session-starts'), '13')
            self.assertIn('Direct', card.inner_text())
            self.assertNotIn('later', card.inner_text())
            self.assertNotIn('older', card.inner_text())
            top = self.page.locator(f'#{key}-table > tbody > tr')
            others = self.page.locator(f'#{key}-others')
            self.assertEqual(top.count(), 5)
            self.assertEqual(others.get_attribute('data-other-count'), '8')
            shares = [Decimal(row.locator('td').last.inner_text().strip('%')) for row in top.all()]
            shares.append(Decimal(others.locator('summary strong').last.inner_text().strip('%')))
            self.assertEqual(sum(shares), 100)
            others.locator('summary').click()
            self.assertEqual(others.locator('tbody tr').count(), 8)
            all_rows = top.all() + others.locator('tbody tr').all()
            self.assertEqual(sum(int(row.locator('td').nth(-2).inner_text()) for row in all_rows), 13)
            self.assertEqual(sum(Decimal(row.locator('td').last.inner_text().strip('%')) for row in all_rows), 100)
            self.assertNotIn('later', card.inner_text())
            self.assertNotIn('older', card.inner_text())
            others.locator('summary').click()
        root = self._artifact_dir()
        root.mkdir(parents=True, exist_ok=True)
        self.page.set_viewport_size({'width':390, 'height':844})
        self.assertLessEqual(self.page.evaluate('document.documentElement.scrollWidth'), 390)
        connect.screenshot(path=str(root/'connect-events-mobile.png'), style='.navbar {visibility:hidden}')
        self.goto('/admin/analytics'+query+'&page_filter=path:/return-path')
        for title in ('sources', 'campaigns'):
            card = self.page.locator(f'#{title}-title').locator('xpath=../../..')
            self.assertEqual(card.get_attribute('data-session-starts'), '0')
            self.assertIn('No session starts', card.inner_text())
        self.goto('/admin/analytics'+query+'&page_filter=path:/landing-00')
        for key in ('sources', 'campaigns'):
            row = self.page.locator(f'#{key}-table > tbody > tr')
            self.assertEqual(row.count(), 1)
            self.assertIn('Direct', row.inner_text())
            self.assertEqual(row.locator('td').last.inner_text(), '100%')
        (root/'attribution-verification.json').write_text(json.dumps({
            'session_starts':13, 'source_total':13, 'campaign_total':13,
            'displayed_share_sum':100, 'later_tags_ignored':True,
            'older_start_excluded':True, 'tie_order_uses_first_insert':True,
            'filtered_returning_page_starts':0, 'filtered_direct_start_share':'100%',
            'connect_generic_events':5, 'same_event_across_booths':10,
        }, indent=2)+'\n')

    def test_top_five_cards_keep_all_other_rows_and_correct_aggregates(self) -> None:
        """Tails beyond old SQL limits must stay inspectable with session-start shares.

        Cover top-five ranking, collapsed totals, keyboard expansion, repeated
        collapse, filtered/empty results, mobile overflow and unchanged storage.
        """
        fixture_time = datetime.combine(self.fixture_date, time(hour=18),
            tzinfo=ZoneInfo('America/Los_Angeles')).astimezone(timezone.utc)
        events = []
        for index in range(25):
            session_hash = f'{index + 1:064x}'
            count = 25 - index
            events.extend(dict(occurred_at=fixture_time, session_id_hash=session_hash,
                event_type='page_view', page_path=f'/audit-page-{index:02}',
                referrer_host=f'source-{index:02}.example', click_target=None) for _ in range(count))
            events.extend(dict(occurred_at=fixture_time, session_id_hash=session_hash,
                event_type='click', page_path=f'/audit-page-{index:02}',
                click_target=f'internal:/audit-target-{index:02}', referrer_host=None) for _ in range(count))
        with self.analytics.engine.begin() as connection:
            connection.execute(site_analytics_events.delete())
            connection.execute(connect_event_counts.delete())
            connection.execute(site_analytics_events.insert(), events)
            connection.execute(connect_event_counts.insert(), [
                dict(event_date=self.fixture_date, trade_show_key=f'audit-show-{index:02}',
                     trade_show_name=f'Audit Show {index:02}', booth='123', action='visit',
                     count=25-index, updated_at=fixture_time)
                for index in range(25)
            ])
        self.goto('/admin/analytics')
        request_summary = self.page.locator('#request-status-card > summary').inner_text()
        for expected in ('5 requests (100%)', '4 successful (80%)', '1 not found (404) (20%)',
                         '0 likely probes (0%)', '0 sensitive-file probes (0%)'):
            self.assertIn(expected, request_summary)
        self.assertIn('Response percentages exclude likely probes', request_summary)
        for key, expected_count, expected_percent in (
                ('pages', '210', '65%'), ('clicks', '210', '65%'),
                ('sources', '20', '80%'), ('connect', '210', '65%')):
            table = self.page.locator(f'#{key}-table')
            self.assertEqual(table.locator(':scope > tbody > tr[data-ranked-entry]').count(), 5)
            others = self.page.locator(f'#{key}-others')
            self.assertIsNone(others.get_attribute('open'))
            self.assertFalse(others.locator('table').is_visible())
            self.assertEqual(others.get_attribute('data-other-count'), expected_count)
            summary = others.locator(':scope > summary')
            self.assertIn(expected_count, summary.inner_text())
            self.assertIn(expected_percent, summary.inner_text())
            summary.focus()
            summary.press('Enter')
            self.assertTrue(others.locator('table').is_visible())
            self.assertEqual(others.locator('tbody tr').count(), 20)
            self.assertIn('24', others.locator('table').inner_text())
            summary.click()
            self.assertFalse(others.locator('table').is_visible())
        self.assertIn('session starts', self.page.locator('#sources-title').locator('xpath=../../..').inner_text())
        self.page.set_viewport_size({'width':390, 'height':844})
        self.page.locator('#connect-others > summary').click()
        self.assertLessEqual(self.page.evaluate('document.documentElement.scrollWidth'), 390)
        root = self._artifact_dir()
        root.mkdir(parents=True, exist_ok=True)
        self.page.locator('#connect-title-card').screenshot(path=str(root / 'connect-others-mobile.png'),
            style='.navbar {visibility:hidden}')
        self.goto('/admin/analytics?page_filter=path:/audit-page-00')
        self.assertEqual(self.page.locator('#pages-table > tbody > tr[data-ranked-entry]').count(), 1)
        self.assertEqual(self.page.locator('#pages-others').count(), 0)
        self.assertEqual(self.page.locator('#clicks-others').count(), 0)
        self.assertEqual(self.page.locator('#sources-others').count(), 0)
        self.assertEqual(self.page.locator('#connect-others').count(), 0)
        with self.analytics.engine.connect() as connection:
            stored_events = list(connection.execute(select(site_analytics_events)).mappings())
            stored_connect = list(connection.execute(select(connect_event_counts)).mappings())
        self.assertEqual(len(stored_events), 650)
        self.assertEqual(sum(row['count'] for row in stored_connect), 325)
        (root / 'top-five-verification.json').write_text(json.dumps({
            'view_total':325, 'click_total':325, 'connect_total':325,
            'remaining_views':210, 'remaining_clicks':210, 'remaining_connect':210,
            'remaining_referrer_session_starts':20, 'remaining_rows_per_card':20,
            'stored_events':len(stored_events), 'filtered_ranked_rows':1,
        }, indent=2) + '\n')

    def test_missing_pages_stay_out_of_shopper_activity_and_beacon_outcomes_are_measurable(self) -> None:
        """A returning shopper's 404 stays in the status report, while beacon outcomes stay distinguishable."""
        beacons = self._watch_analytics()
        missing = "/product/synthetic-missing-code"
        with patch("domains.site_routes.print", create=True) as log:
            anonymous = self._playwright_context.request.new_context()
            try:
                self.assertEqual(anonymous.post(f"{self.base_url}/api/analytics/event", data={}).status, 204)
            finally:
                anonymous.dispose()
            self.goto("/about")
            self._wait_tracking(beacons, event_type="page_view", page_path="/about")
            missing_response = self.page.goto(f"{self.base_url}{missing}", wait_until="load")
            self.assertIsNotNone(missing_response)
            self.assertEqual(missing_response.status, 404)
            self.assertEqual(self.page.locator("script[src*='site_analytics.js']").count(), 0)
            self.assertEqual(self.page.locator("script[src*='cloudflareinsights.com/beacon']").count(), 0)
            self.assertEqual(self.page.evaluate("""async () => (await fetch('/api/analytics/event', {
                method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
            })).status"""), 400)
            with patch.object(self.analytics, "record", side_effect=SQLAlchemyError("synthetic write failure")):
                self.assertEqual(self.page.evaluate("""async () => (await fetch('/api/analytics/event', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({event_type: 'page_view', page_path: '/about'})
                })).status"""), 503)
            metrics = [json.loads(call.args[0]) for call in log.call_args_list]
        self.assertEqual(
            [metric["outcome"] for metric in metrics],
            ["no_session", "stored", "invalid", "database_error"],
        )
        for metric in metrics:
            self.assertEqual(set(metric), {"event", "outcome", "status", "duration_ms"})
            self.assertEqual(metric["event"], "site_analytics_event")
            self.assertGreaterEqual(metric["duration_ms"], 0)
        self.assertEqual([metric["status"] for metric in metrics], [204, 204, 400, 503])
        self.assertFalse(any(beacon["payload"].get("page_path") == missing for beacon in beacons))
        with self.analytics.engine.connect() as connection:
            self.assertIsNone(connection.execute(select(site_analytics_events).where(
                site_analytics_events.c.page_path == missing
            )).first())
            status = connection.execute(select(site_request_status_daily_counts.c.request_count).where(
                site_request_status_daily_counts.c.page_path == missing,
                site_request_status_daily_counts.c.status_code == 404,
            )).scalar_one()
        self.assertEqual(status, 1)
        self.goto("/admin/analytics")
        (self._artifact_dir() / "analytics-outcomes.json").write_text(
            json.dumps({"beacon_outcomes": metrics, "missing_page_requests": status}, indent=2) + "\n"
        )

    def test_request_review_separates_probes_without_hiding_other_missing_pages(self) -> None:
        """Old/new probes, unexpected 200s, pagination and filters must preserve counts.

        Unknown paths and private-download failures cannot be assumed to be bots.
        Browser evidence must also show that the report contains no private tokens.
        """
        with self.analytics.engine.begin() as connection:
            connection.execute(site_request_status_daily_counts.delete())
        client = self._playwright_context.request.new_context()
        try:
            for path in ('/.env', '/wp-login.php', '/.git/config', '/backup.sql',
                         '/phpmyadmin/', '/actuator/env', '/unknown-missing',
                         '/product/missing', '/download/order/synthetic-audit-token.pdf'):
                response = client.get(f'{self.base_url}{path}?private-query=not-recorded')
                self.assertEqual(response.status, 404, path)
            for path in ('/', '/about'):
                self.assertEqual(client.get(f'{self.base_url}{path}').status, 200)
        finally:
            client.dispose()
        with self.analytics.engine.begin() as connection:
            connection.execute(site_request_status_daily_counts.update().values(event_date=self.fixture_date))
            self.assertEqual(len(connection.execute(select(site_request_status_daily_counts)).all()), 5)
            # Historical rows must be classified without rewriting stored counts.
            connection.execute(site_request_status_daily_counts.insert(), [
                dict(event_date=self.fixture_date, page_path=path, status_code=status, request_count=count)
                for path, status, count in [
                    *[(path, 404, 1) for path in ('/.env', '/wp-login.php', '/.git/config',
                                                 '/backup.sql', '/phpmyadmin/', '/actuator/env')],
                    ('/.env.production', 404, 20), ('/wp-login.php', 200, 2),
                    ('/config.json', 200, 3),
                    *[(f'/missing-review-{index:02}', 404, 1) for index in range(30)],
                ]
            ])
            before = list(connection.execute(select(site_request_status_daily_counts)).mappings())
        self.goto('/admin/analytics?count=7&unit=days&metric=clicks')
        card = self.page.locator('#request-status-card')
        self.assertEqual(card.evaluate('element => element.tagName'), 'DETAILS')
        self.assertIsNone(card.get_attribute('open'))
        for total in ('35 requests', '2 successful (6%)', '33 not found (404) (94%)',
                      '31 likely probes'):
            self.assertIn(total, card.locator(':scope > summary').inner_text())
        self.assertNotIn('59 not found', card.locator(':scope > summary').inner_text())
        self.assertFalse(self.page.locator('#request-status-summary').is_visible())
        card.locator(':scope > summary').click()
        self.assertTrue(self.page.locator('#request-status-summary').is_visible())
        self.assertEqual(card.get_attribute('data-all-requests'), '66')
        self.assertEqual(card.get_attribute('data-all-success'), '7')
        self.assertEqual(card.get_attribute('data-all-not-found'), '59')
        self.assertEqual(card.get_attribute('data-probe-requests'), '31')
        self.assertIn('66', self.page.locator('#request-status-all').inner_text())
        self.assertIn('59 not found', self.page.locator('#request-status-all').inner_text())
        summary = self.page.locator('#request-status-summary')
        self.assertEqual(summary.locator('tbody tr').nth(0).locator('td').nth(1).inner_text(), '2')
        self.assertEqual(summary.locator('tbody tr').nth(1).locator('td').nth(1).inner_text(), '33')
        probes = self.page.locator('#request-probe-summary')
        self.assertIn('Sensitive-file probes', probes.inner_text())
        self.assertEqual(probes.locator('tbody tr').nth(0).locator('td').nth(1).inner_text(), '27')
        self.assertEqual(probes.locator('tbody tr').nth(1).locator('td').nth(1).inner_text(), '4')
        self.assertIn('5 probe requests returned 200', card.inner_text())
        self.assertIn('does not prove', card.inner_text())
        self.assertIn('not a count of human visitors', card.inner_text())
        other_missing = self.page.locator('#request-other-missing')
        self.assertNotIn('/wp-login.php', other_missing.inner_text())
        self.assertNotIn('/.env', other_missing.inner_text())
        self.assertIn('/download/order/file.pdf', other_missing.inner_text())
        self.assertNotIn('synthetic-audit-token', self.page.content())
        self.assertNotIn('not-recorded', self.page.content())
        self.page.locator('#request-review-details > summary').click()
        self.assertIn('Private download: denied or missing', card.inner_text())
        self.assertEqual(self.page.locator('#request-review tbody tr').count(), 25)
        first_paths = self.page.locator('#request-review tbody tr td:first-child').all_text_contents()
        self.page.locator('a[data-request-page="next"]').click()
        self.assertIn('count=7', self.page.url)
        self.assertIn('metric=clicks', self.page.url)
        self.assertIn('request_page=2', self.page.url)
        self.assertEqual(self.page.locator('#request-review tbody tr').count(), 16)
        second_paths = self.page.locator('#request-review tbody tr td:first-child').all_text_contents()
        self.assertEqual(len(set(first_paths + second_paths)), 41)
        with self.analytics.engine.connect() as connection:
            after = list(connection.execute(select(site_request_status_daily_counts)).mappings())
        self.assertEqual(before, after)
        self.page.set_viewport_size({'width': 390, 'height': 844})
        self.assertLessEqual(self.page.evaluate('document.documentElement.scrollWidth'), 390)
        with self.analytics.engine.begin() as connection:
            connection.execute(site_request_status_daily_counts.delete())
            connection.execute(site_request_status_daily_counts.insert(), [
                dict(event_date=self.fixture_date, page_path=path, status_code=404, request_count=1)
                for path in ('/wordpress/', '/.env.production')
            ])
        self.goto('/admin/analytics')
        self.page.locator('#request-status-card > summary').click()
        self.assertEqual(self.page.locator('#request-status-card').get_attribute('data-probe-requests'), '2')
        self.assertEqual(self.page.locator('#request-status-summary').count(), 0)
        self.assertIn('All recorded requests in this range match likely probe patterns',
                      self.page.locator('#request-status-card').inner_text())
        with self.analytics.engine.begin() as connection:
            connection.execute(site_request_status_daily_counts.delete())
        self.goto('/admin/analytics')
        self.page.locator('#request-status-card > summary').click()
        self.assertIn('No page response counts', self.page.locator('#request-status-card').inner_text())
        root = self._artifact_dir()
        root.mkdir(parents=True, exist_ok=True)
        (root / 'request-review.json').write_text(json.dumps({
            'all_requests': 66, 'successful': 7, 'not_found': 59,
            'likely_probes': 31, 'other_not_found': 33,
            'reviewed_paths': sorted(first_paths + second_paths),
            'stored_counts_unchanged': before == after,
        }, indent=2) + '\n')

    def test_request_review_does_not_reclassify_unrecognized_or_filtered_traffic_as_human(self) -> None:
        self.goto('/admin/analytics?page_filter=home&request_page=999999')
        card = self.page.locator('#request-status-card')
        self.assertEqual(card.get_attribute('data-all-requests'), '4')
        self.assertEqual(card.get_attribute('data-probe-requests'), '0')
        self.assertEqual(self.page.locator('#request-review tbody tr').count(), 0)
        self.assertIn('No likely scanner probes', card.inner_text())
        self.assertNotIn('human traffic', card.inner_text())
        self.goto('/admin/analytics?request_page=invalid')
        self.assertIn('Page 1 of 1', self.page.locator('#request-review-details').inner_text())
        self.assertIn('/missing-fixture', self.page.locator('#request-other-missing').inner_text())
        self.page.set_viewport_size({'width': 390, 'height': 844})
        self.assertLessEqual(self.page.evaluate('document.documentElement.scrollWidth'), 390)

    def test_request_review_covers_observed_credential_and_software_probe_variants(self) -> None:
        """Live review exposed explicit variants; ambiguous URLs must stay unclassified."""
        sensitive_paths = ('/.env~', '/.env_backup', '/.git-credentials', '/.git.bak/config',
            '/www.git/HEAD', '/credentials.json', '/sendgrid.env', '/secrets.yaml',
            '/config/aws.yml', '/docker-compose.yml', '/terraform.tfstate',
            '/assets/index.js.map', '/storage/logs/laravel.log', '/app_dev.php/_profiler/phpinfo')
        scanner_paths = ('/wp-json/wp/v2/users', '/blog/wp/v2/users',
            '/2019/wp-includes/wlwmanifest.xml', '/livewire/update', '/magento_version')
        ignored = ('/apple-touch-icon.png', '/security.txt', '/ads.txt', '/.well-known/traffic-advice',
                   '/.vscode/sftp.json', '/terraform.tfvars', '/gcp-credentials.json', '/website.zip',
                   '/.pgpass', '/product/101SB.map', '/.well-known/cf-custom-hostname-challenge/test')
        other_paths = ('/contact-us', '/blog/', '/assets/app.js', '/catalogue.zip', '/products.json')
        with self.analytics.engine.begin() as connection:
            connection.execute(site_request_status_daily_counts.delete())
        client = self._playwright_context.request.new_context()
        try:
            for path in (*sensitive_paths, *scanner_paths, *ignored, *other_paths):
                self.assertEqual(client.get(self.base_url + path).status, 404)
        finally:
            client.dispose()
        with self.analytics.engine.begin() as connection:
            connection.execute(site_request_status_daily_counts.update().values(event_date=self.fixture_date))
        self.goto('/admin/analytics')
        self.page.locator('#request-status-card > summary').click()
        self.page.locator('#request-review-details > summary').click()
        rows = self.page.locator('#request-review tbody tr')
        self.assertEqual(rows.count(), len(other_paths))
        for path in other_paths:
            row = rows.filter(has=self.page.get_by_role('cell', name=path, exact=True))
            self.assertEqual(row.get_attribute('data-request-kind'), 'other', path)
        self.assertEqual(self.page.locator('#request-status-card').get_attribute('data-probe-requests'), '0')
        self.assertEqual(self.page.locator('#request-status-summary tbody tr').nth(1)
                         .locator('td').nth(1).inner_text(), '5')
        self.page.locator('#request-status-card > summary').click()
        self.assertFalse(self.page.locator('#request-review').is_visible())
        self.page.locator('#request-status-card > summary').click()
        self.assertTrue(self.page.locator('#request-review').is_visible())
        self.page.set_viewport_size({'width': 390, 'height': 844})
        self.assertLessEqual(self.page.evaluate('document.documentElement.scrollWidth'), 390)

    def test_public_dashboard_shows_aggregates_without_session_identifiers(self) -> None:
        dashboard_query = (
            "range=rolling&count=7&unit=days&granularity=day&metric=views_sessions"
            "&page_filter=all&journey_start=filter"
        )
        anonymous_client = self._playwright_context.request.new_context()
        try:
            response = anonymous_client.get(f"{self.base_url}/admin/analytics?{dashboard_query}")
            self.assertEqual(response.status, 200)
            self.assertNotIn("www-authenticate", response.headers)
            self.assertIn("no-store", response.headers.get("cache-control", ""))
            self.assertNotIn("set-cookie", response.headers)
            self.assertEqual(response.headers.get("x-robots-tag"), "noindex, nofollow")
            self.assertNotIn(self.primary_session, response.text())
            self.assertNotIn(self.primary_session[-8:], response.text())
            self.assertNotIn(self.secondary_session, response.text())
            self.assertNotIn(self.secondary_session[-8:], response.text())
            self.assertNotIn("Recent sessions", response.text())
            self.assertNotIn("session_id_hash", response.text())
            self.assertIn("This public report displays aggregate counts only", response.text())
            self.assertNotIn("Shared reporting", response.text())
            self.assertNotIn("UTC", response.text())
            self.assertIn("custom date range", response.text())
            self.assertIn("complete weeks", response.text())
            self.assertIn("complete years", response.text())
            self.assertIn("Team pages", response.text())
            self.assertIn("/team", response.text())
            robots = anonymous_client.get(f"{self.base_url}/robots.txt")
            self.assertEqual(robots.status, 200)
            self.assertIn("Disallow: /admin/analytics", robots.text())
            sitemap = anonymous_client.get(f"{self.base_url}/sitemap.xml")
            self.assertEqual(sitemap.status, 200)
            self.assertNotIn("/admin/analytics", sitemap.text())
            post_response = anonymous_client.post(
                f"{self.base_url}/admin/analytics",
                data={"session": self.primary_session},
            )
            self.assertEqual(post_response.status, 405)
        finally:
            anonymous_client.dispose()

        tracked_requests: list[str] = []
        self.page.on("request", lambda request: tracked_requests.append(request.url)
                     if "/api/analytics/event" in request.url else None)
        response = self.goto(f"/admin/analytics?{dashboard_query}")
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertNotIn("set-cookie", response.headers)
        self.assertEqual(response.headers.get("x-robots-tag"), "noindex, nofollow")
        self.assertEqual(self.page.locator("h1").inner_text(), "Site analytics")
        self.assertEqual(self.page.locator(".metric-card").nth(0).locator("strong").inner_text(), "3")
        self.assertEqual(self.page.locator(".metric-card").nth(1).locator("strong").inner_text(), "11")
        self.assertEqual(self.page.locator(".metric-card").nth(2).locator("strong").inner_text(), "5")
        self.assertIn(
            "This public report displays aggregate counts only",
            self.page.locator("main.analytics-dashboard").inner_text(),
        )
        self.assertNotIn("Shared reporting", self.page.locator("main.analytics-dashboard").inner_text())
        self.assertNotIn("Pacific", self.page.locator("main.analytics-dashboard").inner_text())
        self.assertEqual(self.page.locator("#analytics-line-chart").count(), 1)
        self.assertEqual(self.page.locator(".analytics-line--page_views").count(), 1)
        self.assertEqual(self.page.locator(".analytics-line--sessions").count(), 1)
        self.assertEqual(self.page.locator(".analytics-line--clicks").count(), 0)
        self.assertEqual(self.page.locator(".analytics-line-point").count(), 2)
        self.assertCountEqual(
            self.page.locator(".analytics-data-label").evaluate_all(
                "elements => elements.map(element => element.textContent)"
            ),
            ["11", "3"],
        )
        first_x_label = self.page.locator(".analytics-x-label").first.evaluate(
            "element => element.textContent"
        )
        self.assertRegex(first_x_label, r"^\d{1,2}/\d{1,2}$")
        self.page.locator('#request-status-card > summary').click()
        self.assertIn("80%", self.page.locator("#request-status-title").locator("xpath=../../..")
                      .inner_text())
        checkout_card = self.page.locator("#checkout-insights-title").locator("xpath=../../..")
        self.assertIn("1m 15s", checkout_card.inner_text())
        self.assertIn("Name", checkout_card.inner_text())
        self.assertIn("Email", checkout_card.inner_text())
        self.assertNotIn("Synthetic Buyer", checkout_card.inner_text())
        self.assertGreater(self.page.locator("#analytics-sankey .sankey-link").count(), 0)
        pages_card = self.page.locator("#pages-title").locator("xpath=../../..")
        sources_card = self.page.locator("#sources-title").locator("xpath=../../..")
        campaigns_card = self.page.locator("#campaigns-title").locator("xpath=../../..")
        clicks_card = self.page.locator("#clicks-title").locator("xpath=../../..")
        contexts_card = self.page.locator("#context-title").locator("xpath=../../..")
        self.assertIn("/connect", pages_card.inner_text())
        self.assertIn("18%", pages_card.inner_text())
        self.assertIn("Add to order", clicks_card.inner_text())
        self.assertIn("20%", clicks_card.inner_text())
        self.assertIn("Toggle menu button", clicks_card.inner_text())
        self.assertIn("Click reel card 1", clicks_card.inner_text())
        self.assertIn("Turn video sound on", clicks_card.inner_text())
        self.assertNotIn("Toggle menu button opens or closes the navigation menu", clicks_card.inner_text())
        self.assertNotIn("Click reel card 1 records a click on that card", clicks_card.inner_text())
        self.assertNotIn("Play video 1", clicks_card.inner_text())
        self.assertIn("newsletter.example", sources_card.inner_text())
        self.assertIn("33.3%", sources_card.inner_text())
        self.assertIn("fall-launch", campaigns_card.inner_text())
        self.assertIn("33.3%", campaigns_card.inner_text())
        self.assertIn("9%", contexts_card.inner_text())
        self.assertIn("20%", contexts_card.inner_text())
        connect_actions_card = self.page.locator("#connect-actions-title").locator("xpath=../../..")
        self.assertIn("JIS Miami", connect_actions_card.inner_text())
        self.assertIn("50%", connect_actions_card.inner_text())
        self.assertIn("100%", self.page.locator("#request-status-title").locator("xpath=../../..")
                      .inner_text())
        self.assertIn("67% of filtered sessions", checkout_card.inner_text())
        self.assertIn("50%", checkout_card.inner_text())
        self.assertEqual(self.page.locator("script[src*='site_analytics.js']").count(), 0)
        self.assertEqual(self.page.locator("script[src*='cloudflareinsights.com']").count(), 0)
        self.assertFalse(any("cloudflareinsights.com/beacon" in url for url in tracked_requests))
        self.assertFalse(any("/api/analytics/event" in url for url in tracked_requests))
        self.assertEqual(self.context.cookies(), [])
        self.assertFalse(any(cookie["name"] == "ce_analytics_session" for cookie in self.context.cookies()))
        self.assertNotIn(self.primary_session, self.page.content())
        self.assertNotIn(self.primary_session[-8:], self.page.content())
        self.assertNotIn(self.secondary_session, self.page.content())
        self.assertNotIn(self.secondary_session[-8:], self.page.content())
        self.assertNotIn("Recent sessions", self.page.content())
        self.assertNotIn("session_id_hash", self.page.content())

        more_filters = self.page.locator("#analytics-more-filters")
        self.assertIsNone(more_filters.get_attribute("open"))
        period_unit = self.page.locator("#analytics-period-unit")
        self.assertTrue(period_unit.is_visible())
        self.assertTrue(self.page.locator("#analytics-page-filter").is_visible())
        self.assertFalse(self.page.locator("#analytics-metric").is_visible())
        period_unit.select_option("custom")
        self.assertTrue(self.page.locator("#analytics-date-from").is_visible())
        self.assertTrue(self.page.locator("#analytics-date-to").is_visible())
        self.assertFalse(self.page.locator("#analytics-period-count").is_visible())
        period_unit.select_option("days")
        self.assertTrue(self.page.locator("#analytics-period-count").is_visible())
        self.page.locator("#analytics-more-filters > summary").click()
        self.page.locator("#analytics-metric").select_option("clicks")
        self.page.locator("#analytics-more-filters > summary").click()
        self.page.wait_for_function(
            "document.querySelector('#analytics-more-filters-state').value === '0'"
        )
        with self.page.expect_navigation(wait_until="domcontentloaded") as applied_filters:
            self.page.locator(".analytics-filter-actions button").click()
        self.assertEqual(applied_filters.value.status, 200)
        self.assertIn("metric=clicks", self.page.url)
        self.assertIn("more_filters=0", self.page.url)
        self.assertEqual(self.page.locator("#analytics-metric").input_value(), "clicks")
        self.assertIsNone(self.page.locator("#analytics-more-filters").get_attribute("open"))

        filtered_response = self.goto(
            "/admin/analytics?range=rolling&count=7&unit=days&page_filter=path:/connect"
            "&journey_start=path:/team&granularity=week&metric=clicks"
        )
        self.assertEqual(filtered_response.status, 200)
        self.assertEqual(self.page.locator("#analytics-page-filter").input_value(), "path:/connect")
        self.assertEqual(self.page.locator("#analytics-granularity").input_value(), "week")
        self.assertEqual(self.page.locator("#analytics-metric").input_value(), "clicks")
        self.assertEqual(self.page.locator(".analytics-line").count(), 1)
        self.assertEqual(self.page.locator(".analytics-line--clicks").count(), 1)
        self.assertEqual(self.page.locator(".analytics-line--page_views").count(), 0)
        self.assertEqual(self.page.locator(".analytics-line--sessions").count(), 0)
        self.assertEqual(self.page.locator(".analytics-line-point--clicks").count(), 1)
        self.assertEqual(self.page.locator("#analytics-sankey .sankey-link").count(), 1)
        self.assertEqual(self.context.cookies(), [])

        journey_response = self.goto(
            "/admin/analytics?range=rolling&count=7&unit=days&granularity=day"
            "&metric=views_sessions&page_filter=all&journey_start=all&journey_depth=5"
        )
        self.assertEqual(journey_response.status, 200)
        expand_link = self.page.locator("#analytics-sankey .sankey-link[aria-label*='More pages']").first
        self.assertGreater(expand_link.count(), 0)
        with self.page.expect_navigation(wait_until="domcontentloaded"):
            expand_link.evaluate(
                "element => element.dispatchEvent(new MouseEvent('click', { bubbles: true }))"
            )
        self.assertIn("journey_depth=10", self.page.url)
        self.assertGreater(self.page.locator("#analytics-sankey .sankey-link").count(), 0)

        first_path_link = self.page.locator("#analytics-sankey .sankey-link[aria-label^='/ → /catalog']").first
        self.assertGreater(first_path_link.count(), 0)
        with self.page.expect_navigation(wait_until="domcontentloaded"):
            first_path_link.evaluate(
                "element => element.dispatchEvent(new MouseEvent('click', { bubbles: true }))"
            )
        self.assertIn("journey_page=%2F", self.page.url)
        self.assertIn("journey_page=%2Fcatalog", self.page.url)
        self.assertIn("1 of 3 starting sessions", self.page.locator(".analytics-journey-result").inner_text())

        fixture_day = self.fixture_date.isoformat()
        custom_response = self.goto(
            f"/admin/analytics?unit=custom&date_from={fixture_day}&date_to={fixture_day}"
            "&granularity=month&metric=both&page_filter=all&journey_start=all"
        )
        self.assertEqual(custom_response.status, 200)
        self.assertEqual(self.page.locator("#analytics-period-unit").input_value(), "custom")
        self.assertEqual(self.page.locator("#analytics-date-from").input_value(), fixture_day)
        self.assertEqual(self.page.locator("#analytics-date-to").input_value(), fixture_day)
        self.assertEqual(self.page.locator(".metric-card").nth(1).locator("strong").inner_text(), "11")
        self.assertEqual(self.page.locator(".metric-card").nth(2).locator("strong").inner_text(), "5")
        self.assertEqual(self.page.locator(".analytics-line-point").count(), 2)

        hourly_response = self.goto(
            "/admin/analytics?range=rolling&count=7&unit=days&granularity=hour"
            "&metric=views_sessions&page_filter=all&journey_start=filter"
        )
        self.assertEqual(hourly_response.status, 200)
        self.assertEqual(self.page.locator("#analytics-granularity").input_value(), "hour")
        self.assertEqual(self.page.locator(".analytics-line-point").count(), 48)
        self.assertEqual(
            self.page.locator(".analytics-x-label").evaluate_all(
                "elements => elements.map(element => element.textContent)"
            ),
            [f"{hour:02}h" for hour in range(24)],
        )
        self.assertIn(
            "hourly totals across selected dates",
            self.page.locator("main.analytics-dashboard").inner_text(),
        )
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.assertEqual(self.page.locator(".analytics-chart-scroll-hint").count(), 0)
        self.assertLessEqual(
            self.page.evaluate("document.documentElement.scrollWidth"),
            390,
            "The analytics dashboard should not overflow the mobile viewport.",
        )
        chart_scroll = self.page.locator(".analytics-chart-scroll")
        self.assertLessEqual(
            chart_scroll.evaluate("element => element.scrollWidth"),
            chart_scroll.evaluate("element => element.clientWidth") + 1,
            "The hourly chart should fit inside its card on narrow screens.",
        )
        mobile_hour_labels = self.page.locator(".analytics-x-label--hour").evaluate_all(
            "elements => elements.filter(element => getComputedStyle(element).display !== 'none')"
            ".map(element => element.textContent)"
        )
        self.assertEqual(mobile_hour_labels, ["00h", "04h", "08h", "12h", "16h", "20h", "23h"])
        chart_scroll.scroll_into_view_if_needed()
        self.page.screenshot(
            path=str(self._artifact_dir() / "analytics-chart-mobile.png"),
            animations="disabled",
        )

        chart_widths = {}
        for width in (320, 390, 767, 768, 1280):
            self.page.set_viewport_size({"width": width, "height": 844})
            chart_widths[width] = self.page.locator("#analytics-line-chart").evaluate(
                "element => element.getBoundingClientRect().width"
            )
            spacing = self.page.evaluate("""() => {
              const cart = document.querySelector('#cartLink svg');
              const toggler = document.querySelector('.navbar-toggler');
              const menu = document.querySelector('.navbar-toggler-icon');
              if (!cart || !toggler || !menu) return null;
              const cartRect = cart.getBoundingClientRect();
              const togglerRect = toggler.getBoundingClientRect();
              const menuRect = menu.getBoundingClientRect();
              const dividerX = togglerRect.left +
                parseFloat(getComputedStyle(toggler).borderLeftWidth || '0');
              return {
                cartGap: dividerX - cartRect.right,
                menuGap: menuRect.left - dividerX,
                visible: cartRect.width > 0 && menuRect.width > 0 &&
                  getComputedStyle(toggler).display !== 'none'
              };
            }""")
            self.assertIsNotNone(spacing, f"Navbar controls should exist at {width}px.")
            self.assertTrue(spacing["visible"], f"Navbar controls should be visible at {width}px.")
            self.assertAlmostEqual(
                spacing["cartGap"], spacing["menuGap"], delta=1,
                msg=f"Cart and menu icon should sit equally from the divider at {width}px: {spacing}",
            )
        self.assertGreater(
            chart_widths[1280], chart_widths[390] + 500,
            f"The chart should expand with the wider page: {chart_widths}",
        )
        self.page.set_viewport_size({"width": 390, "height": 844})

    def test_click_tracking_uses_action_and_product_card_labels(self) -> None:
        self.page.add_init_script("""
          window.__analyticsEvents = [];
          const nativeSendBeacon = navigator.sendBeacon.bind(navigator);
          navigator.sendBeacon = (url, body) => {
            if (url === '/api/analytics/event' && body instanceof Blob) {
              body.text().then(text => {
                try { window.__analyticsEvents.push(JSON.parse(text)); } catch (_) {}
              });
            }
            return nativeSendBeacon(url, body);
          };
        """)
        self.goto("/")

        def click_and_assert(selector: str, target: str) -> None:
            self.page.locator(selector).first.click()
            self.page.wait_for_function(
                "expected => window.__analyticsEvents.some(event => "
                "event.event_type === 'click' && event.click_target === expected)",
                arg=target,
                timeout=8000,
            )

        click_and_assert(".product-card", "component:product-card")
        click_and_assert(".product-card .add-to-cart-btn", "action:add-to-order")

        self.open_checkout_with_item()
        self.page.locator('#checkoutForm [name="name"]').fill("Synthetic Buyer Name")
        self.page.locator('#checkoutForm [name="email"]').fill("buyer@example.test")
        self.page.wait_for_timeout(1200)
        self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.page.wait_for_function(
            "window.__analyticsEvents.some(event => event.event_type === 'page_duration') && "
            "window.__analyticsEvents.some(event => event.event_type === 'checkout_field' && event.field_key === 'name')"
        )
        checkout_events = self.page.evaluate(
            "window.__analyticsEvents.filter(event => ['page_duration', 'checkout_field'].includes(event.event_type))"
        )
        self.assertTrue(any(event["event_type"] == "page_duration" for event in checkout_events))
        self.assertTrue(any(event.get("field_key") == "email" for event in checkout_events))
        self.assertTrue(all("value" not in event for event in checkout_events))
        self.assertNotIn("Synthetic Buyer Name", str(checkout_events))
        self.assertNotIn("buyer@example.test", str(checkout_events))


    def _watch_analytics(self, *, fallback: bool = False) -> list[dict]:
        events = []
        self._analytics_responses = []
        def capture_request(request):
            if request.url.endswith('/api/analytics/event'):
                events.append({"payload": request.post_data_json})
                self._save_tracking_evidence(events)
        self.page.on("request", capture_request)
        if fallback:
            self.page.add_init_script("navigator.sendBeacon = () => false")
        def capture(response):
            if response.url.endswith('/api/analytics/event'):
                self._analytics_responses.append({"status": response.status, "method": response.request.method})
                self._save_tracking_evidence(events)
        self.page.on("response", capture)
        return events

    def _save_tracking_evidence(self, events: list[dict]) -> None:
        root = self._artifact_dir()
        root.mkdir(parents=True, exist_ok=True)
        (root / "analytics-network.json").write_text(json.dumps({"events": events, "responses": self._analytics_responses}, indent=2) + "\n")

    def _wait_tracking(self, events: list[dict], **expected) -> None:
        deadline = clock.monotonic() + 5
        while clock.monotonic() < deadline:
            if any(all(item["payload"].get(k) == v for k, v in expected.items()) for item in events):
                self.page.wait_for_timeout(100)
                self.assertTrue(self._analytics_responses)
                self.assertTrue(all(item["status"] == 204 for item in self._analytics_responses), self._analytics_responses)
                return
            self.page.wait_for_timeout(50)
        self.fail(f"Missing analytics event {expected}: {events}")

    def test_keyboard_and_quantity_edits_are_stored_and_grouped(self) -> None:
        """Catch missing keyboard/input events and per-product quantity labels."""
        from playwright.sync_api import expect
        events = self._watch_analytics()
        self.goto("/")
        card = self.page.locator(".product-card").first
        card.focus()
        card.press("Enter")
        self._wait_tracking(events, click_target="component:product-card")
        expect(card).to_have_attribute("aria-expanded", "true")
        card.locator(".add-to-cart-btn").click()
        expect(card.locator(".product-qty-input")).to_have_value("1")
        card.locator('[data-delta="1"]').click()
        expect(card.locator(".product-qty-input")).to_have_value("2")
        self._wait_tracking(events, click_target="action:order-quantity-plus")
        card.locator('[data-delta="-1"]').click()
        self._wait_tracking(events, click_target="action:order-quantity-minus")
        card.locator(".product-qty-input").fill("4")
        card.locator(".product-qty-input").press("Tab")
        expect(card).to_have_attribute("data-qty", "4")
        self._wait_tracking(events, click_target="action:order-quantity-edit")
        card.locator(".product-detail-link").click()
        self._wait_tracking(events, click_target=f"internal:/product/{self.valid_code}")
        self.page.locator('[data-delta="1"]').click()
        self._wait_tracking(events, page_path=f"/product/{self.valid_code}", click_target="action:order-quantity-plus")
        self.goto("/cart")
        self.page.locator(".qty-plus").first.click()
        self._wait_tracking(events, page_path="/cart", click_target="action:order-summary-quantity-plus")
        expect(self.page.locator(".qty-input").first).to_have_value("6")
        self.page.locator(".qty-input").first.fill("7")
        self.page.locator(".qty-input").first.press("Tab")
        self._wait_tracking(events, click_target="action:order-summary-quantity-edit")
        self.page.locator(".qty-remove").first.click()
        self._wait_tracking(events, click_target="action:order-summary-remove-item")
        with self.analytics.engine.connect() as connection:
            targets = set(connection.execute(select(site_analytics_events.c.click_target).where(
                site_analytics_events.c.occurred_at >= datetime.now(timezone.utc) - timedelta(minutes=2)
            )).scalars())
        self.assertIn("action:order-quantity-edit", targets)
        self.assertIn("action:order-summary-quantity-edit", targets)
        summary = self.analytics.dashboard_summary(
            page_filter="cart",
            range_values=resolve_dashboard_range({}, today=datetime.now(ZoneInfo("America/Los_Angeles")).date() + timedelta(days=1)),
        )
        self.assertIn("Increase order quantity", str(summary))
        self.assertIn("Edit quantity in Order Summary", str(summary))
        self.assertEqual(sum(item["payload"].get("click_target") == "component:product-card" for item in events), 1)

    def test_checkout_progress_survives_backgrounding_without_field_values(self) -> None:
        """Record progress while editing, deduplicate lifecycle flushes, omit option values."""
        events = self._watch_analytics()
        self.open_checkout_with_item()
        self.page.locator('#checkoutForm [name="name"]').fill("Synthetic Secret Buyer")
        self._wait_tracking(events, event_type="checkout_field", field_key="name")
        self.page.locator('#checkoutForm [name="name"]').fill("Different Secret Buyer")
        self.page.locator('#checkoutForm [name="notes"]').fill("Secret order notes")
        self.page.locator("#checkoutCountry").fill("United States")
        self.page.locator("#checkoutCountryCombobox .checkout-combobox__option").first.click()
        self._wait_tracking(events, click_target="action:checkout-select-country")
        self._wait_tracking(events, event_type="checkout_field", field_key="country")
        self.page.locator('#checkoutForm [name="name"]').press("Enter")
        self._wait_tracking(events, click_target="action:checkout-submit")
        self.page.wait_for_timeout(1100)
        self.page.evaluate("""() => {
          Object.defineProperty(document, 'visibilityState', {configurable: true, value: 'hidden'});
          document.dispatchEvent(new Event('visibilitychange'));
          window.dispatchEvent(new Event('pagehide'));
        }""")
        self._wait_tracking(events, event_type="page_duration")
        self.page.wait_for_timeout(100)
        fields = [item["payload"]["field_key"] for item in events if item["payload"]["event_type"] == "checkout_field"]
        self.assertEqual(fields.count("name"), 1)
        self.assertEqual(fields.count("country"), 1)
        self.assertEqual(sum(item["payload"]["event_type"] == "page_duration" for item in events), 1)
        for value in ("Secret Buyer", "Secret order notes", "United States", "united-states"):
            self.assertNotIn(value, json.dumps(events))
        with self.analytics.engine.connect() as connection:
            stored = list(connection.execute(select(site_analytics_events.c.field_key).where(
                site_analytics_events.c.event_type == "checkout_field",
                site_analytics_events.c.occurred_at >= datetime.now(timezone.utc) - timedelta(minutes=2),
            )).scalars())
        self.assertCountEqual(stored, fields)

    def test_page_coverage_attribution_and_search_with_fetch_fallback(self) -> None:
        """Verify real accepted/stored events, shared session, query omission, and fallback."""
        events = self._watch_analytics(fallback=True)
        self.goto("/?utm_source=audit&utm_medium=local&utm_campaign=tracking&q=secret-search&gclid=secret-id")
        self._wait_tracking(events, event_type="page_view", page_path="/", utm_source="audit")
        cookie = next(cookie for cookie in self.context.cookies() if cookie["name"] == "ce_analytics_session")
        for path in ("/about", "/contact", "/team", "/trade-shows", "/connect", "/reels", "/faqs", "/privacy"):
            self.goto(path)
            self._wait_tracking(events, event_type="page_view", page_path=path)
        self.goto("/team")
        member_path = self.page.locator('a[href^="/team/"]').first.get_attribute("href")
        self.goto(member_path)
        self._wait_tracking(events, event_type="page_view", page_path=member_path)
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.locator("#contactQr summary").click()
        self._wait_tracking(events, click_target="action:toggle-contact-qr")
        self.page.set_viewport_size(self.viewport)
        self.goto("/")
        self.page.locator(".nav-search-trigger").click()
        search = self.page.locator('#navSearchForm [name="q"]')
        search.fill("private-search-phrase")
        search.press("Enter")
        self._wait_tracking(events, click_target="action:catalog-search")
        current_cookie = next(cookie for cookie in self.context.cookies() if cookie["name"] == "ce_analytics_session")
        self.assertEqual(cookie["value"], current_cookie["value"])
        self.assertTrue(cookie["httpOnly"])
        self.assertEqual(cookie["expires"], -1)
        with self.analytics.engine.connect() as connection:
            rows = list(connection.execute(select(site_analytics_events).where(
                site_analytics_events.c.occurred_at >= datetime.now(timezone.utc) - timedelta(minutes=2)
            )).mappings())
        self.assertEqual(len({row["session_id_hash"] for row in rows}), 1)
        self.assertTrue(any(row["utm_campaign"] == "tracking" for row in rows))
        for value in ("secret-search", "secret-id", "private-search-phrase", cookie["value"]):
            self.assertNotIn(value, str(rows))
            self.assertNotIn(value, json.dumps(events))

    def test_historical_download_tokens_are_redacted_before_public_reporting(self) -> None:
        """Migration must preserve counts, merge colliding daily keys, and hide old tokens."""
        import hashlib
        import importlib.util
        from pathlib import Path
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        migration_path = Path(webapp.BASE_DIR) / 'migrations/versions/20260930_0006_redact_analytics_downloads.py'
        spec = importlib.util.spec_from_file_location('analytics_redaction', migration_path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with self.analytics.engine.begin() as connection:
            connection.execute(site_analytics_events.insert().values(
                occurred_at=datetime.combine(self.fixture_date, time(hour=18)),
                session_id_hash=self.primary_session,
                event_type='click', page_path='/checkout',
                click_target='internal:/download/order/synthetic-private-token.pdf',
            ))
            for path, count in (('/download/order/file.pdf', 3),
                ('/download/order/synthetic-private-token.pdf', 4),
                ('/download/order/another-private-token.pdf', 5)):
                connection.execute(site_request_status_daily_counts.insert().values(
                    event_date=self.fixture_date, page_path=path, status_code=404, request_count=count,
                ))
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.upgrade()
        self.goto('/admin/analytics')
        html = self.page.content()
        self.assertNotIn('synthetic-private-token', html)
        self.assertNotIn('another-private-token', html)
        if self.page.locator('#clicks-others').count():
            self.page.locator('#clicks-others > summary').click()
        self.assertIn('Download order PDF', self.page.locator('main.analytics-dashboard').inner_text())
        with self.analytics.engine.connect() as connection:
            rows = list(connection.execute(select(site_request_status_daily_counts).where(
                site_request_status_daily_counts.c.page_path.like('/download/order/%')
            )).mappings())
            target = connection.execute(select(site_analytics_events.c.click_target).where(
                site_analytics_events.c.click_target == 'action:download-order-pdf'
            )).scalar_one()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['request_count'], 12)
        root = self._artifact_dir()
        root.mkdir(parents=True, exist_ok=True)
        (root / 'migration-verification.json').write_text(json.dumps({
            'migration_sha256': hashlib.sha256(migration_path.read_bytes()).hexdigest(),
            'preserved_daily_count': rows[0]['request_count'], 'click_target': target,
        }, indent=2) + '\n')
