from __future__ import annotations

import csv
from html import escape
import io
from pathlib import Path
from typing import Any

from domains.image_assets import catalog_thumbnail_sources


MAX_ITEM_NOTE_LENGTH = 500


def country_export_code(customer: dict[str, Any] | None) -> str:
    """Return an ISO alpha-3 country code for compact exported addresses."""
    if not isinstance(customer, dict):
        return ""

    country_key = str(customer.get("country_key") or "").strip().upper()
    country_name = str(customer.get("country") or "").strip()
    try:
        import pycountry

        country = pycountry.countries.get(alpha_2=country_key) if len(country_key) == 2 else None
        if country is None and country_name:
            country = pycountry.countries.lookup(country_name)
        if country is not None:
            return str(country.alpha_3)
    except (LookupError, AttributeError):
        pass

    return country_key or country_name


def get_cart(session_obj: Any) -> dict[str, int]:
    cart = session_obj.get("cart", {})
    if not isinstance(cart, dict):
        cart = {}
    clean: dict[str, int] = {}
    for code, qty in cart.items():
        try:
            parsed_qty = int(qty)
        except Exception:
            parsed_qty = 0
        if parsed_qty > 0:
            clean[code] = max(1, min(999, parsed_qty))
    if session_obj.get("cart", {}) != clean:
        session_obj["cart"] = clean
    return clean


def cart_total_items(cart: dict[str, int]) -> int:
    return int(sum(cart.values()))


def normalize_item_note(note: Any) -> str:
    text = str(note or "").strip()
    return text[:MAX_ITEM_NOTE_LENGTH]


def get_cart_notes(session_obj: Any, cart: dict[str, int]) -> dict[str, str]:
    raw_notes = session_obj.get("cart_notes", {})
    if not isinstance(raw_notes, dict):
        raw_notes = {}

    clean: dict[str, str] = {}
    for code, note in raw_notes.items():
        if code not in cart:
            continue
        normalized = normalize_item_note(note)
        if normalized:
            clean[code] = normalized

    if session_obj.get("cart_notes", {}) != clean:
        session_obj["cart_notes"] = clean
    return clean


def cart_items(product_map: dict[str, dict[str, Any]], cart: dict[str, int], notes: dict[str, str] | None = None) -> list[dict[str, Any]]:
    notes = notes or {}
    items: list[dict[str, Any]] = []
    for code, qty in cart.items():
        product = product_map.get(code)
        if product:
            items.append({"product": product, "qty": qty, "note": notes.get(code, "")})
    return items


def order_rows_from_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in items:
        product = row.get("product") or {}
        rows.append(
            {
                "code": str(product.get("code") or ""),
                "name": str(product.get("name") or ""),
                "quantity": int(row.get("qty") or 0),
                "notes": str(row.get("note") or ""),
                "image": str(product.get("image") or ""),
            }
        )
    return rows


def _build_pdf_image(image_path: Path | io.BytesIO, *, width: int = 40, height: int = 40, max_image_size: tuple[int, int] = (96, 96), jpeg_quality: int = 68) -> Any:
    from PIL import Image as PillowImage
    from reportlab.platypus import Image

    buffer = io.BytesIO()
    with PillowImage.open(image_path) as source_image:
        normalized_image = source_image.convert("RGB")
        try:
            resample_filter = PillowImage.Resampling.LANCZOS
        except AttributeError:  # pragma: no cover - older Pillow fallback
            resample_filter = PillowImage.LANCZOS
        normalized_image.thumbnail(max_image_size, resample_filter)
        normalized_image.save(
            buffer,
            format="JPEG",
            quality=jpeg_quality,
            optimize=True,
            progressive=True,
        )

    buffer.seek(0)
    pdf_image = Image(buffer, width=width, height=height)
    pdf_image.hAlign = "CENTER"
    return pdf_image


