from __future__ import annotations

import csv
import base64
import io
import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formataddr, make_msgid, parseaddr
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image, ImageOps, UnidentifiedImageError

from domains.cart import cart_to_pdf_bytes, country_export_code
from domains.image_assets import catalog_thumbnail_sources


BASE_DIR = Path(__file__).resolve().parent.parent
ORDER_FROM_NAME = "California Earrings"
ORDER_EMAIL_MAX_RETRIES = max(0, int(os.getenv("ORDER_EMAIL_MAX_RETRIES", "0") or "0"))
ORDER_EMAIL_RETRY_DELAY_SECONDS = max(0.0, float(os.getenv("ORDER_EMAIL_RETRY_DELAY_SECONDS", "1") or "1"))
ORDER_EMAIL_REQUEST_TIMEOUT_SECONDS = max(1.0, float(os.getenv("ORDER_EMAIL_REQUEST_TIMEOUT_SECONDS", "8") or "8"))
MAX_ORDER_ITEM_QUANTITY = 999
# Rendered at 56px; keep 2x detail without embedding catalog originals.
EMAIL_THUMBNAIL_SIZE = (112, 112)
EMAIL_THUMBNAIL_JPEG_QUALITY = 65

ORDER_LOG_DIR = BASE_DIR / "logs"
ORDER_DB_PATH = ORDER_LOG_DIR / "orders.db"
ORDER_EVENT_LOG_DIR = ORDER_LOG_DIR / ".logs"
_LEGACY_ORDER_CSV_DIR = ORDER_LOG_DIR / "orders_csv"
ORDER_CSV_DIR = _LEGACY_ORDER_CSV_DIR if _LEGACY_ORDER_CSV_DIR.exists() else ORDER_LOG_DIR / "order_csv"
EMAIL_LOGO_IMAGE_PATH = BASE_DIR / "static" / "assets" / "ce_logo_full.png"
EMAIL_SIGNATURE_IMAGE_PATH = BASE_DIR / "static" / "assets" / "ce_email_signature.png"
EMAIL_SOCIAL_CONFIG_PATH = BASE_DIR / "catalog" / "social.json"
DEFAULT_EMAIL_INSTAGRAM_URL = "https://www.instagram.com/california_earrings/"
DEFAULT_EMAIL_TIKTOK_URL = "https://www.tiktok.com/@californiaearrings"
_CURRENT_LOG_PATH: Path | None = None


@dataclass(frozen=True)
class EmailSettings:
    sender_email: str
    notify_email: str
    bcc_emails: tuple[str, ...]
    graph_tenant_id: str = ""
    graph_client_id: str = ""
    graph_client_secret: str = ""
    graph_sender_upn: str = ""


class OrderEmailDeliveryError(RuntimeError):
    def __init__(self, message: str, *, order_id: str, csv_path: Path, csv_text: str) -> None:
        super().__init__(message)
        self.order_id = order_id
        self.csv_path = csv_path
        self.csv_text = csv_text


def _normalized_email(value: str) -> str:
    parsed = parseaddr((value or "").strip())[1].strip()
    if not parsed or "@" not in parsed:
        return ""
    return parsed


def _load_email_settings() -> EmailSettings:
    configured_transport = (os.getenv("EMAIL_TRANSPORT", "graph") or "graph").strip().lower()
    if configured_transport != "graph":
        raise RuntimeError("Only EMAIL_TRANSPORT=graph is supported.")

    smtp_user = _normalized_email(os.getenv("SMTP_USER", ""))
    raw_bcc_emails = os.getenv("ORDER_BCC_EMAILS", "")
    bcc_emails = tuple(
        dict.fromkeys(
            email
            for email in (
                _normalized_email(candidate)
                for candidate in raw_bcc_emails.split(",")
            )
            if email
        )
    )

    graph_tenant_id = (os.getenv("AZURE_TENANT_ID") or os.getenv("TENANT_ID") or "").strip()
    graph_client_id = (os.getenv("AZURE_CLIENT_ID") or os.getenv("CLIENT_ID") or "").strip()
    graph_client_secret = (os.getenv("AZURE_CLIENT_SECRET") or os.getenv("CLIENT_SECRET") or "").strip()
    graph_sender_upn = _normalized_email(os.getenv("GRAPH_SENDER_UPN", "") or smtp_user)

    if not (graph_tenant_id and graph_client_id and graph_client_secret and graph_sender_upn):
        raise RuntimeError(
            "Graph transport requires TENANT_ID/AZURE_TENANT_ID, "
            "CLIENT_ID/AZURE_CLIENT_ID, CLIENT_SECRET/AZURE_CLIENT_SECRET, and GRAPH_SENDER_UPN."
        )

    notify_email = graph_sender_upn
    bcc_emails = tuple(email for email in bcc_emails if email != notify_email)
    return EmailSettings(
        sender_email=graph_sender_upn,
        notify_email=notify_email,
        bcc_emails=bcc_emails,
        graph_tenant_id=graph_tenant_id,
        graph_client_id=graph_client_id,
        graph_client_secret=graph_client_secret,
        graph_sender_upn=graph_sender_upn,
    )


