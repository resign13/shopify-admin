from __future__ import annotations
import safe_excel
import db
import order_pricing
import order_printing
import order_cancellation
import export_resources
import order_export_service
import order_export_process

import module_permissions
import sales_ownership

import os
import product_weights
import re
import hashlib
import hmac
import zipfile
from copy import copy
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import secrets
import sys
import mimetypes
import unicodedata
from base64 import b64encode
from io import BytesIO
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Callable, TypeVar
from urllib import error as urllib_error
from urllib import request as urllib_request

BASE_DIR = Path(__file__).resolve().parent

import inventory_policy

from flask import Flask, g, jsonify, request, send_file, send_from_directory
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as OpenpyxlImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter, column_index_from_string
from PIL import Image as PILImage
from psycopg.errors import ForeignKeyViolation
from werkzeug.utils import secure_filename
from werkzeug.security import check_password_hash, generate_password_hash

from db import (
    category_key_exists,
    count_active_admin_users,
    count_admin_users,
    count_orders,
    count_products,
    count_store_users,
    count_units_in_stock,
    create_admin_session,
    create_admin_user,
    create_banner,
    create_category,
    create_order,
    delete_orders,
    create_product,
    create_products_batch,
    create_store_user,
    delete_admin_session,
    delete_admin_sessions_for_user,
    delete_admin_user,
    delete_banner,
    delete_category,
    delete_product,
    delete_store_user,
    ensure_database_ready,
    get_admin_user_by_email,
    get_admin_user_by_id,
    get_category_by_id,
    get_admin_user_by_session_token,
    get_banner_by_id,
    get_homepage_config,
    get_order_by_id,
    get_product_by_id,
    get_product_by_slug,
    get_store_user_by_email,
    get_store_user_by_id,
    list_admin_users,
    list_banners,
    list_categories,
    list_category_labels,
    list_orders,
    list_products,
    list_store_users,
    product_code_exists,
    product_sku_exists,
    product_slug_exists,
    restore_product,
    save_homepage_config,
    update_admin_user,
    update_banner,
    update_category,
    update_order_status,
    update_product,
    apply_inventory_import,
    update_product_inventory,
    update_store_user,
)

import workbench
import inventory_snapshots
import inventory_excel
from inventory_excel import inventory_item_title
import presale
import order_notifications
import order_numbering
from time import perf_counter

app = Flask(__name__)
# Register first so this runs after the shared security response handler.
import admin_messages
admin_messages.register(app)
app.teardown_request(export_resources.cleanup)
import security_core
import db as security_db
if os.environ.get('APP_ENV') != 'test':
    security_db.load_env_file(Path(__file__).resolve().parent / '.env.security')
security = security_core.Security(app, security_db, 'admin')
from private_media import Media
media = Media(app, security_db, 'admin', Path(__file__).resolve().parent)
UPLOAD_DIR = BASE_DIR / "uploads"
ADMIN_FRONTEND_DIST = BASE_DIR.parent / "frontend" / "dist"
mimetypes.add_type("image/webp", ".webp")

F = TypeVar("F", bound=Callable[..., Any])
SERVICE_TOKEN = os.environ.get("LUMIERE_SERVICE_TOKEN", "")
if os.environ.get("INTERNAL_COMPAT_ENABLED") == "1" and len(SERVICE_TOKEN) < 32:
    raise RuntimeError("Internal compatibility requires an explicit random service token")
PASSWORD_HASH_METHOD = "pbkdf2:sha256:600000"
SUPPORTED_LANGS = {"zh", "en"}
DEFAULT_LANG = "zh"
ORDER_STATUSES = {"pending_payment", "partially_allocated", "allocated", "paid", "shipped", "completed", "cancelled"}
ORDER_STATUS_LABELS = {
    "pending_payment": "待付款",
    "partially_allocated": "部分配货",
    "allocated": "已配货",
    "paid": "已付款",
    "shipped": "已发货",
    "completed": "已完成",
    "cancelled": "已取消",
}


def parse_bool(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def matches_time_range(value: str, range_key: str) -> bool:
    if range_key == "all":
        return True
    try:
        target = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return False
    now = datetime.now(UTC)
    if range_key == "today":
        target_local = target.astimezone(UTC)
        return target_local.date() == now.date()
    if range_key == "yesterday":
        target_local = target.astimezone(UTC)
        return target_local.date() == (now.date()).fromordinal(now.date().toordinal() - 1)
    diff_days = (now - target.astimezone(UTC)).total_seconds() / 86400
    if range_key == "7d":
        return diff_days <= 7
    if range_key == "30d":
        return diff_days <= 30
    if range_key == "90d":
        return diff_days <= 90
    if range_key == "year":
        return target.astimezone(UTC).year == now.year
    return True


def filter_orders(
    orders: list[dict[str, Any]],
    *,
    time_range: str = "all",
    status: str = "all",
    category: str = "all",
    keyword: str = "",
) -> list[dict[str, Any]]:
    normalized_keyword = str(keyword or "").strip().lower()
    items: list[dict[str, Any]] = []
    for order in orders:
        status_match = status == "all" or order.get("status") == status
        time_match = matches_time_range(str(order.get("createdAt") or ""), time_range)
        category_match = category == "all" or any(
            str(item.get("categoryKey") or "") == category for item in (order.get("items") or [])
        )
        keyword_match = not normalized_keyword or normalized_keyword in " ".join(
            [
                str(order.get("orderNo") or "").lower(),
                str(order.get("userName") or "").lower(),
                str(order.get("contactName") or "").lower(),
            ]
        )
        if status_match and time_match and category_match and keyword_match:
            items.append(order)
    return items


def _parse_dashboard_date(value: str) -> datetime.date | None:
    raw = str(value or '').strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, '%Y-%m-%d').date()
    except ValueError:
        return None


def _parse_dashboard_datetime(value: str) -> datetime | None:
    raw = str(value or '').strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        return None


def _dashboard_style_value(item: dict[str, Any]) -> str:
    raw = (
        item.get('productCode')
        or item.get('sku')
        or item.get('productName')
        or item.get('colorGroup')
        or item.get('familyCode')
        or ''
    )
    return re.sub(r'\s+', '', str(raw or '').strip())


def _dashboard_style_label(item: dict[str, Any]) -> str:
    return _dashboard_style_value(item)


def build_dashboard_order_filters(orders: list[dict[str, Any]]) -> dict[str, list[dict[str, str]]]:
    style_map: dict[str, str] = {}
    countries: set[str] = set()
    for order in orders:
        country = str(order.get('country') or '').strip()
        if country:
            countries.add(country)
        for item in order.get('items') or []:
            value = _dashboard_style_value(item)
            label = _dashboard_style_label(item)
            if value and value not in style_map:
                style_map[value] = label
    return {
        'styles': [{'value': key, 'label': style_map[key]} for key in sorted(style_map, key=str.lower)],
        'countries': [{'value': key, 'label': key} for key in sorted(countries, key=str.lower)],
    }


def filter_dashboard_orders(orders: list[dict[str, Any]], *, style: str = 'all', country: str = 'all', date_from: str = '', date_to: str = '') -> list[dict[str, Any]]:
    style_value = str(style or 'all').strip()
    country_value = str(country or 'all').strip()
    start_date = _parse_dashboard_date(date_from)
    end_date = _parse_dashboard_date(date_to)
    filtered: list[dict[str, Any]] = []
    for order in orders:
        created_at = _parse_dashboard_datetime(str(order.get('createdAt') or ''))
        created_date = created_at.date() if created_at else None
        if start_date and created_date and created_date < start_date:
            continue
        if end_date and created_date and created_date > end_date:
            continue
        if country_value != 'all' and str(order.get('country') or '').strip() != country_value:
            continue
        if style_value != 'all' and not any(_dashboard_style_value(item) == style_value for item in (order.get('items') or [])):
            continue
        filtered.append(order)
    return filtered


