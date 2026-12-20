from __future__ import annotations

import io
import json
import os
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock
from time import perf_counter
from typing import Any, Callable
from urllib.parse import urlencode
from uuid import UUID

from flask import Flask, abort, g, redirect, render_template, request, send_file, session, url_for
from sqlalchemy.exc import SQLAlchemyError

from domains.checkout_funnel import STEPS, TARGET_PREFIX, checkout_context
from domains.catalog import build_sections, find_product_by_code
from domains.connect import (
    build_connect_vcard, connect_event_by_key, connect_whatsapp_url,
)
from domains.connect_analytics import CONNECT_ACTIONS, ConnectAnalytics
from domains.file_cache import load_json_cached
from domains.legacy_products import LEGACY_PRODUCT_SLUGS
from domains.homepage import (
    COLLECTION_PREVIEW_SIZE, build_catalog_sections, build_homepage_context, load_latest_reels,
    prepare_catalog_sections,
)
from domains.reels import load_website_reels
from domains.orders import DatabaseConfigurationError
from domains.site_analytics import (
    ANALYTICS_SESSION_COOKIE, EVENT_TYPES, PACIFIC_TIME, SiteAnalytics, normalize_click_target,
    discard_request_status, normalize_campaign_value, normalize_page_context, normalize_page_path,
    normalize_referrer_host, resolve_dashboard_range, session_id_digest,
)
from domains.team import build_member_vcard, build_team_members, ensure_team_qr_assets

LoadProducts = Callable[[], list[dict[str, Any]]]
LoadCollectionsCfg = Callable[[], dict[str, Any]]
LoadTeam = Callable[[], dict[str, Any]]
LoadFaqs = Callable[[], list[dict[str, Any]]]
LoadTradeShow = Callable[[], dict[str, Any]]
LoadConnectEvent = Callable[[], dict[str, str]]
GetCart = Callable[[], dict[str, int]]
GetTeamMemberBySlug = Callable[[str], tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]]
BuildSitemapUrls = Callable[[str], list[dict[str, str | float | None]]]
CanonicalBaseUrl = Callable[[], str]
Slugify = Callable[[str], str]
GetReelsPath = Callable[[], Path]
GetTradeShowsPath = Callable[[], Path]