def cart_to_csv_bytes(order_rows: list[dict[str, Any]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Code", "Name", "Quantity", "Notes"])

    total_items = len(order_rows)
    total_quantity = sum(int(row.get("quantity") or 0) for row in order_rows)

    for row in order_rows:
        writer.writerow(
            [
                row.get("code", ""),
                row.get("name", ""),
                row.get("quantity", 0),
                row.get("notes", ""),
            ]
        )

    writer.writerow(
        [
            f"Total Items: {total_items}",
            "",
            f"Total Quantity: {total_quantity}",
            "",
        ]
    )

    return buffer.getvalue().encode("utf-8")


def _customer_shipping_address_lines(customer: dict[str, Any] | None) -> list[str]:
    if not isinstance(customer, dict):
        return []

    lines: list[str] = []
    for key in ("address_line_1", "address_line_2"):
        value = str(customer.get(key) or "").strip()
        if value:
            lines.append(value)

    city = str(customer.get("city") or "").strip()
    state = str(customer.get("state") or "").strip()
    postal_code = str(customer.get("postal_code") or "").strip()
    country = country_export_code(customer)

    location_prefix = ", ".join(part for part in [city, state] if part)
    if postal_code:
        location_prefix = f"{location_prefix} {postal_code}".strip() if location_prefix else postal_code

    location_line = ", ".join(part for part in [location_prefix, country] if part)
    if location_line:
        lines.append(location_line)

    return lines


def _customer_invoice_summary_html(customer: dict[str, Any] | None, order_id: str) -> str:
    if not isinstance(customer, dict):
        customer = {}

    detail_lines: list[str] = []
    normalized_order_id = str(order_id or "").strip()
    if normalized_order_id:
        detail_lines.append(f"<b>Order ID:</b> {escape(normalized_order_id)}")

    for label, key in (
        ("Company", "company"),
        ("Customer", "name"),
        ("Phone", "phone"),
        ("Email", "email"),
    ):
        value = str(customer.get(key) or "").strip()
        if value:
            detail_lines.append(f"<b>{label}:</b> {escape(value)}")

    shipping_lines = _customer_shipping_address_lines(customer)
    if shipping_lines:
        first_line = escape(shipping_lines[0])
        remaining_lines = shipping_lines[1:]
        ship_to_html = f"<b>Ship To:</b> {first_line}"
        if remaining_lines:
            ship_to_html = f"{ship_to_html}<br/>" + "<br/>".join(
                escape(line) for line in remaining_lines
            )
        detail_lines.append(ship_to_html)

    notes = str(customer.get("notes") or "").strip()
    if notes:
        detail_lines.append(f"<b>Notes:</b> {escape(notes)}")

    return "<br/>".join(detail_lines)


def cart_to_pdf_bytes(
    order_rows: list[dict[str, Any]],
    product_images_dir: Path,
    *,
    customer: dict[str, Any] | None = None,
    order_id: str = "",
    image_sources: dict[str, bytes | Path] | None = None,
) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        leftMargin=30,
        rightMargin=30,
        topMargin=30,
        bottomMargin=30,
    )

    styles = getSampleStyleSheet()
    cell_style = styles["Normal"].clone("OrderItemCell")
    cell_style.fontSize = 9
    cell_style.leading = 12
    cell_style.alignment = 1
    cell_style.splitLongWords = 1

    def text_cell(value: Any) -> Any:
        # Paragraphs wrap to the padded column width; escape user/catalog text.
        text = escape(str(value or "")).replace("\r\n", "\n").replace("\r", "\n")
        return Paragraph(text.replace("\n", "<br/>"), cell_style)

    logo_path = product_images_dir.parent / "assets" / "ce_logo_dark.png"
    title_style = styles["Title"].clone("OrderSummaryTitle")
    title_style.alignment = 1
    title_cell = Paragraph("Order Summary", title_style)
    detail_style = styles["Title"].clone("OrderSummaryDetails")
    detail_style.alignment = 2
    detail_style.fontSize = 8.5
    detail_style.leading = 10.5
    logo_cell: Any = ""
    if logo_path.exists():
        try:
            logo_cell = Image(str(logo_path), width=155, height=40)
            logo_cell.hAlign = "LEFT"
        except Exception:
            logo_cell = ""

    detail_html = _customer_invoice_summary_html(customer, order_id)
    detail_cell: Any = Paragraph(detail_html, detail_style) if detail_html else ""

    header_side_width = 180
    header_table = Table(
        [[logo_cell, title_cell, detail_cell]],
        colWidths=[header_side_width, doc.width - (header_side_width * 2), header_side_width],
    )
    header_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 0), (0, 0), "LEFT"),
                ("ALIGN", (1, 0), (1, 0), "CENTER"),
                ("ALIGN", (2, 0), (2, 0), "RIGHT"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )

    elements: list[Any] = [header_table, Spacer(1, 10)]

    table_data: list[list[Any]] = [
        ["Image", "Code", "Name", "Quantity", "Notes"]]

    total_items = len(order_rows)
    total_quantity = sum(int(row.get("quantity") or 0) for row in order_rows)

    if image_sources is None:
        image_sources = catalog_thumbnail_sources(
            product_images_dir, (str(row.get("image") or "").strip() for row in order_rows)
        )
    for row in order_rows:
        image_cell: Any = ""
        image_name = str(row.get("image") or "").strip()
        source = image_sources.get(image_name)
        if source is not None:
            try:
                image_cell = _build_pdf_image(io.BytesIO(source) if isinstance(source, bytes) else source)
            except Exception:
                image_cell = ""

        table_data.append(
            [
                image_cell,
                text_cell(row.get("code", "")),
                text_cell(row.get("name", "")),
                str(row.get("quantity", 0)),
                text_cell(row.get("notes", "") or "—"),
            ]
        )

    totals_row_idx = len(table_data)
    table_data.append(
        [
            f"Total Items: {total_items}",
            "",
            "",
            f"Total Quantity: {total_quantity}",
            "",
        ]
    )

    table = Table(table_data, colWidths=[64, 76, 198, 74, 128], repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f1e2a3")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#101010")),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#8d7a3e")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1),
                 [colors.white, colors.HexColor("#f8f8f8")]),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("SPAN", (0, totals_row_idx), (2, totals_row_idx)),
                ("SPAN", (3, totals_row_idx), (4, totals_row_idx)),
                ("FONTNAME", (0, totals_row_idx), (4, totals_row_idx), "Helvetica-Bold"),
                ("ALIGN", (0, totals_row_idx), (2, totals_row_idx), "CENTER"),
                ("ALIGN", (3, totals_row_idx), (4, totals_row_idx), "CENTER"),
                ("BACKGROUND", (0, totals_row_idx), (-1, totals_row_idx), colors.HexColor("#fff8df")),
            ]
        )
    )

    elements.append(table)
    doc.build(elements)
    return buffer.getvalue()