def build_dashboard_style_summary(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    summary: dict[str, dict[str, Any]] = {}
    for order in orders:
        order_styles: set[str] = set()
        for item in order.get('items') or []:
            style_code = _dashboard_style_value(item)
            if not style_code:
                continue
            entry = summary.setdefault(
                style_code,
                {
                    'style': style_code,
                    'label': style_code,
                    'quantity': 0,
                    'orderCount': 0,
                    'totalAmount': 0.0,
                },
            )
            quantity = int(item.get('quantity') or 0)
            entry['quantity'] += quantity
            entry['totalAmount'] += float(order_pricing.to_usd(item.get('totalPrice'), order.get('currency','USD'),order.get('exchangeRate')))
            order_styles.add(style_code)
        for style_code in order_styles:
            summary[style_code]['orderCount'] += 1
    rows = list(summary.values())
    rows.sort(key=lambda item: (-int(item['quantity']), str(item['style']).lower()))
    for row in rows:
        row['totalAmount'] = round(float(row.get('totalAmount') or 0), 2)
    return rows


def _dashboard_trend_granularity(start_date: Any, end_date: Any) -> str:
    day_span = max(1, (end_date - start_date).days + 1)
    if day_span <= 120:
        return 'day'
    if day_span <= 730:
        return 'week'
    return 'month'


def _dashboard_bucket_start(value: Any, granularity: str) -> Any:
    if granularity == 'month':
        return value.replace(day=1)
    if granularity == 'week':
        return value - timedelta(days=value.weekday())
    return value


def _dashboard_next_bucket(value: Any, granularity: str) -> Any:
    if granularity == 'month':
        year = value.year + (1 if value.month == 12 else 0)
        month = 1 if value.month == 12 else value.month + 1
        return value.replace(year=year, month=month, day=1)
    if granularity == 'week':
        return value + timedelta(days=7)
    return value + timedelta(days=1)


def _dashboard_bucket_label(value: Any, granularity: str) -> str:
    if granularity == 'month':
        return value.strftime('%Y-%m')
    if granularity == 'week':
        week_end = value + timedelta(days=6)
        return f"{value.strftime('%Y-%m-%d')}~{week_end.strftime('%m-%d')}"
    return value.isoformat()


def build_dashboard_trend(orders: list[dict[str, Any]], *, date_from: str = '', date_to: str = '') -> dict[str, Any]:
    today = datetime.now(UTC).date()
    start_date = _parse_dashboard_date(date_from)
    end_date = _parse_dashboard_date(date_to)
    parsed_dates = [
        value.date()
        for value in (_parse_dashboard_datetime(str(order.get('createdAt') or '')) for order in orders)
        if value is not None
    ]
    if not end_date:
        end_date = max(parsed_dates) if parsed_dates else today
    if not start_date:
        start_date = min(parsed_dates) if parsed_dates else end_date - timedelta(days=29)
    if start_date > end_date:
        start_date, end_date = end_date, start_date

    granularity = _dashboard_trend_granularity(start_date, end_date)
    buckets: dict[str, dict[str, Any]] = {}
    cursor = _dashboard_bucket_start(start_date, granularity)
    while cursor <= end_date:
        key = cursor.isoformat()
        buckets[key] = {
            'date': _dashboard_bucket_label(cursor, granularity),
            'bucketStart': key,
            'orderCount': 0,
            'itemCount': 0,
            'totalAmount': 0.0,
        }
        cursor = _dashboard_next_bucket(cursor, granularity)

    total_orders = 0
    total_items = 0
    total_amount = 0.0
    for order in orders:
        created_at = _parse_dashboard_datetime(str(order.get('createdAt') or ''))
        if not created_at:
            continue
        bucket_start = _dashboard_bucket_start(created_at.date(), granularity)
        key = bucket_start.isoformat()
        if key not in buckets:
            continue
        item_count = int(order.get('itemCount') or 0)
        amount = float(order_pricing.to_usd(order.get('totalAmount'),order.get('currency','USD'),order.get('exchangeRate')))
        buckets[key]['orderCount'] += 1
        buckets[key]['itemCount'] += item_count
        buckets[key]['totalAmount'] += amount
        total_orders += 1
        total_items += item_count
        total_amount += amount

    points = list(buckets.values())
    for point in points:
        point['totalAmount'] = round(float(point.get('totalAmount') or 0), 2)
    max_order_count = max((int(point['orderCount']) for point in points), default=0)
    return {
        'points': points,
        'granularity': granularity,
        'summary': {
            'orderCount': total_orders,
            'itemCount': total_items,
            'totalAmount': round(total_amount, 2),
            'dateFrom': start_date.isoformat(),
            'dateTo': end_date.isoformat(),
            'maxOrderCount': max_order_count,
        },
    }


def _export_image_source(value: str, attachment: bool):
    """Resolve and authorize in the caller's context, before starting workers."""
    prepared = getattr(g, 'export_sources', None)
    if prepared is not None:
        return prepared[(value, attachment)]
    if media.mode == 'legacy':
        return media.legacy_export_source(value)
    row = media.find(value)
    if not attachment and not __import__('private_media').file_id(value):
        row = media.legacy_alias(value) or row
    if row:
        if not media.can_read(row):
            raise ValueError('Attachment access denied')
        return row
    if attachment:
        raise ValueError('Unregistered private attachment')
    return None


def _read_export_image(value, source):
    from safe_images import fetch_image, check_image, validate_url
    from export_image_cache import ImageBytes, shared_cache, source_identity, source_ttl, export_source_url
    # Authorization is resolved by _export_image_source before reaching here.
    # A cache hit must still honor this request's allowed origins and public DNS.
    download_url = value
    if source is None:
        validate_url(value)
        download_url = export_source_url(value)
        if download_url != value:
            validate_url(download_url)
    def read():
        raw = media.read_legacy_source(source) if source and source.get('legacy_channel') else media.read(source) if source else fetch_image(download_url)
        check_image(raw)
        return raw
    entry = shared_cache().get(source_identity(download_url, source), read, ttl_seconds=source_ttl(source))
    return ImageBytes(entry.data, entry.token)


def _remember_export_image(cache, key, raw):
    cache[key] = raw
    tokens = getattr(cache, 'source_tokens', None)
    if tokens is None:
        tokens = cache.source_tokens = {}
    if getattr(raw, 'cache_token', None):
        tokens[key] = raw.cache_token


def fetch_image_bytes(url: str, *, attachment: bool = False):
    from flask import has_request_context
    from export_image_cache import ExportImageError, image_variant
    value = str(url or '').strip()
    if not value: return None
    cache = export_resources.cache() if has_request_context() else None
    key = (value, attachment)
    try:
        source = _export_image_source(value, attachment)
        if cache is not None and key in cache:
            raw = cache[key]
            if raw is None:
                raise ExportImageError()
            return raw
        with image_variant(1600 if attachment else 640):
            raw = _read_export_image(value, source)
        if cache is not None:
            _remember_export_image(cache, key, raw)
        return raw
    except Exception:
        app.logger.warning('export_image_missing')
        raise ExportImageError() from None


def prefetch_export_images(orders: list[dict[str, Any]]) -> None:
    """Fetch authorized unique images with bounded, dynamically refilled workers."""
    from flask import has_request_context
    from safe_images import ImageTransport
    from export_image_cache import ExportImageError, image_variant
    if not has_request_context():
        return
    wanted = set()
    for order in orders:
        for item in order.get('items', []):
            if item.get('image'):
                wanted.add((str(item['image']).strip(), False))
        for url in split_order_attachments(order)[0]:
            wanted.add((str(url).strip(), True))
    cache = export_resources.cache()
    pending = []
    for key in sorted(wanted):
        try:
            source = _export_image_source(*key)
            if key in cache:
                if cache[key] is None:
                    raise ExportImageError()
            else:
                pending.append((key, source))
        except Exception:
            app.logger.warning('export_image_missing')
            raise ExportImageError() from None
    def read(pair):
        key, source = pair
        try:
            with transport.use(), image_variant(1600 if key[1] else 640):
                return _read_export_image(key[0], source)
        except Exception:
            app.logger.warning('export_image_missing')
            raise ExportImageError() from None
    workers = int(os.environ.get('ORDER_EXPORT_IMAGE_WORKERS', '2'))
    if not 1 <= workers <= 4:
        raise ValueError('Invalid export image worker count')
    progress = getattr(g, 'export_progress', None)
    completed = sum(key in cache for key in wanted)
    if progress:
        progress('images', completed, len(wanted))
    with export_resources.stage('images'), ImageTransport() as transport, ThreadPoolExecutor(max_workers=workers) as pool:
        pairs = iter(pending)
        active = {}
        def submit_next():
            pair = next(pairs, None)
            if pair is not None:
                active[pool.submit(read, pair)] = pair[0]
        for _ in range(workers):
            submit_next()
        failed = False
        while active:
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                key = active.pop(future)
                try:
                    raw = future.result()
                except ExportImageError:
                    # Keep filling the shared cache with other authorized
                    # images, but never turn an incomplete export into success.
                    cache[key] = None
                    failed = True
                else:
                    _remember_export_image(cache, key, raw)
                completed += 1
                if progress:
                    progress('images', completed, len(wanted))
                submit_next()
        if failed:
            raise ExportImageError()


def prepare_export_images(orders):
    """Resolve authorization inside the same snapshot as the order data."""
    from export_image_cache import ExportImageError
    sources = {}
    for order in orders:
        wanted = [(str(item['image']).strip(), False) for item in order.get('items', []) if item.get('image')]
        wanted += [(url.strip(), True) for url in split_order_attachments(order)[0]]
        for key in wanted:
            if key not in sources:
                try:
                    sources[key] = _export_image_source(*key)
                except Exception:
                    app.logger.warning('export_image_missing')
                    raise ExportImageError() from None
    g.export_sources = sources


def build_excel_image(image_bytes: bytes, *, width: int = 54, height: int = 70, pixels: int = 640, source_key=None) -> OpenpyxlImage | None:
    from export_image_cache import ExportImageError, shared_cache
    try:
        from flask import has_request_context
        from PIL import ImageOps
        cache = export_resources.cache() if has_request_context() else None
        key = (source_key, pixels) if source_key is not None and cache is not None else None
        if key is not None and key in cache.converted:
            path, image_width, image_height = cache.converted[key]
        else:
            def convert():
                with PILImage.open(BytesIO(image_bytes)) as img:
                    converted = ImageOps.exif_transpose(img).convert("RGBA")
                    converted.thumbnail((pixels, pixels), PILImage.Resampling.LANCZOS)
                    output = BytesIO()
                    if converted.getextrema()[3][0] == 255:
                        converted.convert("RGB").save(output, format="JPEG", quality=94, subsampling=0)
                    else:
                        converted.save(output, format="PNG")
                    return output.getvalue()
            token = getattr(cache, 'source_tokens', {}).get(source_key) if cache is not None else None
            # The raw entry's random generation ID changes whenever its source
            # version/TTL changes. No new digest is needed for converted reuse.
            converted_bytes = shared_cache().get(['converted-v1', token, pixels, 'jpeg94-rgba'], convert, kind='converted').data if token else convert()
            with PILImage.open(BytesIO(converted_bytes)) as image:
                image_width, image_height = image.size
            if cache is not None:
                path = cache.new_path()
                path.write_bytes(converted_bytes)
                if key is not None:
                    cache.converted[key] = (path, image_width, image_height)
            else:
                path = BytesIO(converted_bytes)
        excel_image = OpenpyxlImage(str(path) if isinstance(path, Path) else path)
        ratio = min(1, width / image_width, height / image_height)
        excel_image.width = image_width * ratio
        excel_image.height = image_height * ratio
        return excel_image
    except Exception:
        app.logger.warning('export_image_missing')
        raise ExportImageError() from None


def autosize_columns(worksheet: Any) -> None:
    widths: dict[int, int] = {}
    for row in worksheet.iter_rows():
        for cell in row:
            if cell.value in (None, ""):
                continue
            widths[cell.column] = max(widths.get(cell.column, 0), len(str(cell.value)))
    for column_index, width in widths.items():
        worksheet.column_dimensions[get_column_letter(column_index)].width = min(max(width + 2, 12), 42)


def set_fixed_column_widths(worksheet: Any, widths: dict[str, float]) -> None:
    for column, width in widths.items():
        worksheet.column_dimensions[str(column).upper()].width = float(width)


def estimate_text_row_height(
    value: Any,
    *,
    line_width: int = 28,
    min_height: float = 24.0,
    line_height: float = 18.0,
    max_height: float = 120.0,
    wide_characters: bool = False,
) -> float:
    text = str(value or "").strip()
    if not text:
        return min_height

    visual_lines = 0
    for raw_line in text.splitlines() or [""]:
        line = raw_line.strip()
        if not line:
            visual_lines += 1
            continue
        length = sum(2 if unicodedata.east_asian_width(char) in {'W', 'F'} else 1 for char in line) if wide_characters else len(line)
        visual_lines += max(1, (length + line_width - 1) // line_width)

    return min(max_height, max(min_height, visual_lines * line_height))


def is_image_attachment(url: str) -> bool:
    value = str(url or "").strip().lower()
    return bool(re.search(r"\.(?:jpg|jpeg|png|webp|gif|avif|bmp)(?:$|[?#])", value))


def split_order_attachments(order: dict[str, Any]) -> tuple[list[str], list[str]]:
    order = media.rewrite(order)
    raw = order.get("labelImageUrls") or ([order.get("labelPdfUrl")] if order.get("labelPdfUrl") else [])
    image_urls: list[str] = []
    file_urls: list[str] = []
    for item in raw:
        url = str(item or "").strip()
        if not url:
            continue
        if is_image_attachment(url):
            image_urls.append(url)
        else:
            file_urls.append(url)
    return image_urls, file_urls


def build_orders_export(orders: list[dict[str, Any]], *, include_images: bool = True) -> BytesIO:
    from order_matrix_export import build
    if include_images:
        prefetch_export_images(orders)
    return build(orders, split=False, include_images=include_images,
                 fetch_image=fetch_image_bytes, make_image=build_excel_image,
                 attachments=split_order_attachments,
                 fetch_attachment=lambda url: fetch_image_bytes(url, attachment=True))


PROFORMA_TEMPLATE_PATH = Path(
    os.environ.get("PROFORMA_TEMPLATE_PATH", str(BASE_DIR / "data" / "proforma_invoice_template.xlsx"))
).expanduser()


def copy_row_style(worksheet: Any, source_row: int, target_row: int, max_col: int = 6) -> None:
    worksheet.row_dimensions[target_row].height = worksheet.row_dimensions[source_row].height
    for column in range(1, max_col + 1):
        source = worksheet.cell(source_row, column)
        target = worksheet.cell(target_row, column)
        if source.has_style:
            target._style = copy(source._style)
        target.font = copy(source.font)
        target.fill = copy(source.fill)
        target.border = copy(source.border)
        target.alignment = copy(source.alignment)
        target.number_format = source.number_format
        target.protection = copy(source.protection)


def prepare_invoice_item_row(worksheet: Any, row: int, *, source_row: int, max_col: int = 10) -> None:
    copy_row_style(worksheet, source_row, row, max_col=max_col)
    worksheet.row_dimensions[row].height = 44
    for column in range(1, max_col + 1):
        cell = worksheet.cell(row, column)
        cell.value = None
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    worksheet[f"A{row}"].alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    worksheet[f"B{row}"].alignment = Alignment(horizontal="center", vertical="center")


def insert_invoice_rows(worksheet: Any, insert_at: int, amount: int) -> None:
    """Unmerge before moving cells, then rebuild merges at their new positions.

    openpyxl.insert_rows moves cells but leaves merged range metadata unchanged.
    Unmerging afterwards can delete shifted content or raise KeyError.
    """
    if amount <= 0:
        return
    ranges = [copy(area) for area in worksheet.merged_cells.ranges if area.max_row >= insert_at]
    for area in ranges:
        worksheet.unmerge_cells(str(area))
    worksheet.insert_rows(insert_at, amount)
    for area in ranges:
        if area.min_row >= insert_at:
            area.shift(row_shift=amount)
        else:
            area.max_row += amount
        worksheet.merge_cells(str(area))


def normalize_order_shipping_fee(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def build_invoice_party_name(order: dict[str, Any]) -> str:
    return (
        str(order.get("companyName") or "").strip()
        or str(order.get("contactName") or "").strip()
        or str(order.get("userName") or "").strip()
        or "--"
    )


def build_invoice_email(order: dict[str, Any]) -> str:
    return str(order.get("contactValue") or "").strip() or str(order.get("userEmail") or "").strip()


def build_invoice_address(order: dict[str, Any]) -> str:
    explicit = str(order.get("shippingAddress") or "").strip()
    if explicit:
        return explicit
    parts = [
        str(order.get("address") or "").strip(),
        str(order.get("apartment") or "").strip(),
        str(order.get("city") or "").strip(),
        str(order.get("state") or "").strip(),
        str(order.get("zip") or "").strip(),
        str(order.get("country") or "").strip(),
    ]
    return ", ".join(part for part in parts if part)


def build_invoice_item_description(item: dict[str, Any]) -> str:
    sku = str(item.get("sku") or "").strip()
    return sku or "--"


INVOICE_SIZE_COLUMNS = {
    "28": "C",
    "S": "C",
    "30": "D",
    "M": "D",
    "32": "E",
    "L": "E",
    "34": "F",
    "XL": "F",
    "36": "G",
    "XXL": "G",
    "2XL": "G",
}


def normalize_invoice_size_code(value: Any) -> str:
    text = str(value or "").strip().upper().replace(" ", "")
    aliases = {
        "2XL": "XXL",
        "XXL": "XXL",
        "XXXL": "XXXL",
        "3XL": "XXXL",
    }
    return aliases.get(text, text)


def invoice_size_column(size_code: Any) -> str:
    raw_text = str(size_code or "").strip().upper().replace(" ", "")
    if not raw_text:
        return ""

    # Order items may store either the pure size (S / 28 / 2XL) or the display
    # label used by the template (28/S, S/28, 36/2XL, etc.). The PI template
    # already lists the size labels in C:G; item rows should only fill the
    # quantity under the matching label, never write the size text itself.
    candidates = [raw_text]
    candidates.extend(part for part in re.split(r"[^A-Z0-9]+", raw_text) if part)

    for candidate in candidates:
        normalized = normalize_invoice_size_code(candidate)
        column = INVOICE_SIZE_COLUMNS.get(normalized)
        if column:
            return column
    return ""


def build_invoice_line_items(items: list[dict[str, Any]], *, draft=False) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, float], dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        description = build_invoice_item_description(item)
        if draft and item.get('productName'):
            description+='\n'+str(item['productName'])
        size_column = invoice_size_column(item.get('sizeCode'))
        if not size_column:
            description += '\nSize: ' + str(item.get('sizeCode') or 'Unspecified')
        image = str(item.get("image") or "").strip()
        unit_price = float(item.get("unitPrice") or 0)
        key = (description, image, unit_price)
        row = grouped.setdefault(
            key,
            {
                "description": description,
                "image": image,
                "unitPrice": unit_price,
                "sizes": {},
                "quantity": 0,
            },
        )
        quantity = int(item.get("quantity") or 0)
        row["quantity"] += quantity
        column = size_column
        if column:
            row["sizes"][column] = int(row["sizes"].get(column, 0)) + quantity
    return list(grouped.values()) or [{"description": "--", "image": "", "unitPrice": 0, "sizes": {}, "quantity": 0}]


def safe_sheet_title(value: Any, fallback: str = "Sheet") -> str:
    text = str(value or "").strip() or fallback
    text = text.translate({ord(ch): "_" for ch in "[]:*?/\\"})
    return text[:31]


def build_orders_sheet_export(orders: list[dict[str, Any]], *, include_images: bool = True) -> BytesIO:
    from order_matrix_export import build
    if include_images:
        prefetch_export_images(orders)
    return build(orders, split=True, include_images=include_images,
                 fetch_image=fetch_image_bytes, make_image=build_excel_image,
                 attachments=split_order_attachments,
                 fetch_attachment=lambda url: fetch_image_bytes(url, attachment=True))


def reset_invoice_summary_merges(
    worksheet: Any,
    item_start_row: int,
    balance_row: int,
    shipping_row: int,
    total_row: int,
    deposit_row: int,
) -> None:
    # openpyxl does not reliably move every merged range when rows are inserted.
    # The PI template only needs merges in the summary/deposit rows below the
    # item table, so clear stale merges from the dynamic A:J block first. This
    # prevents old Shipping/Total merges from landing inside the red-box size
    # rows and swallowing C:G/H formulas. Header merges (rows 11-12) and the
    # remarks/bank/signature area are left untouched.
    for merged_range in list(worksheet.merged_cells.ranges):
        overlaps_dynamic_rows = not (merged_range.max_row < item_start_row or merged_range.min_row > balance_row)
        overlaps_table_columns = not (merged_range.max_col < 1 or merged_range.min_col > 10)
        if overlaps_dynamic_rows and overlaps_table_columns:
            worksheet.unmerge_cells(str(merged_range))

    for row in (shipping_row, total_row):
        worksheet.merge_cells(start_row=row, start_column=3, end_row=row, end_column=9)
    for row in (deposit_row, balance_row):
        worksheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=2)
        worksheet.merge_cells(start_row=row, start_column=3, end_row=row, end_column=4)


def invoice_body_font(worksheet: Any, *, bold: bool = False) -> Font:
    """Use the template's address typography for readable invoice notes."""
    font = copy(worksheet['A2'].font)
    font.name = 'Arial'
    font.size = float(font.size or 11)
    font.bold = bold
    return font


def rebuild_invoice_fixed_footer(worksheet: Any, *, footer_start_row: int) -> None:
    """Recreate the template footer after dynamic item rows."""
    remarks_row = footer_start_row
    packing_row = footer_start_row + 1
    partial_row = footer_start_row + 2
    transhipment_row = footer_start_row + 3
    partial_text = str(worksheet[f'A{partial_row}'].value or '').strip()
    partial_parts = re.split(r'\s*(?=3\.\s*Transhipment\s*:)', partial_text, maxsplit=1, flags=re.IGNORECASE)
    standalone_transhipment = re.match(r'3\.', str(worksheet[f'A{transhipment_row}'].value or '').strip())
    if not standalone_transhipment:
        insert_invoice_rows(worksheet, transhipment_row, 1)
    shipment_row = footer_start_row + 4
    payment_row = footer_start_row + 5
    bank_title_row = footer_start_row + 6
    bank_row = footer_start_row + 7
    seller_name_row = footer_start_row + 10
    seller_label_row = footer_start_row + 11

    # Capture all template content before unmerging/rebuilding the layout. This
    # preserves customized terms, banking instructions and buyer formulas.
    term_values = {
        remarks_row: worksheet[f'A{remarks_row}'].value or 'REMARKS:',
        packing_row: worksheet[f'A{packing_row}'].value or '1. Packing: Single package in Carton',
        partial_row: partial_parts[0] or '2.Partial shipments: ALLOWED',
        transhipment_row: (worksheet[f'A{transhipment_row}'].value if standalone_transhipment else
                          partial_parts[1] if len(partial_parts) > 1 else '3.Transhipment: ALLOWED'),
        shipment_row: worksheet[f'A{shipment_row}'].value or '4.Time of shipment: In  Jun. 2026',
        payment_row: worksheet[f'A{payment_row}'].value or '5. Terms of payment: 100% payment for T/T sample.',
        bank_title_row: worksheet[f'A{bank_title_row}'].value or '6.Beneficiary bank information:',
    }
    # Keep the template's bank/payment details, including their original account
    # currency labels, for both USD and CNY invoices.
    bank_text = worksheet[f'A{bank_row}'].value
    seller_name = worksheet[f'A{seller_name_row}'].value or worksheet[f'B{seller_name_row}'].value or 'QUANZHOU CHENSHENG Trading Co., Ltd.'
    buyer_name = worksheet[f'G{seller_name_row}'].value or worksheet[f'I{seller_name_row}'].value or '=B6'
    seller_label = worksheet[f'A{seller_label_row}'].value or worksheet[f'B{seller_label_row}'].value or 'SELLER'
    buyer_label = worksheet[f'G{seller_label_row}'].value or worksheet[f'I{seller_label_row}'].value or 'BUYER'
    signature_borders = {
        'A': copy(worksheet[f'A{seller_name_row}'].border),
        'G': copy(worksheet[f'G{seller_name_row}'].border if worksheet[f'G{seller_name_row}'].border.bottom.style
                  else worksheet[f'I{seller_name_row}'].border),
    }

    for merged_range in list(worksheet.merged_cells.ranges):
        overlaps_footer = not (merged_range.max_row < remarks_row or merged_range.min_row > seller_label_row)
        overlaps_table_columns = not (merged_range.max_col < 1 or merged_range.min_col > 10)
        if overlaps_footer and overlaps_table_columns:
            worksheet.unmerge_cells(str(merged_range))

    for row in range(remarks_row, seller_label_row + 1):
        for column in range(1, 11):
            worksheet.cell(row, column).value = None

    for row, value in term_values.items():
        worksheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=10)
        cell = worksheet[f'A{row}']
        cell.value = re.sub(r'[\r\n]+', ' ', str(value)).strip()
        cell.font = invoice_body_font(worksheet, bold=row == remarks_row)
        cell.alignment = Alignment(horizontal='left', vertical='center', wrap_text=False)

    for row, left, right in [(seller_name_row, seller_name, buyer_name), (seller_label_row, seller_label, buyer_label)]:
        if row == seller_name_row:
            for column, border in signature_borders.items():
                worksheet[f'{column}{row}'].border = border
        worksheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=5)
        worksheet.merge_cells(start_row=row, start_column=7, end_row=row, end_column=10)
        for column, value in [('A', left), ('G', right)]:
            cell = worksheet[f'{column}{row}']
            cell.value = value
            cell.font = invoice_body_font(worksheet, bold=row == seller_label_row)
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=False)

    for row in range(remarks_row, bank_title_row + 1):
        worksheet.row_dimensions[row].height = 25
    worksheet.row_dimensions[bank_row].height = 175
    worksheet.row_dimensions[footer_start_row + 8].height = 15.35
    worksheet.row_dimensions[footer_start_row + 9].height = 15.35
    worksheet.row_dimensions[seller_name_row].height = 25
    worksheet.row_dimensions[seller_label_row].height = 24

    worksheet.merge_cells(start_row=bank_row, start_column=1, end_row=bank_row, end_column=10)
    bank_cell = worksheet[f"A{bank_row}"]
    bank_cell.value = bank_text
    bank_cell.font = invoice_body_font(worksheet)
    bank_cell.fill = PatternFill(fill_type="solid", fgColor="DDEBF0")
    bank_cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    for column in range(1, 11):
        worksheet.cell(bank_row, column).fill = copy(bank_cell.fill)
    worksheet.print_area = f'A1:J{seller_label_row}'


