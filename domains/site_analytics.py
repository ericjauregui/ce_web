"""Store pseudonymous, browser-session site journeys."""
from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from statistics import median
from zoneinfo import ZoneInfo

from flask import Flask, Response, g, request
from sqlalchemy import (
    CheckConstraint, Column, Date, DateTime, Index, Integer, MetaData, String,
    Table, and_, case, extract, func, inspect, literal, or_, select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from domains.connect_analytics import connect_event_counts
from domains.checkout_funnel import TARGET_PREFIX, summarize_checkout_funnel
from domains.analytics_db import analytics_engine


ANALYTICS_SESSION_COOKIE = "ce_analytics_session"
_SESSION_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_SAFE_PATH_PATTERN = re.compile(r"/[A-Za-z0-9._~/-]*\Z")
_SAFE_CONTEXT_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}\Z")
_SAFE_BUTTON_PATTERN = re.compile(r"button:[A-Za-z0-9_-]{1,80}\Z")
_SAFE_SEMANTIC_TARGET_PATTERN = re.compile(
    r"(?:action|component):[a-z0-9]+(?:-[a-z0-9]+){0,19}\Z"
)
_SAFE_CAMPAIGN_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}\Z")
_SAFE_HOST_PATTERN = re.compile(r"[A-Za-z0-9.-]{1,253}\Z")

EVENT_TYPES = frozenset({"page_view", "click", "page_duration", "checkout_field"})
CLICK_TARGETS = frozenset({
    "button", "external:other", "external:whatsapp", "external:instagram",
    "external:tiktok", "external:facebook", "external:youtube",
    "external:maps", "contact:email", "contact:phone",
})
CHECKOUT_FIELDS = {
    "name": "Name",
    "company": "Company",
    "phone": "Phone",
    "email": "Email",
    "address_line_1": "Address line 1",
    "address_line_2": "Address line 2",
    "city": "City",
    "state": "State",
    "postal_code": "Postal code",
    "country": "Country",
}
PACIFIC_TIME = ZoneInfo("America/Los_Angeles")
GRANULARITIES = frozenset({"hour", "day", "week", "month"})
PERIOD_UNITS = frozenset({"days", "weeks", "months", "years"})
MAX_CUSTOM_RANGE_DAYS = 1825
MAX_JOURNEY_DEPTH = 20
JOURNEY_DEPTH_INCREMENT = 5
MAX_JOURNEY_FILTER_PAGES = 8
MAX_PAGE_DURATION_SECONDS = 1800
REQUEST_REVIEW_PAGE_SIZE = 25


def _shift_months(value: date, offset: int) -> date:
    month_index = value.year * 12 + value.month - 1 + offset
    year, month_zero = divmod(month_index, 12)
    return date(year, month_zero + 1, 1)


def _format_date(value: date) -> str:
    return f"{value.strftime('%b')} {value.day}, {value.year}"


def resolve_dashboard_range(query_args, *, today: date | None = None) -> dict[str, object]:
    """Resolve complete Pacific-time periods or an inclusive custom date range."""
    today = today or datetime.now(PACIFIC_TIME).date()
    latest_complete_date = today - timedelta(days=1)
    unit = query_args.get("unit", "days")
    legacy_mode = query_args.get("range")
    if unit not in PERIOD_UNITS and unit != "custom":
        unit = "days"

    legacy_days = query_args.get("days")
    if legacy_mode is None and legacy_days in {"7", "30", "90"}:
        mode = "rolling"
        unit = "days"
        count_value = legacy_days
    elif legacy_mode == "previous_month":
        mode = "rolling"
        unit = "months"
        count_value = "1"
    else:
        mode = "custom" if legacy_mode == "custom" or unit == "custom" else "rolling"
        if mode == "custom":
            unit = "custom"
        count_value = query_args.get("count")
        if count_value is None:
            count_value = {"days": "30", "weeks": "4", "months": "4", "years": "1"}.get(unit, "30")

    max_count = {"days": 365, "weeks": 104, "months": 60, "years": 5}.get(unit, 365)
    try:
        count = int(count_value)
    except (TypeError, ValueError):
        count = {"days": 30, "weeks": 4, "months": 4, "years": 1}.get(unit, 30)
    count = min(max(count, 1), max_count)

    if mode == "custom":
        try:
            start_date = date.fromisoformat(query_args.get("date_from", ""))
            end_date = date.fromisoformat(query_args.get("date_to", ""))
        except (TypeError, ValueError):
            start_date = latest_complete_date - timedelta(days=29)
            end_date = latest_complete_date
        end_date = min(end_date, latest_complete_date)
        if start_date > end_date:
            start_date = end_date - timedelta(days=29)
        if (end_date - start_date).days + 1 > MAX_CUSTOM_RANGE_DAYS:
            start_date = end_date - timedelta(days=MAX_CUSTOM_RANGE_DAYS - 1)
        end_exclusive = end_date + timedelta(days=1)
        description = "Custom date range"
    else:
        mode = "rolling"
        if unit == "days":
            end_exclusive = today
            start_date = end_exclusive - timedelta(days=count)
            unit_label = "day"
        elif unit == "weeks":
            end_exclusive = today - timedelta(days=today.weekday())
            start_date = end_exclusive - timedelta(weeks=count)
            unit_label = "week"
        elif unit == "years":
            end_exclusive = date(today.year, 1, 1)
            start_date = date(today.year - count, 1, 1)
            unit_label = "year"
        else:
            end_exclusive = date(today.year, today.month, 1)
            start_date = _shift_months(end_exclusive, -count)
            unit_label = "month"
        description = f"Last {count} complete {unit_label}{'' if count == 1 else 's'}"

    end_date = end_exclusive - timedelta(days=1)
    return {
        "mode": mode,
        "unit": unit,
        "count": count,
        "max_count": max_count,
        "start_date": start_date,
        "end_date": end_date,
        "end_exclusive": end_exclusive,
        "date_from": start_date.isoformat(),
        "date_to": end_date.isoformat(),
        "latest_complete_date": latest_complete_date.isoformat(),
        "range_days": (end_exclusive - start_date).days,
        "range_description": description,
        "range_label": f"{_format_date(start_date)} – {_format_date(end_date)}",
    }


def _bucket_start(value: date, granularity: str) -> date:
    if granularity == "week":
        return value - timedelta(days=value.weekday())
    if granularity == "month":
        return date(value.year, value.month, 1)
    return value


def _next_bucket(value: date, granularity: str) -> date:
    if granularity == "week":
        return value + timedelta(days=7)
    if granularity == "month":
        return _shift_months(value, 1)
    return value + timedelta(days=1)


def _pacific_bucket(value: datetime, granularity: str) -> date:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return _bucket_start(value.astimezone(PACIFIC_TIME).date(), granularity)