def register_site_routes(
    app: Flask,
    *,
    base_dir: Path,
    get_reels_path: GetReelsPath,
    get_trade_shows_path: GetTradeShowsPath,
    load_products: LoadProducts,
    load_collections_cfg: LoadCollectionsCfg,
    load_team: LoadTeam,
    load_faqs: LoadFaqs,
    load_trade_show: LoadTradeShow,
    load_connect_event: LoadConnectEvent,
    get_cart: GetCart,
    get_team_member_by_slug: GetTeamMemberBySlug,
    build_sitemap_urls: BuildSitemapUrls,
    canonical_base_url: CanonicalBaseUrl,
    slugify: Slugify,
) -> None:
    connect_analytics_lock = Lock()
    site_analytics_lock = Lock()
    queued_status_token = os.getenv("SITE_STATUS_QUEUE_TOKEN", "")

    def require_status_token():
        supplied = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if not queued_status_token or not secrets.compare_digest(supplied.encode(), queued_status_token.encode()):
            abort(404)

    @app.post("/internal/status-retention")
    def status_retention():
        require_status_token()
        from domains.status_retention import prune_statuses
        return prune_statuses(datetime.now(PACIFIC_TIME).date(), initial=request.args.get("initial") == "1")

    @app.post("/internal/site-request-status")
    def queued_site_request_status():
        require_status_token()
        body = request.get_json(silent=True)
        if not isinstance(body, list) or not 1 <= len(body) <= 100:
            abort(400)
        now = datetime.now(PACIFIC_TIME)
        events = {}
        for entry in body:
            if not isinstance(entry, dict) or entry.get("status") not in (200, 404):
                abort(400)
            path = normalize_page_path(entry.get("path"))
            try:
                event_id = str(UUID(entry["id"]))
                occurred_at = datetime.fromisoformat(entry["at"])
            except (KeyError, AttributeError, TypeError, ValueError):
                abort(400)
            if not path or occurred_at.tzinfo is None or occurred_at > now + timedelta(minutes=5):
                abort(400)
            if occurred_at >= now - timedelta(days=7):
                events[event_id] = (occurred_at.astimezone(PACIFIC_TIME).date(), path, entry["status"])
        with site_analytics_lock:
            analytics = app.extensions.get("site_analytics")
            if analytics is None:
                connect_store = app.extensions.get("connect_analytics")
                analytics = SiteAnalytics(engine=connect_store.engine if connect_store is not None else None)
                app.extensions["site_analytics"] = analytics
        analytics.record_queued_request_statuses(events)
        return "", 204

    @app.route("/privacy")
    def privacy_policy():
        return render_template("privacy.html")

    @app.route("/")
    def index():
        products = load_products()
        q = request.args.get("q", "")
        cfg = load_collections_cfg()
        context = build_homepage_context(
            products, q, cfg, get_reels_path(), get_cart(), expand_all=request.args.get("catalog") == "all",
        )
        return render_template("index.html", **context)

    @app.get("/api/catalog/collection")
    def catalog_collection_fragment():
        key = request.args.get("key")
        section = next((section for section in build_catalog_sections(load_products(), load_collections_cfg())
                        if section.key == key), None)
        if section is None:
            abort(404)
        section.items = section.items[COLLECTION_PREVIEW_SIZE:]
        cards = prepare_catalog_sections([section], get_cart())[0].items
        return render_template("partials/product_cards.html", products=cards, include_product_noscript=False)

    @app.route("/catalog/")
    def catalog_start():
        products = load_products()
        cfg = load_collections_cfg()
        sections = build_sections(products, cfg)
        if not sections:
            return redirect(url_for("index"))
        return redirect(f"{url_for('index')}#section-{sections[0].key}")

    @app.route("/product/<product_code>")
    def product_detail(product_code: str):
        products = load_products()
        product = find_product_by_code(products, product_code)
        if not product and product_code.lower() == "null":
            return redirect(url_for("index"), code=302)
        if not product and product_code.lower() in LEGACY_PRODUCT_SLUGS:
            product = find_product_by_code(products, product_code.split("-", 1)[0])
        if not product:
            abort(404)

        canonical_code = str(product.get("code") or "").strip()
        if canonical_code and canonical_code != product_code:
            return redirect(url_for("product_detail", product_code=canonical_code), code=301)

        cart_data = get_cart()
        initial_qty = max(0, min(999, int(cart_data.get(canonical_code, 0))))

        cfg = load_collections_cfg()
        labels: dict[str, str] = cfg.get("labels") or {}
        collection_key = str(product.get("collection") or "other")
        collection_label = labels.get(collection_key, collection_key.replace("-", " ").title())

        return render_template(
            "product_detail.html",
            product=product,
            initial_qty=initial_qty,
            collection_label=collection_label,
        )

    @app.route("/team")
    def team_page():
        team = load_team()
        members = build_team_members(team)
        return render_template("team.html", team=team, members=members)

    @app.route("/team/<member_slug>")
    def team_member_page(member_slug: str):
        team, _, member = get_team_member_by_slug(member_slug)
        if not member:
            abort(404)
        qr_assets = ensure_team_qr_assets(team, base_dir / "catalog" / "team.json", base_dir / "static")
        member["qr_asset"] = qr_assets[member_slug]
        return render_template("team_member.html", team=team, member=member)

    @app.route("/team/<member_slug>/contact-qr.svg")
    def team_member_vcard_qr(member_slug: str):
        team, _, member = get_team_member_by_slug(member_slug)
        if not member:
            abort(404)
        qr_assets = ensure_team_qr_assets(team, base_dir / "catalog" / "team.json", base_dir / "static")
        # Preserve old links while serving the cacheable static asset.
        return redirect(url_for("static", filename=qr_assets[member_slug]), code=302)

    @app.route("/team/<member_slug>/contact.vcf")
    def team_member_vcard(member_slug: str):
        team, _, member = get_team_member_by_slug(member_slug)
        if not member:
            abort(404)

        photo_bytes, photo_type = _member_photo(member)
        vcard_text = build_member_vcard(member, team, photo_bytes=photo_bytes, photo_type=photo_type)
        filename = f"{slugify(member.get('name', 'contact'))}.vcf"
        return send_file(
            io.BytesIO(vcard_text.encode("utf-8")),
            mimetype="text/vcard; charset=utf-8",
            as_attachment=True,
            download_name=filename,
        )

    def _member_photo(member: dict[str, Any]) -> tuple[bytes | None, str | None]:
        photo_bytes = None
        photo_type = None
        photo_name = str(member.get("photo") or "").strip()
        if photo_name:
            photo_path = base_dir / "static" / "team" / photo_name
            if photo_path.exists() and photo_path.is_file():
                photo_type = {
                    ".jpg": "JPEG",
                    ".jpeg": "JPEG",
                    ".png": "PNG",
                    ".gif": "GIF",
                }.get(photo_path.suffix.lower())
                if photo_type:
                    photo_bytes = photo_path.read_bytes()
        return photo_bytes, photo_type

    @app.route("/about")
    def about():
        return render_template("about.html")

    @app.route("/contact")
    def contact():
        return render_template("contact.html")

    @app.route("/connect")
    def connect_page():
        event = load_connect_event()
        _, _, giancarlo = get_team_member_by_slug("giancarlo")
        if not giancarlo:
            abort(404)
        return render_template(
            "connect.html",
            event=event,
            whatsapp_url=connect_whatsapp_url(event, giancarlo["phone_digits"]),
        )

    @app.route("/connect/contact.vcf")
    def connect_vcard():
        event = load_connect_event()
        team, _, giancarlo = get_team_member_by_slug("giancarlo")
        if not giancarlo:
            abort(404)
        photo_bytes, photo_type = _member_photo(giancarlo)
        social = load_json_cached(base_dir / "catalog" / "social.json", {})
        vcard = build_connect_vcard(
            giancarlo, team, social, event, photo_bytes=photo_bytes, photo_type=photo_type
        )
        return send_file(
            io.BytesIO(vcard.encode("utf-8")),
            mimetype="text/vcard; charset=utf-8",
            as_attachment=True,
            download_name="california-earrings.vcf",
        )

    @app.post("/api/connect/event")
    def connect_event():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return "", 400
        action = payload.get("action")
        key = payload.get("trade_show_key")
        if not isinstance(action, str) or action not in CONNECT_ACTIONS or not isinstance(key, str):
            return "", 400
        event = connect_event_by_key(get_trade_shows_path(), key)
        if event is None:
            return "", 400

        try:
            with connect_analytics_lock:
                analytics = app.extensions.get("connect_analytics")
                if analytics is None:
                    analytics = ConnectAnalytics()
                    app.extensions["connect_analytics"] = analytics
            analytics.record(action=action, event=event)
        except (DatabaseConfigurationError, SQLAlchemyError):
            app.logger.warning("Connect analytics could not be saved")
            return "", 503
        return "", 204

    @app.post("/api/analytics/event")
    def site_analytics_event():
        g.site_analytics_started = perf_counter()
        session_hash = session_id_digest(request.cookies.get(ANALYTICS_SESSION_COOKIE))
        if not session_hash:
            g.site_analytics_outcome = "no_session"
            return "", 204

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return "", 400
        event_type = payload.get("event_type")
        checkout_steps = None
        if event_type == "checkout_funnel":
            context = checkout_context(session.get("checkout_idempotency_key"))
            steps = payload.get("checkout_steps")
            if (
                context is None or context != payload.get("checkout_context")
                or not isinstance(steps, list) or not 1 <= len(steps) <= len(STEPS)
                or any(not isinstance(step, str) or step not in STEPS for step in steps)
            ):
                return "", 400
            checkout_steps = {"start", *steps}
        else:
            page_path = normalize_page_path(payload.get("page_path"))
            context_value = payload.get("page_context")
            page_context = normalize_page_context(context_value)
            target_value = payload.get("click_target")
            click_target = normalize_click_target(target_value) if target_value is not None else None
            attribution_values = {
                "referrer_host": payload.get("referrer_host"),
                "utm_source": payload.get("utm_source"),
                "utm_medium": payload.get("utm_medium"),
                "utm_campaign": payload.get("utm_campaign"),
            }
            attribution = {
                "referrer_host": normalize_referrer_host(attribution_values["referrer_host"]),
                "utm_source": normalize_campaign_value(attribution_values["utm_source"]),
                "utm_medium": normalize_campaign_value(attribution_values["utm_medium"]),
                "utm_campaign": normalize_campaign_value(attribution_values["utm_campaign"]),
            }
            duration_seconds = payload.get("duration_seconds")
            field_key = payload.get("field_key")

            if (
                not isinstance(event_type, str)
                or event_type not in EVENT_TYPES
                or page_path is None
                or (context_value not in (None, "") and page_context is None)
                or (event_type == "click" and (click_target is None or click_target.startswith(TARGET_PREFIX)))
                or (event_type != "click" and target_value is not None)
                or (event_type != "page_view" and any(attribution.values()))
                or (event_type == "page_duration" and (
                    page_path != "/checkout"
                    or not isinstance(duration_seconds, int)
                    or isinstance(duration_seconds, bool)
                    or not 1 <= duration_seconds <= 1800
                    or field_key is not None
                ))
                or (event_type != "page_duration" and duration_seconds is not None)
                or (event_type == "checkout_field" and (
                    page_path != "/checkout"
                    or not isinstance(field_key, str)
                    or field_key not in {
                        "name", "company", "phone", "email", "address_line_1",
                        "address_line_2", "city", "state", "postal_code", "country",
                    }
                ))
                or (event_type != "checkout_field" and field_key is not None)
            ):
                return "", 400

        try:
            with site_analytics_lock:
                analytics = app.extensions.get("site_analytics")
                if analytics is None:
                    connect_store = app.extensions.get("connect_analytics")
                    if app.testing:
                        if connect_store is None:
                            g.site_analytics_outcome = "database_unconfigured"
                            return "", 204
                        analytics = SiteAnalytics(engine=connect_store.engine)
                        analytics.create_schema_for_tests()
                    else:
                        analytics = SiteAnalytics(
                            engine=connect_store.engine if connect_store is not None else None
                        )
                        app.extensions["site_analytics"] = analytics
            if checkout_steps is not None:
                analytics.record_checkout_steps(session_hash, context, checkout_steps)
            else:
                analytics.record(
                    session_hash=session_hash,
                    event_type=event_type,
                    page_path=page_path,
                    page_context=page_context,
                    click_target=click_target,
                    duration_seconds=duration_seconds,
                    field_key=field_key,
                    **attribution,
                )
        except DatabaseConfigurationError:
            g.site_analytics_outcome = "database_unconfigured"
            app.logger.debug("Site analytics is unavailable without database configuration")
            return "", 204
        except SQLAlchemyError:
            g.site_analytics_outcome = "database_error"
            app.logger.warning("Site analytics event could not be saved")
            return "", 503
        except ValueError:
            return "", 400
        g.site_analytics_outcome = "stored"
        return "", 204

    @app.after_request
    def log_site_analytics_event_outcome(response):
        started = g.get("site_analytics_started")
        if started is not None:
            status = response.status_code
            # Cloudflare captures container stdout. Keep the metric free of event payloads.
            print(json.dumps({
                "event": "site_analytics_event",
                "outcome": g.get("site_analytics_outcome", "invalid" if status == 400 else "http_error"),
                "status": status,
                "duration_ms": round((perf_counter() - started) * 1000, 1),
            }), flush=True)
        return response

    @app.route("/admin/analytics", methods=["GET"])
    def site_analytics_dashboard():
        range_values = resolve_dashboard_range(request.args)
        granularity = request.args.get("granularity", "day")
        chart_metric = request.args.get("metric", "views_sessions")
        page_filter = request.args.get("page_filter", "all")
        journey_start = request.args.get("journey_start", "filter")
        journey_depth = request.args.get("journey_depth", "5")
        journey_pages = request.args.getlist("journey_page")[:8]

        try:
            with site_analytics_lock:
                analytics = app.extensions.get("site_analytics")
                if analytics is None:
                    connect_store = app.extensions.get("connect_analytics")
                    analytics = SiteAnalytics(
                        engine=connect_store.engine if connect_store is not None else None
                    )
                    app.extensions["site_analytics"] = analytics
            summary = analytics.dashboard_summary(
                range_values=range_values,
                granularity=granularity,
                chart_metric=chart_metric,
                page_filter=page_filter,
                journey_start=journey_start,
                journey_depth=journey_depth,
                journey_pages=journey_pages,
                request_page=request.args.get('request_page', '1'),
            )
        except DatabaseConfigurationError:
            app.logger.warning("Site analytics dashboard is unavailable without database configuration")
            return "Analytics are unavailable", 503
        except SQLAlchemyError:
            app.logger.warning("Site analytics dashboard could not read its data")
            return "Analytics are temporarily unavailable", 503

        review = summary['request_status']['review']
        # Preserve repeated journey filters while replacing just the review page.
        review_args = [(key, value) for key, value in request.args.items(multi=True)
                       if key != 'request_page']
        for direction, page_number in (('previous_url', review['page'] - 1),
                                       ('next_url', review['page'] + 1)):
            review[direction] = (
                url_for('site_analytics_dashboard') + '?'
                + urlencode([*review_args, ('request_page', page_number)]) + '#request-status-title'
                if 1 <= page_number <= review['page_count'] else None
            )
        response = app.make_response(
            render_template("site_analytics_dashboard.html", analytics=summary)
        )
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.after_request
    def record_html_page_status(response):
        if (
            request.method != "GET"
            or response.status_code not in {200, 404}
            or response.mimetype != "text/html"
            or request.endpoint == "static"
            or request.path.startswith(("/api/", "/admin/analytics"))
        ):
            return response

        if queued_status_token:
            path = normalize_page_path(request.path)
            if path and not discard_request_status(path, response.status_code):
                response.headers["X-Storefront-Status-Path"] = path
            return response

        try:
            with site_analytics_lock:
                analytics = app.extensions.get("site_analytics")
                if analytics is None:
                    if app.testing:
                        return response
                    connect_store = app.extensions.get("connect_analytics")
                    analytics = SiteAnalytics(
                        engine=connect_store.engine if connect_store is not None else None
                    )
                    app.extensions["site_analytics"] = analytics
            analytics.record_request_status(
                page_path=request.path,
                status_code=response.status_code,
            )
        except DatabaseConfigurationError:
            app.logger.debug("Page response status analytics is unavailable without database configuration")
        except SQLAlchemyError:
            app.logger.warning("Page response status analytics could not be saved")
        except ValueError:
            # Invalid paths are omitted rather than changing the page response.
            pass
        return response

    @app.route("/trade-shows")
    def trade_shows_page():
        trade_show = load_trade_show()
        if not trade_show:
            abort(404)
        return render_template("trade_shows.html", show=trade_show, latest_reels=load_latest_reels(get_reels_path()))

    @app.route("/faq")
    def faq_redirect():
        return redirect(url_for("faqs_page"), code=301)

    @app.route("/faqs")
    def faqs_page():
        return render_template("faqs.html", faq_items=load_faqs())

    @app.route("/reels")
    def reels_page():
        reels = load_website_reels(get_reels_path())
        return render_template("reels.html", reels=reels)

    @app.route("/favicon.ico")
    def favicon():
        return send_file(
            base_dir / "static" / "favicon.ico",
            mimetype="image/x-icon",
            max_age=60 * 60 * 24 * 30,
        )

    @app.route("/.well-known/security.txt")
    def security_txt():
        return (
            "Contact: mailto:californiaearrings@gmail.com\n"
            "Expires: 2028-12-01T00:00:00Z\n"
            "Canonical: https://californiaearrings.com/.well-known/security.txt\n"
            "Preferred-Languages: en, es\n",
            200,
            {"Content-Type": "text/plain; charset=utf-8"},
        )

    @app.route("/robots.txt")
    def robots():
        base = canonical_base_url()
        return (
            render_template("robots.txt", sitemap_url=f"{base}/sitemap.xml"),
            200,
            {"Content-Type": "text/plain; charset=utf-8"},
        )

    @app.route("/sitemaps.xml")
    @app.route("/sitemap.xml")
    def sitemap():
        base_url = canonical_base_url()
        urls = build_sitemap_urls(base_url)
        return (
            render_template("sitemap.xml", urls=urls),
            200,
            {"Content-Type": "application/xml"},
        )

    @app.errorhandler(404)
    def not_found(_):
        return render_template("404.html", track_page_analytics=False), 404