def build_order_invoice_export(order: dict[str, Any], *, draft=False) -> BytesIO:
    if not PROFORMA_TEMPLATE_PATH.exists():
        raise FileNotFoundError(f"Proforma invoice template not found: {PROFORMA_TEMPLATE_PATH}")

    shipping_fee = normalize_order_shipping_fee(order.get("shippingFee"))
    if shipping_fee <= 0 and not draft:
        raise ValueError("Please enter shipping fee before exporting PI")

    # PI always uses the existing USD template/payment details. Convert a CNY
    # order's saved transaction prices, not today's catalog or public FX. Round
    # each unit price and freight to cents before the invoice quantity formulas.
    # Work on copies: exporting never changes the order, its quotes or stock.
    if order.get('currency') == 'CNY':
        rate = order_pricing.decimal(order.get('exchangeRate'), '本单汇率', rate=True)
        shipping_fee = float(order_pricing.to_usd(shipping_fee, 'CNY', rate))
        order = {**order, 'currency': 'USD', 'shippingFee': shipping_fee, 'items': [
            {**item, 'unitPrice': float(order_pricing.to_usd(item.get('unitPrice'), 'CNY', rate))}
            for item in (order.get('items') or []) if isinstance(item, dict)
        ]}
    currency = 'USD'
    prefetch_export_images([order])
    workbook = safe_excel.trust_template(load_workbook(PROFORMA_TEMPLATE_PATH))
    worksheet = workbook["PI"] if "PI" in workbook.sheetnames else workbook.active
    for address in ('J11','I12'):
        if isinstance(worksheet[address].value,str):
            worksheet[address].value = worksheet[address].value.replace('(USD)',f'({currency})')
    worksheet.sheet_view.showGridLines = False
    # The inherited PI template styles empty cells through XFC. Remove only
    # unused columns before insert_rows, which otherwise visits ~1M cells.
    for key, cell in list(worksheet._cells.items()):
        if key[1] > 10 and cell.value is None:
            del worksheet._cells[key]
    for name, dimension in list(worksheet.column_dimensions.items()):
        if (dimension.min or column_index_from_string(name)) > 10:
            del worksheet.column_dimensions[name]

    raw_items = [item for item in (order.get("items") or []) if isinstance(item, dict)]
    invoice_items = build_invoice_line_items(raw_items,draft=draft)

    item_start_row = 13
    template_item_rows = 3
    reserved_item_rows = 8
    template_last_item_row = item_start_row + template_item_rows - 1
    required_item_rows = max(len(invoice_items), reserved_item_rows)
    extra_rows = required_item_rows - template_item_rows

    if extra_rows > 0:
        insert_at = template_last_item_row + 1
        insert_invoice_rows(worksheet, insert_at, extra_rows)
        for offset in range(extra_rows):
            prepare_invoice_item_row(worksheet, insert_at + offset, source_row=template_last_item_row, max_col=10)

    product_total_row = 16 + extra_rows
    shipping_row = 17 + extra_rows
    total_row = 18 + extra_rows
    spacer_row = 19 + extra_rows
    deposit_row = 20 + extra_rows
    balance_row = 21 + extra_rows
    pre_footer_spacer_row = 22 + extra_rows
    remarks_row = 23 + extra_rows
    last_item_row = product_total_row - 1

    reset_invoice_summary_merges(worksheet, item_start_row, balance_row, shipping_row, total_row, deposit_row)
    attachment_images, attachment_files = split_order_attachments(order)
    note_text = str(order.get("note") or "").strip()
    has_attachments = bool(note_text or attachment_files or attachment_images)
    if has_attachments:
        insert_invoice_rows(worksheet, remarks_row, 5)
    rebuild_invoice_fixed_footer(worksheet, footer_start_row=remarks_row + (5 if has_attachments else 0))
    worksheet.column_dimensions["B"].width = 22
    worksheet.sheet_view.zoomScale = 90
    worksheet.sheet_view.zoomScaleNormal = 90

    # Header/customer fields: keep all original template formatting.
    worksheet["B5"] = order_numbering.export_label(order)
    if draft:
        worksheet['B5']='草稿 / 非正式订单\n'+worksheet['B5'].value
        for row in worksheet.iter_rows(min_row=1,max_row=4,max_col=10):
            for cell in row:
                if isinstance(cell.value,str) and 'PROFORMA' in cell.value.upper():
                    cell.value='DRAFT PROFORMA INVOICE'
    # A full customer name is part of new numbers. Keep the printable value,
    # wrapping inside the existing header instead of shrinking the font.
    number_alignment = copy(worksheet['B5'].alignment)
    number_alignment.wrap_text = True
    number_alignment.shrink_to_fit = False
    worksheet['B5'].alignment = number_alignment
    worksheet.row_dimensions[5].height = max(
        float(worksheet.row_dimensions[5].height or 24),
        order_numbering.wrapped_lines(worksheet['B5'].value, 42) * 18 + 6,
    )
    worksheet["I5"] = datetime.now().strftime("%Y.%m.%d")
    worksheet["B6"] = build_invoice_party_name(order)
    worksheet["I6"] = build_invoice_email(order)
    worksheet["I7"] = str(order.get("phone") or "").strip()
    worksheet["B9"] = build_invoice_address(order)
    worksheet["B9"].alignment = copy(worksheet["B6"].alignment)
    worksheet.row_dimensions[9].height = estimate_text_row_height(
        worksheet["B9"].value,
        line_width=72,
        min_height=float(worksheet.row_dimensions[9].height or 34),
        line_height=18,
        max_height=72,
    )

    # Preserve the paired-size columns while giving product pictures more room.
    for row in range(item_start_row, product_total_row):
        prepare_invoice_item_row(worksheet, row, source_row=template_last_item_row, max_col=10)

    for index, item in enumerate(invoice_items):
        row = item_start_row + index
        worksheet.row_dimensions[row].height = 132
        worksheet[f"A{row}"] = item.get("description") or "--"
        if item.get('sizes'):
            safe_excel.formula(worksheet,f'H{row}',f'=SUM(C{row}:G{row})')
        else:
            worksheet[f'H{row}'] = int(item.get('quantity') or 0)
        worksheet[f"I{row}"] = float(item.get("unitPrice") or 0)
        safe_excel.formula(worksheet,f'J{row}',f'=H{row}*I{row}')
        worksheet[f"I{row}"].font = copy(worksheet[f"J{row}"].font)
        worksheet[f"I{row}"].number_format = worksheet[f"J{row}"].number_format
        worksheet[f"I{row}"].number_format = worksheet[f"J{row}"].number_format = order_pricing.excel_format(currency)

        for column, quantity in (item.get("sizes") or {}).items():
            worksheet[f"{column}{row}"] = quantity

        image_bytes = fetch_image_bytes(str(item.get("image") or ""))
        excel_image = None
        if image_bytes:
            excel_image = build_excel_image(image_bytes, width=140, height=160, source_key=(str(item.get('image') or '').strip(), False))
            if excel_image:
                worksheet.add_image(excel_image, f"B{row}")
        if item.get('image') and not excel_image:
            worksheet[f'B{row}'] = 'Image unavailable'
            worksheet[f'B{row}'].font = invoice_body_font(worksheet)
            worksheet[f'B{row}'].alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

    # Summary and formulas. These are the only formula positions that move when
    # more than three item rows are inserted.
    worksheet[f"B{product_total_row}"] = "Product Total"
    safe_excel.formula(worksheet,f'H{product_total_row}',f'=SUM(H{item_start_row}:H{last_item_row})')
    safe_excel.formula(worksheet,f'J{product_total_row}',f'=SUM(J{item_start_row}:J{last_item_row})')

    worksheet[f"B{shipping_row}"] = "Shipping Cost"
    worksheet[f"C{shipping_row}"] = "(DDP) Air freight: Delivery time is approximately 10-16 days."
    worksheet[f"J{shipping_row}"] = shipping_fee

    worksheet[f"B{total_row}"] = "Total"
    safe_excel.formula(worksheet,f'J{total_row}',f'=J{product_total_row}+J{shipping_row}')

    worksheet[f"A{deposit_row}"] = "50% DEPOSITE:"
    safe_excel.formula(worksheet,f'C{deposit_row}',f'=ROUND(J{total_row}*0.5,2)')
    worksheet[f"A{balance_row}"] = "50% BALANCE:"
    safe_excel.formula(worksheet,f'C{balance_row}',f'=ROUND(J{total_row}-C{deposit_row},2)')

    # Keep the moving summary/footer rows visually identical to the one-item
    # template, so Shipping Cost and the blue bank area never get squeezed.
    worksheet.row_dimensions[product_total_row].height = 30
    worksheet.row_dimensions[shipping_row].height = 30
    worksheet.row_dimensions[total_row].height = 30
    worksheet.row_dimensions[spacer_row].height = 28
    worksheet.merge_cells(start_row=spacer_row, start_column=1, end_row=spacer_row, end_column=10)
    worksheet[f"A{spacer_row}"] = product_weights.description(order, english=True)
    worksheet[f"A{spacer_row}"].font = invoice_body_font(worksheet)
    worksheet[f"A{spacer_row}"].alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    worksheet.row_dimensions[deposit_row].height = 20.1
    worksheet.row_dimensions[balance_row].height = 20.1
    worksheet.row_dimensions[pre_footer_spacer_row].height = 11

    for row in (product_total_row, shipping_row, total_row):
        for column in range(1, 11):
            worksheet.cell(row, column).alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    worksheet[f"C{shipping_row}"].font = invoice_body_font(worksheet)
    worksheet[f"C{shipping_row}"].alignment = Alignment(horizontal="center", vertical="center", wrap_text=False)
    for cell_ref in (f"J{product_total_row}", f"J{shipping_row}", f"J{total_row}", f"C{deposit_row}", f"C{balance_row}"):
        worksheet[cell_ref].number_format = order_pricing.excel_format(currency)

    # Show order-specific remarks directly below totals, before the fixed terms.
    if has_attachments:
        append_row = remarks_row
        worksheet.merge_cells(start_row=append_row, start_column=1, end_row=append_row, end_column=10)
        worksheet[f"A{append_row}"] = f"订单备注 / 附件图片（{len(attachment_images)} 张） / ORDER NOTE / ATTACHMENTS"
        worksheet[f"A{append_row}"].font = invoice_body_font(worksheet, bold=True)
        worksheet[f"A{append_row}"].alignment = Alignment(horizontal="left", vertical="center", wrap_text=False)
        worksheet.row_dimensions[append_row].height = 25
        worksheet[f"A{append_row + 1}"] = "\n".join(
            [part for part in [f"Note: {note_text}" if note_text else "", "Attachments: " + ", ".join(attachment_files) if attachment_files else ""] if part]
        )
        worksheet[f"A{append_row + 1}"].alignment = Alignment(wrap_text=True, vertical="top")
        worksheet[f"A{append_row + 1}"].font = invoice_body_font(worksheet)
        worksheet.merge_cells(start_row=append_row + 1, start_column=1, end_row=append_row + 1, end_column=10)
        worksheet.row_dimensions[append_row + 1].height = estimate_text_row_height(
            worksheet[f"A{append_row + 1}"].value,
            line_width=100,
            min_height=26,
            line_height=18,
            max_height=409,
            wide_characters=True,
        )

        from order_matrix_export import add_attachment_strip
        pictures = []
        missing_images = 0
        for attachment_url in attachment_images:
            attachment_bytes = fetch_image_bytes(attachment_url, attachment=True)
            attachment_image = build_excel_image(attachment_bytes, width=480, height=480, pixels=1600, source_key=(str(attachment_url).strip(), True)) if attachment_bytes else None
            if attachment_image:
                pictures.append(attachment_image)
            else:
                missing_images += 1
        if missing_images:
            cell = worksheet[f'A{append_row + 1}']
            cell.value = str(cell.value or '') + f'\nAttachment images unavailable: {missing_images}'
            worksheet.row_dimensions[append_row + 1].height = estimate_text_row_height(cell.value, line_width=100, min_height=26, line_height=18, max_height=409, wide_characters=True)
        add_attachment_strip(worksheet, append_row + 3, pictures)

    output = BytesIO()
    safe_excel.prepare(workbook).save(output)
    output.seek(0)
    return output


INVENTORY_TEMPLATE_VERSION = "inventory-v8"
INVENTORY_HEADERS = [
    "模板版本",
    "商品ID",
    "商品标题",
    "颜色 SKU",
    "颜色",
    "分类",
    "尺码",
    "当前库存",
    "合同未送",
    "原始库存",
    "原始合同未送",
    "导出指纹",
    "待入库",
    "原始待入库",
    "待验货",
    "原始待验货",
    "临时待入库",
    "原始临时待入库",
]
LEGACY_INVENTORY_HEADERS = INVENTORY_HEADERS.copy()
INVENTORY_HEADERS[12:14] = ["合格", "原始合格"]
INVENTORY_HEADERS.append("次品（只读）")
INVENTORY_HEADER_VERSIONS = {
    "inventory-v1": LEGACY_INVENTORY_HEADERS[:12],
    "inventory-v2": LEGACY_INVENTORY_HEADERS[:14],
    "inventory-v3": LEGACY_INVENTORY_HEADERS[:16],
    "inventory-v4": LEGACY_INVENTORY_HEADERS,
    "inventory-v5": INVENTORY_HEADERS.copy(),
}
INVENTORY_HEADERS.extend(['原合同数量（只读）', '超量额度（只读）', '累计超量（只读）', '待验货超量（只读）', '合格超量（只读）'])
INVENTORY_HEADER_VERSIONS['inventory-v6'] = INVENTORY_HEADERS.copy()
INVENTORY_HEADERS[19:] = ['单次最多到货（只读）', '可超收数量（只读）', '历史超收（只读）',
                          '待验货超量（只读）', '合格超量（只读）', '本次超收（选填）']
INVENTORY_HEADER_VERSIONS['inventory-v7'] = INVENTORY_HEADERS.copy()
INVENTORY_HEADERS[16:18] = ['临时库存', '临时待入库']
INVENTORY_HEADERS.extend(['原始临时库存', '原始临时待入库'])
INVENTORY_HEADER_VERSIONS['inventory-v8'] = INVENTORY_HEADERS
INVENTORY_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
INVENTORY_MAX_ROWS = 20_000
INVENTORY_MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024


def filter_inventory_items(
    items: list[dict[str, Any]], *, category: str = "", keyword: str = ""
) -> list[dict[str, Any]]:
    category_value = str(category or "").strip()
    keyword_value = str(keyword or "").strip().lower()
    filtered: list[dict[str, Any]] = []
    for item in items:
        if category_value and str(item.get("categoryKey") or "") != category_value:
            continue
        if keyword_value:
            haystack = " ".join(
                str(value or "")
                for value in (
                    inventory_item_title(item),
                    (item.get("name") or {}).get("en") if isinstance(item.get("name"), dict) else "",
                    item.get("sku"),
                    item.get("productCode"),
                    item.get("colorName"),
                    item.get("categoryLabel"),
                )
            ).lower()
            if keyword_value not in haystack:
                continue
        filtered.append(item)
    return filtered


def inventory_export_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in items:
        for size in item.get("sizePrices") or []:
            size_code = str(size.get("sizeCode") or "").strip()
            if not size_code:
                continue
            product_id = int(item.get("id") or 0)
            rows.append(
                {
                    "productId": product_id,
                    "title": inventory_item_title(item),
                    "styleCode": item.get("styleCode") or "",
                    "sku": str(item.get("sku") or item.get("productCode") or "").strip(),
                    "colorName": str(item.get("colorName") or "").strip(),
                    "categoryKey": str(item.get("categoryKey") or "").strip(),
                    "categoryLabel": str(item.get("categoryLabel") or "").strip(),
                    "sizeCode": size_code,
                    "stock": int(size.get("stock") or 0),
                    "contractPending": int(size.get("contractPending") or 0),
                    **{k: int(size.get(k) or 0) for k in ['overdeliveryLimit','overdeliveryUsed','overdeliveryInspection','overdeliveryQualified']},
                    "pendingInbound": int(size.get("pendingInbound") or 0),
                    "pendingInspection": int(size.get("pendingInspection") or 0),
                    "temporaryStock": int(size.get("temporaryStock") or 0),
                    "temporaryInbound": int(size.get("temporaryInbound") or 0),
                    "defectivePending": int(size.get("defectivePending") or 0),
                }
            )
    return rows


def build_inventory_export(items: list[dict[str, Any]]) -> BytesIO:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "库存数据"
    worksheet.sheet_view.showGridLines = False
    worksheet.freeze_panes = "B2"
    # Append display-only fields outside the inventory-v8 import range (A:AA).
    worksheet.append([*INVENTORY_HEADERS, "可用现货（只读）", "欠货件数（只读）", "款号（只读）"])
    for cell in worksheet[1]:
        temporary = cell.value in ("临时库存", "临时待入库")
        cell.font = Font(bold=True, color="906000" if temporary else "FFFFFF")
        cell.fill = PatternFill("solid", fgColor="FEF3C7" if temporary else "6F4E37")
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for row in inventory_export_rows(items):
        worksheet.append(
            [
                INVENTORY_TEMPLATE_VERSION,
                str(row["productId"]),
                row["title"],
                row["sku"],
                row["colorName"],
                row["categoryKey"],
                row["sizeCode"],
                row["stock"],
                row["contractPending"],
                row["stock"],
                row["contractPending"],
                f"{row['productId']}:{row['sizeCode']}",
                row["pendingInbound"],
                row["pendingInbound"],
                row["pendingInspection"],
                row["pendingInspection"],
                row["temporaryStock"],
                row["temporaryInbound"],
                row["defectivePending"],
                row['contractPending'] + row['overdeliveryLimit'],
                *[row[k] for k in ['overdeliveryLimit','overdeliveryUsed','overdeliveryInspection','overdeliveryQualified']],
                None,
                row["temporaryStock"],
                row["temporaryInbound"],
                *inventory_excel.stock_columns([row["stock"]])[1:],
                row["styleCode"],
            ]
        )

    from openpyxl.comments import Comment
    worksheet['I1'].comment = Comment('转移待验货或合格时可保持此列原值，系统会自动按阶段差额计算合同未送；若同时填写此列，须与自动计算结果一致。', 'GINGTTO')
    worksheet['M1'].comment = Comment('填写合格目标数量。增加量从待验货扣减；单独修改此列时系统自动计算待验货余额，一键入库另行操作。', 'GINGTTO')
    worksheet['O1'].comment = Comment('填写待验货目标数量。按提交前的实际未送计算单次15%上限（向下取整），不区分合同或手工。与合格同时修改时，两列均为最终余额。Y列可选填本次超收，超收不扣未送。', 'GINGTTO')
    worksheet['Q1'].comment = Comment('填写转移前的临时库存余额，R 列增加时自动从这里扣减，减少时退回，请勿重复扣减。', 'GINGTTO')
    worksheet['R1'].comment = Comment('填写临时待入库目标数量，确认临时入库后才增加正式现货。', 'GINGTTO')
    worksheet.column_dimensions['R'].width = 18
    worksheet['S1'].comment = Comment('只读：在库存页面登记次品并一键打回；修改本列不会写入。已登记次品预留待验货，不可转为合格。', 'GINGTTO')
    worksheet.column_dimensions['S'].width = 20
    worksheet.column_dimensions['Q'].width = 18
    worksheet.column_dimensions['M'].width = 16
    worksheet.column_dimensions['O'].width = 16
    widths = {"A": 16, "B": 12, "C": 36, "D": 22, "E": 16, "F": 20, "G": 14, "H": 14, "I": 14, "J": 14, "K": 18, "L": 24}
    for column, width in widths.items():
        worksheet.column_dimensions[column].width = width
    for column in ("A", "J", "K", "L", "N", "P", "Z", "AA"):
        worksheet.column_dimensions[column].hidden = True
    for row in worksheet.iter_rows():
        for cell in row:
            if cell.row > 1 and cell.column in (17, 18):
                cell.fill = PatternFill("solid", fgColor="FFFBEB")
            cell.alignment = Alignment(vertical="center", wrap_text=cell.column in (3, 4, 5, 6))
    if worksheet.max_row > 1:
        worksheet.auto_filter.ref = f"B1:AD{worksheet.max_row}"
    for column in ('T','U','V','W','X','Y','AB','AC','AD'):
        worksheet.column_dimensions[column].width = 22

    inventory_excel.write_report(workbook.create_sheet("颜色 SKU 汇总"), items)
    output = BytesIO()
    safe_excel.prepare(workbook).save(output)
    output.seek(0)
    return output