def _pacific_hour(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(PACIFIC_TIME).hour


def _format_hour(hour: int) -> str:
    return f"{hour:02d}h"


def _format_percentage(part: int, total: int) -> str:
    if part <= 0 or total <= 0:
        return "0"
    percentage = part * 100 / total
    if percentage < 1:
        return "<0.1" if percentage < 0.05 else f"{percentage:.1f}"
    return str(math.floor(percentage + 0.5))


def _partition_shares(rows: list[dict]) -> list[dict]:
    """Allocate tenths of a percent so an exhaustive partition displays 100%."""
    total = sum(row['sessions'] for row in rows)
    if not total:
        return rows
    portions = [divmod(row['sessions'] * 1000, total) for row in rows]
    units = [portion[0] for portion in portions]
    # Stable ranking resolves equal remainders consistently on every database.
    for index in sorted(range(len(rows)), key=lambda index: (-portions[index][1], index))[:1000-sum(units)]:
        units[index] += 1
    return [{**row, 'percent_units': share, 'percent': f'{share / 10:g}'}
            for row, share in zip(rows, units)]


metadata = MetaData()
site_analytics_events = Table(
    "site_analytics_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("session_id_hash", String(64), nullable=False),
    Column("event_type", String(24), nullable=False),
    Column("page_path", String(255), nullable=False),
    Column("page_context", String(80), nullable=True),
    Column("click_target", String(264), nullable=True),
    Column("referrer_host", String(253), nullable=True),
    Column("utm_source", String(80), nullable=True),
    Column("utm_medium", String(80), nullable=True),
    Column("utm_campaign", String(80), nullable=True),
    Column("duration_seconds", Integer, nullable=True),
    Column("field_key", String(40), nullable=True),
    CheckConstraint(
        "event_type IN ('page_view', 'click', 'page_duration', 'checkout_field')",
        name="ck_site_analytics_events_type",
    ),
    CheckConstraint(
        "(event_type IN ('page_view', 'page_duration', 'checkout_field') AND click_target IS NULL) OR "
        "(event_type = 'click' AND click_target IS NOT NULL)",
        name="ck_site_analytics_events_click_target",
    ),
    CheckConstraint(
        "(event_type = 'page_duration' AND duration_seconds BETWEEN 1 AND 1800) OR "
        "(event_type <> 'page_duration' AND duration_seconds IS NULL)",
        name="ck_site_analytics_events_duration",
    ),
    CheckConstraint(
        "(event_type = 'checkout_field' AND field_key IN "
        "('name', 'company', 'phone', 'email', 'address_line_1', 'address_line_2', "
        "'city', 'state', 'postal_code', 'country')) OR "
        "(event_type <> 'checkout_field' AND field_key IS NULL)",
        name="ck_site_analytics_events_checkout_field",
    ),
)
Index(
    "ix_site_analytics_events_session_id",
    site_analytics_events.c.session_id_hash,
    site_analytics_events.c.id,
)
Index("ix_site_analytics_events_occurred_at", site_analytics_events.c.occurred_at)

site_request_status_daily_counts = Table(
    "site_request_status_daily_counts",
    metadata,
    Column("event_date", Date, primary_key=True),
    Column("page_path", String(255), primary_key=True),
    Column("status_code", Integer, primary_key=True),
    Column("request_count", Integer, nullable=False),
    CheckConstraint("status_code IN (200, 404)", name="ck_site_request_status_code"),
    CheckConstraint("request_count > 0", name="ck_site_request_count_positive"),
)

site_request_status_receipts = Table(
    "site_request_status_receipts", metadata,
    Column("event_id", String(36), primary_key=True),
    Column("event_date", Date, nullable=False, index=True),
)


def session_id_digest(token: object) -> str | None:
    """Return a one-way digest for a valid random analytics session token."""
    if not isinstance(token, str) or not _SESSION_TOKEN_PATTERN.fullmatch(token):
        return None
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def normalize_page_path(value: object) -> str | None:
    """Accept only a safe URL path; reject query strings, fragments, and unusual data."""
    if not isinstance(value, str) or not value.startswith("/") or len(value) > 1024:
        return None

    from urllib.parse import unquote

    path = unquote(value)
    if len(path) > 255 or not _SAFE_PATH_PATTERN.fullmatch(path) or "//" in path:
        return None
    if any(segment in {".", ".."} for segment in path.split("/")):
        return None
    # Order download paths contain private bearer tokens. Never store them, even
    # when a denied download renders the shared 404 HTML page.
    download = re.fullmatch(r"/download/order/[^/]+\.(csv|pdf)", path)
    if download:
        return f"/download/order/file.{download.group(1)}"
    return path


def is_discovery_path(path: str) -> bool:
    """Optional browser icons, metadata and automated service discovery."""
    lower = path.lower()
    return (lower.startswith("/.well-known/") or lower in {
        "/ads.txt", "/app-ads.txt", "/llms.txt", "/llms-full.txt", "/security.txt",
        "/manifest.json", "/site.webmanifest", "/favicon.png", "/favicon.ico.png",
        "/sitemap_index.xml", "/sitemap-index.xml", "/sitemap.xml.gz", "/sitemap.txt",
    } or bool(re.fullmatch(r"/apple-touch-icon(?:-\d+x\d+)?(?:-precomposed)?\.png", lower)))


def _deployment_probe(lower: str, filename: str) -> bool:
    # Keep ordinary product URLs, assets, downloads and unknown JSON/ZIP links.
    if lower.startswith(("/product/", "/team/", "/download/", "/assets/", "/static/")):
        return False
    if lower.startswith("/.") and not lower.startswith("/.well-known"):
        return True
    if re.search(r"(?:credentials?|(?:^|[._-])secrets?(?:$|[._-])|passwd|privatekey|service[-_]?account|authorized_keys|"
                 r"\.tfvars|\.tfstate|\.env[._]|_history$)", filename):
        return True
    if filename.endswith((".key", ".pem", ".ovpn", ".ppk", ".php~", ".axd", ".log", ".sql.gz",
                          ".cfg", ".conf", ".ini", ".properties", ".toml", ".config", ".hcl")):
        return True
    if re.fullmatch(r"(?:[a-z0-9_.-]+[._-])?(?:config(?:s|uration)?|settings|env|docker-compose|"
                    r"compose|serverless|appspec|buildspec|wp-config|firebase|aws|gcp|sftp|"
                    r"google-services|keyfile|amplify|database|databases|application)"
                    r"(?:[._-][a-z0-9_-]+)*\.(?:js|ts|py|rb|xml|ya?ml|json|txt|bak|example|inc)", filename):
        return True
    if re.fullmatch(r"(?:backups?|db|database|data|public_html|htdocs|html|web|app|website|"
                    r"(?:backup-)?californiaearrings(?:\.com)?(?:\.backup)?)"
                    r"(?:\.(?:zip|7z|rar|tar(?:\.gz)?|bak|tgz))", filename):
        return True
    return (lower.startswith(("/config/", "/etc/", "/_darcs/", "/cvs/", "/wp-config.",
                             "/debug/pprof/", "/_debugbar/", "/__clockwork/"))
            or lower in {"/app/etc/local.xml", "/media/system/js/core.js", "/v2/_catalog",
                         "/debug/vars", "/grafana/provisioning/datasources/default.yml",
                         "/latest/meta-data/iam/security-credentials"}
            or filename in {
                "jenkinsfile", "procfile", "vagrantfile", "makefile", "gemfile", "pipfile",
                "rakefile", "error_log", "_netrc", "_environment", "oai_config_list", "wp-config",
                "backup", "backups", "config", "configs", "configprops", "aws-exports.js", "__env.js", "schema.prisma",
                "bitbucket-pipelines.yml", "azure-pipelines.yml", "gitlab-ci.yml", "dockerrun.aws.json",
                "amplifyconfiguration.json", "awsconfiguration.json", "googleservice-info.plist",
                "filezilla.xml", "recentservers.xml", "robomongo.json", "ftpsync.settings",
                "awsconfig.json", "sa.json", "key.json", "token.json", "mcp.json", "google-key.json",
                "vercel.json", "launchsettings.json", "litellm.yaml", "aider.conf.yml",
                "alertmanager.yml", "prometheus.yml", "phpunit.xml", "local_settings.py",
                "firebase-adminsdk.json", "gcp-key.json", "gcp-sa.json", "firebase-key.json",
            })


def classify_request_path(path: str) -> tuple[str, str]:
    """Recognize likely probes by path, without asserting visitor identity or intent.

    Unknown paths stay in the ordinary 404 count. No IP, user agent, query string,
    or new tracking data is needed; classification also applies to historical rows.
    """
    lower = path.lower().rstrip('/')
    segments = lower.split('/')[1:]
    filename = segments[-1] if segments else ''
    if any(segment in {'.svn', '.hg'} or re.fullmatch(
            r'(?:[a-z0-9_-]+)?\.git(?:\.(?:bak|old|backup))?', segment)
            for segment in segments):
        return 'sensitive_probe', 'Source-control metadata'
    if (any(segment in {'.aws', '.ssh', '.docker', '.kube'} for segment in segments)
        or filename in {'.git-credentials', '.amplifyrc', '.boto', '.s3cfg', 'auth.json',
                        'application_default_credentials.json', 'client_secrets.json',
                        'google-api-private-key.json', 'server.key', 'id_rsa', 'id_dsa',
                        'id_ecdsa', 'id_ed25519'}
        or re.fullmatch(r'(?:credentials|secrets)(?:\.(?:ini|json|xml|ya?ml|env))?', filename)):
        return 'sensitive_probe', 'Credentials or private keys'
    if (re.fullmatch(r'\.?env(?:[._~-][a-z0-9._~-]*)?', filename)
        or filename.endswith('.env') or filename == '.environment'
        or re.fullmatch(r'(?:\.npmrc|\.pypirc)(?:\.bak)?', filename)
        or re.fullmatch(r'(?:wp-config\.(?:php|bak|old)|config(?:\.inc)?\.(?:php|json|js|ya?ml|ini)|'
                        r'configuration\.(?:php|json|xml|ya?ml)|settings(?:\.local)?\.(?:py|json)|'
                        r'(?:aws|parameters)\.(?:ya?ml|json)|database\.(?:ya?ml|config)|web\.config|'
                        r'runtime-config\.js|claude_desktop_config\.json|'
                        r'appsettings(?:\.[a-z0-9_-]+)?\.json|application\.(?:ya?ml|properties))'
                        r'(?:\.(?:bak|old|save|orig|txt))?', filename)):
        return 'sensitive_probe', 'Secrets or configuration files'
    if (re.search(r'\.(?:sql|sqlite3?|db)(?:\.(?:gz|zip|bak))?$', filename)
        or re.fullmatch(r'(?:backup|backups|dump|database|site|www|wwwroot)'
                        r'\.(?:zip|tar|tar\.gz|tgz|bak)', filename)):
        return 'sensitive_probe', 'Database or backup files'
    if (lower in {'/actuator/env', '/actuator/configprops', '/actuator/heapdump',
                   '/debug/default/view', '/frontend/web/debug/default/view'}
        or any(segment in {'phpinfo', '_profiler', '_ignition', 'telescope'} for segment in segments)
        or filename in {'app.log', 'debug.log', 'error.log', 'laravel.log', 'php_error.log',
                        'php_errors.log', 'php.ini'}):
        return 'sensitive_probe', 'Application diagnostics'
    if (filename.endswith('.js.map') or filename in {
            '.gitmodules', '.gitlab-ci.yml', 'dockerfile', 'terraform.tfstate',
            'composer.json', 'composer.lock', 'package.json', 'package-lock.json',
            '.package-lock.json', 'yarn.lock', 'pnpm-lock.yaml', 'bun.lock', 'requirements.txt',
            'pipfile.lock', 'gemfile.lock', 'go.sum'}
        or re.fullmatch(r'docker-compose\.ya?ml(?:\.bak)?', filename)
        or lower.startswith(('/.github/workflows/', '/.circleci/', '/vendor/composer/'))):
        return 'sensitive_probe', 'Deployment or source files'
    if (segments and segments[0] in {'wp', 'wordpress'}
        or any(segment in {'wp-admin', 'wp-content', 'wp-includes', 'wp-json'} for segment in segments)
        or lower.startswith('/blog/wp/v2/') or filename in {'wp-login.php', 'xmlrpc.php'}):
        return 'scanner_probe', 'WordPress paths'
    if re.search(r'\.(?:php\d?|phtml|asp|aspx)(?:\.[a-z0-9_-]+)?$', filename):
        return 'scanner_probe', 'PHP or legacy script paths'
    if (segments and segments[0] in {'phpmyadmin', 'pma', 'cgi-bin', 'actuator', 'solr',
                                     'jenkins', 'boaform', 'hnap1', 'owa', 'ecp'}
        or lower in {'/server-status', '/server-info', '/manager/html',
                     '/autodiscover/autodiscover.xml', '/livewire/update', '/magento_version',
                     '/rest/settings', '/rest/workflows', '/access/api/v1/system/ping',
                     '/admin/controller/extension/extension', '/sites/default/files',
                     '/node_modules', '/vendor'}
        or lower.startswith('/vendor/phpunit/') or filename == '.ds_store'):
        return 'scanner_probe', 'Other software probes'
    if lower.endswith('.map'):
        return 'scanner_probe', 'Source map probes'
    if _deployment_probe(lower, filename):
        return 'sensitive_probe', 'Development or deployment files'
    if lower in {'/download/order/file.pdf', '/download/order/file.csv'}:
        return 'other', 'Private download: denied or missing'
    return 'other', 'Other missing page'


def discard_request_status(path: str, status: int) -> bool:
    return status == 404 and (is_discovery_path(path) or classify_request_path(path)[0] != "other")


def _request_status_summary(rows, *, review_page: object) -> dict[str, object]:
    """Keep raw totals, separate recognized probes, and paginate every review path."""
    counts = {200: 0, 404: 0}
    other_counts = {200: 0, 404: 0}
    groups = {
        'sensitive_probe': {'label': 'Sensitive-file probes', 'success': 0, 'not_found': 0},
        'scanner_probe': {'label': 'Other scanner probes', 'success': 0, 'not_found': 0},
    }
    paths = {}
    expired = 0
    for row in rows:
        count = int(row.count or 0)
        status = int(row.status_code)
        if status == 404 and row.page_path.startswith("@expired:"):
            expired += count
            counts[404] += count
            other_counts[404] += count
            continue
        path = normalize_page_path(row.page_path) or '[Unreportable path]'
        kind, reason = classify_request_path(path)
        counts[status] += count
        if kind == 'other':
            other_counts[status] += count
        else:
            groups[kind]['success' if status == 200 else 'not_found'] += count
        if status == 404 or kind != 'other':
            entry = paths.setdefault(path, {'path': path, 'kind': kind, 'reason': reason,
                'success': 0, 'not_found': 0, 'count': 0})
            entry['success' if status == 200 else 'not_found'] += count
            entry['count'] += count
    ordered = sorted(paths.values(), key=lambda entry: (-entry['count'], entry['path']))
    other_missing = sorted((entry for entry in ordered if entry['kind'] == 'other'),
                           key=lambda entry: (-entry['not_found'], entry['path']))
    for entry in other_missing:
        entry['percent'] = _format_percentage(entry['not_found'], other_counts[404])
    probe_pages = [entry for entry in ordered if entry['kind'] != 'other']
    for group in groups.values():
        group['count'] = group['success'] + group['not_found']
    probe_total = sum(group['count'] for group in groups.values())
    page_count = max(1, math.ceil(len(ordered) / REQUEST_REVIEW_PAGE_SIZE))
    try:
        page = min(max(1, int(review_page)), page_count)
    except (TypeError, ValueError):
        page = 1
    offset = (page - 1) * REQUEST_REVIEW_PAGE_SIZE
    other_total = sum(other_counts.values())
    all_total = sum(counts.values())
    return {
        'success_count': other_counts[200], 'not_found_count': other_counts[404],
        'total': other_total,
        'success_percent': _format_percentage(other_counts[200], other_total),
        'not_found_percent': _format_percentage(other_counts[404], other_total),
        'not_found_pages': other_missing[:8],
        'expired': expired, 'all_total': all_total, 'all_success_count': counts[200],
        'all_not_found_count': counts[404], 'probe_total': probe_total,
        'all_percent': _format_percentage(all_total, all_total),
        'all_success_percent': _format_percentage(counts[200], all_total),
        'all_not_found_percent': _format_percentage(counts[404], all_total),
        'probe_percent': _format_percentage(probe_total, all_total),
        'sensitive_probe_percent': _format_percentage(groups['sensitive_probe']['count'], all_total),
        'probe_success_count': sum(group['success'] for group in groups.values()),
        'probe_groups': list(groups.values()), 'probe_pages': probe_pages[:8],
        'review': {'page': page, 'page_count': page_count, 'path_count': len(ordered),
                   'rows': ordered[offset:offset + REQUEST_REVIEW_PAGE_SIZE]},
    }


def normalize_page_context(value: object) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not _SAFE_CONTEXT_PATTERN.fullmatch(value):
        return None
    return value


def normalize_campaign_value(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.strip().split())
    if not normalized or not _SAFE_CAMPAIGN_PATTERN.fullmatch(normalized):
        return None
    if normalized.isdigit() and len(normalized) >= 7:
        return None
    return normalized


def normalize_referrer_host(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    host = value.strip().lower().rstrip(".")
    if not _SAFE_HOST_PATTERN.fullmatch(host):
        return None
    labels = host.split(".")
    if any(
        not label
        or len(label) > 63
        or label.startswith("-")
        or label.endswith("-")
        for label in labels
    ):
        return None
    return host


def normalize_click_target(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if (
        value in CLICK_TARGETS
        or _SAFE_BUTTON_PATTERN.fullmatch(value)
        or _SAFE_SEMANTIC_TARGET_PATTERN.fullmatch(value)
    ):
        return value
    if value.startswith("internal:"):
        path = normalize_page_path(value[len("internal:"):])
        if path in {"/download/order/file.csv", "/download/order/file.pdf"}:
            return f"action:download-order-{path.rsplit('.', 1)[1]}"
        return f"internal:{path}" if path else None
    return None


def normalize_checkout_field(value: object) -> str | None:
    return value if isinstance(value, str) and value in CHECKOUT_FIELDS else None


def _page_filter_clause(events, page_filter: str):
    if page_filter == "home":
        return events.c.page_path == "/"
    if page_filter == "cart":
        return or_(
            events.c.page_path.in_(("/cart", "/checkout", "/order-summary", "/order-submitted")),
            events.c.click_target.like("action:order-summary-%"),
            events.c.click_target.like("action:order-quantity-%"),
            events.c.click_target.like("action:download-order-%"),
            events.c.click_target.in_((
                "internal:/cart",
                "internal:/checkout",
                "action:add-to-order",
                "action:add-to-cart",
                "action:open-cart",
                "action:order-bar-checkout",
                "action:order-remove-item",
                "action:checkout-submit",
            )),
        )
    if page_filter == "team":
        return or_(events.c.page_path == "/team", events.c.page_path.like("/team/%"))
    if page_filter == "trade-shows":
        return or_(
            events.c.page_path.in_(("/connect", "/trade-shows")),
            events.c.page_context.is_not(None),
        )
    if page_filter.startswith("path:"):
        path = normalize_page_path(page_filter[5:])
        return events.c.page_path == path if path else literal(False)
    return None


def _page_filter_label(page_filter: str) -> str:
    labels = {
        "all": "All pages",
        "home": "Homepage",
        "cart": "Cart and checkout",
        "team": "Team pages",
        "trade-shows": "Trade-show pages",
    }
    if page_filter.startswith("path:"):
        return "Order Summary" if page_filter[5:] == "/order-summary" else page_filter[5:]
    return labels.get(page_filter, "All pages")


def _request_page_filter_clause(requests, page_filter: str):
    if page_filter == "home":
        return requests.c.page_path.in_(("/", "@expired:home"))
    if page_filter == "cart":
        return requests.c.page_path.in_(("/cart", "/checkout", "@expired:cart"))
    if page_filter == "team":
        return or_(requests.c.page_path.in_(("/team", "@expired:team")), requests.c.page_path.like("/team/%"))
    if page_filter == "trade-shows":
        return requests.c.page_path.in_(("/connect", "/trade-shows", "@expired:trade-shows"))
    if page_filter.startswith("path:"):
        path = normalize_page_path(page_filter[5:])
        return requests.c.page_path == path if path else literal(False)
    return None


def _format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    minutes, remainder = divmod(max(0, int(seconds)), 60)
    if minutes:
        return f"{minutes}m {remainder}s"
    return f"{remainder}s"


def _click_target_label(target: str) -> str:
    labels = {
        "button": "Unlabeled button (older event)",
        "external:other": "Other external link",
        "external:whatsapp": "WhatsApp",
        "external:instagram": "Instagram",
        "external:tiktok": "TikTok",
        "external:facebook": "Facebook",
        "external:youtube": "YouTube",
        "external:maps": "Maps",
        "contact:email": "Email link",
        "contact:phone": "Phone link",
        "internal:/cart": "Open cart",
        "internal:/checkout": "Open checkout",
        "internal:/": "Open homepage",
        "action:toggle-navigation": "Toggle menu button",
        "action:turn-video-sound-on": "Turn video sound on",
        "action:mute-video": "Mute video",
        "action:add-to-order": "Add to order",
        "action:add-to-cart": "Add to cart",
        "action:open-cart": "Open cart",
        "action:order-summary-open-bar": "Open Order Summary from order bar",
        "action:order-summary-open-button": "Open Order Summary from Review Order button",
        "action:order-bar-checkout": "Checkout from order bar",
        "action:order-summary-close": "Close Order Summary",
        "action:order-summary-retry": "Retry Order Summary",
        "action:order-summary-quantity-minus": "Decrease quantity in Order Summary",
        "action:order-summary-quantity-plus": "Increase quantity in Order Summary",
        "action:order-summary-remove-item": "Remove item in Order Summary",
        "action:order-summary-undo-removal": "Undo item removal in Order Summary",
        "action:order-summary-undo-clear": "Undo Clear Order in Order Summary",
        "action:order-summary-clear": "Clear Order in Order Summary",
        "action:order-summary-checkout": "Checkout from Order Summary",
        "action:order-quantity-plus": "Increase order quantity",
        "action:order-quantity-minus": "Decrease order quantity",
        "action:order-quantity-edit": "Edit order quantity",
        "action:order-remove-item": "Remove order item",
        "action:order-summary-quantity-edit": "Edit quantity in Order Summary",
        "action:checkout-submit": "Attempt to submit order",
        "action:catalog-search": "Search inventory",
        "action:checkout-select-country": "Select checkout country",
        "action:checkout-select-state": "Select checkout state",
        "action:checkout-select-phone-country": "Select phone country code",
        "action:download-order-csv": "Download order CSV",
        "action:download-order-pdf": "Download order PDF",
        "action:share-product": "Share product",
        "action:toggle-contact-qr": "Toggle contact QR",
        "component:product-card": "Product card",
    }
    if target in labels:
        return labels[target]
    reel_match = re.fullmatch(r"action:play-video-(\d+)", target)
    if reel_match:
        return f"Click reel card {reel_match.group(1)}"
    for prefix, label in (("internal:", "Open"), ("action:", ""), ("component:", ""), ("button:", "Button")):
        if target.startswith(prefix):
            value = target[len(prefix):].replace("-", " ").replace("_", " ").strip()
            title = value.title()
            return f"{label} {title}".strip() if label else title
    return "Other click"


class SiteAnalytics:
    def __init__(self, engine: Engine | None = None) -> None:
        self.engine = engine or analytics_engine()

    def create_schema_for_tests(self) -> None:
        if self.engine.dialect.name != "sqlite":
            raise RuntimeError("Test schema creation requires an explicit SQLite engine.")
        metadata.create_all(self.engine)

    def record_checkout_steps(self, session_hash: str, context: str, steps: set[str]) -> None:
        occurred_at = datetime.now(timezone.utc)
        with self.engine.begin() as connection:
            connection.execute(site_analytics_events.insert(), [
                {"occurred_at": occurred_at, "session_id_hash": session_hash, "event_type": "click",
                 "page_path": "/checkout", "page_context": context, "click_target": TARGET_PREFIX + step}
                for step in sorted(steps)
            ])

    def record(
        self,
        *,
        session_hash: str,
        event_type: str,
        page_path: str,
        page_context: str | None = None,
        click_target: str | None = None,
        referrer_host: str | None = None,
        utm_source: str | None = None,
        utm_medium: str | None = None,
        utm_campaign: str | None = None,
        duration_seconds: int | None = None,
        field_key: str | None = None,
    ) -> None:
        if not re.fullmatch(r"[0-9a-f]{64}", session_hash):
            raise ValueError("Invalid analytics session hash")
        if event_type not in EVENT_TYPES:
            raise ValueError("Unknown site analytics event")

        safe_path = normalize_page_path(page_path)
        safe_context = normalize_page_context(page_context)
        safe_target = normalize_click_target(click_target) if click_target is not None else None
        safe_referrer = normalize_referrer_host(referrer_host)
        safe_utm_source = normalize_campaign_value(utm_source)
        safe_utm_medium = normalize_campaign_value(utm_medium)
        safe_utm_campaign = normalize_campaign_value(utm_campaign)
        safe_field_key = normalize_checkout_field(field_key) if field_key is not None else None
        if not safe_path or (page_context is not None and page_context != "" and not safe_context):
            raise ValueError("Invalid analytics page")
        if event_type == "click" and safe_target is None:
            raise ValueError("Clicks require a valid target")
        if event_type != "click" and safe_target is not None:
            raise ValueError("Only clicks can have a click target")
        if event_type != "page_view" and any((
            safe_referrer, safe_utm_source, safe_utm_medium, safe_utm_campaign,
        )):
            raise ValueError("Attribution fields belong on page views")
        if event_type == "page_duration":
            if (
                safe_path != "/checkout"
                or not isinstance(duration_seconds, int)
                or isinstance(duration_seconds, bool)
                or not 1 <= duration_seconds <= MAX_PAGE_DURATION_SECONDS
                or safe_field_key is not None
            ):
                raise ValueError("Invalid checkout duration")
        elif duration_seconds is not None:
            raise ValueError("Duration belongs on page-duration events")
        if event_type == "checkout_field":
            if safe_path != "/checkout" or safe_field_key is None:
                raise ValueError("Invalid checkout field event")
        elif field_key is not None:
            raise ValueError("Field keys belong on checkout-field events")

        with self.engine.begin() as connection:
            connection.execute(
                site_analytics_events.insert().values(
                    occurred_at=datetime.now(timezone.utc),
                    session_id_hash=session_hash,
                    event_type=event_type,
                    page_path=safe_path,
                    page_context=safe_context,
                    click_target=safe_target,
                    referrer_host=safe_referrer,
                    utm_source=safe_utm_source,
                    utm_medium=safe_utm_medium,
                    utm_campaign=safe_utm_campaign,
                    duration_seconds=duration_seconds,
                    field_key=safe_field_key,
                )
            )

    def record_request_status(self, *, page_path: str, status_code: int) -> None:
        safe_path = normalize_page_path(page_path)
        if not safe_path or status_code not in {200, 404}:
            raise ValueError("Invalid page response status")

        if discard_request_status(safe_path, status_code):
            return
        table = site_request_status_daily_counts
        insert = postgres_insert if self.engine.dialect.name == "postgresql" else sqlite_insert
        statement = insert(table).values(
            event_date=datetime.now(PACIFIC_TIME).date(),
            page_path=safe_path,
            status_code=status_code,
            request_count=1,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[table.c.event_date, table.c.page_path, table.c.status_code],
            set_={"request_count": table.c.request_count + 1},
        )
        with self.engine.begin() as connection:
            connection.execute(statement)

    def record_queued_request_statuses(self, events: dict[str, tuple[date, str, int]]) -> None:
        events = {key: event for key, event in events.items() if not discard_request_status(event[1], event[2])}
        if not events:
            return
        if getattr(self.engine.dialect, "is_d1", False):
            # One trigger increments the counter only for a newly accepted UUID.
            entries = [[key, day.isoformat(), path, status] for key, (day, path, status) in events.items()]
            with self.engine.begin() as connection:
                connection.exec_driver_sql("""
                    INSERT INTO site_request_status_receipts(event_id,event_date,page_path,status_code)
                    SELECT value->>0, value->>1, value->>2, value->>3 FROM json_each(?) WHERE true
                    ON CONFLICT(event_id) DO NOTHING
                """, (json.dumps(entries),))
                connection.exec_driver_sql("DELETE FROM site_request_status_receipts WHERE event_date < ?",
                    ((datetime.now(PACIFIC_TIME).date() - timedelta(days=7)).isoformat(),))
            return
        counts = site_request_status_daily_counts
        receipts = site_request_status_receipts
        with self.engine.begin() as connection:
            accepted = connection.execute(
                postgres_insert(receipts).values([
                    {"event_id": event_id, "event_date": event[0]}
                    for event_id, event in sorted(events.items())
                ]).on_conflict_do_nothing(index_elements=[receipts.c.event_id]).returning(receipts.c.event_id)
            ).scalars()
            changes = Counter(events[event_id] for event_id in accepted)
            if changes:
                statement = postgres_insert(counts).values([
                    {"event_date": day, "page_path": path, "status_code": status, "request_count": amount}
                    for (day, path, status), amount in sorted(changes.items())
                ])
                connection.execute(statement.on_conflict_do_update(
                    index_elements=[counts.c.event_date, counts.c.page_path, counts.c.status_code],
                    set_={"request_count": counts.c.request_count + statement.excluded.request_count},
                ))
            cutoff = datetime.now(PACIFIC_TIME).date() - timedelta(days=7)
            connection.execute(receipts.delete().where(receipts.c.event_date < cutoff))

    def _journey_edges(
        self,
        connection,
        *,
        time_conditions: list,
        page_filter: str,
        journey_start: str,
        max_depth: int,
    ) -> list[dict[str, object]]:
        events = site_analytics_events
        ordering = [events.c.occurred_at, events.c.id]
        sequence = select(
            events.c.session_id_hash,
            events.c.page_path,
            events.c.page_context,
            events.c.click_target,
            func.row_number().over(
                partition_by=events.c.session_id_hash,
                order_by=ordering,
            ).label("step"),
            func.lead(events.c.page_path).over(
                partition_by=events.c.session_id_hash,
                order_by=ordering,
            ).label("next_path"),
        ).where(*time_conditions, events.c.event_type == "page_view").cte("page_sequence")

        first_page_conditions = [sequence.c.step == 1]
        if journey_start == "filter":
            start_clause = _page_filter_clause(sequence, page_filter)
            if start_clause is not None:
                first_page_conditions.append(start_clause)
        elif journey_start.startswith("path:"):
            start_path = normalize_page_path(journey_start[5:])
            if start_path:
                first_page_conditions.append(sequence.c.page_path == start_path)
        starts = select(sequence.c.session_id_hash).where(*first_page_conditions).cte("journey_starts")

        target_path = case(
            (
                and_(sequence.c.step == max_depth, sequence.c.next_path.is_not(None)),
                literal("More pages"),
            ),
            (sequence.c.next_path.is_(None), literal("Exit")),
            else_=sequence.c.next_path,
        ).label("target_path")
        edge_counts = select(
            sequence.c.step,
            sequence.c.page_path.label("source_path"),
            target_path,
            func.count(func.distinct(sequence.c.session_id_hash)).label("sessions"),
        ).select_from(
            sequence.join(starts, sequence.c.session_id_hash == starts.c.session_id_hash)
        ).where(sequence.c.step <= max_depth).group_by(
            sequence.c.step,
            sequence.c.page_path,
            target_path,
        ).cte("journey_edge_counts")
        edges_with_source_totals = select(
            edge_counts.c.step,
            edge_counts.c.source_path,
            edge_counts.c.target_path,
            edge_counts.c.sessions,
            func.sum(edge_counts.c.sessions).over(
                partition_by=[edge_counts.c.step, edge_counts.c.source_path]
            ).label("previous_step_count"),
        ).cte("journey_edges_with_source_totals")
        ranked_edges = select(
            edges_with_source_totals.c.step,
            edges_with_source_totals.c.source_path,
            edges_with_source_totals.c.target_path,
            edges_with_source_totals.c.sessions,
            edges_with_source_totals.c.previous_step_count,
            func.row_number().over(
                partition_by=edges_with_source_totals.c.step,
                order_by=[
                    edges_with_source_totals.c.sessions.desc(),
                    edges_with_source_totals.c.source_path,
                    edges_with_source_totals.c.target_path,
                ],
            ).label("edge_rank"),
        ).cte("ranked_journey_edges")
        rows = connection.execute(
            select(
                ranked_edges.c.step,
                ranked_edges.c.source_path,
                ranked_edges.c.target_path,
                ranked_edges.c.sessions,
                ranked_edges.c.previous_step_count,
            )
            .where(ranked_edges.c.edge_rank <= 8)
            .order_by(ranked_edges.c.step, ranked_edges.c.edge_rank)
        ).all()
        return [
            {
                "step": int(row.step),
                "source": row.source_path,
                "target": row.target_path,
                "count": int(row.sessions or 0),
                "previous_step_count": int(row.previous_step_count or 0),
                "is_more_pages": row.target_path == "More pages",
            }
            for row in rows
        ]

    def _journey_sequence_metrics(
        self,
        connection,
        *,
        time_conditions: list,
        page_filter: str,
        journey_start: str,
        journey_pages: list[str],
    ) -> tuple[int, int | None]:
        events = site_analytics_events
        sequence = select(
            events.c.session_id_hash,
            events.c.page_path,
            events.c.page_context,
            events.c.click_target,
            func.row_number().over(
                partition_by=events.c.session_id_hash,
                order_by=[events.c.occurred_at, events.c.id],
            ).label("step"),
        ).where(*time_conditions, events.c.event_type == "page_view").cte("journey_filter_sequence")

        first_page = sequence.alias("journey_filter_start_page")
        start_conditions = [first_page.c.step == 1]
        if journey_start == "filter":
            start_clause = _page_filter_clause(first_page, page_filter)
            if start_clause is not None:
                start_conditions.append(start_clause)
        elif journey_start.startswith("path:"):
            start_path = normalize_page_path(journey_start[5:])
            if start_path:
                start_conditions.append(first_page.c.page_path == start_path)
        starts = select(first_page.c.session_id_hash).where(*start_conditions).cte(
            "journey_filter_starts"
        )
        population = int(connection.execute(
            select(func.count(func.distinct(starts.c.session_id_hash)))
        ).scalar_one() or 0)
        if not journey_pages:
            return population, None

        steps = [sequence.alias(f"journey_filter_page_{index}") for index in range(len(journey_pages))]
        from_clause = steps[0].join(
            starts,
            steps[0].c.session_id_hash == starts.c.session_id_hash,
        )
        conditions = [steps[0].c.page_path == journey_pages[0]]
        for previous, current, page_path in zip(steps, steps[1:], journey_pages[1:]):
            from_clause = from_clause.join(
                current,
                and_(
                    current.c.session_id_hash == previous.c.session_id_hash,
                    current.c.step == previous.c.step + 1,
                ),
            )
            conditions.append(current.c.page_path == page_path)
        matches = connection.execute(
            select(func.count(func.distinct(steps[0].c.session_id_hash)))
            .select_from(from_clause)
            .where(*conditions)
        ).scalar_one()
        return population, int(matches or 0)

    def dashboard_summary(
        self,
        *,
        range_values: dict[str, object],
        granularity: str = "day",
        chart_metric: str = "views_sessions",
        page_filter: str = "all",
        journey_start: str = "filter",
        journey_depth: int = JOURNEY_DEPTH_INCREMENT,
        journey_pages: list[str] | None = None,
        request_page: object = 1,
    ) -> dict[str, object]:
        """Return aggregate analytics for the selected Pacific-time range and filters."""
        if granularity not in GRANULARITIES:
            granularity = "day"
        if chart_metric == "both":
            chart_metric = "views_clicks"
        allowed_metrics = {
            "views_sessions", "page_views", "sessions", "clicks", "all", "views_clicks",
        }
        if chart_metric not in allowed_metrics:
            chart_metric = "views_sessions"
        try:
            journey_depth = int(journey_depth)
        except (TypeError, ValueError):
            journey_depth = JOURNEY_DEPTH_INCREMENT
        journey_depth = min(
            MAX_JOURNEY_DEPTH,
            max(JOURNEY_DEPTH_INCREMENT, math.ceil(journey_depth / JOURNEY_DEPTH_INCREMENT)
                * JOURNEY_DEPTH_INCREMENT),
        )
        journey_pages = journey_pages or []

        start_date = range_values["start_date"]
        end_date = range_values["end_date"]
        end_exclusive = range_values["end_exclusive"]
        start_at = datetime.combine(start_date, time.min, tzinfo=PACIFIC_TIME).astimezone(timezone.utc)
        end_at = datetime.combine(end_exclusive, time.min, tzinfo=PACIFIC_TIME).astimezone(timezone.utc)
        events = site_analytics_events
        is_page_view = events.c.event_type == "page_view"
        is_click = events.c.event_type == "click"
        is_tracked_activity = or_(is_page_view, is_click)
        time_conditions = [
            events.c.occurred_at >= start_at, events.c.occurred_at < end_at,
            or_(events.c.click_target.is_(None), ~events.c.click_target.startswith(TARGET_PREFIX)),
        ]
        page_paths: list[str]

        with self.engine.connect() as connection:
            page_paths = [
                str(row.page_path)
                for row in connection.execute(
                    select(events.c.page_path.distinct())
                    .where(*time_conditions, is_page_view)
                    .order_by(events.c.page_path)
                ).all()
                if normalize_page_path(row.page_path)
            ]

            if page_filter not in {"all", "home", "cart", "team", "trade-shows"}:
                candidate_path = normalize_page_path(page_filter[5:]) if page_filter.startswith("path:") else None
                page_filter = f"path:{candidate_path}" if candidate_path in page_paths else "all"
            page_clause = _page_filter_clause(events, page_filter)
            scoped_conditions = [*time_conditions]
            if page_clause is not None:
                scoped_conditions.append(page_clause)

            if journey_start not in {"filter", "all"}:
                candidate_start = normalize_page_path(journey_start[5:]) if journey_start.startswith("path:") else None
                journey_start = f"path:{candidate_start}" if candidate_start in page_paths else "filter"

            journey_pages = [
                path for path in journey_pages[:MAX_JOURNEY_FILTER_PAGES]
                if normalize_page_path(path) in page_paths
            ]

            page_views = connection.execute(
                select(func.count()).select_from(events).where(*scoped_conditions, is_page_view)
            ).scalar_one()
            clicks = connection.execute(
                select(func.count()).select_from(events).where(*scoped_conditions, is_click)
            ).scalar_one()
            sessions = connection.execute(
                select(func.count(func.distinct(events.c.session_id_hash)))
                .select_from(events)
                .where(*scoped_conditions)
            ).scalar_one()

            if self.engine.dialect.name == "postgresql":
                local_event_time = func.timezone("America/Los_Angeles", events.c.occurred_at)
                event_bucket = (
                    extract("hour", local_event_time)
                    if granularity == "hour"
                    else func.date_trunc(granularity, local_event_time)
                )
                chart_rows = connection.execute(
                    select(
                        event_bucket.label("event_bucket"),
                        func.sum(case((is_page_view, 1), else_=0)).label("page_views"),
                        func.sum(case((is_click, 1), else_=0)).label("clicks"),
                        func.count(func.distinct(case(
                            (is_page_view, events.c.session_id_hash),
                            else_=None,
                        ))).label("sessions"),
                    )
                    .where(*scoped_conditions, is_tracked_activity)
                    .group_by(event_bucket)
                    .order_by(event_bucket)
                ).all()
                chart_lookup = {}
                for row in chart_rows:
                    if granularity == "hour":
                        bucket_key = str(int(row.event_bucket))
                    else:
                        bucket = row.event_bucket
                        bucket_date = bucket.date() if isinstance(bucket, datetime) else bucket
                        bucket_key = bucket_date.isoformat()
                    chart_lookup[bucket_key] = {
                        "page_views": int(row.page_views or 0),
                        "clicks": int(row.clicks or 0),
                        "sessions": int(row.sessions or 0),
                    }
            else:
                chart_rows = connection.execute(
                    select(events.c.occurred_at, events.c.event_type, events.c.session_id_hash)
                    .where(*scoped_conditions, is_tracked_activity)
                ).all()
                chart_accumulator: dict[str, dict[str, object]] = {}
                for row in chart_rows:
                    bucket_key = (
                        str(_pacific_hour(row.occurred_at))
                        if granularity == "hour"
                        else _pacific_bucket(row.occurred_at, granularity).isoformat()
                    )
                    bucket = chart_accumulator.setdefault(
                        bucket_key,
                        {"page_views": 0, "clicks": 0, "sessions": set()},
                    )
                    bucket["page_views" if row.event_type == "page_view" else "clicks"] += 1
                    if row.event_type == "page_view":
                        bucket["sessions"].add(row.session_id_hash)
                chart_lookup = {
                    key: {
                        "page_views": int(bucket["page_views"]),
                        "clicks": int(bucket["clicks"]),
                        "sessions": len(bucket["sessions"]),
                    }
                    for key, bucket in chart_accumulator.items()
                }

            page_rows = connection.execute(
                select(events.c.page_path, func.count().label("count"))
                .where(*scoped_conditions, is_page_view)
                .group_by(events.c.page_path)
                .order_by(func.count().desc(), events.c.page_path)
            ).all()
            click_rows = connection.execute(
                select(events.c.click_target, func.count().label("count"))
                .where(*scoped_conditions, is_click)
                .group_by(events.c.click_target)
                .order_by(func.count().desc(), events.c.click_target)
            ).all()
            # Rank before date/page filters: returning views cannot become starts.
            entry_pages = select(
                events.c.occurred_at, events.c.page_path, events.c.page_context, events.c.click_target,
                events.c.referrer_host, events.c.utm_source, events.c.utm_medium,
                events.c.utm_campaign,
                func.row_number().over(partition_by=events.c.session_id_hash,
                    order_by=[events.c.occurred_at, events.c.id]).label('entry_rank'),
            ).where(is_page_view).cte('session_entry_pages')
            entry_conditions = [entry_pages.c.entry_rank == 1,
                entry_pages.c.occurred_at >= start_at, entry_pages.c.occurred_at < end_at]
            entry_page_clause = _page_filter_clause(entry_pages, page_filter)
            if entry_page_clause is not None:
                entry_conditions.append(entry_page_clause)
            attribution_columns = [entry_pages.c.referrer_host, entry_pages.c.utm_source,
                                   entry_pages.c.utm_medium, entry_pages.c.utm_campaign]
            entry_rows = connection.execute(
                select(*attribution_columns, func.count().label('sessions'))
                .where(*entry_conditions).group_by(*attribution_columns)
            ).all()
            source_counts: dict[str, int] = {}
            campaign_counts: dict[tuple, int] = {}
            for row in entry_rows:
                host = row.referrer_host or 'Direct'
                source_counts[host] = source_counts.get(host, 0) + int(row.sessions)
                tags = (row.utm_source or None, row.utm_medium or None, row.utm_campaign or None)
                campaign_counts[tags] = campaign_counts.get(tags, 0) + int(row.sessions)
            session_starts = sum(source_counts.values())
            referrer_summary = _partition_shares([
                {'host': host, 'sessions': count}
                for host, count in sorted(source_counts.items(), key=lambda item: (-item[1], item[0]))
            ])
            campaign_summary = _partition_shares([
                {'source': tags[0] or 'Direct', 'medium': tags[1] or 'Direct',
                 'campaign': tags[2] or 'Direct', 'sessions': count}
                for tags, count in sorted(campaign_counts.items(),
                    key=lambda item: (-item[1], tuple(value or '' for value in item[0])))
            ])
            context_rows = connection.execute(
                select(
                    events.c.page_context,
                    func.sum(case((is_page_view, 1), else_=0)).label("page_views"),
                    func.sum(case((is_click, 1), else_=0)).label("clicks"),
                )
                .where(*scoped_conditions, events.c.page_context.is_not(None))
                .group_by(events.c.page_context)
                .order_by(func.sum(case((is_page_view, 1), else_=0)).desc())
                .limit(10)
            ).all()

            d1 = getattr(connection.dialect, "is_d1", False)
            connect = connect_event_counts
            request_status = site_request_status_daily_counts
            if d1:
                connect = connect.to_metadata(MetaData(), name="all_connect_counts")
                request_status = request_status.to_metadata(MetaData(), name="all_request_counts")
            connect_rows = []
            connect_total = 0
            if (
                page_filter in {"all", "trade-shows", "path:/connect"}
                and (d1 or inspect(connection).has_table(connect.name))
            ):
                connect_total = int(connection.execute(
                    select(func.sum(connect.c.count)).where(
                        connect.c.event_date >= start_date,
                        connect.c.event_date <= end_date,
                    )
                ).scalar_one() or 0)
                connect_event_name = func.coalesce(
                    func.nullif(func.trim(connect.c.trade_show_name), ''), 'Generic')
                connect_rows = connection.execute(
                    select(
                        connect.c.trade_show_key,
                        connect_event_name.label('trade_show_name'),
                        connect.c.action,
                        func.sum(connect.c.count).label("count"),
                    )
                    .where(
                        connect.c.event_date >= start_date,
                        connect.c.event_date <= end_date,
                    )
                    .group_by(
                        connect.c.trade_show_key,
                        connect_event_name,
                        connect.c.action,
                    )
                    .order_by(func.sum(connect.c.count).desc(),
                              connect.c.trade_show_key,
                              connect_event_name,
                              connect.c.action)
                ).all()


            request_conditions = [
                request_status.c.event_date >= start_date,
                request_status.c.event_date <= end_date,
            ]
            request_page_clause = _request_page_filter_clause(request_status, page_filter)
            if request_page_clause is not None:
                request_conditions.append(request_page_clause)
            request_status_rows = connection.execute(
                select(
                    request_status.c.page_path,
                    request_status.c.status_code,
                    func.sum(request_status.c.request_count).label("count"),
                )
                .where(*request_conditions)
                .group_by(request_status.c.page_path, request_status.c.status_code)
            ).all()
            request_summary = _request_status_summary(request_status_rows, review_page=request_page)

            checkout_is_in_scope = page_filter in {"all", "cart", "path:/checkout"}
            checkout_conditions = [*time_conditions, events.c.page_path == "/checkout"]
            checkout_sessions = 0
            checkout_durations: list[int] = []
            checkout_field_counts: dict[str, int] = {}
            checkout_funnel = None
            if checkout_is_in_scope:
                checkout_funnel = summarize_checkout_funnel(connection, events, start_at, end_at)
                checkout_sessions = int(connection.execute(
                    select(func.count(func.distinct(events.c.session_id_hash)))
                    .where(*checkout_conditions, is_page_view)
                ).scalar_one() or 0)
                duration_rows = connection.execute(
                    select(
                        events.c.session_id_hash,
                        func.sum(events.c.duration_seconds).label("duration_seconds"),
                    )
                    .where(
                        *checkout_conditions,
                        events.c.event_type == "page_duration",
                    )
                    .group_by(events.c.session_id_hash)
                ).all()
                checkout_durations = [
                    min(MAX_PAGE_DURATION_SECONDS, int(row.duration_seconds or 0))
                    for row in duration_rows if row.duration_seconds
                ]
                field_rows = connection.execute(
                    select(
                        events.c.field_key,
                        func.count(func.distinct(events.c.session_id_hash)).label("sessions"),
                    )
                    .where(*checkout_conditions, events.c.event_type == "checkout_field")
                    .group_by(events.c.field_key)
                ).all()
                checkout_field_counts = {
                    str(row.field_key): int(row.sessions or 0) for row in field_rows
                }

            journey_edges = self._journey_edges(
                connection,
                time_conditions=time_conditions,
                page_filter=page_filter,
                journey_start=journey_start,
                max_depth=journey_depth,
            )
            journey_population, journey_match_count = self._journey_sequence_metrics(
                connection,
                time_conditions=time_conditions,
                page_filter=page_filter,
                journey_start=journey_start,
                journey_pages=journey_pages,
            )

        chart = []
        metric_fields = {
            "views_sessions": ("page_views", "sessions"),
            "page_views": ("page_views",),
            "sessions": ("sessions",),
            "clicks": ("clicks",),
            "views_clicks": ("page_views", "clicks"),
            "all": ("page_views", "sessions", "clicks"),
        }[chart_metric]
        if granularity == "hour":
            has_selected_activity = any(
                any(int(counts.get(field, 0)) for field in metric_fields)
                for counts in chart_lookup.values()
            )
            if has_selected_activity:
                for hour in range(24):
                    counts = chart_lookup.get(str(hour), {})
                    chart.append({
                        "label": _format_hour(hour),
                        "page_views": int(counts.get("page_views", 0)),
                        "sessions": int(counts.get("sessions", 0)),
                        "clicks": int(counts.get("clicks", 0)),
                    })
        else:
            last_day = end_exclusive - timedelta(days=1)
            bucket_date = _bucket_start(start_date, granularity)
            final_bucket = _bucket_start(last_day, granularity)
            while bucket_date <= final_bucket:
                counts = chart_lookup.get(bucket_date.isoformat(), {})
                bucket_counts = {
                    "page_views": int(counts.get("page_views", 0)),
                    "sessions": int(counts.get("sessions", 0)),
                    "clicks": int(counts.get("clicks", 0)),
                }
                if any(bucket_counts[field] for field in metric_fields):
                    chart.append({
                        "label": f"{bucket_date.month}/{bucket_date.day}",
                        **bucket_counts,
                    })
                bucket_date = _next_bucket(bucket_date, granularity)

        label_interval = 1 if granularity == "hour" else max(1, math.ceil(len(chart) / 14))
        value_label_interval = max(1, math.ceil(len(chart) / 8))
        for index, bucket in enumerate(chart):
            bucket["show_label"] = (
                index == 0 or index == len(chart) - 1 or index % label_interval == 0
            )
            bucket["show_value_label"] = (
                index == 0 or index == len(chart) - 1 or index % value_label_interval == 0
            )

        top_peak = max(
            (max(row[field] for field in metric_fields) for row in chart),
            default=1,
        ) or 1

        chart_plot_left = 66
        chart_plot_right = 984
        chart_plot_top = 50
        chart_plot_bottom = 250
        chart_series_config = (
            {"key": "page_views", "label": "Page views", "label_offset": -12},
            {"key": "sessions", "label": "Sessions", "label_offset": 17},
            {"key": "clicks", "label": "Clicks", "label_offset": -24},
        )
        chart_series = [
            dict(series) for series in chart_series_config if series["key"] in metric_fields
        ]
        for index, bucket in enumerate(chart):
            if len(chart) == 1:
                point_x = (chart_plot_left + chart_plot_right) / 2
            else:
                point_x = chart_plot_left + (
                    (chart_plot_right - chart_plot_left) * index / (len(chart) - 1)
                )
            bucket["x"] = round(point_x, 2)
            bucket["line_points"] = {}
            for series in chart_series:
                value = int(bucket[series["key"]])
                point_y = chart_plot_bottom - (
                    value / top_peak * (chart_plot_bottom - chart_plot_top)
                )
                label_y = min(
                    chart_plot_bottom + 16,
                    max(chart_plot_top - 18, point_y + series["label_offset"]),
                )
                bucket["line_points"][series["key"]] = {
                    "y": round(point_y, 2),
                    "label_y": round(label_y, 2),
                    "value": value,
                }
        for series in chart_series:
            series["points"] = " ".join(
                f"{bucket['x']},{bucket['line_points'][series['key']]['y']}"
                for bucket in chart
            )

        chart_y_ticks = []
        for tick_value in sorted({round(top_peak * step / 4) for step in range(5)}):
            tick_y = chart_plot_bottom - (
                tick_value / top_peak * (chart_plot_bottom - chart_plot_top)
            )
            chart_y_ticks.append({
                "value": tick_value,
                "label": f"{tick_value:,}",
                "y": round(tick_y, 2),
            })

        chart_note = "Populated periods only"
        if granularity == "hour":
            chart_note = "Hourly totals across selected dates"
            if "sessions" in metric_fields:
                chart_note += "; a session may appear in multiple hours"
        page_filter_options = [
            {"value": "all", "label": "All pages"},
            {"value": "home", "label": "Homepage only"},
            {"value": "cart", "label": "Cart-related events"},
            {"value": "team", "label": "Team pages"},
            {"value": "trade-shows", "label": "Trade-show pages"},
            *({"value": f"path:{path}", "label": _page_filter_label(f"path:{path}")} for path in page_paths),
        ]
        journey_start_options = [
            {"value": "filter", "label": f"Match page filter: {_page_filter_label(page_filter)}"},
            {"value": "all", "label": "Any entry page"},
            *({"value": f"path:{path}", "label": _page_filter_label(f"path:{path}")} for path in page_paths),
        ]

        return {
            **range_values,
            "days": int(range_values["range_days"]),
            "page_views": int(page_views),
            "clicks": int(clicks),
            "sessions": int(sessions),
            "pages_per_session": round(page_views / sessions, 1) if sessions else 0,
            "chart": chart,
            "chart_peak": top_peak,
            "chart_series": chart_series,
            "chart_y_ticks": chart_y_ticks,
            "granularity": granularity,
            "granularity_label": {
                "hour": "Hourly",
                "day": "Daily",
                "week": "Weekly",
                "month": "Monthly",
            }[granularity],
            "chart_note": chart_note,
            "chart_metric": chart_metric,
            "chart_metric_label": {
                "views_sessions": "Page views and sessions",
                "page_views": "Page views",
                "sessions": "Sessions",
                "clicks": "Clicks",
                "views_clicks": "Page views and clicks",
                "all": "Page views, sessions, and clicks",
            }[chart_metric],
            "page_filter": page_filter,
            "page_filter_label": _page_filter_label(page_filter),
            "page_filter_options": page_filter_options,
            "page_paths": page_paths,
            "journey_start": journey_start,
            "journey_start_options": journey_start_options,
            "journey_flow": journey_edges,
            "journey_depth": journey_depth,
            "journey_depth_limit": MAX_JOURNEY_DEPTH,
            "journey_pages": journey_pages,
            "journey_population_sessions": journey_population,
            "journey_match_count": journey_match_count,
            "journey_match_percent": _format_percentage(
                journey_match_count or 0, journey_population
            ),
            "request_status": request_summary,
            "session_starts": session_starts,
            "others": {
                **{key: {'count': sum(row['sessions'] for row in rows[5:]),
                         'percent': f"{sum(row['percent_units'] for row in rows[5:]) / 10:g}"}
                   for key, rows in (('sources', referrer_summary), ('campaigns', campaign_summary))},
                **{
                    key: {"count": count, "percent": _format_percentage(count, total)}
                    for key, count, total in (
                        ("pages", sum(int(row.count) for row in page_rows[5:]), int(page_views)),
                        ("clicks", sum(int(row.count) for row in click_rows[5:]), int(clicks)),
                        ("connect", sum(int(row.count or 0) for row in connect_rows[5:]), connect_total),
                    )
                },
            },
            "checkout_insights": {
                "in_scope": checkout_is_in_scope,
                "funnel": checkout_funnel,
                "conversion": _format_percentage(checkout_funnel["converted"], checkout_funnel["starts"])
                if checkout_funnel and checkout_funnel["starts"] else None,
                "sessions": checkout_sessions,
                "session_percent": _format_percentage(checkout_sessions, int(sessions)),
                "timed_sessions": len(checkout_durations),
                "average_duration": _format_duration(
                    round(sum(checkout_durations) / len(checkout_durations))
                    if checkout_durations else None
                ),
                "median_duration": _format_duration(
                    round(median(checkout_durations)) if checkout_durations else None
                ),
                "field_progress": [
                    {
                        "key": key,
                        "label": label,
                        "sessions": checkout_field_counts.get(key, 0),
                        "percent": _format_percentage(
                            checkout_field_counts.get(key, 0), checkout_sessions
                        ),
                    }
                    for key, label in CHECKOUT_FIELDS.items()
                ],
            },
            "top_pages": [
                {
                    "path": row.page_path,
                    "count": int(row.count),
                    "percent": _format_percentage(int(row.count), int(page_views)),
                }
                for row in page_rows
            ],
            "top_clicks": [
                {
                    "target": _click_target_label(row.click_target),
                    "count": int(row.count),
                    "percent": _format_percentage(int(row.count), int(clicks)),
                }
                for row in click_rows
            ],
            "referrers": referrer_summary,
            "campaigns": campaign_summary,
            "contexts": [
                {
                    "name": row.page_context,
                    "page_views": int(row.page_views or 0),
                    "page_views_percent": _format_percentage(int(row.page_views or 0), int(page_views)),
                    "clicks": int(row.clicks or 0),
                    "clicks_percent": _format_percentage(int(row.clicks or 0), int(clicks)),
                }
                for row in context_rows
            ],
            "connect_actions": [
                {
                    "key": row.trade_show_key,
                    "show": row.trade_show_name,
                    "action": row.action,
                    "count": int(row.count or 0),
                    "percent": _format_percentage(int(row.count or 0), connect_total),
                }
                for row in connect_rows
            ],
        }


def install_analytics_session_cookie(app: Flask) -> None:
    """Issue a separate HttpOnly cookie that expires with the browser session."""

    @app.before_request
    def prepare_analytics_session_cookie() -> None:
        if request.method != "GET" or request.endpoint in {"static", "site_analytics_dashboard"}:
            return

        existing = request.cookies.get(ANALYTICS_SESSION_COOKIE)
        if session_id_digest(existing):
            return
        g.new_analytics_session_cookie = secrets.token_urlsafe(32)

    @app.after_request
    def set_analytics_session_cookie(response: Response) -> Response:
        token = getattr(g, "new_analytics_session_cookie", None)
        if token and response.status_code < 400 and response.mimetype == "text/html":
            response.set_cookie(
                ANALYTICS_SESSION_COOKIE,
                token,
                httponly=True,
                secure=bool(app.config.get("SESSION_COOKIE_SECURE", False)),
                samesite="Lax",
                path="/",
            )
        return response