def _normalize_customer(customer: dict[str, Any]) -> dict[str, str]:
    return {
        "name": str(customer.get("name") or "").strip(),
        "company": str(customer.get("company") or "").strip(),
        "phone": str(customer.get("phone") or "").strip(),
        "email": _normalized_email(str(customer.get("email") or "")),
        "address_line_1": str(customer.get("address_line_1") or "").strip(),
        "address_line_2": str(customer.get("address_line_2") or "").strip(),
        "postal_code": str(customer.get("postal_code") or "").strip(),
        "city": str(customer.get("city") or "").strip(),
        "state": str(customer.get("state") or "").strip(),
        "country": str(customer.get("country") or "").strip(),
        "country_key": str(customer.get("country_key") or "").strip(),
        "notes": str(customer.get("notes") or "").strip(),
    }


def _customer_shipping_address_lines(customer: dict[str, str]) -> list[str]:
    lines: list[str] = []
    for key in ("address_line_1", "address_line_2"):
        value = str(customer.get(key) or "").strip()
        if value:
            lines.append(value)

    city = str(customer.get("city") or "").strip()
    state = str(customer.get("state") or "").strip()
    postal_code = str(customer.get("postal_code") or "").strip()
    country = str(customer.get("country") or "").strip()

    location_prefix = ", ".join(part for part in [city, state] if part)
    if postal_code:
                location_prefix = f"{location_prefix} {postal_code}".strip() if location_prefix else postal_code

    location_line = ", ".join(part for part in [location_prefix, country] if part)
    if location_line:
        lines.append(location_line)

    return lines