def _excel_text(cell: Any) -> str:
    value = cell.value
    if value is None:
        return ""
    return str(value).strip()


def _excel_quantity(cell: Any, label: str, *, signed: bool = False) -> int:
    if cell.value is None or (isinstance(cell.value, str) and not cell.value.strip()):
        raise ValueError(f"{label}不能为空")
    if cell.data_type == "f" or (isinstance(cell.value, str) and cell.value.startswith("=")):
        raise ValueError(f"{label}不能使用公式")
    value = cell.value
    if signed:
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return inventory_policy.parse_stock(value, label)
    if isinstance(value, bool):
        raise ValueError(f"{label}必须是非负整数")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{label}必须是非负整数")
    raw = str(value).strip()
    if not re.fullmatch(r"\d+", raw):
        raise ValueError(f"{label}必须是非负整数")
    if int(raw) > 2147483647:
        raise ValueError(f"{label}超出允许范围")
    return int(raw)


def parse_inventory_workbook(raw: bytes, snapshot: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if len(raw) > INVENTORY_MAX_UPLOAD_BYTES:
        raise ValueError("导入文件不能超过 10 MB")
    try:
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            total_uncompressed = sum(max(0, int(info.file_size)) for info in archive.infolist())
            if total_uncompressed > INVENTORY_MAX_UNCOMPRESSED_BYTES:
                raise ValueError("导入文件解压后体积过大")
    except zipfile.BadZipFile as exc:
        raise ValueError("请上传有效的 .xlsx 文件") from exc

    try:
        workbook = load_workbook(BytesIO(raw), read_only=True, data_only=False)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("请上传有效的 .xlsx 文件") from exc
    try:
        if not workbook.worksheets:
            raise ValueError("工作簿中没有库存数据表")
        worksheet = workbook.worksheets[0]
        if worksheet.max_row > INVENTORY_MAX_ROWS + 1:
            raise ValueError("数据行不能超过 20,000 行")
        header = [_excel_text(cell) for cell in next(worksheet.iter_rows(min_row=1, max_row=1, max_col=len(INVENTORY_HEADERS)))]
        while header and not header[-1]: header.pop()
        header_version = next((v for v, names in INVENTORY_HEADER_VERSIONS.items() if header == names), None)
        if header_version is None:
            raise ValueError("库存模板版本或列名不匹配，请使用库存页面导出的文件")

        lookup: dict[tuple[int, str], dict[str, Any]] = {}
        for item in snapshot:
            for size in item.get("sizePrices") or []:
                size_code = str(size.get("sizeCode") or "").strip()
                if size_code:
                    lookup[(int(item["id"]), size_code)] = {"item": item, "size": size}

        parsed: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        seen: set[tuple[int, str]] = set()
        for row_number, cells in enumerate(
            worksheet.iter_rows(min_row=2, max_col=len(INVENTORY_HEADERS)), start=2
        ):
            if not any(cell.value not in (None, "") for cell in cells):
                continue
            try:
                for cell in cells[:min(len(header), 18)]:
                    if cell.data_type == "f" or (isinstance(cell.value, str) and cell.value.startswith("=")):
                        raise ValueError("不支持公式，请填写固定值")
                version = _excel_text(cells[0])
                if version != header_version:
                    raise ValueError("模板版本不匹配")
                product_id_raw = _excel_text(cells[1])
                if not re.fullmatch(r"\d+", product_id_raw) or int(product_id_raw) <= 0:
                    raise ValueError("商品ID必须是正整数")
                product_id = int(product_id_raw)
                title = _excel_text(cells[2])
                sku = _excel_text(cells[3])
                color_name = _excel_text(cells[4])
                category_key = _excel_text(cells[5])
                size_code = _excel_text(cells[6])
                if not all((title, sku, category_key, size_code)):
                    raise ValueError("商品ID、标题、SKU、分类和尺码不能为空")
                key = (product_id, size_code)
                if key in seen:
                    raise ValueError("商品与尺码重复")
                seen.add(key)
                fingerprint = _excel_text(cells[11])
                if fingerprint != f"{product_id}:{size_code}":
                    raise ValueError("商品ID与尺码指纹不匹配")
                target = lookup.get(key)
                if not target:
                    raise ValueError("商品或尺码不存在")
                item = target["item"]
                actual_identity = {
                    "标题": inventory_item_title(item),
                    "SKU": str(item.get("sku") or item.get("productCode") or "").strip(),
                    "颜色": str(item.get("colorName") or "").strip(),
                    "分类": str(item.get("categoryKey") or "").strip(),
                }
                imported_identity = {"标题": title, "SKU": sku, "颜色": color_name, "分类": category_key}
                mismatches = [label for label in actual_identity if actual_identity[label] != imported_identity[label]]
                if mismatches:
                    raise ValueError("身份字段不匹配：" + ", ".join(mismatches))
                original_stock = _excel_quantity(cells[9], "原始库存", signed=True)
                original_pending = _excel_quantity(cells[10], "原始合同未送")
                stock = _excel_quantity(cells[7], "当前库存", signed=True)
                contract_pending = _excel_quantity(cells[8], "合同未送")
                size = target['size']
                inbound_fields = {"pendingInbound": size['pendingInbound'], "originalPendingInbound": size['pendingInbound'],
                                  "pendingInspection": size['pendingInspection'], "originalPendingInspection": size['pendingInspection']}
                if len(header) >= 14:
                    inbound_fields.update(pendingInbound=_excel_quantity(cells[12], "合格"), originalPendingInbound=_excel_quantity(cells[13], "原始合格"))
                if len(header) >= 16:
                    inbound_fields.update(pendingInspection=_excel_quantity(cells[14], "待验货"), originalPendingInspection=_excel_quantity(cells[15], "原始待验货"))
                if header_version == 'inventory-v8':
                    inbound_fields.update(
                        temporaryStock=_excel_quantity(cells[16], '临时库存'),
                        temporaryInbound=_excel_quantity(cells[17], '临时待入库'),
                        originalTemporaryStock=_excel_quantity(cells[25], '原始临时库存'),
                        originalTemporaryInbound=_excel_quantity(cells[26], '原始临时待入库'))
                elif len(header) >= 18:
                    inbound_fields.update(temporaryInbound=_excel_quantity(cells[16], "临时待入库"), originalTemporaryInbound=_excel_quantity(cells[17], "原始临时待入库"))
                if header_version in ('inventory-v7', 'inventory-v8') and cells[24].value not in (None, ''):
                    inbound_fields['receiptExtra'] = _excel_quantity(cells[24], '本次超收')
                parsed.append(
                    {
                        **inbound_fields,
                        "rowNumber": row_number,
                        "productId": product_id,
                        "title": title,
                        "sku": sku,
                        "colorName": color_name,
                        "categoryKey": category_key,
                        "sizeCode": size_code,
                        "stock": stock,
                        "contractPending": contract_pending,
                        "originalStock": original_stock,
                        "originalContractPending": original_pending,
                    }
                )
            except ValueError as exc:
                errors.append({"row": row_number, "message": str(exc)})
        if not parsed and not errors:
            raise ValueError("库存文件没有可处理的数据行")
        return parsed, errors
    finally:
        workbook.close()


def inventory_import_payload(raw: bytes):
    import db as inventory_db
    snapshot = list_products(include_contract_pending=True, include_inactive=True)
    parsed, errors = parse_inventory_workbook(raw, snapshot)
    current = {(int(item['id']), str(size['sizeCode'])): size for item in snapshot for size in item.get('sizePrices', [])}
    rows, changed_rows, changed_fields = [], 0, 0
    for row in parsed:
        size = current[(row['productId'], row['sizeCode'])]
        state = {**size, **{col:size[key] for key,(_,col,_) in inventory_db.IMPORT_FIELDS.items()},
                 'defective_pending':size.get('defectivePending',0)}
        changes = {}
        try:
            changes, _ = inventory_db.inventory_import_changes(row,state)
        except ValueError as exc:
            errors.append({'row':row['rowNumber'],'message':f"{row['sku']} / {row['sizeCode']}：{exc}"})
        preview = dict(row)
        if 'temporaryInbound' in row:
            preview['originalTemporaryStock'] = size['temporaryStock']
            preview['temporaryStock'] = changes.get('temporaryStock', size['temporaryStock'])
            preview['originalTemporaryInbound'] = size['temporaryInbound']
            preview['temporaryInbound'] = changes.get('temporaryInbound', size['temporaryInbound'])
        rows.append({**preview, **changes, **{k+'Changed': k in changes for k in inventory_db.IMPORT_FIELDS}})
        changed_rows += bool(changes)
        changed_fields += len(changes)
    return {'fileHash':hashlib.sha256(raw).hexdigest(), 'rows':rows, 'errors':errors,
            'summary':{'rowCount':len(parsed),'changedRowCount':changed_rows,'changedFieldCount':changed_fields,
                       'productCount':len({r['productId'] for r in parsed})}}, parsed


HOME_SECTION_KEYS = ("bestSeller", "newArrival", "specialPrice")
ADMIN_USER_ROLES = {"admin", "sales", "warehouse", "customer", "finance"}
CLOUDINARY_CLOUD_NAME = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
CLOUDINARY_API_KEY = os.environ.get("CLOUDINARY_API_KEY", "").strip()
CLOUDINARY_API_SECRET = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
CLOUDINARY_FOLDER = os.environ.get("CLOUDINARY_UPLOAD_FOLDER", "gingtto").strip() or "gingtto"


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def pick_language() -> str:
    lang = request.args.get("lang", request.headers.get("X-Lang", DEFAULT_LANG))
    return lang if lang in SUPPORTED_LANGS else DEFAULT_LANG


def localize(value: Any, lang: str) -> Any:
    if isinstance(value, dict) and SUPPORTED_LANGS & set(value.keys()):
        return value.get(lang) or value.get(DEFAULT_LANG) or next(iter(value.values()))
    if isinstance(value, list):
        return [localize(item, lang) for item in value]
    if isinstance(value, dict):
        return {key: localize(item, lang) for key, item in value.items()}
    return value


def serialize_product(product: dict[str, Any], lang: str) -> dict[str, Any]:
    product = inventory_policy.public_inventory(product)
    category_label = product.get("categoryLabel") or product.get("categoryKey", "")
    name = localize(product["name"], lang)
    summary = localize(product["summary"], lang)
    return {
        "id": product["id"],
        "slug": product["slug"],
        "sku": product["sku"],
        "productCode": product.get("productCode", ""),
        "colorGroup": product.get("colorGroup", ""),
        "colorName": product.get("colorName", ""),
        "colorHex": product.get("colorHex", ""),
        "categoryKey": product["categoryKey"],
        "categoryId": product.get("categoryId"),
        "categorySortOrder": product.get("categorySortOrder"),
        "categoryLabel": category_label,
        "price": product["price"],
        "formattedPrice": f"${product['price']}",
        "stock": product["stock"],
        "featured": bool(product.get("featured")),
        "origin": product.get("origin", ""),
        "sizes": product.get("sizes", []),
        "sizePrices": product.get("sizePrices", []),
        "image": product["image"],
        "gallery": product.get("gallery", []),
        "sizeChartImage": product.get("sizeChartImage", ""),
        "descriptionImage": product.get("descriptionImage", ""),
        "colorOptions": product.get("colorOptions", []),
        "name": name,
        "summary": summary,
        "description": localize(product["description"], lang),
        "searchText": " ".join([name, summary, category_label, product["sku"], product.get("productCode", ""), product.get("colorName", "")]).lower(),
    }

def serialize_banner(banner: dict[str, Any], lang: str) -> dict[str, Any]:
    return {
        "id": banner["id"],
        "image": banner["image"],
        "ctaPath": banner.get("ctaPath", "/shop"),
        "title": localize(banner["title"], lang),
        "subtitle": localize(banner["subtitle"], lang),
        "ctaLabel": localize(banner["ctaLabel"], lang),
    }


def sanitize_admin_user(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": user["id"],
        "name": user["name"],
        "email": user["email"],
        "role": user.get("role", "admin"),
        "permissions": module_permissions.effective(user),
        "status": user["status"],
        "createdAt": user["createdAt"],
    }


def sanitize_store_user(user: dict[str, Any], *, internal: bool = False) -> dict[str, Any]:
    return {
        "id": user["id"],
        "name": user["name"],
        **({"linkedAdminId": user.get("linkedAdminId"),
            "linkedAdminName": user.get("linkedAdminName", "")} if internal else {}),
        "companyName": user.get("companyName", ""),
        "email": user["email"],
        "status": user["status"],
        "createdAt": user["createdAt"],
    }


def redact_order_amounts_for_warehouse(order: dict[str, Any]) -> dict[str, Any]:
    """Remove financial fields before returning an order to warehouse staff."""
    sanitized = dict(order)
    for key in ("totalAmount", "goodsAmount", "shippingFee", "paymentLink", "currency", "exchangeRate"):
        sanitized.pop(key, None)
    sanitized["items"] = [
        {key: value for key, value in item.items() if key not in {"unitPrice", "totalPrice", "priceSource", "referencePriceUsd"}}
        for item in (order.get("items") or [])
    ]
    return sanitized


def extract_token() -> str:
    return security.raw_token()



def require_auth(func: F) -> F:
    return security.authenticated(func)



def require_roles(*roles: str) -> Callable[[F], F]:
    allowed_roles = {role.strip().lower() for role in roles if role.strip()}

    def decorator(func: F) -> F:
        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not module_permissions.allows_operation(g.current_user, request.path, request.method, allowed_roles):
                return jsonify({"message": "Forbidden"}), 403
            if func.__name__ in {'export_orders', 'export_orders_by_sheet', 'export_order_invoice', 'export_draft_invoice', 'contract_export_route', 'contract_batch_export_route'}:
                return func(*args, **kwargs)
            if request.path.startswith('/api/admin/') and request.method in {'POST', 'PUT', 'DELETE', 'PATCH'} and not request.path.endswith(('/uploads', '/preview')):
                return workbench.atomic_admin_call(func, args, kwargs)
            if request.method == "GET":
                return workbench.snapshot_admin_call(func, args, kwargs)
            return func(*args, **kwargs)

        return wrapper  # type: ignore[return-value]

    return decorator


def require_service_auth(func: F) -> F:
    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if request.remote_addr not in {"127.0.0.1", "::1"} or not SERVICE_TOKEN or not hmac.compare_digest(request.headers.get("X-Service-Token", ""), SERVICE_TOKEN):
            return jsonify({"message": "Unauthorized service"}), 401
        return func(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


def normalize_admin_role(raw_value: Any, default: str = "admin") -> str:
    role = str(raw_value or default).strip().lower() or default
    if role not in ADMIN_USER_ROLES:
        raise ValueError("Invalid role")
    return role


def validate_product_payload(payload: dict[str, Any]) -> str | None:
    if not str(payload.get("categoryKey", "")).strip():
        return "Missing field: categoryKey"
    if not str(payload.get("title", "")).strip():
        return "Missing field: title"

    if not str(payload.get("sizeChartImage", "")).strip():
        return "Missing field: sizeChartImage"
    if not str(payload.get("descriptionImage", "")).strip():
        return "Missing field: descriptionImage"

    sizes = [str(item).strip() for item in payload.get("sizes", []) if str(item).strip()]
    if not sizes:
        return "Missing field: sizes"


    variants = payload.get("variants")
    if variants is None:
        for field in ["productCode", "slug", "sku", "image"]:
            if not str(payload.get(field, "")).strip():
                return f"Missing field: {field}"
        size_prices = payload.get("sizePrices") or []
        if len(size_prices) != len(sizes):
            return "Missing field: sizePrices"
        for index, item in enumerate(size_prices, start=1):
            if not str(item.get("sizeCode", "")).strip() or item.get("price") in (None, "") or item.get("stock") in (None, ""):
                return f"Invalid sizePrices row at index {index}"
        return None

    if not isinstance(variants, list) or not variants:
        return "Missing field: variants"
    if not str(payload.get("familyCode", "")).strip() and not str(payload.get("colorGroup", "")).strip():
        return "Missing field: familyCode"

    for index, variant in enumerate(variants, start=1):
        if not isinstance(variant, dict):
            return f"Invalid variant at index {index}"
        if not str(variant.get("colorName", "")).strip():
            return f"Missing field: variants[{index}].colorName"
        if not str(variant.get("colorHex", "")).strip():
            return f"Missing field: variants[{index}].colorHex"
        image_urls = variant.get("imageUrls") or variant.get("gallery") or []
        if not isinstance(image_urls, list) or not image_urls or len(image_urls) > 10:
            return f"Invalid field: variants[{index}].imageUrls"
        size_prices = variant.get("sizePrices") or []
        if not isinstance(size_prices, list) or len(size_prices) != len(sizes):
            return f"Missing field: variants[{index}].sizePrices"
        for size_index, size_price in enumerate(size_prices, start=1):
            if (
                not str(size_price.get("sizeCode", "")).strip()
                or size_price.get("price") in (None, "")
                or size_price.get("stock") in (None, "")
            ):
                return f"Invalid sizePrices row at index {index}-{size_index}"
    return None


def apply_default_category(payload: dict[str, Any]) -> None:
    if str(payload.get("categoryKey", "")).strip():
        return
    categories = list_categories()
    if categories:
        payload["categoryKey"] = categories[0]["key"]

def validate_banner_payload(payload: dict[str, Any]) -> str | None:
    if not str(payload.get("image", "")).strip():
        return "Missing field: image"
    for field in ["title", "subtitle", "ctaLabel"]:
        bundle = payload.get(field, {})
        if not isinstance(bundle, dict):
            return f"Invalid field: {field}"
        for lang in ["zh", "en"]:
            if not str(bundle.get(lang, "")).strip():
                return f"Missing field: {field}.{lang}"
    return None


def validate_category_payload(payload: dict[str, Any]) -> str | None:
    key = str(payload.get("key") or payload.get("categoryKey") or "").strip().lower()
    if not key:
        return "Missing field: key"
    labels = payload.get("labels") or payload.get("name")
    if not isinstance(labels, dict):
        return "Invalid field: labels"
    for lang in ("zh", "en"):
        if not str(labels.get(lang, "")).strip():
            return f"Missing field: labels.{lang}"
    try:
        int(payload.get("sortOrder") or 0)
    except (TypeError, ValueError):
        return "Invalid field: sortOrder"
    return None


def validate_homepage_config_payload(payload: dict[str, Any]) -> str | None:
    hero_banners = payload.get("heroBanners")
    section_product_ids = payload.get("sectionProductIds")
    collection_product_ids = payload.get("collectionProductIds")
    display_category_keys = payload.get("displayCategoryKeys")

    if not isinstance(hero_banners, dict):
        return "Invalid field: heroBanners"
    if not isinstance(section_product_ids, dict):
        return "Invalid field: sectionProductIds"
    if not isinstance(collection_product_ids, dict):
        return "Invalid field: collectionProductIds"
    if not isinstance(display_category_keys, list):
        return "Invalid field: displayCategoryKeys"
    if len(display_category_keys) > 5:
        return "Display categories cannot exceed 5"

    valid_product_ids = {row["id"] for row in workbench.db._fetch_all("SELECT id FROM products WHERE is_active=TRUE")}
    valid_category_keys = {str(item["key"]) for item in list_categories()}

    for key in HOME_SECTION_KEYS:
        hero_image = str(hero_banners.get(key, "") or "").strip()
        if not hero_image:
            return f"Missing field: heroBanners.{key}"

        product_ids = section_product_ids.get(key)
        if not isinstance(product_ids, list):
            return f"Invalid field: sectionProductIds.{key}"
        if len(product_ids) > 5:
            return f"{key} home products cannot exceed 5"
        for product_id in product_ids:
            try:
                normalized_product_id = int(product_id)
            except (TypeError, ValueError):
                return f"Invalid product id for {key}"
            if normalized_product_id not in valid_product_ids:
                return f"Product not found for {key}"

        collection_ids = collection_product_ids.get(key)
        if not isinstance(collection_ids, list):
            return f"Invalid field: collectionProductIds.{key}"
        for product_id in collection_ids:
            try:
                normalized_product_id = int(product_id)
            except (TypeError, ValueError):
                return f"Invalid collection product id for {key}"
            if normalized_product_id not in valid_product_ids:
                return f"Collection product not found for {key}"

    for key in display_category_keys:
        normalized_key = str(key or "").strip().lower()
        if normalized_key not in valid_category_keys:
            return f"Category not found: {normalized_key}"

    return None


def build_homepage_payload(lang: str) -> dict[str, Any]:
    config = get_homepage_config()
    products = list_products()
    product_map = {int(item["id"]): item for item in products}
    category_map = {item["key"]: item["label"] for item in list_category_labels(lang)}

    selected_banners = []
    for key in HOME_SECTION_KEYS:
        image_url = str(config["heroBanners"].get(key, "") or "").strip()
        if not image_url:
            continue
        selected_banners.append(
            {
                "id": 0,
                "slotKey": key,
                "image": image_url,
                "ctaPath": "/shop",
                "title": "",
                "subtitle": "",
                "ctaLabel": "",
            }
        )

    sections = {}
    for key in HOME_SECTION_KEYS:
        section_items = []
        for product_id in config["sectionProductIds"].get(key, []):
            product = product_map.get(int(product_id))
            if product:
                section_items.append(serialize_product(product, lang))
        sections[key] = section_items[:5]

    categories = [
        {"key": key, "label": category_map[key]}
        for key in config["displayCategoryKeys"]
        if key in category_map
    ]

    stats = [
        {"label": {"zh": "在线 SKU", "en": "Live SKUs"}[lang], "value": str(count_products())},
        {"label": {"zh": "现货库存", "en": "Units in stock"}[lang], "value": str(count_units_in_stock())},
    ]

    return {
        "banners": selected_banners,
        "sections": sections,
        "categories": categories,
        "stats": stats,
        "featured": sections.get("bestSeller", []),
    }


def build_upload_url(filename: str) -> str:
    return f"{request.host_url.rstrip('/')}/uploads/{filename}"


def cloudinary_enabled() -> bool:
    return os.environ.get('APP_ENV') != 'test' and bool(CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET)


def build_multipart_form_data(fields: dict[str, str], file_name: str, file_bytes: bytes, content_type: str) -> tuple[bytes, str]:
    boundary = f"----CloudinaryBoundary{secrets.token_hex(12)}"
    body = bytearray()

    for key, value in fields.items():
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        body.extend(str(value).encode("utf-8"))
        body.extend(b"\r\n")

    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        f'Content-Disposition: form-data; name="file"; filename="{file_name}"\r\n'.encode("utf-8")
    )
    body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
    body.extend(file_bytes)
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("utf-8"))

    return bytes(body), boundary


def upload_file_to_cloudinary(file_storage: Any) -> str:
    if os.environ.get('APP_ENV') == 'test':
        raise RuntimeError('External uploads are disabled for isolated fixtures')
    if not cloudinary_enabled():
        raise RuntimeError("Cloudinary is not configured")

    file_name = secure_filename(file_storage.filename or "") or f"upload-{secrets.token_hex(4)}.jpg"
    content_type = file_storage.mimetype or "application/octet-stream"
    file_bytes = file_storage.read()
    file_storage.stream.seek(0)
    if not file_bytes:
        raise ValueError("Empty file")

    endpoint = f"https://api.cloudinary.com/v1_1/{CLOUDINARY_CLOUD_NAME}/image/upload"
    fields = {
        "folder": CLOUDINARY_FOLDER,
        "use_filename": "true",
        "unique_filename": "true",
        "overwrite": "false",
    }
    payload, boundary = build_multipart_form_data(fields, file_name, file_bytes, content_type)
    auth_token = b64encode(f"{CLOUDINARY_API_KEY}:{CLOUDINARY_API_SECRET}".encode("utf-8")).decode("ascii")
    request_obj = urllib_request.Request(
        endpoint,
        data=payload,
        headers={
            "Authorization": f"Basic {auth_token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )

    try:
        with urllib_request.urlopen(request_obj, timeout=60) as response:
            data = response.read().decode("utf-8")
    except urllib_error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"Cloudinary upload failed: {detail or exc.reason}") from exc
    except urllib_error.URLError as exc:
        raise RuntimeError(f"Cloudinary upload failed: {exc.reason}") from exc

    try:
        import json

        parsed = json.loads(data)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("Cloudinary upload failed: invalid response") from exc

    secure_url = str(parsed.get("secure_url", "")).strip()
    if not secure_url:
        raise RuntimeError("Cloudinary upload failed: missing secure_url")
    return secure_url


def save_file_locally(file_storage: Any) -> str:
    upload_dir = media.uploads['admin']
    upload_dir.mkdir(parents=True, exist_ok=True)
    stem = secure_filename(Path(file_storage.filename or "").stem) or "upload"
    suffix = Path(file_storage.filename or "").suffix.lower() or ".jpg"
    unique_name = f"{stem}-{secrets.token_hex(6)}{suffix}"
    file_storage.save(upload_dir / unique_name)
    return build_upload_url(unique_name)


def admin_frontend_ready() -> bool:
    return (ADMIN_FRONTEND_DIST / "index.html").exists()


@app.get("/uploads/<path:filename>")
def serve_upload(filename: str):
    if media.mode == 'legacy':
        from image_delivery import deliver_image
        return deliver_image(media.uploads['admin'], media.cache, filename, app.logger)
    row = media.legacy_alias(request.url_root.rstrip('/') + '/uploads/' + filename, '/uploads/' + filename)
    if not row:
        from flask import abort
        abort(404)
    return media.content(row['id'])


@app.post("/api/admin/uploads")
@require_auth
@require_roles("admin", "sales")
def upload_files():
    files = [f for f in request.files.getlist('files') if f.filename]
    purpose = request.form.get('purpose', 'order')
    required = {'product': 'products', 'order': 'orders', 'contract': 'contracts'}
    if purpose not in required or required[purpose] not in module_permissions.effective(g.current_user):
        return jsonify({'message':'Forbidden'}), 403
    if not 1 <= len(files) <= (10 if purpose == 'product' else 9):
        return jsonify({'message':'Invalid file count'}), 400
    try:
        app.extensions['legacy_media_uploader'] = upload_file_to_cloudinary if cloudinary_enabled() else save_file_locally
        return jsonify({'urls':[media.upload(f,purpose=purpose) for f in files]})
    except ValueError as exc:
        g.security_event = 'upload_rejected'
        return jsonify({'message':str(exc)}), 400


@app.get("/api/health")
def health() -> Any:
    return jsonify({"status": "ok", "timestamp": utc_now()})


@app.post("/api/auth/admin/login")
def admin_login() -> Any:
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({'message':'Invalid request'}), 400
    email = str(payload.get('email','')).strip().lower()
    password = str(payload.get('password','')).strip()
    return security.sign_in(email, password, sanitize_admin_user)



@app.get("/api/auth/me")
@require_auth
def auth_me() -> Any:
    return jsonify({'role':'admin','user':sanitize_admin_user(g.current_user), **security.metadata(g.current_session)})



@app.post("/api/auth/logout")
@require_auth
def logout() -> Any:
    return security.logout_response()



@app.get("/api/public/home")
def public_home() -> Any:
    lang = pick_language()
    return jsonify(build_homepage_payload(lang))


@app.get("/api/public/products")
def public_products() -> Any:
    lang = pick_language()
    category = request.args.get("category", "").strip().lower()
    keyword = request.args.get("keyword", "").strip().lower()
    items = [serialize_product(item, lang) for item in list_products()]
    if category:
        items = [item for item in items if item["categoryKey"] == category]
    if keyword:
        items = [item for item in items if keyword in item["searchText"]]
    return jsonify({"items": items, "total": len(items)})


@app.get("/api/public/products/<slug>")
def public_product_detail(slug: str) -> Any:
    lang = pick_language()
    product = get_product_by_slug(slug)
    if not product:
        return jsonify({"message": "Product not found"}), 404
    related = [
        serialize_product(item, lang)
        for item in list_products()
        if item["categoryKey"] == product["categoryKey"] and item["id"] != product["id"]
    ][:3]
    return jsonify({"product": serialize_product(product, lang), "related": related})


@app.post("/api/internal/store-users/authenticate")
@require_service_auth
def service_auth_store_user() -> Any:
    payload = request.get_json(silent=True) or {}
    email = str(payload.get("email", "")).strip().lower()
    password = str(payload.get("password", "")).strip()
    user = get_store_user_by_email(email, include_password_hash=True)
    password_ok = user is not None and check_password_hash(user["passwordHash"], password)
    if not user or user["status"] != "active" or not password_ok:
        return jsonify({"message": "Invalid email or password"}), 401
    return jsonify({"user": sanitize_store_user(user)})


@app.get("/api/internal/store-users/<int:user_id>")
@require_service_auth
def service_get_store_user(user_id: int) -> Any:
    user = get_store_user_by_id(user_id, include_password_hash=False)
    if not user or user["status"] != "active":
        return jsonify({"message": "Store user not found"}), 404
    return jsonify({"user": sanitize_store_user(user)})


@app.get("/api/internal/orders")
@require_service_auth
def service_get_orders() -> Any:
    user_id = request.args.get("userId", "").strip()
    if user_id:
        try:
            target_user_id = int(user_id)
        except ValueError:
            return jsonify({"message": "Invalid userId"}), 400
        return jsonify({"items": [sales_ownership.public_order(order) for order in list_orders(user_id=target_user_id)]})
    if 'page' in request.args:
        result = workbench.orders_page(request.args)
        result['items'] = [sales_ownership.public_order(order) for order in result['items']]
        return jsonify(result)
    return jsonify({"items": [sales_ownership.public_order(order) for order in list_orders()]})


@app.post("/api/internal/orders")
@require_service_auth
def service_create_order() -> Any:
    payload = request.get_json(silent=True) or {}
    required = ["userId", "productId", "quantity", "contactName", "phone", "shippingAddress"]
    missing = [field for field in required if not str(payload.get(field, "")).strip()]
    if missing:
        return jsonify({"message": f"Missing field: {', '.join(missing)}"}), 400
    try:
        user_id = int(payload["userId"])
        product_id = int(payload["productId"])
        quantity = int(payload["quantity"])
    except (TypeError, ValueError):
        return jsonify({"message": "Invalid order payload"}), 400
    try:
        order = create_order(
            {
                "userId": user_id,
                "productId": product_id,
                "quantity": quantity,
                "sizeCode": str(payload.get("sizeCode", "")).strip(),
                "contactName": str(payload["contactName"]).strip(),
                "phone": str(payload["phone"]).strip(),
                "country": str(payload.get("country", "")).strip(),
                "shippingAddress": str(payload["shippingAddress"]).strip(),
                "note": str(payload.get("note", "")).strip(),
                "labelImageUrls": payload.get("labelImageUrls") or payload.get("labelImageUrl") or [],
                "labelPdfUrl": str(payload.get("labelPdfUrl", "")).strip(),
            }
        )
    except ValueError as error:
        return jsonify({"message": str(error)}), 404
    except LookupError as error:
        return jsonify({"message": str(error)}), 404
    except RuntimeError as error:
        return jsonify({"message": str(error)}), 400
    return jsonify({"message": "Order submitted to admin system", "order": sales_ownership.public_order(order)}), 201


@app.get("/api/admin/dashboard")
@require_auth
@require_roles("admin", "sales")
def dashboard() -> Any:
    owner_id = sales_ownership.scope(request.args, g.current_user)
    args = {**request.args, '_ownerId': owner_id}
    view = request.args.get('view')
    if view == 'workbench':
        return jsonify(sales_ownership.personalize(workbench.dashboard(args), owner_id))
    if view == 'style-performance':
        return jsonify(sales_ownership.personalize(workbench.style_performance(args), owner_id))
    if view == 'style-detail':
        try:
            return jsonify(sales_ownership.personalize(workbench.style_detail(args), owner_id))
        except LookupError as error:
            return jsonify({'message': str(error)}), 404
    if view == 'style-size-detail':
        return jsonify(sales_ownership.personalize(workbench.style_size_detail(args), owner_id))
    hero_count = len(
        [item for item in get_homepage_config().get("heroBanners", {}).values() if str(item or "").strip()]
    )
    style = request.args.get('style', 'all')
    country = request.args.get('country', 'all')
    date_from = request.args.get('dateFrom', '')
    date_to = request.args.get('dateTo', '')
    all_orders = list_orders(order_ids=workbench.order_ids({}, owner_id=owner_id))
    filtered_orders = filter_dashboard_orders(
        all_orders,
        style=style,
        country=country,
        date_from=date_from,
        date_to=date_to,
    )
    return jsonify(
        {
            "stats": [
                {"label": "Products", "value": count_products()},
                {"label": "Hero banners", "value": hero_count},
                {"label": "Store accounts", "value": count_store_users() if owner_id is None else len({order["userId"] for order in all_orders})},
                {"label": "Admin accounts", "value": count_admin_users() if owner_id is None else 1},
                {"label": "Orders", "value": len(all_orders)},
            ],
            "filters": build_dashboard_order_filters(all_orders),
            "appliedFilters": {
                'style': str(style or 'all'),
                'country': str(country or 'all'),
                'dateFrom': str(date_from or ''),
                'dateTo': str(date_to or ''),
            },
            "trend": build_dashboard_trend(filtered_orders, date_from=date_from, date_to=date_to),
            "styleSummary": build_dashboard_style_summary(filtered_orders),
            "recentOrders": filtered_orders[:5],
        }
    )


@app.get("/api/admin/dashboard/style-performance/export")
@require_auth
@require_roles("admin", "sales")
def export_style_performance() -> Any:
    import dashboard_export
    return dashboard_export.export(request.args, g.current_user)


@app.get("/api/admin/products")
@require_auth
@require_roles("admin", "sales")
def products() -> Any:
    if 'page' in request.args:
        return jsonify(workbench.products_page(request.args))
    return jsonify({"items": list_products()})


@app.get("/api/admin/inventory")
@require_auth
@require_roles("admin", "sales", "warehouse", "customer")
def inventory_products() -> Any:
    include_contract_pending = str(g.current_user.get("role") or "").lower() != "customer"
    if request.args.get('snapshotMonth'):
        if not include_contract_pending:
            return jsonify({'message': '无权查看库存快照'}), 403
        snapshot = inventory_snapshots.read(request.args)
        if snapshot is None:
            return jsonify({'message': '该月没有库存快照，请重新选择月份'}), 404
        return jsonify(inventory_snapshots.page(snapshot, request.args))
    if 'page' in request.args or request.args.get('stock'):
        return jsonify(workbench.products_page(request.args, pending=include_contract_pending))
    return jsonify({"items": workbench.products_for_export(request.args) if include_contract_pending else list_products()})


@app.get("/api/admin/inventory/snapshots")
@require_auth
@require_roles("admin", "sales", "warehouse")
def inventory_monthly_snapshots():
    return jsonify({'months': inventory_snapshots.months()})


@app.get("/api/admin/inventory/export")
@require_auth
@require_roles("admin", "sales", "warehouse")
def export_inventory() -> Any:
    if request.args.get('snapshotMonth'):
        snapshot = inventory_snapshots.read(request.args)
        if snapshot is None:
            return jsonify({'message': '该月没有库存快照，请重新选择月份'}), 404
        file_stream = inventory_snapshots.export(snapshot)
        filename = f"inventory_snapshot_{snapshot['monthEnd']}.xlsx"
    else:
        file_stream = build_inventory_export(workbench.products_for_export(request.args))
        filename = f"inventory_export_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    return send_file(
        file_stream,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def _inventory_upload_bytes() -> bytes:
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        raise ValueError("请选择库存 .xlsx 文件")
    raw = uploaded.read(INVENTORY_MAX_UPLOAD_BYTES + 1)
    if len(raw) > INVENTORY_MAX_UPLOAD_BYTES:
        raise ValueError("导入文件不能超过 10 MB")
    return raw


@app.post("/api/admin/inventory/import/preview")
@require_auth
@require_roles("admin", "sales", "warehouse")
def preview_inventory_import() -> Any:
    try:
        raw = _inventory_upload_bytes()
        payload, rows = inventory_import_payload(raw)
    except ValueError as error:
        return jsonify({"message": str(error)}), 400
    return jsonify(payload)


@app.post("/api/admin/inventory/import/confirm")
@require_auth
@require_roles("admin", "sales", "warehouse")
def confirm_inventory_import() -> Any:
    try:
        raw = _inventory_upload_bytes()
        expected_hash = str(request.form.get("fileHash", "")).strip().lower()
        actual_hash = hashlib.sha256(raw).hexdigest()
        if not expected_hash or expected_hash != actual_hash:
            return jsonify({"message": "导入文件与预览文件不一致，请重新预览"}), 409
        workbench.db._fetch_one('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))', (actual_hash,))
        processed = workbench.db._fetch_one('SELECT result FROM inventory_import_receipts WHERE file_hash=%s', (actual_hash,))
        if processed:
            return jsonify({'message':'此文件已经导入，不会重复修改','updatedProducts':0,'updatedRows':0,'updatedFields':0,'fileHash':actual_hash,'alreadyProcessed':True})
        payload, rows = inventory_import_payload(raw)
    except ValueError as error:
        return jsonify({"message": str(error)}), 400
    if payload["errors"]:
        return jsonify({"message": "导入文件存在错误，请修正后重新预览", **payload}), 400
    try:
        result = apply_inventory_import(rows)
        workbench.db._fetch_one('INSERT INTO inventory_import_receipts(file_hash,result) VALUES(%s,%s) RETURNING file_hash',(actual_hash,workbench.Jsonb(result)))
    except ValueError as error:
        return jsonify({"message": str(error)}), 409
    return jsonify({"message": "库存导入完成", **result, "fileHash": actual_hash})


@app.put("/api/admin/inventory/<int:product_id>")
@require_auth
@require_roles("admin", "sales", "warehouse")
def update_inventory_route(product_id: int) -> Any:
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict) or not isinstance(payload.get('version'), str) or not payload['version'].strip():
        return jsonify({'code':'inventory_version_required','message':'缺少库存版本，请重新读取当前库存后保存。'}), 400
    size_stocks = payload.get("sizeStocks", {})
    stage_fields = ("contractPendingBySize", "pendingInboundBySize", "pendingInspectionBySize",
                    "temporaryStockBySize", "temporaryInboundBySize", "defectivePendingBySize")
    if not isinstance(size_stocks, dict) or not (size_stocks or any(payload.get(k) for k in stage_fields)):
        return jsonify({"message": "Missing field: sizeStocks"}), 400
    contract_pending_by_size = payload.get("contractPendingBySize")
    if contract_pending_by_size is not None and not isinstance(contract_pending_by_size, dict):
        return jsonify({"message": "contractPendingBySize must be an object"}), 400
    try:
        inbound = payload.get('pendingInboundBySize')
        if inbound is not None and not isinstance(inbound, dict):
            raise ValueError('pendingInboundBySize must be an object')
        inspection = payload.get('pendingInspectionBySize')
        if inspection is not None and not isinstance(inspection,dict): raise ValueError('待验货数量格式错误')
        temporary_stock = payload.get('temporaryStockBySize')
        if temporary_stock is not None and not isinstance(temporary_stock, dict): raise ValueError('临时库存数量格式错误')
        temporary = payload.get('temporaryInboundBySize')
        if temporary is not None and not isinstance(temporary, dict): raise ValueError('临时待入库数量格式错误')
        defective = payload.get('defectivePendingBySize')
        if defective is not None and not isinstance(defective, dict): raise ValueError('次品数量格式错误')
        extra = payload.get('receiptExtraBySize')
        if extra is not None and not isinstance(extra, dict):
            raise ValueError('本次超收数量格式错误')
        locked = workbench.db._fetch_one('SELECT updated_at::text AS version FROM products WHERE id=%s FOR UPDATE', (product_id,))
        if not locked:
            return jsonify({"message": "Product not found"}), 404
        if locked['version'] != payload['version']:
            raise workbench.Conflict('库存已被其他操作更新。当前草稿已保留，请读取最新数据并核对后保存。')
        before = get_product_by_id(product_id, include_contract_pending=True, include_inactive=True)
        product = update_product_inventory(product_id, size_stocks, contract_pending_by_size, inbound, inspection, temporary, defective, extra, temporary_stock_by_size=temporary_stock)
    except ValueError as error:
        return jsonify({"message": str(error)}), 400
    if not product:
        return jsonify({"message": "Product not found"}), 404
    workbench.record_inventory_registration(before, product)
    return jsonify({"message": "Inventory updated", "product": product})