def _load_order_email_social_links() -> dict[str, str]:
    social_links = {
        "instagram_url": DEFAULT_EMAIL_INSTAGRAM_URL,
        "tiktok_url": DEFAULT_EMAIL_TIKTOK_URL,
    }

    if not EMAIL_SOCIAL_CONFIG_PATH.exists():
        return social_links

    try:
        payload = json.loads(EMAIL_SOCIAL_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return social_links

    if not isinstance(payload, dict):
        return social_links

    instagram = payload.get("instagram")
    if isinstance(instagram, dict):
        instagram_url = str(instagram.get("profile_url") or "").strip()
        if instagram_url:
            social_links["instagram_url"] = instagram_url

    tiktok = payload.get("tiktok")
    if isinstance(tiktok, dict):
        tiktok_url = str(tiktok.get("profile_url") or "").strip()
        if tiktok_url:
            social_links["tiktok_url"] = tiktok_url

    return social_links


def _social_handle_from_url(profile_url: str) -> str:
    normalized = str(profile_url or "").strip().rstrip("/")
    if not normalized:
        return ""

    handle = normalized.rsplit("/", 1)[-1].replace("@", "").strip()
    return f"@{handle}" if handle else ""


def _normalize_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized_items: list[dict[str, Any]] = []
    for item in items:
        code = str(item.get("code") or "").strip()
        name = str(item.get("name") or "").strip() or code
        collection = str(item.get("collection") or "").strip()
        item_notes = str(item.get("notes") or item.get("note") or "").strip()
        image = str(item.get("image") or "").strip()

        try:
            quantity = int(item.get("qty", item.get("quantity", 0)) or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid quantity for order item {code or '<unknown>'}.") from exc

        if not code:
            raise ValueError("Every order item requires a valid product code.")
        if quantity <= 0 or quantity > MAX_ORDER_ITEM_QUANTITY:
            raise ValueError(f"Invalid quantity for order item {code}.")

        normalized_items.append(
            {
                "code": code,
                "name": name,
                "collection": collection,
                "quantity": quantity,
                "notes": item_notes,
                "image": image,
            }
        )

    if not normalized_items:
        raise ValueError("At least one valid order item is required.")

    return normalized_items


def ensure_storage(*, include_legacy_sequence: bool = True) -> None:
    ORDER_LOG_DIR.mkdir(parents=True, exist_ok=True)
    ORDER_CSV_DIR.mkdir(parents=True, exist_ok=True)
    ORDER_EVENT_LOG_DIR.mkdir(parents=True, exist_ok=True)

    if not include_legacy_sequence:
        return

    with closing(sqlite3.connect(ORDER_DB_PATH, timeout=30)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS order_sequence (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def next_order_number() -> tuple[int, str]:
    ensure_storage()
    created_at = datetime.now().isoformat(timespec="seconds")

    with closing(sqlite3.connect(ORDER_DB_PATH, timeout=30)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "INSERT INTO order_sequence (created_at) VALUES (?)",
            (created_at,),
        )
        conn.commit()
        order_num = int(cursor.lastrowid or 0)

    return order_num, f"#{order_num:05d}"


def current_week_log_path() -> Path:
    now = datetime.now()
    week_start = now.date() - timedelta(days=now.weekday())
    return ORDER_EVENT_LOG_DIR / f"email_events_{week_start:%Y%m%d}.log"


def setup_order_logger() -> logging.Logger:
    global _CURRENT_LOG_PATH

    ensure_storage(include_legacy_sequence=False)
    logger = logging.getLogger("order_email_events")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    target_path = current_week_log_path()
    if _CURRENT_LOG_PATH != target_path:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()

        handler = logging.FileHandler(target_path, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
        logger.addHandler(handler)
        _CURRENT_LOG_PATH = target_path

    return logger


def log_event(
    event_type: str,
    order_id: str,
    customer: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    *,
    level: str = "info",
) -> None:
    logger = setup_order_logger()
    payload = {
        "event_type": event_type,
        "order_id": order_id,
        "customer_name": (customer or {}).get("name", ""),
        "company": (customer or {}).get("company", ""),
        "phone": (customer or {}).get("phone", ""),
        "email": (customer or {}).get("email", ""),
        "extra": extra or {},
    }
    message = json.dumps(payload, ensure_ascii=False)

    if level == "error":
        logger.error(message)
    elif level == "warning":
        logger.warning(message)
    else:
        logger.info(message)


def safe_company_name(company: str) -> str:
    sanitized = "".join(
        character
        for character in (company or "Unknown_Company")
        if character.isalnum() or character in {" ", "-", "_"}
    ).strip()
    return (sanitized or "Unknown_Company").replace(" ", "_")


def _csv_safe(value: Any) -> Any:
    """Prevent spreadsheet programs from evaluating user-controlled CSV cells."""
    if not isinstance(value, str):
        return value
    if value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
        return f"'{value}"
    return value


def build_order_csv(
    order_id: str,
    customer: dict[str, str],
    items: list[dict[str, Any]],
    *,
    submitted_at: datetime | str | None = None,
) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)

    writer.writerow(["California Earrings Wholesale Order"])
    writer.writerow(["order_id", order_id])
    if isinstance(submitted_at, datetime):
        submitted_at_text = submitted_at.astimezone(UTC).isoformat(timespec="seconds")
    elif submitted_at:
        submitted_at_text = str(submitted_at)
    else:
        submitted_at_text = datetime.now(UTC).isoformat(timespec="seconds")
    writer.writerow(["submitted_at", submitted_at_text])
    writer.writerow([])
    writer.writerow(["customer_name", _csv_safe(customer.get("name", ""))])
    writer.writerow(["company_name", _csv_safe(customer.get("company", ""))])
    writer.writerow(["phone", _csv_safe(customer.get("phone", ""))])
    writer.writerow(["email", _csv_safe(customer.get("email", ""))])
    writer.writerow(["address_line_1", _csv_safe(customer.get("address_line_1", ""))])
    writer.writerow(["address_line_2", _csv_safe(customer.get("address_line_2", ""))])
    writer.writerow(["city", _csv_safe(customer.get("city", ""))])
    writer.writerow(["state", _csv_safe(customer.get("state", ""))])
    writer.writerow(["postal_code", _csv_safe(customer.get("postal_code", ""))])
    writer.writerow(["country", _csv_safe(country_export_code(customer))])
    writer.writerow(["order_notes", _csv_safe(customer.get("notes", ""))])
    writer.writerow([])
    writer.writerow(["code", "quantity", "item_notes"])

    for item in items:
        writer.writerow(
            [
                _csv_safe(item.get("code", "")),
                item.get("quantity", 0),
                _csv_safe(item.get("notes", "")),
            ]
        )

    return buffer.getvalue()


def save_order_csv(order_id: str, customer: dict[str, str], csv_text: str) -> Path:
    ensure_storage(include_legacy_sequence=False)
    timestamp = datetime.now().strftime("%Y%m%d")
    clean_order_id = order_id.replace("#", "")
    csv_path = ORDER_CSV_DIR / f"ce_order_{clean_order_id}_{timestamp}.csv"
    csv_path.write_text(csv_text, encoding="utf-8")
    return csv_path


_EMAIL_TEMPLATES = Environment(
    loader=FileSystemLoader(BASE_DIR / "templates" / "emails"),
    autoescape=select_autoescape(("html",)),
)


def _receipt_context(
    order_id: str,
    customer: dict[str, str],
    items: list[dict[str, Any]],
    *,
    support_email: str = "",
    submitted_at: datetime | str | None = None,
) -> dict[str, Any]:
    # Codes are the existing orderable identity; retain each submitted line and note.
    unique_count = len({item["code"] for item in items})
    total_quantity = sum(int(item.get("quantity", 0)) for item in items)
    date_label = ""
    if submitted_at:
        try:
            timestamp = (submitted_at if isinstance(submitted_at, datetime)
                         else datetime.fromisoformat(str(submitted_at).replace("Z", "+00:00")))
            if timestamp.tzinfo is not None:
                date_label = timestamp.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%b %d, %Y at %I:%M %p %Z")
        except ValueError:
            pass  # Never invent a submission date when the snapshot lacks one.
    support_email = _normalized_email(support_email)
    phone = customer.get("phone", "")
    phone_target = "".join(c for c in phone if c in "+0123456789")
    shipping_lines = _customer_shipping_address_lines(customer)
    return dict(
        order_id=order_id, customer=customer, items=items,
        metrics=f"{unique_count} unique {'item' if unique_count == 1 else 'items'} · Total quantity: {total_quantity}",
        submitted_date=date_label,
        shipping_lines=shipping_lines,
        shipping_map_url="https://www.google.com/maps/search/?api=1&" + urlencode({"query": ", ".join(shipping_lines)}, quote_via=quote),
        support_email=support_email,
        contact_url="mailto:" + quote(customer.get("email", ""), safe="@."),
        phone_url="tel:" + phone_target if any(c.isdigit() for c in phone_target) else "",
        action_url=("mailto:" + quote(support_email, safe="@.") + "?" + urlencode(
            {"subject": f"Question about order request {order_id}"}, quote_via=quote
        )) if support_email else "",
        socials=_load_order_email_social_links(),
        next_steps="Our team will review your request and contact you to confirm pricing, availability, and shipping before finalizing your order.",
    )


def build_order_plain_text(
    order_id: str, customer: dict[str, str], items: list[dict[str, Any]],
    *, support_email: str = "", submitted_at: datetime | str | None = None,
) -> str:
    context = _receipt_context(order_id, customer, items, support_email=support_email, submitted_at=submitted_at)
    return _EMAIL_TEMPLATES.get_template("order_receipt.txt").render(**context).strip() + "\n"


def build_order_html(
    order_id: str,
    customer: dict[str, str],
    items: list[dict[str, Any]],
    *,
    logo_cid: str | None = None,
    thumbnail_cids: dict[str, str] | None = None,
    social_cids: dict[str, str] | None = None,
    signature_cid: str | None = None,
    support_email: str = "",
    submitted_at: datetime | str | None = None,
) -> str:
    context = _receipt_context(order_id, customer, items, support_email=support_email, submitted_at=submitted_at)
    # Keep the existing inline attachment interface; the receipt no longer displays the business card.
    return _EMAIL_TEMPLATES.get_template("order_receipt.html").render(logo_cid=logo_cid, thumbnail_cids=thumbnail_cids or {}, social_cids=social_cids or {}, **context)


def _guess_image_type(path: Path) -> tuple[str, str]:
    extension = path.suffix.lower()
    return {
        ".jpg": ("image", "jpeg"),
        ".jpeg": ("image", "jpeg"),
        ".png": ("image", "png"),
        ".gif": ("image", "gif"),
        ".webp": ("image", "webp"),
    }.get(extension, ("image", "jpeg"))


def _inline_image_attachments() -> dict[str, tuple[bytes, str, str, str]]:
    inline_images: dict[str, tuple[bytes, str, str, str]] = {}

    if EMAIL_LOGO_IMAGE_PATH.exists():
        logo_cid = make_msgid(domain="californiaearrings.com")[1:-1]
        logo_maintype, logo_subtype = _guess_image_type(EMAIL_LOGO_IMAGE_PATH)
        inline_images["logo"] = (
            EMAIL_LOGO_IMAGE_PATH.read_bytes(),
            logo_maintype,
            logo_subtype,
            logo_cid,
        )

    if EMAIL_SIGNATURE_IMAGE_PATH.exists():
        signature_cid = make_msgid(domain="californiaearrings.com")[1:-1]
        signature_maintype, signature_subtype = _guess_image_type(EMAIL_SIGNATURE_IMAGE_PATH)
        inline_images["signature"] = (
            EMAIL_SIGNATURE_IMAGE_PATH.read_bytes(),
            signature_maintype,
            signature_subtype,
            signature_cid,
        )

    for name in ("instagram", "tiktok"):
        path = BASE_DIR / "static" / "assets" / "email" / f"{name}.png"
        if path.is_file():
            inline_images[name] = (path.read_bytes(), "image", "png", make_msgid(domain="californiaearrings.com")[1:-1])
    return inline_images


def _product_thumbnail_attachments(
    items: list[dict[str, Any]], base_dir: Path, *,
    sources: dict[str, bytes | Path] | None = None,
) -> dict[str, tuple[bytes, str, str, str]]:
    """Embed small JPEG previews, once per filename."""
    if sources is None:
        sources = catalog_thumbnail_sources(base_dir / "static" / "product_images",
                                            (str(item.get("image") or "").strip() for item in items))
    attachments = {}
    for filename, source in sources.items():
        path = io.BytesIO(source) if isinstance(source, bytes) else source
        try:
            with Image.open(path) as source:
                thumbnail = ImageOps.exif_transpose(source)
                thumbnail.thumbnail(EMAIL_THUMBNAIL_SIZE, Image.Resampling.LANCZOS)
                # Palette and transparent photos need a white background in JPEG.
                rgba = thumbnail.convert("RGBA")
                flattened = Image.new("RGB", rgba.size, "white")
                flattened.paste(rgba, mask=rgba.getchannel("A"))
                buffer = io.BytesIO()
                flattened.save(buffer, format="JPEG", quality=EMAIL_THUMBNAIL_JPEG_QUALITY, optimize=True)
                data = buffer.getvalue()
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
            continue  # Missing or unreadable photos must not prevent a receipt.
        attachments[filename] = (data, "image", "jpeg", make_msgid(domain="californiaearrings.com")[1:-1])
    return attachments


def make_message(
    order_id: str,
    customer: dict[str, str],
    items: list[dict[str, Any]],
    csv_text: str,
    csv_path: Path,
    settings: EmailSettings,
    *,
    base_dir: Path | None = None,
    submitted_at: datetime | str | None = None,
) -> EmailMessage:
    if base_dir is None:
        base_dir = BASE_DIR
    company = "California Earrings"
    subject = f"{company} | Wholesale Order"

    product_images_dir = base_dir / "static" / "product_images"
    sources = catalog_thumbnail_sources(product_images_dir,
                                        (str(item.get("image") or "").strip() for item in items))
    thumbnails = _product_thumbnail_attachments(items, base_dir, sources=sources)
    thumbnail_cids = {name: image[3] for name, image in thumbnails.items()}
    inline_images = _inline_image_attachments()
    logo_cid = inline_images["logo"][3] if "logo" in inline_images else None
    signature_cid = inline_images["signature"][3] if "signature" in inline_images else None

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = formataddr((ORDER_FROM_NAME, settings.sender_email))

    customer_email = _normalized_email(customer.get("email", ""))
    if customer_email:
        message["To"] = customer_email
        bcc_recipients = [settings.notify_email, *settings.bcc_emails]
    else:
        message["To"] = settings.notify_email
        bcc_recipients = list(settings.bcc_emails)

    deduped_bcc = [
        recipient
        for recipient in dict.fromkeys(recipient for recipient in bcc_recipients if recipient)
        if recipient != message["To"]
    ]
    if deduped_bcc:
        message["Bcc"] = ", ".join(deduped_bcc)

    message.set_content(build_order_plain_text(order_id, customer, items, support_email=settings.sender_email, submitted_at=submitted_at))
    message.add_alternative(
        build_order_html(order_id, customer, items, logo_cid=logo_cid, thumbnail_cids=thumbnail_cids, social_cids={name: inline_images[name][3] for name in ("instagram", "tiktok") if name in inline_images}, signature_cid=signature_cid, support_email=settings.sender_email, submitted_at=submitted_at),
        subtype="html",
    )

    html_part = message.get_body(preferencelist=("html",))
    if html_part is not None:
        for name in ("instagram", "tiktok"):
            if name in inline_images:
                data, maintype, subtype, cid = inline_images[name]
                html_part.add_related(data, maintype=maintype, subtype=subtype, cid=f"<{cid}>", filename=f"{name}.png", disposition="inline")
        for filename, (data, maintype, subtype, cid) in thumbnails.items():
            html_part.add_related(
                data, maintype=maintype, subtype=subtype,
                cid=f"<{cid}>", filename=Path(filename).with_suffix(".jpg").name, disposition="inline",
            )
        if "logo" in inline_images:
            logo_bytes, logo_maintype, logo_subtype, logo_cid = inline_images["logo"]
            html_part.add_related(
                logo_bytes,
                maintype=logo_maintype,
                subtype=logo_subtype,
                cid=f"<{logo_cid}>",
                filename=EMAIL_LOGO_IMAGE_PATH.name,
                disposition="inline",
            )

        if "signature" in inline_images:
            signature_bytes, signature_maintype, signature_subtype, signature_cid = inline_images["signature"]
            html_part.add_related(
                signature_bytes,
                maintype=signature_maintype,
                subtype=signature_subtype,
                cid=f"<{signature_cid}>",
                filename=EMAIL_SIGNATURE_IMAGE_PATH.name,
                disposition="inline",
            )

    # Convert email items to PDF order row format (preserving product images)
    pdf_order_rows = [
        {
            "code": str(item.get("code", "")),
            "name": str(item.get("name", "")),
            "quantity": int(item.get("quantity", 0)),
            "notes": str(item.get("notes", "")),
            "image": str(item.get("image", "")),
        }
        for item in items
    ]
    pdf_bytes = cart_to_pdf_bytes(
        pdf_order_rows,
        product_images_dir,
        customer=customer,
        order_id=order_id,
        image_sources=sources,
    )
    pdf_filename = csv_path.name.replace(".csv", ".pdf")

    message.add_attachment(
        pdf_bytes,
        maintype="application",
        subtype="pdf",
        filename=pdf_filename,
    )
    return message


def make_order_email_payload(order) -> tuple[str, str]:
    """Render a saved order for delivery by the Cloudflare Worker."""
    customer = _normalize_customer(order.customer)
    items = _normalize_items(order.order_rows)
    csv_text = build_order_csv(order.order_number, customer, items, submitted_at=order.created_at)
    filename = Path(f"ce_order_{order.order_number.lstrip('#')}.csv")
    settings = _load_email_settings()
    message = make_message(order.order_number, customer, items, csv_text, filename,
                           settings, submitted_at=order.created_at)
    message["Message-ID"] = f"<order-{order.id}@californiaearrings.com>"
    return settings.graph_sender_upn, base64.b64encode(message.as_bytes(policy=SMTP)).decode("ascii")


def _fetch_graph_access_token(settings: EmailSettings) -> str:
    token_url = f"https://login.microsoftonline.com/{settings.graph_tenant_id}/oauth2/v2.0/token"
    payload = urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": settings.graph_client_id,
            "client_secret": settings.graph_client_secret,
            "scope": "https://graph.microsoft.com/.default",
        }
    ).encode("utf-8")

    request = Request(
        token_url,
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=ORDER_EMAIL_REQUEST_TIMEOUT_SECONDS) as response:
            raw = response.read().decode("utf-8")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Graph token request failed ({exc.code}): {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"Graph token request failed: {exc.reason}") from exc

    body = json.loads(raw)
    token = str(body.get("access_token") or "").strip()
    if not token:
        raise RuntimeError("Graph token response did not include an access_token.")
    return token


def graph_send(message: EmailMessage, settings: EmailSettings) -> None:
    access_token = _fetch_graph_access_token(settings)
    mime_bytes = message.as_bytes(policy=SMTP)
    mime_payload = base64.b64encode(mime_bytes)

    send_url = f"https://graph.microsoft.com/v1.0/users/{quote(settings.graph_sender_upn)}/sendMail"
    request = Request(
        send_url,
        data=mime_payload,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "text/plain",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=ORDER_EMAIL_REQUEST_TIMEOUT_SECONDS) as response:
            status_code = response.getcode()
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Graph sendMail failed ({exc.code}): {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"Graph sendMail failed: {exc.reason}") from exc

    if status_code != 202:
        raise RuntimeError(f"Graph sendMail returned unexpected status: {status_code}")


def send_with_retry(
    message: EmailMessage,
    order_id: str,
    customer: dict[str, str],
    settings: EmailSettings,
    *,
    mode: str,
) -> bool:
    for attempt in range(1, ORDER_EMAIL_MAX_RETRIES + 2):
        try:
            log_event(f"{mode}_attempt", order_id, customer, {"attempt": attempt})
            graph_send(message, settings)
            log_event(f"{mode}_success", order_id, customer, {"attempt": attempt})
            return True
        except Exception as exc:
            log_event(
                f"{mode}_failure",
                order_id,
                customer,
                {"attempt": attempt, "error": repr(exc)},
                level="error",
            )
            if attempt <= ORDER_EMAIL_MAX_RETRIES:
                time.sleep(ORDER_EMAIL_RETRY_DELAY_SECONDS)

    return False


def send_order_email(
    customer: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    order_id: str | None = None,
    submitted_at: datetime | str | None = None,
) -> dict[str, Any]:
    # Checkout supplies the durable PostgreSQL order number. The optional legacy
    # path remains for direct callers while they migrate to persistence.
    ensure_storage(include_legacy_sequence=order_id is None)
    normalized_customer = _normalize_customer(customer)
    normalized_items = _normalize_items(items)
    if order_id is None:
        _, order_id = next_order_number()
    else:
        order_id = str(order_id).strip()
        if not order_id:
            raise ValueError("A persisted order ID is required.")

    csv_text = build_order_csv(
        order_id,
        normalized_customer,
        normalized_items,
        submitted_at=submitted_at,
    )
    csv_path = save_order_csv(order_id, normalized_customer, csv_text)
    log_event(
        "order_csv_saved",
        order_id,
        normalized_customer,
        {"csv_path": str(csv_path), "item_count": len(normalized_items)},
    )

    try:
        settings = _load_email_settings()
    except RuntimeError as exc:
        log_event(
            "order_email_configuration_error",
            order_id,
            normalized_customer,
            {"error": str(exc)},
            level="error",
        )
        raise OrderEmailDeliveryError(
            str(exc),
            order_id=order_id,
            csv_path=csv_path,
            csv_text=csv_text,
        ) from exc

    normal_message = make_message(
        order_id,
        normalized_customer,
        normalized_items,
        csv_text,
        csv_path,
        settings,
        submitted_at=submitted_at,
    )
    if send_with_retry(normal_message, order_id, normalized_customer, settings, mode="order_email"):
        return {
            "ok": True,
            "order_id": order_id,
            "csv_path": str(csv_path),
            "csv_text": csv_text,
            "csv_filename": csv_path.name,
            "fallback_used": False,
        }

    log_event(
        "order_email_exhausted_retries",
        order_id,
        normalized_customer,
        {"csv_path": str(csv_path)},
        level="error",
    )

    fallback_message = make_message(
        order_id,
        normalized_customer,
        normalized_items,
        csv_text,
        csv_path,
        settings,
        submitted_at=submitted_at,
    )
    if send_with_retry(fallback_message, order_id, normalized_customer, settings, mode="fallback_email"):
        return {
            "ok": True,
            "order_id": order_id,
            "csv_path": str(csv_path),
            "csv_text": csv_text,
            "csv_filename": csv_path.name,
            "fallback_used": True,
        }

    log_event(
        "fallback_email_failed",
        order_id,
        normalized_customer,
        {"csv_path": str(csv_path)},
        level="error",
    )
    raise OrderEmailDeliveryError(
        f"Order email and fallback email both failed for order_id={order_id}",
        order_id=order_id,
        csv_path=csv_path,
        csv_text=csv_text,
    )