@app.post('/api/admin/inventory/<int:product_id>/defective/return')
@require_auth
@require_roles('admin', 'sales', 'warehouse')
def return_defective_inventory_route(product_id):
    return jsonify(workbench.return_defective_inventory(product_id, request.get_json(silent=True) or {}))


@app.get('/api/admin/inventory/<int:product_id>/operations')
@require_auth
@require_roles('admin', 'sales', 'warehouse')
def inventory_operations_route(product_id):
    result = workbench.inventory_registrations_page(product_id, request.args)
    if result is None:
        return jsonify({'message': '商品不存在'}), 404
    return jsonify(result)


@app.post("/api/admin/products")
@require_auth
@require_roles("admin", "sales")
def create_product_route() -> Any:
    payload = request.get_json(silent=True) or {}
    apply_default_category(payload)
    error = validate_product_payload(payload)
    if error:
        return jsonify({"message": error}), 400
    try:
        if payload.get("variants"):
            family_code = str(payload.get("familyCode") or payload.get("colorGroup") or payload.get("productCode") or "").strip()
            for index, variant in enumerate(payload.get("variants") or [], start=1):
                variant_code = str(variant.get("productCode") or "").strip() or f"{family_code}-{index:02d}"
                variant_slug = str(variant.get("slug") or variant_code).strip()
                variant_sku = str(variant.get("sku") or variant_code).strip()
                if product_slug_exists(variant_slug):
                    return jsonify({"message": f"Product slug already exists: {variant_slug}"}), 400
                if product_sku_exists(variant_sku):
                    return jsonify({"message": f"Product SKU already exists: {variant_sku}"}), 400
                if product_code_exists(variant_code):
                    return jsonify({"message": f"Product code already exists: {variant_code}"}), 400
            product = create_products_batch(payload)
        else:
            if product_slug_exists(str(payload["slug"]).strip()):
                return jsonify({"message": "Product slug already exists"}), 400
            if product_sku_exists(str(payload["sku"]).strip()):
                return jsonify({"message": "Product SKU already exists"}), 400
            if product_code_exists(str(payload["productCode"]).strip()):
                return jsonify({"message": "Product code already exists"}), 400
            product = create_product(payload)
    except ValueError as error:
        return jsonify({"message": str(error)}), 400
    return jsonify({"message": "Product created", "product": product}), 201


@app.put("/api/admin/products/<int:product_id>")
@require_auth
@require_roles("admin", "sales")
def update_product_route(product_id: int) -> Any:
    payload = request.get_json(silent=True) or {}
    apply_default_category(payload)
    error = validate_product_payload(payload)
    if error:
        return jsonify({"message": error}), 400
    if product_slug_exists(str(payload["slug"]).strip(), exclude_id=product_id):
        return jsonify({"message": "Product slug already exists"}), 400
    if product_sku_exists(str(payload["sku"]).strip(), exclude_id=product_id):
        return jsonify({"message": "Product SKU already exists"}), 400
    if product_code_exists(str(payload["productCode"]).strip(), exclude_id=product_id):
        return jsonify({"message": "Product code already exists"}), 400
    try:
        product = update_product(product_id, payload)
    except ValueError as error:
        return jsonify({"message": str(error)}), 400
    if not product:
        return jsonify({"message": "Product not found"}), 404
    return jsonify({"message": "Product updated", "product": product})


@app.get("/api/admin/categories")
@require_auth
@require_roles("admin", "sales")
def categories() -> Any:
    items = list_categories()
    return jsonify({"items": items, "orderVersion": workbench.category_order_version(items)})


@app.put('/api/admin/categories/order')
@require_auth
@require_roles('admin', 'sales')
def reorder_categories_route():
    return jsonify(workbench.reorder_categories(request.get_json(silent=True) or {}))


@app.post("/api/admin/categories")
@require_auth
@require_roles("admin", "sales")
def create_category_route() -> Any:
    payload = request.get_json(silent=True) or {}
    error = validate_category_payload(payload)
    if error:
        return jsonify({"message": error}), 400
    key = str(payload.get("key") or payload.get("categoryKey") or "").strip().lower()
    if category_key_exists(key):
        return jsonify({"message": "Category key already exists"}), 400
    try:
        category = create_category(payload)
    except ValueError as error:
        return jsonify({"message": str(error)}), 400
    return jsonify({"message": "Category created", "category": category}), 201


@app.put("/api/admin/categories/<int:category_id>")
@require_auth
@require_roles("admin", "sales")
def update_category_route(category_id: int) -> Any:
    payload = request.get_json(silent=True) or {}
    error = validate_category_payload(payload)
    if error:
        return jsonify({"message": error}), 400
    key = str(payload.get("key") or payload.get("categoryKey") or "").strip().lower()
    if category_key_exists(key, exclude_id=category_id):
        return jsonify({"message": "Category key already exists"}), 400
    try:
        category = update_category(category_id, payload)
    except ValueError as error:
        return jsonify({"message": str(error)}), 400
    if not category:
        return jsonify({"message": "Category not found"}), 404
    return jsonify({"message": "Category updated", "category": category})


@app.delete("/api/admin/categories/<int:category_id>")
@require_auth
@require_roles("admin", "sales")
def delete_category_route(category_id: int) -> Any:
    try:
        deleted = delete_category(category_id)
    except ValueError as error:
        return jsonify({"message": str(error)}), 400
    if not deleted:
        return jsonify({"message": "Category not found"}), 404
    return jsonify({"message": "Category deleted"})


@app.delete("/api/admin/products/<int:product_id>")
@require_auth
@require_roles("admin", "sales")
def delete_product_route(product_id: int) -> Any:
    result = delete_product(product_id)
    if not result:
        return jsonify({"message": "Product not found"}), 404
    if result.get("action") == "hidden":
        return jsonify(
            {
                "message": "Product has related orders, so it was hidden instead of deleted",
                "action": "hidden",
            }
        )
    return jsonify({"message": "Product deleted", "action": "deleted"})


@app.post("/api/admin/products/<int:product_id>/restore")
@require_auth
@require_roles("admin", "sales")
def restore_product_route(product_id: int) -> Any:
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload.get("version"), str) or not payload["version"]:
        return jsonify({"message": "请刷新商品列表后再恢复"}), 400
    if not restore_product(product_id):
        return jsonify({"message": "商品不存在或已删除"}), 404
    return jsonify({"message": "商品已恢复", "action": "restored"})


@app.get("/api/admin/banners")
@require_auth
@require_roles("admin", "sales")
def banners() -> Any:
    return jsonify({"items": list_banners()})


@app.post("/api/admin/banners")
@require_auth
@require_roles("admin", "sales")
def create_banner_route() -> Any:
    payload = request.get_json(silent=True) or {}
    error = validate_banner_payload(payload)
    if error:
        return jsonify({"message": error}), 400
    banner = create_banner(payload)
    return jsonify({"message": "Banner created", "banner": banner}), 201


@app.put("/api/admin/banners/<int:banner_id>")
@require_auth
@require_roles("admin", "sales")
def update_banner_route(banner_id: int) -> Any:
    payload = request.get_json(silent=True) or {}
    error = validate_banner_payload(payload)
    if error:
        return jsonify({"message": error}), 400
    banner = update_banner(banner_id, payload)
    if not banner:
        return jsonify({"message": "Banner not found"}), 404
    return jsonify({"message": "Banner updated", "banner": banner})


@app.delete("/api/admin/banners/<int:banner_id>")
@require_auth
@require_roles("admin", "sales")
def delete_banner_route(banner_id: int) -> Any:
    if not delete_banner(banner_id):
        return jsonify({"message": "Banner not found"}), 404
    return jsonify({"message": "Banner deleted"})


@app.get('/api/admin/presale')
@require_auth
@require_roles('admin', 'sales')
def presale_config_route():
    return jsonify({'config': presale.get_config(), 'items': presale.catalog()})


@app.put('/api/admin/presale')
@require_auth
@require_roles('admin', 'sales')
def presale_save_route():
    return jsonify({'config': presale.save_config(request.get_json(silent=True)), 'message': '预售配置已保存'})


@app.get("/api/admin/activity-config")
@app.get("/api/admin/home-config")
@require_auth
@require_roles("admin", "sales")
def get_home_config_route() -> Any:
    return jsonify({"config": {**get_homepage_config(), "version": workbench.version("homepage_configs", 1)}})


@app.put("/api/admin/activity-config")
@app.put("/api/admin/home-config")
@require_auth
@require_roles("admin", "sales")
def update_home_config_route() -> Any:
    return jsonify({'message': '旧商城配置已停用，请使用预售管理', 'code': 'module_retired'}), 410


@app.get("/api/admin/store-users")
@require_auth
@require_roles("admin")
def store_users() -> Any:
    if 'page' in request.args:
        return jsonify(workbench.users_page(request.args))
    return jsonify({"items": [sanitize_store_user(item, internal=True) for item in list_store_users(include_password_hash=False)]})


@app.post("/api/admin/store-users")
@require_auth
@require_roles("admin")
def create_store_user_route() -> Any:
    payload = request.get_json(silent=True) or {}
    if payload.get('password'):
        try:
            security_core.validate_password(str(payload['password']).strip())
        except ValueError as exc:
            return jsonify({'message':str(exc),'code':'weak_password'}), 400
    required = ["name", "email", "password"]
    missing = [field for field in required if not str(payload.get(field, "")).strip()]
    if missing:
        return jsonify({"message": f"Missing field: {', '.join(missing)}"}), 400
    email = str(payload["email"]).strip().lower()
    if get_store_user_by_email(email, include_password_hash=False):
        return jsonify({"message": "Store account email already exists"}), 400
    user = create_store_user(
        {
            "name": str(payload["name"]).strip(),
            "companyName": str(payload.get("companyName", "")).strip(),
            "email": email,
            "passwordHash": generate_password_hash(str(payload["password"]).strip(), method=PASSWORD_HASH_METHOD),
            "status": str(payload.get("status", "active")).strip() or "active",
        }
    )
    if 'linkedAdminId' in payload:
        sales_ownership.link_account(user['id'], payload['linkedAdminId'])
        user = get_store_user_by_id(user['id'], include_password_hash=False)
    return jsonify({"message": "Store account created", "user": sanitize_store_user(user, internal=True)}), 201


@app.put("/api/admin/store-users/<int:user_id>")
@require_auth
@require_roles("admin")
def update_store_user_route(user_id: int) -> Any:
    payload = request.get_json(silent=True) or {}
    if payload.get('password'):
        try:
            security_core.validate_password(str(payload['password']).strip())
        except ValueError as exc:
            return jsonify({'message':str(exc),'code':'weak_password'}), 400
    user = get_store_user_by_id(user_id, include_password_hash=True)
    if not user:
        return jsonify({"message": "Store account not found"}), 404
    email = str(payload.get("email", user["email"])).strip().lower()
    existing = get_store_user_by_email(email, include_password_hash=False)
    if existing and existing["id"] != user_id:
        return jsonify({"message": "Store account email already exists"}), 400
    updated = update_store_user(
        user_id,
        {
            "name": str(payload.get("name", user["name"])).strip(),
            "companyName": str(payload.get("companyName", user.get("companyName", ""))).strip(),
            "email": email,
            "status": str(payload.get("status", user["status"])).strip() or user["status"],
            "passwordHash": generate_password_hash(str(payload["password"]).strip(), method=PASSWORD_HASH_METHOD)
            if str(payload.get("password", "")).strip()
            else None,
        },
    )
    if 'linkedAdminId' in payload:
        sales_ownership.link_account(user_id, payload['linkedAdminId'])
        updated = get_store_user_by_id(user_id, include_password_hash=False)
    return jsonify({"message": "Store account updated", "user": sanitize_store_user(updated, internal=True)})  # type: ignore[arg-type]


@app.delete("/api/admin/store-users/<int:user_id>")
@require_auth
@require_roles("admin")
def delete_store_user_route(user_id: int) -> Any:
    try:
        deleted = delete_store_user(user_id)
    except ForeignKeyViolation:
        return jsonify({"message": "Store account has related orders and cannot be deleted"}), 400
    if not deleted:
        return jsonify({"message": "Store account not found"}), 404
    return jsonify({"message": "Store account deleted"})


@app.get("/api/admin/admin-users")
@require_auth
@require_roles("admin")
def admin_users() -> Any:
    if 'page' in request.args:
        return jsonify(workbench.users_page(request.args, admin=True))
    return jsonify({"items": [sanitize_admin_user(item) for item in list_admin_users(include_password_hash=False)]})


@app.post("/api/admin/admin-users")
@require_auth
@require_roles("admin")
def create_admin_user_route() -> Any:
    payload = request.get_json(silent=True) or {}
    if payload.get('password'):
        try:
            security_core.validate_password(str(payload['password']).strip())
        except ValueError as exc:
            return jsonify({'message':str(exc),'code':'weak_password'}), 400
    required = ["name", "email", "password"]
    missing = [field for field in required if not str(payload.get(field, "")).strip()]
    if missing:
        return jsonify({"message": f"Missing field: {', '.join(missing)}"}), 400
    email = str(payload["email"]).strip().lower()
    if get_admin_user_by_email(email, include_password_hash=False):
        return jsonify({"message": "Admin account email already exists"}), 400
    try:
        role = normalize_admin_role(payload.get("role"), default="sales")
        permissions = module_permissions.validate(payload.get("permissions", module_permissions.DEFAULTS[role]), role)
    except ValueError as error:
        return jsonify({"message": str(error)}), 400
    user = create_admin_user(
        {
            "name": str(payload["name"]).strip(),
            "email": email,
            "passwordHash": generate_password_hash(str(payload["password"]).strip(), method=PASSWORD_HASH_METHOD),
            "role": role,
            "permissions": permissions,
            "status": str(payload.get("status", "active")).strip() or "active",
        }
    )
    return jsonify({"message": "Admin account created", "user": sanitize_admin_user(user)}), 201


@app.put("/api/admin/admin-users/<int:user_id>")
@require_auth
@require_roles("admin")
def update_admin_user_route(user_id: int) -> Any:
    user = get_admin_user_by_id(user_id, include_password_hash=True)
    if not user:
        return jsonify({"message": "Admin account not found"}), 404
    payload = request.get_json(silent=True) or {}
    if payload.get('password'):
        try:
            security_core.validate_password(str(payload['password']).strip())
        except ValueError as exc:
            return jsonify({'message':str(exc),'code':'weak_password'}), 400
    email = str(payload.get("email", user["email"])).strip().lower()
    existing = get_admin_user_by_email(email, include_password_hash=False)
    if existing and existing["id"] != user_id:
        return jsonify({"message": "Admin account email already exists"}), 400

    try:
        next_role = normalize_admin_role(payload.get("role", user.get("role", "admin")))
        selected = payload.get("permissions", user["permissions"] if next_role == user.get("role") else module_permissions.DEFAULTS[next_role])
        permissions = module_permissions.validate(selected, next_role)
    except ValueError as error:
        return jsonify({"message": str(error)}), 400
    next_status = str(payload.get("status", user["status"])).strip() or user["status"]
    if (
        user["status"] == "active"
        and user.get("role", "admin") == "admin"
        and (next_status != "active" or next_role != "admin")
        and count_active_admin_users("admin") <= 1
    ):
        return jsonify({"message": "At least one active administrator is required"}), 400
    if user_id == g.current_user["id"] and next_status != "active":
        return jsonify({"message": "You cannot disable the current signed-in admin"}), 400

    candidate = {**user, "role": next_role, "status": next_status, "permissions": permissions}
    if module_permissions.can_administer(user) and not module_permissions.can_administer(candidate):
        if not any(u["id"] != user_id and module_permissions.can_administer(u) for u in list_admin_users(include_password_hash=False)):
            return jsonify({"message": "至少保留一名启用且拥有后台账号权限的管理员"}), 400

    if next_role != user.get('role') and workbench.db._fetch_one('SELECT 1 FROM orders WHERE owner_admin_id=%s UNION ALL SELECT 1 FROM store_users WHERE linked_admin_user_id=%s LIMIT 1',(user_id,user_id)):
        raise ValueError('该账号存在订单归属或商城关联，请保留业务员角色；离职可停用账号')
    updated = update_admin_user(
        user_id,
        {
            "name": str(payload.get("name", user["name"])).strip(),
            "email": email,
            "role": next_role,
            "permissions": permissions,
            "status": next_status,
            "passwordHash": generate_password_hash(str(payload["password"]).strip(), method=PASSWORD_HASH_METHOD)
            if str(payload.get("password", "")).strip()
            else None,
        },
    )
    if next_status != "active":
        delete_admin_sessions_for_user(user_id)
    return jsonify({"message": "Admin account updated", "user": sanitize_admin_user(updated)})  # type: ignore[arg-type]


@app.delete("/api/admin/admin-users/<int:user_id>")
@require_auth
@require_roles("admin")
def delete_admin_user_route(user_id: int) -> Any:
    user = get_admin_user_by_id(user_id, include_password_hash=False)
    if not user:
        return jsonify({"message": "Admin account not found"}), 404
    if user_id == g.current_user["id"]:
        return jsonify({"message": "You cannot delete the current signed-in admin"}), 400
    if user["status"] == "active" and user.get("role", "admin") == "admin" and count_active_admin_users("admin") <= 1:
        return jsonify({"message": "At least one active administrator is required"}), 400
    if module_permissions.can_administer(user) and not any(u["id"] != user_id and module_permissions.can_administer(u) for u in list_admin_users(include_password_hash=False)):
        return jsonify({"message": "至少保留一名启用且拥有后台账号权限的管理员"}), 400
    delete_admin_sessions_for_user(user_id)
    if workbench.db._fetch_one('SELECT 1 FROM orders WHERE owner_admin_id=%s UNION ALL SELECT 1 FROM store_users WHERE linked_admin_user_id=%s LIMIT 1',(user_id,user_id)):
        raise ValueError('该账号存在订单归属或商城关联，请停用账号以保留历史业绩')
    if not delete_admin_user(user_id):
        return jsonify({"message": "Admin account not found"}), 404
    return jsonify({"message": "Admin account deleted"})


@app.get("/api/admin/orders")
@require_auth
@require_roles("admin", "sales", "warehouse")
def orders() -> Any:
    owner_id = sales_ownership.scope(request.args, g.current_user)
    if 'page' in request.args:
        result = workbench.orders_page(request.args, owner_id=owner_id)
    else:
        result = {"items": list_orders(order_ids=workbench.order_ids(request.args, owner_id=owner_id))}
    if g.current_user.get("role") == "warehouse":
        result["items"] = [redact_order_amounts_for_warehouse(item) for item in result["items"]]
    return jsonify(result)


def load_export_orders(time_range, selected_order_ids, include_images):
    def load():
        owner = sales_ownership.scope(request.args, g.current_user)
        result = list_orders(order_ids=workbench.order_ids(request.args, owner_id=owner), include_weight=True)
        if request.args.get('view') != 'workbench':
            result = filter_orders(result, time_range=time_range)
        if selected_order_ids:
            result = [order for order in result if int(order['id']) in selected_order_ids]
        if g.current_user.get('role') == 'warehouse':
            result = [redact_order_amounts_for_warehouse(order) for order in result]
        if include_images:
            prepare_export_images(result)
        return result
    return order_export_service.snapshot(load)


from export_image_cache import ExportImageError


@app.errorhandler(ExportImageError)
@app.errorhandler(order_export_process.ImageUnavailable)
def export_image_unavailable(error):
    g.security_export_image_failure = True
    return jsonify({'code': 'export_image_unavailable', 'message': '图片读取失败，请重试导出。'}), 502


@app.errorhandler(order_export_process.ExportTimeout)
def export_timeout(error):
    g.security_export_timeout = True
    return jsonify({'code': 'export_timeout', 'message': '导出超时，请减少订单数量后重试。',
                    **error.progress}), 504


@app.route("/api/admin/orders/export", methods=["GET", "POST"])
@require_auth
@require_roles("admin", "sales", "warehouse")
def export_orders() -> Any:
    if g.current_user.get('role') == 'warehouse' and request.method != 'POST':
        return jsonify({'code': 'warehouse_export_requires_post', 'message': '请使用订单页面的导出按钮进行仓库打单'}), 405, {'Allow': 'POST'}
    time_range = str(request.args.get("timeRange", "all")).strip() or "all"
    include_images = parse_bool(request.args.get("includeImages", "1"))
    order_ids_raw = str(request.args.get("orderIds", "")).strip()
    selected_order_ids = {
        int(item)
        for item in order_ids_raw.split(",")
        if str(item).strip().isdigit()
    }
    orders = load_export_orders(time_range, selected_order_ids, include_images)
    with export_resources.stage('workbook'):
        file_stream = order_export_process.build('combined', orders, include_images=include_images)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    import order_export_results
    return order_export_results.deliver(file_stream, orders, f"orders_export_{timestamp}.xlsx",
                                        'export' if request.method == 'POST' else None)


@app.route("/api/admin/orders/export-by-sheet", methods=["GET", "POST"])
@require_auth
@require_roles("admin", "sales", "warehouse")
def export_orders_by_sheet() -> Any:
    if g.current_user.get('role') == 'warehouse' and request.method != 'POST':
        return jsonify({'code': 'warehouse_export_requires_post', 'message': '请使用订单页面的导出按钮进行仓库打单'}), 405, {'Allow': 'POST'}
    time_range = str(request.args.get("timeRange", "all")).strip() or "all"
    include_images = parse_bool(request.args.get("includeImages", "1"))
    order_ids_raw = str(request.args.get("orderIds", "")).strip()
    selected_order_ids = {
        int(item)
        for item in order_ids_raw.split(",")
        if str(item).strip().isdigit()
    }
    orders = load_export_orders(time_range, selected_order_ids, include_images)
    with export_resources.stage('workbook'):
        file_stream = order_export_process.build('split', orders, include_images=include_images)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    import order_export_results
    return order_export_results.deliver(file_stream, orders, f"orders_by_sheet_{timestamp}.xlsx",
                                        'export-by-sheet' if request.method == 'POST' else None)


@app.get("/api/admin/orders/<int:order_id>/invoice")
@require_auth
@require_roles("admin", "sales")
def export_order_invoice(order_id: int) -> Any:
    def load():
        sales_ownership.assert_access(order_id)
        value = get_order_by_id(order_id, include_weight=True)
        if value:
            prepare_export_images([value])
        return value
    order = order_export_service.snapshot(load)
    if not order:
        return jsonify({"message": "Order not found"}), 404
    try:
        with export_resources.stage('workbook'):
            file_stream = order_export_process.build('invoice', [order])
    except order_export_process.InvoiceInvalid as error:
        return jsonify({"message": str(error)}), 400
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    order_no = secure_filename(str(order.get("orderNo") or order_id)) or f"order_{order_id}"
    import order_export_results
    return order_export_results.deliver(file_stream, [order], f"proforma_{order_no}_{timestamp}.xlsx")


@app.get('/api/admin/orders/export-results/<ticket>')
@require_auth
def order_export_result_status(ticket):
    import order_export_results
    return order_export_results.status(ticket)


@app.get('/api/admin/orders/export-results/<ticket>/download')
@require_auth
def order_export_result_download(ticket):
    import order_export_results
    return order_export_results.status(ticket, download=True)


def admin_order_snapshot(order_id):
    """Canonical detail response: totals, current weight/stock and edit version."""
    item = get_order_by_id(order_id, include_weight=True, include_stock=True)
    if not item:
        return None
    item['version'] = workbench.version('orders', order_id)
    item['goodsAmount'] = round(sum(float(row['totalPrice']) for row in item['items']), 2)
    return redact_order_amounts_for_warehouse(item) if g.current_user.get('role') == 'warehouse' else item


@app.put("/api/admin/orders/<int:order_id>")
@require_auth
@require_roles("admin", "sales", "warehouse")
def update_order_route(order_id: int) -> Any:
    payload = request.get_json(silent=True) or {}
    if "cancelNote" in payload and not payload.get("version"):
        return jsonify({"message": "请读取最新订单后提交取消备注"}), 400
    if "cancelNote" in payload and set(payload) <= {"cancelNote", "version"}:
        order = workbench.db.update_order_cancel_note(order_id, payload["cancelNote"])
        if not order:
            return jsonify({"message": "Order not found"}), 404
        order = admin_order_snapshot(order_id)
        return jsonify({"message": "取消备注已保存", "order": order})
    current = workbench.db._fetch_one(
        "SELECT shipping_fee,payment_link,tracking_no FROM orders WHERE id=%s FOR UPDATE", (order_id,)
    )
    if not current:
        return jsonify({"message": "Order not found"}), 404
    status = str(payload.get("status", "")).strip()
    tracking_no = str(payload.get("trackingNo", current["tracking_no"] or "")).strip()
    payment_link = str(payload.get("paymentLink", current["payment_link"] or "")).strip()
    from order_management import amount
    shipping_fee = amount(payload.get("shippingFee", current["shipping_fee"]), "运费")
    if g.current_user.get("role") == "warehouse":
        shipping_fee = current["shipping_fee"]
        payment_link = current["payment_link"] or ""
    if not status:
        return jsonify({"message": "Missing status"}), 400
    if status not in ORDER_STATUSES:
        return jsonify({"message": "Invalid status"}), 400
    if status == "shipped" and not tracking_no:
        return jsonify({"message": "Missing trackingNo"}), 400
    order = update_order_status(order_id, status, tracking_no, payment_link, shipping_fee,
                                cancel_note=payload.get("cancelNote", order_cancellation.MISSING))
    if not order:
        return jsonify({"message": "Order not found"}), 404
    order = admin_order_snapshot(order_id)
    return jsonify({"message": "Order updated", "order": order})


@app.delete("/api/admin/orders")
@require_auth
@require_roles("admin")
def delete_orders_route() -> Any:
    payload = request.get_json(silent=True) or {}
    raw_order_ids = payload.get("orderIds") or []
    if not isinstance(raw_order_ids, list):
        return jsonify({"message": "orderIds must be a list"}), 400

    order_ids: list[int] = []
    for item in raw_order_ids:
        try:
            order_id = int(item)
        except (TypeError, ValueError):
            continue
        if order_id > 0:
            order_ids.append(order_id)

    if not order_ids:
        return jsonify({"message": "Missing orderIds"}), 400

    result = delete_orders(order_ids)
    if not result["deletedCount"]:
        return jsonify({"message": "Order not found"}), 404
    return jsonify(
        {
            "message": "Orders deleted",
            "deletedCount": result["deletedCount"],
            "deletedIds": result["deletedIds"],
        }
    )


@app.get("/favicon.svg")
def serve_admin_favicon() -> Any:
    if admin_frontend_ready():
        favicon_path = ADMIN_FRONTEND_DIST / "favicon.svg"
        if favicon_path.exists():
            return send_from_directory(ADMIN_FRONTEND_DIST, "favicon.svg")
    return jsonify({"message": "Not found"}), 404


@app.get("/assets/<path:filename>")
def serve_admin_assets(filename: str) -> Any:
    if admin_frontend_ready():
        assets_dir = ADMIN_FRONTEND_DIST / "assets"
        file_path = assets_dir / filename
        if file_path.exists():
            return send_from_directory(assets_dir, filename)
    return jsonify({"message": "Not found"}), 404


@app.get("/")
def serve_admin_index() -> Any:
    if admin_frontend_ready():
        return send_from_directory(ADMIN_FRONTEND_DIST, "index.html")
    return jsonify({"message": "Admin frontend build not found"}), 404


@app.get("/<path:path>")
def serve_admin_spa(path: str) -> Any:
    if path.startswith("api/") or path.startswith("uploads/"):
        return jsonify({"message": "Not found"}), 404
    if admin_frontend_ready():
        target = ADMIN_FRONTEND_DIST / path
        if target.exists() and target.is_file():
            return send_from_directory(ADMIN_FRONTEND_DIST, path)
        return send_from_directory(ADMIN_FRONTEND_DIST, "index.html")
    return jsonify({"message": "Admin frontend build not found"}), 404


@app.get('/api/admin/orders/pricing-settings')
@require_auth
@require_roles('admin', 'sales')
def order_pricing_settings():
    import order_pricing
    return jsonify(order_pricing.settings(workbench.db))


@app.get('/api/admin/orders/customers')
@require_auth
@require_roles('admin', 'sales')
def order_customer_options():
    page, size = workbench.paging(request.args)
    keyword = '%' + request.args.get('keyword', '').strip() + '%'
    params = (keyword,)
    where = "status='active' AND concat_ws(' ',name,company_name,email) ILIKE %s"
    total = workbench.db._fetch_one('SELECT COUNT(*) AS total FROM store_users WHERE '+where, params)['total']
    rows = workbench.db._fetch_all('SELECT id,name,email,company_name AS "companyName" FROM store_users WHERE '+where+' ORDER BY id DESC LIMIT %s OFFSET %s', (*params,size,(page-1)*size))
    return jsonify({'items':rows,'total':total,'page':page,'pageSize':size})


@app.post('/api/admin/orders/weights/preview')
@require_auth
@require_roles('admin', 'sales')
def order_weight_preview_route():
    try:
        return jsonify(workbench.order_weight_preview(request.get_json(silent=True)))
    except ValueError as error:
        return jsonify({'message': str(error)}), 400


@app.post('/api/admin/orders')
@require_auth
@require_roles('admin', 'sales')
def create_admin_order():
    from order_management import save_order
    result = save_order(request.get_json(silent=True) or {})
    result['order'] = admin_order_snapshot(result['order']['id'])
    return jsonify(result)


@app.get('/api/admin/orders/<int:order_id>/reorder-draft')
@require_auth
@require_roles('admin', 'sales')
def reorder_draft_route(order_id):
    import order_reorder
    return jsonify(order_reorder.draft(order_id))


@app.route('/api/admin/orders/<int:order_id>/cancellation-requests', methods=['GET','POST'])
@require_auth
@require_roles('admin','sales','warehouse','finance')
def order_cancellation_requests_route(order_id):
    import order_cancel_policy as policy
    sales_ownership.assert_access(order_id)
    if request.method=='GET':
        return jsonify({'items':policy.history(db,order_id)})
    item=policy.submit(db,order_id,g.current_user,'admin',request.get_json(silent=True) or {})
    return jsonify({'item':item,'order':admin_order_snapshot(order_id)})


@app.get('/api/admin/orders/cancellation-requests')
@require_auth
@require_roles('admin','sales','warehouse','finance')
def order_cancellation_review_list():
    if not module_permissions.can_approve_cancellation(g.current_user):
        return jsonify({'message':'没有取消审批权限'}),403
    import order_cancel_policy as policy
    return jsonify(policy.listing(db,request.args))


@app.get('/api/admin/orders/cancellation-requests/<int:request_id>')
@require_auth
@require_roles('admin','sales','warehouse','finance')
def order_cancellation_review_detail(request_id):
    if not module_permissions.can_approve_cancellation(g.current_user):
        return jsonify({'message':'没有取消审批权限'}),403
    import order_cancel_policy as policy
    row=db._fetch_one('SELECT * FROM order_cancellation_requests WHERE id=%s',(request_id,))
    if not row: return jsonify({'message':'申请不存在'}),404
    return jsonify({'item':policy.serialize(row),'order':admin_order_snapshot(row['order_id']) if row['order_id'] else None})


@app.post('/api/admin/orders/cancellation-requests/<int:request_id>/<decision>')
@require_auth
@require_roles('admin','sales','warehouse','finance')
def order_cancellation_decision(request_id,decision):
    import order_cancel_policy as policy
    actions={'approve':'approved','reject':'rejected','withdraw':'withdrawn'}
    if decision not in actions: return jsonify({'message':'操作不存在'}),404
    if decision!='withdraw' and not module_permissions.can_approve_cancellation(g.current_user):
        return jsonify({'message':'没有取消审批权限'}),403
    def cancel(order,row):
        db.update_order_status(order['id'],'cancelled',order.get('tracking_no') or '',
            order.get('payment_link') or '',order['shipping_fee'],cancel_note=row['reason'],approved_request_id=row['id'])
    item=policy.decide(db,request_id,g.current_user,'admin',request.get_json(silent=True) or {},actions[decision],apply_cancel=cancel)
    return jsonify({'item':item})


@app.get('/api/admin/orders/drafts/<int:draft_id>/invoice')
@require_auth
@require_roles('admin','sales')
def export_draft_invoice(draft_id):
    import order_drafts
    def load():
        value=order_drafts.invoice_snapshot(draft_id,request.args.get('version'))
        prepare_export_images([value])
        return value
    draft=order_export_service.snapshot(load)
    try:
        with export_resources.stage('workbook'):
            stream=order_export_process.build('draft_invoice',[draft])
    except order_export_process.InvoiceInvalid as error:
        return jsonify({'message':str(error)}),400
    import order_export_results
    return order_export_results.deliver(stream,[],f'订单草稿详情-DRAFT-{draft_id}.xlsx',draft=draft)


@app.get('/api/admin/orders/drafts')
@require_auth
@require_roles('admin', 'sales')
def order_draft_list():
    import order_drafts
    try:
        return jsonify(order_drafts.listing(request.args))
    except ValueError as exc:
        return jsonify({'message': str(exc)}), 400


@app.get('/api/admin/orders/drafts/<int:draft_id>')
@require_auth
@require_roles('admin', 'sales')
def order_draft_detail(draft_id):
    import order_drafts
    try:
        return jsonify(order_drafts.detail(draft_id))
    except workbench.Conflict as exc:
        return jsonify({'message': str(exc), 'code': 'version_conflict'}), 409


@app.post('/api/admin/orders/drafts')
@app.put('/api/admin/orders/drafts/<int:draft_id>')
@require_auth
@require_roles('admin', 'sales')
def order_draft_save(draft_id=None):
    import order_drafts
    return jsonify(order_drafts.save(request.get_json(silent=True) or {}, draft_id))


@app.delete('/api/admin/orders/drafts/<int:draft_id>')
@require_auth
@require_roles('admin', 'sales')
def order_draft_delete(draft_id):
    import order_drafts
    return jsonify(order_drafts.delete(draft_id, request.get_json(silent=True) or {}))


@app.put('/api/admin/orders/<int:order_id>/details')
@require_auth
@require_roles('admin', 'sales')
def edit_admin_order(order_id):
    from order_management import save_order
    result = save_order(request.get_json(silent=True) or {}, order_id)
    result['order'] = admin_order_snapshot(order_id)
    return jsonify(result)


@app.get('/api/admin/orders/templates')
@require_auth
@require_roles('admin', 'sales')
def customer_template_list():
    import customer_templates
    return jsonify(customer_templates.listing(request.args))


@app.get('/api/admin/orders/templates/<int:template_id>')
@require_auth
@require_roles('admin', 'sales')
def customer_template_detail(template_id):
    import customer_templates
    item = customer_templates.detail(template_id)
    return (jsonify({'template': item}) if item else
            (jsonify({'message': '客户模板不存在'}), 404))


@app.post('/api/admin/orders/templates')
@require_auth
@require_roles('admin', 'sales')
def customer_template_create():
    import customer_templates
    return jsonify({'template': customer_templates.save(request.get_json(silent=True) or {})})


@app.put('/api/admin/orders/templates/<int:template_id>')
@require_auth
@require_roles('admin', 'sales')
def customer_template_update(template_id):
    import customer_templates
    return jsonify({'template': customer_templates.save(request.get_json(silent=True) or {}, template_id)})


@app.delete('/api/admin/orders/templates/<int:template_id>')
@require_auth
@require_roles('admin', 'sales')
def customer_template_delete(template_id):
    import customer_templates
    customer_templates.delete(template_id, request.get_json(silent=True) or {})
    return jsonify({'ok': True})


@app.post('/api/admin/orders/templates/attachments')
@require_auth
@require_roles('admin', 'sales')
def customer_template_pdf_upload():
    file = request.files.get('files') or request.files.get('file')
    if not file or Path(file.filename or '').suffix.lower() != '.pdf':
        return jsonify({'message':'Select one PDF file'}), 400
    try:
        return jsonify({'urls':[media.upload(file,purpose='order')]})
    except ValueError as exc:
        g.security_event='upload_rejected'
        return jsonify({'message':str(exc)}),400


@app.get('/api/admin/catalog-options')
@require_auth
@require_roles('admin','sales','warehouse','customer')
def catalog_options_route():
    with db.get_connection() as conn, conn.cursor() as cur:
        on_payment = inventory_policy.order_stock_on_payment_enabled(cur)
    return jsonify({'items': [{'key': c['key'], 'labels': c['labels']} for c in list_categories()],
                    'stockOnPaymentEnabled': on_payment})


@app.post('/api/admin/inventory/<int:product_id>/receive')
@require_auth
@require_roles('admin','sales','warehouse')
def receive_inventory_route(product_id):
    return jsonify(workbench.receive_inventory(product_id, request.get_json() or {}))


@app.get('/api/admin/inventory/batch/preview')
@require_auth
@require_roles('admin', 'sales', 'warehouse')
def inventory_batch_preview_route():
    return jsonify(workbench.inventory_batch_preview(request.args))


@app.post('/api/admin/inventory/batch/receive')
@app.post('/api/admin/inventory/batch/temporary/receive')
@app.post('/api/admin/inventory/batch/defective/return')
@require_auth
@require_roles('admin', 'sales', 'warehouse')
def inventory_batch_operation_route():
    source = 'defective' if request.path.endswith('/defective/return') else 'temporary' if request.path.endswith('/temporary/receive') else 'normal'
    return jsonify(workbench.process_inventory_batch(request.get_json(silent=True) or {}, source=source))


@app.post('/api/admin/inventory/<int:product_id>/temporary/receive')
@require_auth
@require_roles('admin','sales','warehouse')
def receive_temporary_inventory_route(product_id):
    return jsonify(workbench.receive_inventory(product_id, request.get_json() or {}, source='temporary'))


@app.errorhandler(workbench.Conflict)
def handle_order_version_conflict(error):
    return jsonify({'message':str(error),'code':'version_conflict'}),409


@app.errorhandler(ValueError)
def invalid_workbench_input(error):
    return jsonify({"message": str(error)}), 400


@app.get('/api/admin/products/<int:product_id>')
@require_auth
@require_roles('admin', 'sales')
def product_detail_route(product_id):
    item = workbench.product_detail(product_id, include_weight=True)
    return (jsonify({'product': item}) if item else (jsonify({'message': '商品不存在'}), 404))


@app.get('/api/admin/products/<int:product_id>/family')
@require_auth
@require_roles('admin', 'sales')
def product_family_route(product_id):
    item = workbench.product_detail(product_id, include_weight=True)
    if not item:
        return jsonify({'message': '商品不存在'}), 404
    ids = workbench.db._fetch_all("SELECT p.id FROM products p JOIN product_categories pc ON pc.id=p.category_id WHERE p.is_active=TRUE AND (p.id=%s OR (p.color_group<>'' AND p.color_group=%s)) ORDER BY pc.sort_order,pc.id,p.id", (product_id, item['colorGroup']))
    return jsonify({'items': [workbench.product_detail(row['id'], include_weight=True) for row in ids]})


@app.post('/api/admin/products/save-group')
@require_auth
@require_roles('admin', 'sales')
def save_product_group():
    body = request.get_json() or {}
    rows = body.get('products')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError('请提交 1–100 个颜色商品')
    versions = body.get('versions') or {}
    existing_ids = [int(row['id']) for row in rows if row.get('id')]
    if len(existing_ids) != len(set(existing_ids)):
        raise ValueError('同一商品不能重复提交')
    saved = []
    for payload in rows:
        error = validate_product_payload(payload)
        if error:
            raise ValueError(error)
        product_id = payload.get('id')
        if product_id and str(product_id) not in versions:
            raise ValueError('缺少商品版本，请重新读取商品')
        for field, check in [('slug', product_slug_exists), ('sku', product_sku_exists), ('productCode', product_code_exists)]:
            if check(str(payload[field]).strip(), exclude_id=product_id):
                label = {"slug": "商品链接标识", "sku": "SKU", "productCode": "商品编码"}[field]
                raise ValueError(f"{label}重复：{payload[field]}")
        product = update_product(int(product_id), payload) if product_id else create_product(payload)
        if not product:
            raise ValueError('商品不存在')
        saved.append(product)
    return jsonify({'items': saved})


@app.post('/api/admin/products/batch')
@require_auth
@require_roles('admin', 'sales')
def batch_products_route():
    body = request.get_json() or {}
    ids = sorted(set(int(value) for value in body.get('ids', [])))
    if not ids or len(ids) > 500:
        raise ValueError('请选择 1–500 个商品')
    if any(str(value) not in (body.get('versions') or {}) for value in ids):
        raise ValueError('缺少商品版本，请重新选择商品')
    rows = workbench.db._fetch_all('SELECT id FROM products WHERE is_active=TRUE AND id=ANY(%s) ORDER BY id FOR UPDATE', (ids,))
    if len(rows) != len(ids):
        raise ValueError('选择的商品包含已删除记录')
    assignments, params = [], []
    if body.get('categoryKey'):
        category = workbench.db._fetch_one('SELECT id FROM product_categories WHERE category_key=%s AND is_active=TRUE', (body['categoryKey'],))
        if not category: raise ValueError('分类不存在')
        assignments.append('category_id=%s'); params.append(category['id'])
    if 'featured' in body:
        if not isinstance(body['featured'], bool): raise ValueError('推荐状态无效')
        assignments.append('featured=%s'); params.append(body['featured'])
    if not assignments: raise ValueError('请选择要修改的字段')
    workbench.db._fetch_all('UPDATE products SET '+','.join(assignments)+',updated_at=NOW() WHERE id=ANY(%s) RETURNING id', tuple([*params, ids]))
    return jsonify({'updatedCount': len(ids)})


@app.get('/api/admin/inventory/<int:product_id>')
@require_auth
@require_roles('admin', 'sales', 'warehouse', 'customer')
def inventory_detail_route(product_id):
    item = workbench.product_detail(product_id, pending=g.current_user.get('role') != 'customer')
    return jsonify({'product': item}) if item else (jsonify({'message': '商品不存在'}),404)


@app.get('/api/admin/orders/<int:order_id>')
@require_auth
@require_roles('admin', 'sales', 'warehouse')
def order_detail_route(order_id):
    item = admin_order_snapshot(order_id)
    if not item: return jsonify({'message':'订单不存在'}),404
    return jsonify({'order': item})


@app.get('/api/admin/orders/<int:order_id>/operations')
@require_auth
@require_roles('admin', 'sales', 'warehouse')
def order_operations_route(order_id):
    import order_operations
    result = order_operations.page(order_id, request.args, hide_amounts=g.current_user.get('role') == 'warehouse')
    return jsonify(result) if result is not None else (jsonify({'message': '订单不存在'}), 404)


@app.get('/api/admin/audit-logs')
@require_auth
@require_roles('admin')
def audit_logs_route():
    return jsonify(workbench.audit_page(request.args))


@app.get('/api/admin/audit-logs/<int:log_id>')
@require_auth
@require_roles('admin')
def audit_detail_route(log_id):
    row = workbench.db._fetch_one('SELECT * FROM admin_audit_logs WHERE id=%s',(log_id,))
    return jsonify({'item':workbench.serialize_audit(row)}) if row else (jsonify({'message':'记录不存在'}),404)



@app.route('/api/admin/contracts', methods=['GET', 'POST'])
@require_auth
@require_roles('admin', 'sales')
def contracts_route():
    import contracts
    return jsonify(contracts.create(request.get_json() or {}) if request.method == 'POST' else contracts.listing(request.args))


@app.get('/api/admin/contracts/<int:contract_id>')
@require_auth
@require_roles('admin', 'sales')
def contract_detail_route(contract_id):
    import contracts
    item = contracts.detail(contract_id)
    return jsonify({'item': item}) if item else (jsonify({'message': '合同不存在'}), 404)


@app.get('/api/admin/contracts/export')
@require_auth
@require_roles('admin', 'sales')
def contract_batch_export_route():
    import contracts
    def load():
        values = contracts.export_items(request.args)
        urls = {url for value in values for url in [value.get('styleImage'), value.get('sizeChartImage'), *(value.get('attachments') or [])] if url}
        g.export_sources = {(url, True): _export_image_source(url, True) for url in urls}
        return values
    items = order_export_service.snapshot(load)
    with export_resources.stage('workbook'):
        stream = order_export_process.build('contracts', items)
    month = request.args.get('createdMonth') or '全部月份'
    response = send_file(stream, download_name=f'采购合同批量-{month}.xlsx', as_attachment=True,
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    expected = {item['id']:item.get('revision', 1) for item in items}
    def validate():
        rows = db._fetch_all('SELECT id,snapshot FROM purchase_contracts WHERE id=ANY(%s) ORDER BY id FOR SHARE', (sorted(expected),))
        if {row['id']:row['snapshot'].get('revision', 1) for row in rows} != expected:
            raise workbench.Conflict('导出期间合同已修改或移除，请重新导出。')
    return order_export_service.finish(response, [], on_success=validate)


@app.put('/api/admin/contracts/<int:contract_id>')
@require_auth
@require_roles('admin', 'sales')
def contract_update_route(contract_id):
    import contracts
    return jsonify({'item': contracts.update(contract_id, request.get_json() or {})})


@app.route('/api/admin/contracts/<int:contract_id>/cancel', methods=['GET','POST'])
@require_auth
@require_roles('admin', 'sales')
def contract_cancel_route(contract_id):
    import contracts
    if request.method == 'GET':
        try:
            return jsonify(contracts.cancel_preview(contract_id))
        except ValueError as error:
            return jsonify({'message':str(error)}), 400
    return jsonify({'item': contracts.cancel(contract_id, request.get_json() or {})})


@app.get('/api/admin/contracts/<int:contract_id>/export')
@require_auth
@require_roles('admin', 'sales')
def contract_export_route(contract_id):
    import contracts
    def load():
        value = contracts.detail(contract_id)
        if value:
            urls = [value.get('styleImage'), value.get('sizeChartImage'), *(value.get('attachments') or [])]
            g.export_sources = {(url, True): _export_image_source(url, True) for url in urls if url}
        return value
    item = order_export_service.snapshot(load)
    if not item: return jsonify({'message': '合同不存在'}), 404
    with export_resources.stage('workbook'):
        result = contracts.export(item, lambda url: fetch_image_bytes(url, attachment=True), build_excel_image)
    response = send_file(result, download_name=f"购买合同-{item['contractNo']}.xlsx", as_attachment=True,
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    def finalize():
        row = workbench.db._fetch_one('SELECT snapshot FROM purchase_contracts WHERE id=%s FOR SHARE', (contract_id,))
        if not row or row['snapshot'].get('revision', 1) != item.get('revision', 1):
            raise workbench.Conflict('导出期间合同已修改，请重新导出。')
        return response
    try:
        final = workbench.atomic_admin_call(finalize, (), {})
        if final is not response:
            response.close()
        return final
    except BaseException:
        response.close()
        raise


@app.after_request
def sanitize_customer_inventory(response):
    user = getattr(g, 'current_user', None) or {}
    if user.get('role') == 'customer' and request.path.startswith('/api/admin/inventory') and response.is_json:
        response.set_data(app.json.dumps(inventory_policy.public_inventory(response.get_json())))
    return response


@app.post('/api/admin/order-notifications/<operation>')
@require_auth
@require_roles('admin', 'sales', 'warehouse')
def order_notification_api(operation):
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({'message':'请求内容必须为对象'}), 400
    started = perf_counter()
    try:
        if operation == 'start':
            result = order_notifications.start(extract_token(), body)
        elif operation == 'poll':
            result = order_notifications.poll(extract_token(), body, g.current_user)
        elif operation == 'validate':
            result = order_notifications.validate(extract_token(), body, g.current_user)
        else:
            return jsonify({'message':'通知操作不存在'}), 404
        app.logger.info('order_notification operation=%s count=%d duration_ms=%.1f',
                        operation, len(result.get('events', [])), (perf_counter()-started)*1000)
        return jsonify(result)
    except order_notifications.NotificationError as exc:
        app.logger.warning('order_notification operation=%s code=%s status=%d', operation, exc.code, exc.status)
        return jsonify({'message':str(exc), 'code':exc.code}), exc.status


ensure_database_ready()




@app.get('/api/admin/salespeople')
@require_auth
@require_roles('admin','sales')
def salespeople():
    where = "role='sales'"
    params = ()
    if g.current_user.get('role') == 'sales':
        where += ' AND id=%s'; params = (g.current_user['id'],)
    items = workbench.db._fetch_all('SELECT id,name,email,status FROM admin_users WHERE '+where+' ORDER BY name,id', params)
    return jsonify({'items':items})

import finance
finance.register(app, require_auth)
import size_charts
size_charts.register(app, require_auth)
import api_integrations
api_integrations.register(app, require_auth)



@app.get('/api/admin/admin-users/security-audit')
@require_auth
@require_roles('admin')
def security_audit_list():
    if not module_permissions.can_administer(g.current_user): return jsonify({'message':'Forbidden'}),403
    page,size=workbench.paging(request.args)
    code=request.args.get('event','')
    if len(code)>80: return jsonify({'message':'Invalid event filter'}),400
    with security_db.get_connection() as conn:
        where=' WHERE event_code=%s' if code else ''
        params=(code,) if code else ()
        total=conn.execute('SELECT COUNT(*) AS count FROM security_audit_events'+where,params).fetchone()['count']
        rows=conn.execute('SELECT id,created_at,channel,event_code,actor_type,actor_id,route,status FROM security_audit_events'+where+' ORDER BY id DESC LIMIT %s OFFSET %s',params+(size,(page-1)*size)).fetchall()
    return jsonify({'items':[dict(r,created_at=r['created_at'].isoformat()) for r in rows],'total':total,'page':page,'pageSize':size})


if __name__ == "__main__":
    app.run(debug=False, use_reloader=False, host="127.0.0.1", port=5002)
