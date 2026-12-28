from __future__ import annotations

import json
import catalog_order
import inventory_policy
import inventory_overdelivery
import style_catalog
import product_weights
import order_notification_schema
import order_numbering
import order_pricing
import order_printing
import order_cancellation
import order_cancel_policy
import os
import secrets
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

from psycopg import connect
from psycopg.errors import InvalidCatalogName
from psycopg.rows import dict_row
from psycopg.sql import Identifier, SQL

BASE_DIR = Path(__file__).resolve().parent
REPO_DIR = BASE_DIR.parent
SCHEMA_SQL_FILE = REPO_DIR / "db" / "postgres" / "init_lumiere_admin.sql"
DEFAULT_LANG = "zh"
SUPPORTED_LANGS = ("zh", "en")
HOME_SECTION_KEYS = ("bestSeller", "newArrival", "specialPrice")
ORDER_STATUSES = ("pending_payment", "paid", "partially_allocated", "allocated", "shipped", "completed", "cancelled")


def _safe_decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value or 0))
    except Exception:
        return Decimal("0")


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


if os.environ.get('APP_ENV') != 'test':
    load_env_file(BASE_DIR / '.env.security')
load_env_file(BASE_DIR / ".env")

DB_HOST = os.environ.get("PGHOST", "127.0.0.1")
DB_PORT = int(os.environ.get("PGPORT", "5432"))
DB_NAME = os.environ.get("PGDATABASE", "lumiere_admin")
DB_USER = os.environ.get("PGUSER", "postgres")
DB_PASSWORD = os.environ.get("PGPASSWORD") or os.environ.get("POSTGRES_PASSWORD") or ""
REQUEST_CONNECTION = ContextVar("admin_request_connection", default=None)


class TransactionConnection:
    """Nested legacy helpers share one request transaction; only its owner commits."""
    def __init__(self, connection):
        self.connection = connection

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def commit(self):
        pass


def _connect(dbname: str | None = None, *, autocommit: bool = False, coordination: bool = False):
    kwargs: dict[str, Any] = {
        "host": DB_HOST,
        "port": DB_PORT,
        "dbname": dbname or DB_NAME,
        "user": DB_USER,
        "row_factory": dict_row,
        "autocommit": autocommit,
        "connect_timeout": 5,
    }
    if DB_PASSWORD:
        kwargs["password"] = DB_PASSWORD
    timeout = int(os.environ.get('DB_STATEMENT_TIMEOUT_MS', '15000'))
    from flask import g, has_request_context
    if has_request_context() and getattr(g, 'security_exporting', False):
        timeout = int(os.environ.get('DB_EXPORT_STATEMENT_TIMEOUT_MS', '60000'))
    lock_timeout = int(os.environ.get('DB_LOCK_TIMEOUT_MS', '5000'))
    if not 100 <= timeout <= 300000 or not 100 <= lock_timeout <= 30000:
        raise RuntimeError('Invalid database timeout configuration')
    kwargs['options'] = f'-c statement_timeout={timeout} -c lock_timeout={lock_timeout} -c idle_in_transaction_session_timeout=60000'
    if os.environ.get("ORDER_NOTIFICATION_MAINTENANCE", "").lower() in {"1", "true", "on"}:
        kwargs["options"] += " -c gingtto.notifications_paused=on"
    import database_pool
    if (dbname is None or dbname==DB_NAME) and database_pool.enabled():
        return database_pool.borrow(kwargs,namespace='coordination' if coordination else 'business',
            prefix='DB_COORDINATION' if coordination else 'DB',default_size=2 if coordination else 4,
            settings={'statement_timeout':timeout,'lock_timeout':lock_timeout,
                'idle_in_transaction_session_timeout':60000,
                'gingtto.notifications_paused':'on' if os.environ.get('ORDER_NOTIFICATION_MAINTENANCE','').lower() in {'1','true','on'} else 'off'})
    return connect(**kwargs)


@contextmanager
def get_connection() -> Iterator[Any]:
    shared = REQUEST_CONNECTION.get()
    if shared is not None:
        yield TransactionConnection(shared)
        return
    with _connect() as conn:
        yield conn


def _fetch_all(query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return list(cur.fetchall())


def _fetch_one(query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchone()


def _sync_order_status_constraint(cur: Any) -> None:
    cur.execute(
        """
        SELECT con.conname
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace nsp ON nsp.oid = con.connamespace
        WHERE nsp.nspname = 'public'
          AND rel.relname = 'orders'
          AND con.contype = 'c'
          AND pg_get_constraintdef(con.oid) ILIKE '%status%'
        """
    )
    rows = cur.fetchall()
    for row in rows:
        cur.execute(SQL("ALTER TABLE orders DROP CONSTRAINT IF EXISTS {}").format(Identifier(row["conname"])))
    cur.execute(
        """
        ALTER TABLE orders
        ADD CONSTRAINT orders_status_check
        CHECK (status IN ('pending_payment', 'partially_allocated', 'allocated', 'paid', 'shipped', 'completed', 'cancelled'))
        """
    )


def _migrate_order_status_values(cur: Any) -> None:
    cur.execute(
        """
        SELECT con.conname
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace nsp ON nsp.oid = con.connamespace
        WHERE nsp.nspname = 'public'
          AND rel.relname = 'orders'
          AND con.contype = 'c'
          AND pg_get_constraintdef(con.oid) ILIKE '%status%'
        """
    )
    rows = cur.fetchall()
    for row in rows:
        cur.execute(SQL("ALTER TABLE orders DROP CONSTRAINT IF EXISTS {}").format(Identifier(row["conname"])))

    cur.execute("UPDATE orders SET status = 'pending_payment' WHERE status = 'pending'")
    cur.execute("UPDATE orders SET status = 'paid' WHERE status = 'packed'")
    _sync_order_status_constraint(cur)


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


def _num(value: Any) -> int | float:
    if isinstance(value, Decimal):
        as_int = int(value)
        return as_int if value == as_int else float(value)
    return value


def _empty_bundle() -> dict[str, str]:
    return {lang: "" for lang in SUPPORTED_LANGS}


def _apply_schema_migrations(cur: Any) -> None:
    order_cancellation.migrate(cur)
    order_pricing.migrate(cur)
    order_printing.migrate(cur)
    from workbench import migrate
    import finance
    finance.migrate(cur)
    import size_charts
    size_charts.migrate(cur)
    order_numbering.migrate(cur)
    for column in ('product_code', 'color_group', 'color_name', 'color_hex'):
        cur.execute(f"ALTER TABLE products ADD COLUMN IF NOT EXISTS {column} VARCHAR(160) NOT NULL DEFAULT ''")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS style_code VARCHAR(160) NOT NULL DEFAULT ''")
    cur.execute(
        """
        UPDATE products
        SET style_code = CASE
          WHEN NULLIF(BTRIM(color_group), '') IS NOT NULL
               AND LOWER(BTRIM(color_group)) <> LOWER(BTRIM(product_code))
            THEN BTRIM(color_group)
          ELSE COALESCE(
            NULLIF(regexp_replace(BTRIM(COALESCE(NULLIF(product_code, ''), NULLIF(sku, ''))), '[-_－][^-_－]+$', ''), ''),
            NULLIF(BTRIM(product_code), ''),
            NULLIF(BTRIM(sku), ''),
            ''
          )
        END
        WHERE style_code = ''
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_products_style_code_active ON products (style_code, is_active)")
    cur.execute("ALTER TABLE admin_users ADD COLUMN IF NOT EXISTS permissions JSONB")
    # Workbench migration runs after the legacy schema below is ready.
    cur.execute("ALTER TABLE admin_users ADD COLUMN IF NOT EXISTS role VARCHAR(32) NOT NULL DEFAULT 'admin'")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS size_chart_image_url TEXT")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS description_image_url TEXT")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS product_size_prices (
          id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          product_id BIGINT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
          size_code VARCHAR(32) NOT NULL,
          price NUMERIC(12, 2) NOT NULL CHECK (price >= 0),
          sort_order INTEGER NOT NULL DEFAULT 0,
          UNIQUE (product_id, size_code)
        )
        """
    )
    cur.execute("SELECT EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='product_size_prices' AND column_name='stock') AS present")
    had_size_stock = cur.fetchone()['present']
    style_catalog.migrate(cur)
    product_weights.migrate(cur)
    cur.execute("ALTER TABLE product_size_prices ADD COLUMN IF NOT EXISTS stock INTEGER NOT NULL DEFAULT 0")
    cur.execute("ALTER TABLE product_size_prices ADD COLUMN IF NOT EXISTS contract_pending INTEGER NOT NULL DEFAULT 0")
    cur.execute("ALTER TABLE product_size_prices DROP CONSTRAINT IF EXISTS product_size_prices_contract_pending_check")
    cur.execute(
        "ALTER TABLE product_size_prices ADD CONSTRAINT product_size_prices_contract_pending_check CHECK (contract_pending >= 0)"
    )
    if not had_size_stock:
        cur.execute(
            """
            WITH grouped AS (
              SELECT product_id, COUNT(*)::INTEGER AS row_count, COALESCE(SUM(stock), 0)::INTEGER AS current_stock
              FROM product_size_prices
              GROUP BY product_id
            ),
            ranked AS (
              SELECT id, product_id, ROW_NUMBER() OVER (PARTITION BY product_id ORDER BY sort_order, id) AS row_index
              FROM product_size_prices
            )
            UPDATE product_size_prices psp
            SET stock = CASE
              WHEN ranked.row_index = 1
                THEN (products.stock / grouped.row_count) + (products.stock % grouped.row_count)
              ELSE products.stock / grouped.row_count
            END
            FROM ranked
            JOIN grouped ON grouped.product_id = ranked.product_id
            JOIN products ON products.id = ranked.product_id
            WHERE psp.id = ranked.id
              AND grouped.row_count > 0
              AND grouped.current_stock = 0
              AND products.stock > 0
            """
        )
    inventory_policy.migrate(cur)
    order_notification_schema.migrate(cur)
    cur.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS size_code VARCHAR(32)")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS contact_email VARCHAR(190)")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS marketing_opt_in BOOLEAN NOT NULL DEFAULT FALSE")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS first_name VARCHAR(120)")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS last_name VARCHAR(120)")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS address_line1 TEXT")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS apartment VARCHAR(190)")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS city VARCHAR(120)")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS state VARCHAR(120)")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS postal_code VARCHAR(40)")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tracking_no VARCHAR(120)")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_link TEXT")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipping_fee NUMERIC(12, 2) NOT NULL DEFAULT 0")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS label_pdf_url TEXT")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS label_image_urls TEXT NOT NULL DEFAULT '[]'")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipped_at TIMESTAMPTZ")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS created_by_admin_id BIGINT REFERENCES admin_users(id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_created_by_admin_id ON orders (created_by_admin_id)")
    _migrate_order_status_values(cur)
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS homepage_configs (
          id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
          hero_banner_ids TEXT NOT NULL DEFAULT '{}',
          hero_banner_images TEXT NOT NULL DEFAULT '{}',
          section_product_ids TEXT NOT NULL DEFAULT '{}',
          collection_product_ids TEXT NOT NULL DEFAULT '{}',
          display_category_keys TEXT NOT NULL DEFAULT '[]',
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    cur.execute("ALTER TABLE homepage_configs ADD COLUMN IF NOT EXISTS hero_banner_images TEXT NOT NULL DEFAULT '{}'")
    cur.execute("ALTER TABLE homepage_configs ADD COLUMN IF NOT EXISTS collection_product_ids TEXT NOT NULL DEFAULT '{}'")
    cur.execute("ALTER TABLE product_size_prices ADD COLUMN IF NOT EXISTS pending_inbound INTEGER NOT NULL DEFAULT 0")
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name='product_size_prices' AND column_name='pending_inspection'")
    new_flow = cur.fetchone() is None
    cur.execute("ALTER TABLE product_size_prices ADD COLUMN IF NOT EXISTS pending_inspection INTEGER NOT NULL DEFAULT 0 CHECK(pending_inspection >= 0)")
    cur.execute("ALTER TABLE product_size_prices DROP CONSTRAINT IF EXISTS product_size_prices_pending_inbound_check")
    if new_flow:
        cur.execute("UPDATE product_size_prices SET contract_pending=contract_pending-pending_inbound WHERE pending_inbound>0")
    cur.execute("SELECT 1 FROM pg_constraint WHERE conname='product_size_prices_inbound_nonnegative'")
    if not cur.fetchone(): cur.execute("ALTER TABLE product_size_prices ADD CONSTRAINT product_size_prices_inbound_nonnegative CHECK(pending_inbound >= 0)")
    inventory_overdelivery.migrate(cur)
    migrate(cur)
    cur.execute("""UPDATE orders o SET created_by_admin_id = r.actor_id
                 FROM (SELECT DISTINCT ON (order_id) order_id, actor_id
                       FROM admin_order_requests ORDER BY order_id, created_at) r
                 WHERE o.id = r.order_id AND o.created_by_admin_id IS NULL""")
    import sales_ownership
    sales_ownership.migrate(cur)
    import security_core
    security_core.migrate(cur)
    import external_api_schema
    external_api_schema.migrate(cur)
    import finance_order_styles
    finance_order_styles.migrate(cur)
    cur.execute((SCHEMA_SQL_FILE.parent / 'inventory_monthly_snapshots.sql').read_text(encoding='utf-8'))



def ensure_database_ready() -> None:
    if os.environ.get('DB_SCHEMA_AUTO_MIGRATE') == '1':
        import security_core
        if not security_core.test_database():
            raise RuntimeError('Runtime auto-migration is restricted to isolated local test databases')
        migrate_database()
        return
    with _connect() as conn:
        conn.execute('SET TRANSACTION READ ONLY')
        row = conn.execute("SELECT to_regclass('public.security_schema_versions') AS name").fetchone()
        if not row or not row['name']:
            raise RuntimeError('Database migration required; run scripts/migrate-database.py with migration credentials')
        order_cancel_policy.require_ready(conn)
        import security_core
        if not conn.execute('SELECT 1 FROM security_schema_versions WHERE version=%s', (security_core.VERSION,)).fetchone():
            raise RuntimeError('Database security schema version is not ready')
        import export_queue
        if not conn.execute('SELECT 1 FROM security_schema_versions WHERE version=%s', (export_queue.VERSION,)).fetchone():
            raise RuntimeError('Database export queue schema version is not ready')
        import finance_order_styles
        if not conn.execute('SELECT 1 FROM security_schema_versions WHERE version=%s', (finance_order_styles.VERSION,)).fetchone():
            raise RuntimeError('Database finance order style binding migration is required')
        with conn.cursor() as cur:
            if not inventory_overdelivery.stage_sources_ready(cur):
                raise RuntimeError('Database contract receipt stage provenance migration is required')
            cur.execute("""SELECT 1 FROM information_schema.columns WHERE table_schema='public'
                AND table_name='purchase_contracts' AND column_name='delivery_date' AND is_nullable='YES'""")
            if not cur.fetchone():
                raise RuntimeError('Database optional contract delivery date migration is required')
    if os.environ.get('APP_ENV','production') == 'production':
        with _connect() as conn:
            role = conn.execute('SELECT rolsuper,rolcreatedb,rolcreaterole,rolbypassrls FROM pg_roles WHERE rolname=current_user').fetchone()
            ddl = conn.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS allowed").fetchone()['allowed']
            if any(role.values()) or ddl: raise RuntimeError('Runtime database role has excessive privileges')


def _json_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item or "").strip()]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except Exception:
            return [value.strip()]
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item or "").strip()]
        if isinstance(parsed, str) and parsed.strip():
            return [parsed.strip()]
    return []


def _serialize_label_image_urls(value: Any, fallback: str = "") -> str:
    urls = _json_list(value)[:5]
    if not urls and fallback:
        urls = [str(fallback).strip()]
    return json.dumps(urls[:5], ensure_ascii=False)


def _parse_label_image_urls(row: dict[str, Any]) -> list[str]:
    urls = _json_list(row.get("label_image_urls"))
    if not urls and str(row.get("label_pdf_url") or "").strip():
        urls = [str(row.get("label_pdf_url") or "").strip()]
    return urls

def migrate_database() -> None:
    try:
        with _connect():
            pass
    except InvalidCatalogName:
        with _connect("postgres", autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(SQL("CREATE DATABASE {}").format(Identifier(DB_NAME)))

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='admin_users') AS exists"
            )
            row = cur.fetchone()
            if not row or not row["exists"]:
                if not SCHEMA_SQL_FILE.exists():
                    raise FileNotFoundError(f"Database schema file not found: {SCHEMA_SQL_FILE}")
                schema_sql = SCHEMA_SQL_FILE.read_text(encoding="utf-8-sig")
                cur.execute(schema_sql)
            _apply_schema_migrations(cur)
        conn.commit()


def _build_product_bundles(product_ids: list[int], *, include_contract_pending: bool = False, include_weight: bool = False) -> tuple[
    dict[int, dict[str, str]],
    dict[int, dict[str, str]],
    dict[int, dict[str, str]],
    dict[int, list[str]],
    dict[int, list[str]],
    dict[int, list[dict[str, Any]]],
]:
    translation_rows = _fetch_all(
        """
        SELECT product_id, lang_code, name, summary, description
        FROM product_translations
        WHERE product_id = ANY(%s)
        ORDER BY product_id, lang_code
        """,
        (product_ids,),
    )
    image_rows = _fetch_all(
        """
        SELECT product_id, image_url
        FROM product_images
        WHERE product_id = ANY(%s)
        ORDER BY product_id, sort_order, id
        """,
        (product_ids,),
    )
    size_rows = _fetch_all(
        """
        SELECT product_id, size_code
        FROM product_sizes
        WHERE product_id = ANY(%s)
        ORDER BY product_id, sort_order, id
        """,
        (product_ids,),
    )
    size_price_rows = _fetch_all(
        """
        SELECT product_id, size_code, price, stock, contract_pending, pending_inbound, pending_inspection, temporary_stock, temporary_inbound, defective_pending, weight_grams, sort_order
        FROM product_size_prices
        WHERE product_id = ANY(%s)
        ORDER BY product_id, sort_order, id
        """,
        (product_ids,),
    )

    names = {product_id: _empty_bundle() for product_id in product_ids}
    summaries = {product_id: _empty_bundle() for product_id in product_ids}
    descriptions = {product_id: _empty_bundle() for product_id in product_ids}
    galleries = {product_id: [] for product_id in product_ids}
    sizes = {product_id: [] for product_id in product_ids}
    size_prices = {product_id: [] for product_id in product_ids}
    ledger = {}
    if include_contract_pending:
        with get_connection() as conn, conn.cursor() as cur:
            ledger = inventory_overdelivery.states(cur, product_ids)

    for row in translation_rows:
        product_id = int(row["product_id"])
        lang = row["lang_code"]
        names[product_id][lang] = row["name"] or ""
        summaries[product_id][lang] = row["summary"] or ""
        descriptions[product_id][lang] = row["description"] or ""
    for row in image_rows:
        galleries[int(row["product_id"])].append(row["image_url"])
    for row in size_rows:
        sizes[int(row["product_id"])].append(row["size_code"])
    for row in size_price_rows:
        size_price = {
            "sizeCode": row["size_code"],
            "price": _num(row["price"]),
            "stock": int(row["stock"]),
            "sortOrder": int(row["sort_order"]),
        }
        if include_weight:
            size_price["weightGrams"] = row["weight_grams"]
        if include_contract_pending:
            size_price["contractPending"] = int(row["contract_pending"] or 0)
            size_price["pendingInbound"] = int(row["pending_inbound"] or 0)
            size_price["pendingInspection"] = int(row["pending_inspection"] or 0)
            size_price["temporaryStock"] = int(row["temporary_stock"])
            size_price["temporaryInbound"] = int(row["temporary_inbound"])
            size_price["defectivePending"] = int(row["defective_pending"])
            key = (int(row['product_id']), row['size_code'])
            size_price.update(inventory_overdelivery.internal(row, ledger.get(key)))
        size_prices[int(row["product_id"])].append(size_price)
    return names, summaries, descriptions, galleries, sizes, size_prices


def _build_product_result(rows: list[dict[str, Any]], *, include_contract_pending: bool = False, include_weight: bool = False) -> list[dict[str, Any]]:
    if not rows:
        return []
    product_ids = [int(row["id"]) for row in rows]
    names, summaries, descriptions, galleries, sizes, size_prices = _build_product_bundles(
        product_ids, include_contract_pending=include_contract_pending, include_weight=include_weight
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        product_id = int(row["id"])
        size_price_list = size_prices[product_id]
        default_price = size_price_list[0]["price"] if size_price_list else _num(row["price"])
        items.append(
            {
                "id": product_id,
                "isActive": bool(row.get("is_active", True)),
                **inventory_policy.stock_metrics([int(x["stock"]) for x in size_price_list] if size_price_list else [int(row["stock"])]),
                "slug": row["slug"],
                "sku": row["sku"],
                "productCode": row.get("product_code") or "",
                "colorGroup": row.get("color_group") or "",
                "styleCode": style_catalog.style_code(row.get("product_code"),row.get("color_group"),row.get("sku"),row.get("style_code")),
                "colorName": row.get("color_name") or "",
                "colorHex": row.get("color_hex") or "",
                "categoryKey": row["category_key"],
                "categoryId": int(row["category_id"]),
                "categorySortOrder": int(row["category_sort_order"]),
                "categoryLabel": row.get("category_label", ""),
                "price": default_price,
                "formattedPrice": f"${default_price}",
                "stock": int(row["stock"]),
                "featured": bool(row["featured"]),
                "origin": row["origin"] or "",
                "sizes": sizes[product_id],
                "sizePrices": size_price_list,
                "image": row["main_image_url"],
                "gallery": galleries[product_id],
                "sizeChartImage": row.get("size_chart_image_url") or "",
                "descriptionImage": row.get("description_image_url") or "",
                "name": names[product_id],
                "summary": summaries[product_id],
                "description": descriptions[product_id],
            }
        )
    return items


def _product_base_query() -> str:
    return """
        SELECT
          p.id,
          p.is_active,
          p.slug,
          p.sku,
          p.product_code,
          p.style_code,
          p.color_group,
          p.color_name,
          p.color_hex,
          p.price,
          p.stock,
          p.featured,
          p.origin,
          p.main_image_url,
          p.size_chart_image_url,
          p.description_image_url,
          pc.category_key,
          pc.id AS category_id,
          pc.sort_order AS category_sort_order,
          pct.label AS category_label
        FROM products p
        JOIN product_categories pc ON pc.id = p.category_id
        LEFT JOIN product_category_translations pct
          ON pct.category_id = pc.id AND pct.lang_code = %s
    """


def _format_color_options(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    available = {r['id']: int(r['available']) for r in _fetch_all(
        'SELECT p.id,' + inventory_policy.available_sql('p') + ' AS available FROM products p WHERE p.id=ANY(%s)',
        ([r['id'] for r in rows],))} if rows else {}
    return [
        {
            "id": int(row["id"]),
            "slug": row["slug"],
            "productCode": row.get("product_code") or "",
            "colorName": row.get("color_name") or "",
            "colorHex": row.get("color_hex") or "",
            "image": row["main_image_url"],
            "stock": int(row["stock"]),
            "availableStock": available[int(row["id"])],
        }
        for row in rows
    ]


def _product_code_family_prefix(product_code: str) -> str:
    code = str(product_code or "").strip()
    for separator in ("-", "－", "_"):
        if separator in code:
            prefix = code.split(separator, 1)[0].strip()
            if len(prefix) >= 3 and prefix.lower() != code.lower():
                return prefix
    return ""


def normalize_style_code(product_code: str = "", color_group: str = "", sku: str = "") -> str:
    """Return the stable style identifier shared by all color variants."""
    return style_catalog.style_code(product_code, color_group, sku)


def _list_color_options(
    color_group: str,
    product_code: str = "",
    category_key: str = "",
    names: dict[str, str] | None = None,
    explicit_style: str = "",
) -> list[dict[str, Any]]:
    code = style_catalog.style_code(product_code,color_group,explicit=explicit_style)
    rows = _fetch_all(f"""SELECT p.id,p.slug,p.product_code,p.color_name,p.color_hex,p.main_image_url,p.stock
      FROM products p WHERE p.is_active=TRUE AND {style_catalog.style_sql('p')}=%s
      ORDER BY (SELECT sort_order FROM product_categories WHERE id=p.category_id),p.category_id,p.id""", (code,))
    return _format_color_options(rows)



def _attach_color_options(product: dict[str, Any] | None) -> dict[str, Any] | None:
    if not product:
        return None
    product["colorOptions"] = _list_color_options(
        product.get("colorGroup", ""),
        product.get("productCode", ""),
        product.get("categoryKey", ""),
        product.get("name") or {},
        product.get("styleCode", ""),
    )
    return product



def list_products(*, include_contract_pending: bool = False, include_inactive: bool = False) -> list[dict[str, Any]]:
    rows = _fetch_all(
        _product_base_query() + """
        WHERE (p.is_active = TRUE OR %s)
        ORDER BY pc.sort_order, pc.id, p.id
        """,
        (DEFAULT_LANG, include_inactive),
    )
    return _build_product_result(rows, include_contract_pending=include_contract_pending)


def get_product_by_id(product_id: int, *, include_contract_pending: bool = False, include_inactive: bool = False, include_weight: bool = False) -> dict[str, Any] | None:
    rows = _fetch_all(
        _product_base_query() + """
        WHERE p.id = %s AND (p.is_active = TRUE OR %s)
        """,
        (DEFAULT_LANG, product_id, include_inactive),
    )
    items = _build_product_result(rows, include_contract_pending=include_contract_pending, include_weight=include_weight)
    return _attach_color_options(items[0] if items else None)


def get_product_by_slug(slug: str, *, include_contract_pending: bool = False) -> dict[str, Any] | None:
    rows = _fetch_all(
        _product_base_query() + """
        WHERE p.slug = %s AND p.is_active = TRUE
        """,
        (DEFAULT_LANG, slug),
    )
    items = _build_product_result(rows, include_contract_pending=include_contract_pending)
    return _attach_color_options(items[0] if items else None)


def product_slug_exists(slug: str, *, exclude_id: int | None = None) -> bool:
    query = "SELECT 1 FROM products WHERE slug = %s AND is_active = TRUE"
    params: list[Any] = [slug]
    if exclude_id is not None:
        query += " AND id <> %s"
        params.append(exclude_id)
    return _fetch_one(query, tuple(params)) is not None

def product_sku_exists(sku: str, *, exclude_id: int | None = None) -> bool:
    query = "SELECT 1 FROM products WHERE sku = %s AND is_active = TRUE"
    params: list[Any] = [sku]
    if exclude_id is not None:
        query += " AND id <> %s"
        params.append(exclude_id)
    return _fetch_one(query, tuple(params)) is not None



def product_code_exists(product_code: str, *, exclude_id: int | None = None) -> bool:
    query = "SELECT 1 FROM products WHERE LOWER(product_code) = LOWER(%s) AND is_active = TRUE"
    params: list[Any] = [product_code]
    if exclude_id is not None:
        query += " AND id <> %s"
        params.append(exclude_id)
    return _fetch_one(query, tuple(params)) is not None


def _build_archived_identifier(
    value: str | None, product_id: int, *, max_length: int, label: str
) -> str:
    base = str(value or "").strip()
    suffix = f"__deleted__{label}_{product_id}"
    if len(suffix) >= max_length:
        return suffix[:max_length]
    remaining = max_length - len(suffix)
    return f"{base[:remaining]}{suffix}"

def _get_category_id(cur: Any, category_key: str) -> int:
    cur.execute("SELECT id FROM product_categories WHERE category_key = %s", (category_key,))
    row = cur.fetchone()
    if not row:
        raise ValueError("Invalid categoryKey")
    return int(row["id"])



def _parse_non_negative_int(value: Any, label: str, *, allow_blank: bool = False) -> int:
    if allow_blank and value in (None, ""):
        return 0
    if isinstance(value, bool):
        raise ValueError(f"Invalid {label}")
    raw = str(value).strip()
    if not raw or not raw.isdigit():
        raise ValueError(f"Invalid {label}")
    number = int(raw)
    if number < 0 or number > 2147483647:
        raise ValueError(f"Invalid {label}")
    return number


def _normalize_size_prices(size_prices: list[dict[str, Any]] | None, sizes: list[str]) -> list[dict[str, Any]]:
    rows = size_prices or []
    if not rows:
        rows = [{"sizeCode": size, "price": 0, "stock": 0, "sortOrder": index} for index, size in enumerate(sizes, start=1)]
    normalized: list[dict[str, Any]] = []
    for index, row in enumerate(rows, start=1):
        size_code = str(row.get("sizeCode") or row.get("size_code") or "").strip()
        if not size_code:
            raise ValueError("Missing sizeCode in sizePrices")
        try:
            price = Decimal(str(row.get("price") or 0))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Invalid size price for {size_code}") from exc
        if not price.is_finite() or price < 0:
            raise ValueError(f"Invalid size price for {size_code}")
        stock = inventory_policy.parse_stock(row.get("stock"), f"size stock for {size_code}", allow_blank=True)
        contract_pending = _parse_non_negative_int(
            row.get("contractPending"), f"contract pending for {size_code}", allow_blank=True
        )
        if any(item["sizeCode"] == size_code for item in normalized):
            raise ValueError(f"Duplicate sizeCode: {size_code}")
        normalized.append(
            {
                **({"weightGrams": product_weights.parse(row["weightGrams"], f"{size_code} 单件净重")} if "weightGrams" in row else {}),
                "sizeCode": size_code,
                "price": price,
                "stock": stock,
                "contractPending": contract_pending,
                "sortOrder": int(row.get("sortOrder") or index),
            }
        )
    return normalized


def _sum_size_stock(size_prices: list[dict[str, Any]]) -> int:
    total = sum(int(item.get("stock") or 0) for item in size_prices)
    if not -2147483648 <= total <= 2147483647:
        raise ValueError("库存总数超出允许范围")
    return total


def _normalize_localized_bundle(value: Any, fallback: Any = "") -> dict[str, str]:
    source = value if value not in (None, "") else fallback
    if isinstance(source, dict):
        return {lang: str(source.get(lang, "")).strip() for lang in SUPPORTED_LANGS}
    text = str(source or "").strip()
    return {lang: text for lang in SUPPORTED_LANGS}


def _normalize_product_details(payload: dict[str, Any]) -> dict[str, Any]:
    title = str(payload.get("title", "")).strip()
    normalized_sizes = [str(item).strip() for item in payload.get("sizes", []) if str(item).strip()]
    if not normalized_sizes:
        raise ValueError("Missing field: sizes")
    if not title:
        raise ValueError("Missing field: title")
    normalized_name = _normalize_localized_bundle(title)
    if not any(normalized_name.values()):
        raise ValueError("Missing field: title")
    return {
        "name": normalized_name,
        "summary": _normalize_localized_bundle(title, normalized_name),
        "description": _normalize_localized_bundle(title, normalized_name),
        "sizes": normalized_sizes,
        "sizeChartImage": str(payload.get("sizeChartImage", "")).strip(),
        "descriptionImage": str(payload.get("descriptionImage", "")).strip(),
    }


def _write_product_details(cur: Any, product_id: int, payload: dict[str, Any]) -> None:
    # Product edits rebuild size rows. Keep the independent contract-pending
    # values attached to existing real size codes instead of resetting them.
    cur.execute(
        """
        SELECT size_code, stock, contract_pending, pending_inbound, pending_inspection, temporary_stock, temporary_inbound, defective_pending, weight_grams
        FROM product_size_prices
        WHERE product_id = %s
        FOR UPDATE
        """,
        (product_id,),
    )
    existing_size_rows = list(cur.fetchall())
    existing_weights = {str(row["size_code"]): row["weight_grams"] for row in existing_size_rows}
    existing_contract_pending = {str(row["size_code"]): int(row["contract_pending"] or 0) for row in existing_size_rows}
    existing_inbound = {str(row["size_code"]): int(row["pending_inbound"] or 0) for row in existing_size_rows}
    existing_inspection = {str(row["size_code"]): int(row["pending_inspection"] or 0) for row in existing_size_rows}
    existing_temporary_stock = {str(row["size_code"]): int(row["temporary_stock"]) for row in existing_size_rows}
    existing_temporary = {str(row["size_code"]): int(row["temporary_inbound"]) for row in existing_size_rows}
    existing_defective = {str(row["size_code"]): int(row["defective_pending"]) for row in existing_size_rows}
    normalized_size_prices = _normalize_size_prices(payload.get("sizePrices"), payload.get("sizes", []))
    next_size_codes = {item["sizeCode"] for item in normalized_size_prices}
    if set(existing_contract_pending) - next_size_codes:
        referenced = {size for (_,size), qty in inventory_overdelivery.contract_totals(cur, [product_id]).items() if qty}
        if referenced - next_size_codes:
            raise ValueError('有效采购合同订购的尺码不可删除或改名：' + ', '.join(sorted(referenced-next_size_codes)))
    cur.execute('SELECT size_code FROM inventory_overdelivery WHERE product_id=%s AND (used>0 OR normal_received>0)', (product_id,))
    protected_overdelivery = {r['size_code'] for r in cur.fetchall()}
    if protected_overdelivery - next_size_codes:
        raise ValueError('有累计到货或超量记录的尺码不可删除或改名：' + ', '.join(sorted(protected_overdelivery-next_size_codes)))
    cur.execute("SELECT DISTINCT i.size_code FROM order_items i JOIN orders o ON o.id=i.order_id WHERE i.product_id=%s AND o.status IN ('pending_payment','partially_allocated','allocated','paid')", (product_id,))
    protected = {r['size_code'] for r in cur.fetchall()} | {r['size_code'] for r in existing_size_rows if r['stock'] < 0}
    if protected - next_size_codes:
        raise ValueError('不能删除或改掉仍有欠货或未履约订单引用的尺码：' + ', '.join(sorted(protected-next_size_codes)))
    removed_temporary = [s for s in existing_temporary if s not in next_size_codes
                         and (existing_temporary_stock[s] or existing_temporary[s])]
    if removed_temporary:
        raise ValueError('仍有临时库存或临时待入库的尺码不能删除或改名：' + ', '.join(removed_temporary))
    removed_pending = [
        size_code
        for size_code, amount in existing_contract_pending.items()
        if size_code not in next_size_codes and (amount > 0 or existing_inbound.get(size_code,0) > 0 or existing_inspection.get(size_code,0) > 0 or existing_defective.get(size_code,0) > 0)
    ]
    if removed_pending:
        raise ValueError(
            "Cannot remove sizes with contract pending quantities: " + ", ".join(removed_pending)
        )

    cur.execute("DELETE FROM product_translations WHERE product_id = %s", (product_id,))
    for lang in SUPPORTED_LANGS:
        cur.execute(
            """
            INSERT INTO product_translations (product_id, lang_code, name, summary, description)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                product_id,
                lang,
                payload["name"][lang],
                payload["summary"][lang],
                payload["description"][lang],
            ),
        )

    cur.execute("DELETE FROM product_images WHERE product_id = %s", (product_id,))
    gallery = payload.get("gallery") or [payload["image"]]
    for index, image_url in enumerate(gallery, start=1):
        cur.execute(
            "INSERT INTO product_images (product_id, image_url, sort_order) VALUES (%s, %s, %s)",
            (product_id, image_url, index),
        )

    cur.execute("DELETE FROM product_sizes WHERE product_id = %s", (product_id,))
    for index, size_code in enumerate(payload.get("sizes", []), start=1):
        cur.execute(
            "INSERT INTO product_sizes (product_id, size_code, sort_order) VALUES (%s, %s, %s)",
            (product_id, size_code, index),
        )

    cur.execute("DELETE FROM product_size_prices WHERE product_id = %s", (product_id,))
    for item in normalized_size_prices:
        contract_pending = int(existing_contract_pending.get(item["sizeCode"], 0))
        cur.execute(
            """
            INSERT INTO product_size_prices
              (product_id, size_code, price, stock, contract_pending, pending_inbound, pending_inspection, temporary_stock, temporary_inbound, defective_pending, weight_grams, sort_order)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                product_id,
                item["sizeCode"],
                item["price"],
                item["stock"],
                contract_pending,
                existing_inbound.get(item["sizeCode"], 0),
                existing_inspection.get(item["sizeCode"], 0),
                existing_temporary_stock.get(item["sizeCode"], 0),
                existing_temporary.get(item["sizeCode"], 0),
                existing_defective.get(item["sizeCode"], 0),
                item.get("weightGrams", existing_weights.get(item["sizeCode"])),
                item["sortOrder"],
            ),
        )


    cur.execute(
        """
        UPDATE products
        SET size_chart_image_url = %s,
            description_image_url = %s,
            updated_at = NOW()
        WHERE id = %s
        """,
        (payload.get("sizeChartImage", ""), payload.get("descriptionImage", ""), product_id),
    )
    _bind_product_media(product_id, payload)


def _insert_product_row(cur: Any, payload: dict[str, Any]) -> int:
    category_id = _get_category_id(cur, payload["categoryKey"])
    size_prices = _normalize_size_prices(payload.get("sizePrices"), payload.get("sizes", []))
    price = size_prices[0]["price"] if size_prices else Decimal(str(payload.get("price", 0) or 0))
    stock = _sum_size_stock(size_prices) if size_prices else inventory_policy.parse_stock(payload.get("stock", 0))
    product_code = str(payload["productCode"]).strip()
    sku = str(payload["sku"]).strip()
    color_group = str(payload.get("colorGroup") or payload.get("familyCode") or product_code).strip()
    cur.execute(
        """
        INSERT INTO products (
          category_id, slug, sku, product_code, style_code, color_group, color_name, color_hex,
          price, stock, featured, origin, main_image_url, size_chart_image_url, description_image_url,
          is_active, created_at, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE, NOW(), NOW())
        RETURNING id
        """,
        (
            category_id,
            payload["slug"],
            sku,
            product_code,
            normalize_style_code(product_code, color_group, sku),
            color_group,
            payload.get("colorName", ""),
            payload.get("colorHex", ""),
            price,
            stock,
            bool(payload.get("featured")),
            payload.get("origin", ""),
            payload["image"],
            payload.get("sizeChartImage", ""),
            payload.get("descriptionImage", ""),
        ),
    )
    product_id = int(cur.fetchone()["id"])
    _write_product_details(cur, product_id, {**payload, "price": price, "sizePrices": size_prices})
    return product_id


def create_products_batch(payload: dict[str, Any]) -> list[dict[str, Any]]:
    details = _normalize_product_details(payload)
    variants = payload.get("variants") or []
    if not variants:
        raise ValueError("Missing field: variants")
    family_code = str(payload.get("familyCode") or payload.get("colorGroup") or payload.get("productCode") or "").strip()
    if not family_code:
        raise ValueError("Missing field: familyCode")

    created_ids: list[int] = []
    with get_connection() as conn:
        with conn.cursor() as cur:
            for index, raw_variant in enumerate(variants, start=1):
                variant = raw_variant or {}
                variant_product_code = str(variant.get("productCode") or "").strip() or f"{family_code}-{index:02d}"
                variant_slug = str(variant.get("slug") or variant_product_code).strip().lower().replace(" ", "-")
                image_urls = [str(item).strip() for item in (variant.get("imageUrls") or variant.get("gallery") or []) if str(item).strip()]
                if not image_urls:
                    raise ValueError(f"Missing field: variants[{index}].imageUrls")
                size_prices = _normalize_size_prices(variant.get("sizePrices"), details["sizes"])
                if len(size_prices) != len(details["sizes"]):
                    raise ValueError(f"Missing field: variants[{index}].sizePrices")
                stock = _sum_size_stock(size_prices)
                payload_row = {
                    "categoryKey": payload["categoryKey"],
                    "slug": variant_slug,
                    "sku": str(variant.get("sku") or variant_product_code).strip(),
                    "productCode": variant_product_code,
                    "colorGroup": family_code,
                    "colorName": str(variant.get("colorName") or "").strip(),
                    "colorHex": str(variant.get("colorHex") or "").strip(),
                    "stock": stock,
                    "featured": bool(payload.get("featured")),
                    "origin": str(payload.get("origin") or "").strip(),
                    "image": image_urls[0],
                    "gallery": image_urls,
                    "sizes": details["sizes"],
                    "sizePrices": size_prices,
                    "name": details["name"],
                    "summary": details["summary"],
                    "description": details["description"],
                    "sizeChartImage": details["sizeChartImage"],
                    "descriptionImage": details["descriptionImage"],
                }
                created_ids.append(_insert_product_row(cur, payload_row))
        conn.commit()
    return [product for product in (get_product_by_id(product_id) for product_id in created_ids) if product]


def create_product(payload: dict[str, Any]) -> dict[str, Any]:
    payload = {**payload, **_normalize_product_details(payload)}
    with get_connection() as conn:
        with conn.cursor() as cur:
            product_id = _insert_product_row(cur, payload)
            _bind_product_media(product_id, payload)
        conn.commit()
    return get_product_by_id(product_id)  # type: ignore[return-value]


def update_product(product_id: int, payload: dict[str, Any]) -> dict[str, Any] | None:
    details = _normalize_product_details(payload)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, color_group, featured FROM products WHERE id = %s AND is_active = TRUE FOR UPDATE",
                (product_id,),
            )
            existing_product = cur.fetchone()
            if not existing_product:
                return None
            category_id = _get_category_id(cur, payload["categoryKey"])
            next_color_group = str(
                payload.get("colorGroup")
                or payload.get("familyCode")
                or existing_product.get("color_group")
                or payload["productCode"]
            ).strip()
            size_prices = _normalize_size_prices(payload.get("sizePrices"), details["sizes"])
            price = size_prices[0]["price"] if size_prices else Decimal(str(payload.get("price", 0) or 0))
            stock = _sum_size_stock(size_prices) if size_prices else inventory_policy.parse_stock(payload.get("stock", 0))
            cur.execute(
                """
                UPDATE products
                SET category_id = %s,
                    slug = %s,
                    sku = %s,
                    product_code = %s,
                    style_code = %s,
                    color_group = %s,
                    color_name = %s,
                    color_hex = %s,
                    price = %s,
                    stock = %s,
                    featured = %s,
                    origin = %s,
                    main_image_url = %s,
                    size_chart_image_url = %s,
                    description_image_url = %s,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (
                    category_id,
                    payload["slug"],
                    payload["sku"],
                    payload["productCode"],
                    normalize_style_code(payload["productCode"], next_color_group, payload["sku"]),
                    next_color_group,
                    payload.get("colorName", ""),
                    payload.get("colorHex", ""),
                    price,
                    stock,
                    bool(payload.get("featured", existing_product["featured"])),
                    payload.get("origin", ""),
                    payload["image"],
                    details["sizeChartImage"],
                    details["descriptionImage"],
                    product_id,
                ),
            )
            _write_product_details(cur, product_id, {**payload, **details, "price": price, "sizePrices": size_prices})
            _bind_product_media(product_id, payload)
        conn.commit()
    return get_product_by_id(product_id)



def temporary_balance(size_code, base, previous, target):
    """The entered balance is before the transfer; pending is an absolute target."""
    moved = target - previous
    if moved > base:
        raise ValueError(f'{size_code}：临时库存剩余 {base} 件，本次需转入 {moved} 件，还差 {moved-base} 件。')
    return _parse_non_negative_int(base - moved, '临时库存')


def update_product_inventory(
    product_id: int,
    size_stocks: dict[str, Any],
    contract_pending_by_size: dict[str, Any] | None = None,
    pending_inbound_by_size: dict[str, Any] | None = None,
    pending_inspection_by_size: dict[str, Any] | None = None,
    temporary_inbound_by_size: dict[str, Any] | None = None,
    defective_pending_by_size: dict[str, Any] | None = None,
    receipt_extra_by_size: dict[str, Any] | None = None,
    temporary_stock_by_size: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    normalized: dict[str, int] = {}
    for size_code, stock_value in (size_stocks or {}).items():
        size_key = str(size_code or "").strip()
        if not size_key:
            continue
        stock = inventory_policy.parse_stock(stock_value, f"size stock for {size_key}")
        normalized[size_key] = stock

    normalized_contract_pending: dict[str, int] = {}
    for size_code, pending_value in (contract_pending_by_size or {}).items():
        size_key = str(size_code or "").strip()
        if not size_key:
            continue
        normalized_contract_pending[size_key] = _parse_non_negative_int(
            pending_value, f"contract pending for {size_key}"
        )

    normalized_inbound = {str(size): _parse_non_negative_int(value, f"pending inbound for {size}") for size, value in (pending_inbound_by_size or {}).items()}
    inspection = {str(k): _parse_non_negative_int(v,"待验货") for k,v in (pending_inspection_by_size or {}).items()}
    temporary_stock = {str(k): _parse_non_negative_int(v, "临时库存") for k, v in (temporary_stock_by_size or {}).items()}
    temporary = {str(k): _parse_non_negative_int(v, "临时待入库") for k,v in (temporary_inbound_by_size or {}).items()}
    defective = {str(k): _parse_non_negative_int(v, "次品") for k,v in (defective_pending_by_size or {}).items()}
    receipt_extra = {str(k): _parse_non_negative_int(v, "本次超收") for k,v in (receipt_extra_by_size or {}).items()}
    if not normalized and not normalized_contract_pending and not normalized_inbound and not inspection and not temporary_stock and not temporary and not defective:
        raise ValueError("Missing field: sizeStocks")

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM products WHERE id = %s FOR UPDATE", (product_id,))
            if not cur.fetchone():
                return None

            cur.execute(
                """
                SELECT size_code, stock, contract_pending, pending_inbound, pending_inspection, temporary_stock, temporary_inbound, defective_pending
                FROM product_size_prices
                WHERE product_id = %s
                ORDER BY sort_order, id
                FOR UPDATE
                """,
                (product_id,),
            )
            rows = cur.fetchall()
            if not rows:
                raise ValueError("Product has no size inventory")

            existing_sizes = [str(row["size_code"]) for row in rows]
            requested = set(normalized) | set(normalized_contract_pending) | set(normalized_inbound) | set(inspection) | set(temporary_stock) | set(temporary) | set(defective) | set(receipt_extra)
            unknown_sizes = sorted(requested - set(existing_sizes))
            if unknown_sizes:
                raise ValueError(f"Unknown sizes: {', '.join(unknown_sizes)}")

            has_transfers = normalized_contract_pending or normalized_inbound or inspection or receipt_extra
            ledger = inventory_overdelivery.states(cur, [product_id]) if has_transfers else {}

            for row in rows:
                size_code = row['size_code']
                if size_code not in requested: continue
                stock = normalized.get(size_code, row['stock'])
                updates = {}
                for values,key in [(normalized_contract_pending,'contractPending'),(normalized_inbound,'pendingInbound'),(inspection,'pendingInspection'),(receipt_extra,'receiptExtra')]:
                    if size_code in values: updates[key]=values[size_code]
                pending, inspect, inbound = row['contract_pending'], row['pending_inspection'], row['pending_inbound']
                if updates:
                    state_row = inventory_overdelivery.attach(row, ledger.get((product_id, size_code)))
                    pending, inspect, inbound, excess = inventory_overdelivery.transition(state_row, updates)
                    if any(value != state_row[field] for field, value in excess.items()):
                        inventory_overdelivery.save(cur, product_id, size_code, excess)
                next_defective = defective.get(size_code, row['defective_pending'])
                if updates or size_code in defective:
                    validate_defective_reservation(next_defective, inspect, size_code)
                target = temporary.get(size_code, row['temporary_inbound'])
                remaining = temporary_balance(size_code, temporary_stock.get(size_code, row['temporary_stock']),
                                              row['temporary_inbound'], target)
                cur.execute('''UPDATE product_size_prices SET stock=%s, contract_pending=%s, pending_inspection=%s,
                               pending_inbound=%s, temporary_stock=%s, temporary_inbound=%s, defective_pending=%s
                               WHERE product_id=%s AND size_code=%s''',
                            (stock, pending, inspect, inbound, remaining, target, next_defective, product_id, size_code))

            cur.execute(
                "SELECT COALESCE(SUM(stock), 0) AS total_stock FROM product_size_prices WHERE product_id = %s",
                (product_id,),
            )
            total_stock = inventory_policy.parse_stock((cur.fetchone() or {}).get("total_stock") or 0, "商品库存合计")
            cur.execute(
                """
                UPDATE products
                SET stock = %s,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (total_stock, product_id),
            )
        conn.commit()

    return get_product_by_id(product_id, include_contract_pending=True, include_inactive=True)


def apply_inventory_import(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Apply validated absolute inventory values as one optimistic transaction."""
    if not rows:
        return {"updatedRows": 0, "updatedFields": 0, "updatedProducts": 0}

    affected_products: set[int] = set()
    updated_rows = 0
    updated_fields = 0
    with get_connection() as conn:
        with conn.cursor() as cur:
            # Lock rows in a stable order so concurrent imports cannot deadlock
            # when their spreadsheets list products in different orders.
            ordered_rows = sorted(rows, key=lambda row: (int(row["productId"]), str(row["sizeCode"])))
            cur.execute("SELECT id FROM products WHERE id=ANY(%s) ORDER BY id FOR UPDATE", (sorted({int(row['productId']) for row in ordered_rows}),))
            cur.fetchall()
            ledger = inventory_overdelivery.states(cur, sorted({int(r['productId']) for r in ordered_rows}))
            for row in ordered_rows:
                product_id = int(row["productId"])
                size_code = str(row["sizeCode"])
                cur.execute(
                    """
                    SELECT
                      p.id AS product_id,
                       COALESCE(NULLIF(p.sku, ''), p.product_code, '') AS sku,
                       p.color_name,
                       pc.category_key,
                       COALESCE(NULLIF(pt.name, ''), NULLIF(pte.name, ''), p.product_code, p.sku, '') AS title,
                       psp.size_code,
                       psp.stock,
                       psp.contract_pending, psp.pending_inbound, psp.pending_inspection, psp.temporary_stock, psp.temporary_inbound, psp.defective_pending
                    FROM product_size_prices psp
                    JOIN products p ON p.id = psp.product_id
                    JOIN product_categories pc ON pc.id = p.category_id
                    LEFT JOIN product_translations pt
                      ON pt.product_id = p.id AND pt.lang_code = 'zh'
                    LEFT JOIN product_translations pte
                      ON pte.product_id = p.id AND pte.lang_code = 'en'
                    WHERE psp.product_id = %s AND psp.size_code = %s
                    FOR UPDATE OF psp
                    """,
                    (product_id, size_code),
                )
                current = cur.fetchone()
                if not current:
                    raise ValueError(f"Product or size not found: {product_id} / {size_code}")
                identity_fields = {
                    "sku": (str(current["sku"] or ""), str(row.get("sku") or "")),
                    "title": (str(current["title"] or ""), str(row.get("title") or "")),
                    "color": (str(current["color_name"] or ""), str(row.get("colorName") or "")),
                    "category": (str(current["category_key"] or ""), str(row.get("categoryKey") or "")),
                }
                mismatches = [label for label, (actual, expected) in identity_fields.items() if actual != expected]
                if mismatches:
                    raise ValueError(f"Identity changed for {product_id} / {size_code}: {', '.join(mismatches)}")

                state = inventory_overdelivery.attach(current, ledger.get((product_id,size_code)))
                changes, markers = inventory_import_changes(row, state)
                if changes:
                    if markers and any(value != state[field] for field,value in markers.items()):
                        inventory_overdelivery.save(cur, product_id, size_code, markers)
                    assignments = ', '.join(f'{IMPORT_FIELDS[k][1]} = %s' for k in changes)
                    cur.execute(f"UPDATE product_size_prices SET {assignments} WHERE product_id=%s AND size_code=%s",
                                (*changes.values(),product_id,size_code))
                    affected_products.add(product_id)
                    updated_rows += 1
                    updated_fields += len(changes)

            for product_id in sorted(affected_products):
                cur.execute('SELECT COALESCE(SUM(stock),0) AS total FROM product_size_prices WHERE product_id=%s', (product_id,))
                total = inventory_policy.parse_stock(cur.fetchone()['total'], '商品库存合计')
                cur.execute('UPDATE products SET stock=%s,updated_at=clock_timestamp() WHERE id=%s', (total, product_id))
        conn.commit()
    return {
        "updatedRows": updated_rows,
        "updatedFields": updated_fields,
        "updatedProducts": len(affected_products),
    }


def delete_product(product_id: int) -> dict[str, Any] | None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id
                FROM products
                WHERE id = %s AND is_active = TRUE FOR UPDATE
                """,
                (product_id,),
            )
            row = cur.fetchone()
            if not row:
                conn.commit()
                return None
            if any(inventory_overdelivery.contract_totals(cur, [product_id]).values()):
                raise ValueError('商品被有效采购合同引用，请先核对并作废合同；商品保持原状态')

            has_related_orders = False
            action = "deleted"
            if row is not None:
                cur.execute("SELECT COUNT(*) AS total FROM order_items WHERE product_id = %s", (product_id,))
                order_row = cur.fetchone()
                if order_row and int(order_row["total"]) > 0:
                    has_related_orders = True

                cur.execute('SELECT 1 FROM product_size_prices WHERE product_id=%s AND (stock<0 OR contract_pending>0 OR pending_inspection>0 OR pending_inbound>0 OR temporary_stock>0 OR temporary_inbound>0 OR defective_pending>0) LIMIT 1', (product_id,))
                if cur.fetchone():
                    has_related_orders = True
                cur.execute('SELECT 1 FROM inventory_overdelivery WHERE product_id=%s AND (used>0 OR normal_received>0) LIMIT 1', (product_id,))
                if cur.fetchone():
                    # Cumulative allowance must survive even after every current
                    # stage and stock balance has been cleared.
                    has_related_orders = True
                if has_related_orders:
                    cur.execute(
                        """
                        UPDATE products
                        SET is_active = FALSE,
                            updated_at = NOW()
                        WHERE id = %s AND is_active = TRUE
                        """,
                        (product_id,),
                    )
                    action = "hidden"
                else:
                    cur.execute(
                        """
                        DELETE FROM products
                        WHERE id = %s AND is_active = TRUE
                        """,
                        (product_id,),
                    )

                cur.execute(
                    """
                    SELECT section_product_ids, collection_product_ids
                    FROM homepage_configs
                    WHERE id = 1
                    """
                )
                row = cur.fetchone()
                if row:
                    cur.execute("SELECT id FROM products WHERE is_active = TRUE ORDER BY id")
                    valid_product_ids = {int(item["id"]) for item in cur.fetchall()}
                    defaults = _default_homepage_config()
                    section_product_ids = _filter_section_product_map(
                        _normalize_home_section_products(
                            _parse_json_text(row.get("section_product_ids"), defaults["sectionProductIds"])
                        ),
                        valid_product_ids,
                        limit=5,
                    )
                    collection_product_ids = _filter_section_product_map(
                        _normalize_collection_section_products(
                            _parse_json_text(
                                row.get("collection_product_ids"), defaults["collectionProductIds"]
                            )
                        ),
                        valid_product_ids,
                        limit=None,
                    )
                    cur.execute(
                        """
                        UPDATE homepage_configs
                        SET section_product_ids = %s,
                            collection_product_ids = %s,
                            updated_at = NOW()
                        WHERE id = 1
                        """,
                        (
                            json.dumps(section_product_ids, ensure_ascii=False),
                            json.dumps(collection_product_ids, ensure_ascii=False),
                        ),
                    )
        conn.commit()
    return {"action": action, "hasRelatedOrders": has_related_orders}


def restore_product(product_id: int) -> bool:
    """Restore an inactive color SKU without changing its inventory or history."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            # Serialize against category deletion so a restored product cannot
            # be placed back into a category that is being disabled.
            cur.execute('SELECT pg_advisory_xact_lock(%s)', (catalog_order.CATEGORY_ORDER_LOCK,))
            cur.execute(
                '''SELECT p.is_active, p.product_code, pc.is_active AS category_active
                   FROM products p JOIN product_categories pc ON pc.id = p.category_id
                   WHERE p.id = %s FOR UPDATE OF p''',
                (product_id,),
            )
            row = cur.fetchone()
            if not row:
                return False
            if row['is_active']:
                raise ValueError('该商品已经启用，请刷新列表')
            if not row['category_active']:
                raise ValueError('商品所属分类已停用，请先处理分类后再恢复商品')
            if row['product_code']:
                cur.execute(
                    '''SELECT 1 FROM products WHERE id <> %s AND is_active = TRUE
                       AND LOWER(product_code) = LOWER(%s) LIMIT 1''',
                    (product_id, row['product_code']),
                )
                if cur.fetchone():
                    raise ValueError('该商品的颜色商品编码已被其他启用商品使用，请先处理重复编码')
            cur.execute(
                'UPDATE products SET is_active = TRUE, updated_at = clock_timestamp() WHERE id = %s',
                (product_id,),
            )
        conn.commit()
    return True


def count_products() -> int:
    row = _fetch_one("SELECT COUNT(*) AS total FROM products WHERE is_active = TRUE")
    return int(row["total"]) if row else 0


def count_units_in_stock() -> int:
    row = _fetch_one("SELECT COALESCE(SUM(" + inventory_policy.available_sql("p") + "),0) AS total FROM products p WHERE p.is_active=TRUE")
    return int(row["total"]) if row else 0


def _build_banner_result(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    banner_ids = [int(row["id"]) for row in rows]
    translation_rows = _fetch_all(
        """
        SELECT banner_id, lang_code, title, subtitle, cta_label
        FROM banner_translations
        WHERE banner_id = ANY(%s)
        ORDER BY banner_id, lang_code
        """,
        (banner_ids,),
    )
    titles = {banner_id: _empty_bundle() for banner_id in banner_ids}
    subtitles = {banner_id: _empty_bundle() for banner_id in banner_ids}
    cta_labels = {banner_id: _empty_bundle() for banner_id in banner_ids}
    for row in translation_rows:
        banner_id = int(row["banner_id"])
        lang = row["lang_code"]
        titles[banner_id][lang] = row["title"] or ""
        subtitles[banner_id][lang] = row["subtitle"] or ""
        cta_labels[banner_id][lang] = row["cta_label"] or ""
    return [
        {
            "id": int(row["id"]),
            "image": row["image_url"],
            "ctaPath": row["cta_path"],
            "title": titles[int(row["id"])],
            "subtitle": subtitles[int(row["id"])],
            "ctaLabel": cta_labels[int(row["id"])],
        }
        for row in rows
    ]


def list_banners() -> list[dict[str, Any]]:
    rows = _fetch_all(
        """
        SELECT id, image_url, cta_path
        FROM banners
        WHERE is_active = TRUE
        ORDER BY sort_order, id
        """
    )
    return _build_banner_result(rows)


def get_banner_by_id(banner_id: int) -> dict[str, Any] | None:
    rows = _fetch_all(
        "SELECT id, image_url, cta_path FROM banners WHERE id = %s AND is_active = TRUE",
        (banner_id,),
    )
    items = _build_banner_result(rows)
    return items[0] if items else None


def _write_banner_details(cur: Any, banner_id: int, payload: dict[str, Any]) -> None:
    cur.execute("DELETE FROM banner_translations WHERE banner_id = %s", (banner_id,))
    for lang in SUPPORTED_LANGS:
        cur.execute(
            """
            INSERT INTO banner_translations (banner_id, lang_code, title, subtitle, cta_label)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                banner_id,
                lang,
                payload["title"][lang],
                payload["subtitle"][lang],
                payload["ctaLabel"][lang],
            ),
        )


def create_banner(payload: dict[str, Any]) -> dict[str, Any]:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO banners (image_url, cta_path, sort_order, is_active, created_at, updated_at)
                VALUES (%s, %s, COALESCE((SELECT MAX(sort_order) + 1 FROM banners), 1), TRUE, NOW(), NOW())
                RETURNING id
                """,
                (payload["image"], payload.get("ctaPath", "/shop")),
            )
            banner_id = int(cur.fetchone()["id"])
            _write_banner_details(cur, banner_id, payload)
        conn.commit()
    return get_banner_by_id(banner_id)  # type: ignore[return-value]


def update_banner(banner_id: int, payload: dict[str, Any]) -> dict[str, Any] | None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM banners WHERE id = %s AND is_active = TRUE", (banner_id,))
            if not cur.fetchone():
                return None
            cur.execute(
                """
                UPDATE banners
                SET image_url = %s,
                    cta_path = %s,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (payload["image"], payload.get("ctaPath", "/shop"), banner_id),
            )
            _write_banner_details(cur, banner_id, payload)
        conn.commit()
    return get_banner_by_id(banner_id)


def delete_banner(banner_id: int) -> bool:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE banners SET is_active = FALSE, updated_at = NOW() WHERE id = %s AND is_active = TRUE RETURNING id",
                (banner_id,),
            )
            deleted = cur.fetchone() is not None
        conn.commit()
    return deleted


def count_banners() -> int:
    row = _fetch_one("SELECT COUNT(*) AS total FROM banners WHERE is_active = TRUE")
    return int(row["total"]) if row else 0


def _parse_json_text(value: str | None, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return fallback


def _normalize_home_banner_ids(value: Any) -> dict[str, int]:
    result = {key: 0 for key in HOME_SECTION_KEYS}
    if not isinstance(value, dict):
        return result
    for key in HOME_SECTION_KEYS:
        raw = value.get(key)
        try:
            banner_id = int(raw)
        except (TypeError, ValueError):
            banner_id = 0
        result[key] = banner_id if banner_id > 0 else 0
    return result


def _normalize_home_banner_images(value: Any) -> dict[str, str]:
    result = {key: "" for key in HOME_SECTION_KEYS}
    if not isinstance(value, dict):
        return result
    for key in HOME_SECTION_KEYS:
        result[key] = str(value.get(key, "") or "").strip()
    return result


def _normalize_section_product_map(value: Any, *, limit: int | None = None) -> dict[str, list[int]]:
    result = {key: [] for key in HOME_SECTION_KEYS}
    if not isinstance(value, dict):
        return result
    for key in HOME_SECTION_KEYS:
        rows = value.get(key)
        if not isinstance(rows, list):
            continue
        seen: set[int] = set()
        normalized: list[int] = []
        for item in rows:
            try:
                product_id = int(item)
            except (TypeError, ValueError):
                continue
            if product_id < 1 or product_id in seen:
                continue
            seen.add(product_id)
            normalized.append(product_id)
        result[key] = normalized[:limit] if limit is not None else normalized
    return result


def _normalize_home_section_products(value: Any) -> dict[str, list[int]]:
    return _normalize_section_product_map(value, limit=5)


def _normalize_collection_section_products(value: Any) -> dict[str, list[int]]:
    return _normalize_section_product_map(value, limit=None)


def _filter_section_product_map(
    value: dict[str, list[int]], valid_product_ids: set[int], *, limit: int | None = None
) -> dict[str, list[int]]:
    result = {key: [] for key in HOME_SECTION_KEYS}
    for key in HOME_SECTION_KEYS:
        rows = value.get(key) or []
        filtered = [product_id for product_id in rows if product_id in valid_product_ids]
        result[key] = filtered[:limit] if limit is not None else filtered
    return result


def _normalize_home_category_keys(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        key = str(item or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(key)
    return result[:5]


def _default_homepage_config() -> dict[str, Any]:
    banners = list_banners()
    return {
        "heroBanners": {
            "bestSeller": str(banners[0]["image"]) if len(banners) > 0 else "",
            "newArrival": str(banners[1]["image"]) if len(banners) > 1 else "",
            "specialPrice": str(banners[2]["image"]) if len(banners) > 2 else "",
        },
        "sectionProductIds": {
            "bestSeller": [],
            "newArrival": [],
            "specialPrice": [],
        },
        "collectionProductIds": {
            "bestSeller": [],
            "newArrival": [],
            "specialPrice": [],
        },
        "displayCategoryKeys": [],
    }


def get_homepage_config() -> dict[str, Any]:
    row = _fetch_one(
        """
        SELECT hero_banner_ids, hero_banner_images, section_product_ids, collection_product_ids, display_category_keys
        FROM homepage_configs
        WHERE id = 1
        """
    )
    defaults = _default_homepage_config()
    if not row:
        return defaults

    hero_banners = _normalize_home_banner_images(
        _parse_json_text(row.get("hero_banner_images"), defaults["heroBanners"])
    )
    legacy_banner_images = {}
    for key, banner_id in _normalize_home_banner_ids(_parse_json_text(row.get("hero_banner_ids"), {})).items():
        banner = get_banner_by_id(banner_id) if banner_id else None
        legacy_banner_images[key] = str(banner["image"]) if banner else ""
    section_product_ids = _normalize_home_section_products(
        _parse_json_text(row.get("section_product_ids"), defaults["sectionProductIds"])
    )
    collection_product_ids = _normalize_collection_section_products(
        _parse_json_text(row.get("collection_product_ids"), defaults["collectionProductIds"])
    )
    display_category_keys = _normalize_home_category_keys(
        _parse_json_text(row.get("display_category_keys"), defaults["displayCategoryKeys"])
    )
    valid_product_rows = _fetch_all("SELECT id FROM products WHERE is_active = TRUE ORDER BY id")
    valid_product_ids = {int(item["id"]) for item in valid_product_rows}
    section_product_ids = _filter_section_product_map(section_product_ids, valid_product_ids, limit=5)
    collection_product_ids = _filter_section_product_map(
        collection_product_ids, valid_product_ids, limit=None
    )

    for key in HOME_SECTION_KEYS:
        if not hero_banners[key]:
            hero_banners[key] = legacy_banner_images.get(key) or defaults["heroBanners"][key]

    config = {
        "heroBanners": hero_banners,
        "sectionProductIds": section_product_ids,
        "collectionProductIds": collection_product_ids,
        "displayCategoryKeys": display_category_keys,
    }
    return catalog_order.arrange_config(
        config,
        _fetch_all('SELECT p.id,p.category_id,pc.sort_order FROM products p JOIN product_categories pc ON pc.id=p.category_id'),
        _fetch_all('SELECT id,category_key,sort_order FROM product_categories WHERE is_active=TRUE'),
    )


def save_homepage_config(payload: dict[str, Any]) -> dict[str, Any]:
    hero_banners = _normalize_home_banner_images(payload.get("heroBanners"))
    section_product_ids = _normalize_home_section_products(payload.get("sectionProductIds"))
    collection_product_ids = _normalize_collection_section_products(payload.get("collectionProductIds"))
    display_category_keys = _normalize_home_category_keys(payload.get("displayCategoryKeys"))

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO homepage_configs (
                    id, hero_banner_ids, hero_banner_images, section_product_ids,
                    collection_product_ids, display_category_keys, updated_at
                )
                VALUES (1, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (id) DO UPDATE
                SET hero_banner_ids = EXCLUDED.hero_banner_ids,
                    hero_banner_images = EXCLUDED.hero_banner_images,
                    section_product_ids = EXCLUDED.section_product_ids,
                    collection_product_ids = EXCLUDED.collection_product_ids,
                    display_category_keys = EXCLUDED.display_category_keys,
                    updated_at = NOW()
                """,
                (
                    json.dumps({}, ensure_ascii=False),
                    json.dumps(hero_banners, ensure_ascii=False),
                    json.dumps(section_product_ids, ensure_ascii=False),
                    json.dumps(collection_product_ids, ensure_ascii=False),
                    json.dumps(display_category_keys, ensure_ascii=False),
                ),
            )
        conn.commit()
    return get_homepage_config()


def _build_category_result(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    category_ids = [int(row["id"]) for row in rows]
    translation_rows = _fetch_all(
        """
        SELECT category_id, lang_code, label
        FROM product_category_translations
        WHERE category_id = ANY(%s)
        ORDER BY category_id, lang_code
        """,
        (category_ids,),
    )
    product_count_rows = _fetch_all(
        """
        SELECT category_id, COUNT(*) AS total
        FROM products
        WHERE category_id = ANY(%s) AND is_active = TRUE
        GROUP BY category_id
        """,
        (category_ids,),
    )

    labels = {category_id: _empty_bundle() for category_id in category_ids}
    product_counts = {category_id: 0 for category_id in category_ids}

    for row in translation_rows:
        labels[int(row["category_id"])][row["lang_code"]] = row["label"] or ""
    for row in product_count_rows:
        product_counts[int(row["category_id"])] = int(row["total"])

    return [
        {
            "id": int(row["id"]),
            "key": row["category_key"],
            "label": labels[int(row["id"])].get(DEFAULT_LANG, ""),
            "labels": labels[int(row["id"])],
            "sortOrder": int(row["sort_order"]),
            "isActive": bool(row["is_active"]),
            "productCount": product_counts[int(row["id"])],
            "createdAt": _iso(row["created_at"]),
        }
        for row in rows
    ]


def list_categories(*, include_inactive: bool = False) -> list[dict[str, Any]]:
    query = """
        SELECT id, category_key, sort_order, is_active, created_at
        FROM product_categories
    """
    params: tuple[Any, ...] = ()
    if not include_inactive:
        query += " WHERE is_active = TRUE"
    query += " ORDER BY sort_order, id"
    return _build_category_result(_fetch_all(query, params))


def get_category_by_id(category_id: int) -> dict[str, Any] | None:
    rows = _fetch_all(
        """
        SELECT id, category_key, sort_order, is_active, created_at
        FROM product_categories
        WHERE id = %s
        """,
        (category_id,),
    )
    items = _build_category_result(rows)
    return items[0] if items else None


def category_key_exists(category_key: str, *, exclude_id: int | None = None) -> bool:
    query = "SELECT 1 FROM product_categories WHERE LOWER(category_key) = LOWER(%s)"
    params: list[Any] = [category_key]
    if exclude_id is not None:
        query += " AND id <> %s"
        params.append(exclude_id)
    return _fetch_one(query, tuple(params)) is not None


def _normalize_category_payload(payload: dict[str, Any]) -> dict[str, Any]:
    labels = payload.get("labels") or payload.get("name") or {}
    if not isinstance(labels, dict):
        raise ValueError("Invalid field: labels")
    category_key = str(payload.get("key") or payload.get("categoryKey") or "").strip().lower()
    if not category_key:
        raise ValueError("Missing field: key")
    normalized_labels = {lang: str(labels.get(lang, "")).strip() for lang in SUPPORTED_LANGS}
    if any(not normalized_labels[lang] for lang in SUPPORTED_LANGS):
        raise ValueError("Missing field: labels")
    sort_order = int(payload.get("sortOrder") or 0)
    return {
        "key": category_key,
        "labels": normalized_labels,
        "sortOrder": sort_order,
    }


def _write_category_translations(cur: Any, category_id: int, labels: dict[str, str]) -> None:
    cur.execute("DELETE FROM product_category_translations WHERE category_id = %s", (category_id,))
    for lang in SUPPORTED_LANGS:
        cur.execute(
            """
            INSERT INTO product_category_translations (category_id, lang_code, label)
            VALUES (%s, %s, %s)
            """,
            (category_id, lang, labels[lang]),
        )


def create_category(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = _normalize_category_payload(payload)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT pg_advisory_xact_lock(%s)', (catalog_order.CATEGORY_ORDER_LOCK,))
            cur.execute(
                """
                INSERT INTO product_categories (category_key, sort_order, is_active, created_at)
                VALUES (%s, %s, TRUE, NOW())
                RETURNING id
                """,
                (normalized["key"], normalized["sortOrder"]),
            )
            category_id = int(cur.fetchone()["id"])
            _write_category_translations(cur, category_id, normalized["labels"])
        conn.commit()
    return get_category_by_id(category_id)  # type: ignore[return-value]


def update_category(category_id: int, payload: dict[str, Any]) -> dict[str, Any] | None:
    normalized = _normalize_category_payload(payload)
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT pg_advisory_xact_lock(%s)', (catalog_order.CATEGORY_ORDER_LOCK,))
            cur.execute("SELECT id FROM product_categories WHERE id = %s", (category_id,))
            if not cur.fetchone():
                return None
            cur.execute(
                """
                UPDATE product_categories
                SET category_key = %s,
                    sort_order = %s,
                    is_active = TRUE
                WHERE id = %s
                """,
                (normalized["key"], normalized["sortOrder"], category_id),
            )
            _write_category_translations(cur, category_id, normalized["labels"])
        conn.commit()
    return get_category_by_id(category_id)


def delete_category(category_id: int) -> bool:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT pg_advisory_xact_lock(%s)', (catalog_order.CATEGORY_ORDER_LOCK,))
            cur.execute(
                "SELECT COUNT(*) AS total FROM products WHERE category_id = %s AND is_active = TRUE",
                (category_id,),
            )
            row = cur.fetchone()
            if row and int(row["total"]) > 0:
                raise ValueError("Category has related products and cannot be deleted")
            cur.execute(
                """
                UPDATE product_categories
                SET is_active = FALSE
                WHERE id = %s AND is_active = TRUE
                RETURNING id
                """,
                (category_id,),
            )
            deleted = cur.fetchone() is not None
        conn.commit()
    return deleted


def list_category_labels(lang: str) -> list[dict[str, str]]:
    rows = _fetch_all(
        """
        SELECT pc.category_key, pct.label
        FROM product_categories pc
        JOIN product_category_translations pct
          ON pct.category_id = pc.id AND pct.lang_code = %s
        WHERE pc.is_active = TRUE
        ORDER BY pc.sort_order, pc.id
        """,
        (lang,),
    )
    return [{"key": row["category_key"], "label": row["label"]} for row in rows]


def _build_user_dict(row: dict[str, Any], *, include_password_hash: bool, company_name: bool) -> dict[str, Any]:
    item = {
        "id": int(row["id"]),
        "name": row["name"],
        "email": row["email"],
        "status": row["status"],
        "createdAt": _iso(row["created_at"]),
    }
    if "role" in row:
        item["role"] = row["role"] or "admin"
        from module_permissions import effective
        item["permissions"] = effective({"role": item["role"], "permissions": row.get("permissions")})
    if include_password_hash:
        item["passwordHash"] = row["password_hash"]
    if "linked_admin_user_id" in row:
        item["linkedAdminId"] = row["linked_admin_user_id"]
        item["linkedAdminName"] = row.get("linked_admin_name") or ""
    if company_name:
        item["companyName"] = row["company_name"] or ""
    return item


def list_admin_users(*, include_password_hash: bool = True) -> list[dict[str, Any]]:
    rows = _fetch_all(
        "SELECT id, name, email, password_hash, role, permissions, status, created_at FROM admin_users ORDER BY id"
    )
    return [_build_user_dict(row, include_password_hash=include_password_hash, company_name=False) for row in rows]


def get_admin_user_by_id(user_id: int, *, include_password_hash: bool = True) -> dict[str, Any] | None:
    row = _fetch_one(
        "SELECT id, name, email, password_hash, role, permissions, status, created_at FROM admin_users WHERE id = %s",
        (user_id,),
    )
    return _build_user_dict(row, include_password_hash=include_password_hash, company_name=False) if row else None


def get_admin_user_by_email(email: str, *, include_password_hash: bool = True) -> dict[str, Any] | None:
    row = _fetch_one(
        "SELECT id, name, email, password_hash, role, permissions, status, created_at FROM admin_users WHERE LOWER(email) = LOWER(%s)",
        (email,),
    )
    return _build_user_dict(row, include_password_hash=include_password_hash, company_name=False) if row else None


def count_admin_users() -> int:
    row = _fetch_one("SELECT COUNT(*) AS total FROM admin_users")
    return int(row["total"]) if row else 0


def count_active_admin_users(role: str | None = None) -> int:
    if role:
        row = _fetch_one(
            "SELECT COUNT(*) AS total FROM admin_users WHERE status = 'active' AND role = %s",
            (role,),
        )
    else:
        row = _fetch_one("SELECT COUNT(*) AS total FROM admin_users WHERE status = 'active'")
    return int(row["total"]) if row else 0


def create_admin_user(payload: dict[str, Any]) -> dict[str, Any]:
    row = _fetch_one(
        """
        INSERT INTO admin_users (name, email, password_hash, role, status, permissions, created_at, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s::jsonb, NOW(), NOW())
        RETURNING id
        """,
        (
            payload["name"],
            payload["email"],
            payload["passwordHash"],
            payload.get("role", "admin"),
            payload.get("status", "active"),
            json.dumps(payload["permissions"]) if "permissions" in payload else None,
        ),
    )
    return get_admin_user_by_id(int(row["id"]), include_password_hash=True)  # type: ignore[arg-type]


def update_admin_user(user_id: int, payload: dict[str, Any]) -> dict[str, Any] | None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM admin_users WHERE id = %s", (user_id,))
            if not cur.fetchone():
                return None
            fields = ["name = %s", "email = %s", "role = %s", "status = %s", "updated_at = NOW()"]
            params: list[Any] = [payload["name"], payload["email"], payload["role"], payload["status"]]
            if payload.get("passwordHash"):
                fields.insert(4, "password_hash = %s")
                params.append(payload["passwordHash"])
            if "permissions" in payload:
                fields.append("permissions = %s::jsonb")
                params.append(json.dumps(payload["permissions"]))
            params.append(user_id)
            cur.execute(f"UPDATE admin_users SET {', '.join(fields)} WHERE id = %s", tuple(params))
            cur.execute("UPDATE admin_sessions SET revoked_at=clock_timestamp() WHERE admin_user_id=%s AND revoked_at IS NULL", (user_id,))
            from flask import has_request_context, g
            if has_request_context() and getattr(g,'current_user',{}).get('id') == user_id: g.security_session_revoked = True
        conn.commit()
    return get_admin_user_by_id(user_id, include_password_hash=True)



def delete_admin_user(user_id: int) -> bool:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM admin_users WHERE id = %s RETURNING id", (user_id,))
            deleted = cur.fetchone() is not None
        conn.commit()
    return deleted


def list_store_users(*, include_password_hash: bool = True) -> list[dict[str, Any]]:
    rows = _fetch_all(
        "SELECT id, name, company_name, email, password_hash, status, created_at, linked_admin_user_id, (SELECT name FROM admin_users WHERE id=store_users.linked_admin_user_id) AS linked_admin_name FROM store_users ORDER BY id"
    )
    return [_build_user_dict(row, include_password_hash=include_password_hash, company_name=True) for row in rows]


def get_store_user_by_id(user_id: int, *, include_password_hash: bool = True) -> dict[str, Any] | None:
    row = _fetch_one(
        "SELECT id, name, company_name, email, password_hash, status, created_at, linked_admin_user_id, (SELECT name FROM admin_users WHERE id=store_users.linked_admin_user_id) AS linked_admin_name FROM store_users WHERE id = %s",
        (user_id,),
    )
    return _build_user_dict(row, include_password_hash=include_password_hash, company_name=True) if row else None


def get_store_user_by_email(email: str, *, include_password_hash: bool = True) -> dict[str, Any] | None:
    row = _fetch_one(
        "SELECT id, name, company_name, email, password_hash, status, created_at, linked_admin_user_id, (SELECT name FROM admin_users WHERE id=store_users.linked_admin_user_id) AS linked_admin_name FROM store_users WHERE LOWER(email) = LOWER(%s)",
        (email,),
    )
    return _build_user_dict(row, include_password_hash=include_password_hash, company_name=True) if row else None


def count_store_users() -> int:
    row = _fetch_one("SELECT COUNT(*) AS total FROM store_users")
    return int(row["total"]) if row else 0


def create_store_user(payload: dict[str, Any]) -> dict[str, Any]:
    row = _fetch_one(
        """
        INSERT INTO store_users (name, company_name, email, password_hash, status, created_at, updated_at)
        VALUES (%s, %s, %s, %s, %s, NOW(), NOW())
        RETURNING id
        """,
        (
            payload["name"],
            payload.get("companyName", ""),
            payload["email"],
            payload["passwordHash"],
            payload.get("status", "active"),
        ),
    )
    return get_store_user_by_id(int(row["id"]), include_password_hash=True)  # type: ignore[arg-type]


def update_store_user(user_id: int, payload: dict[str, Any]) -> dict[str, Any] | None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id,email,password_hash,status FROM store_users WHERE id = %s FOR UPDATE", (user_id,))
            old_user = cur.fetchone()
            if not old_user:
                return None
            fields = [
                "name = %s",
                "company_name = %s",
                "email = %s",
                "status = %s",
                "updated_at = NOW()",
            ]
            params: list[Any] = [
                payload["name"],
                payload.get("companyName", ""),
                payload["email"],
                payload["status"],
            ]
            if payload.get("passwordHash"):
                fields.insert(4, "password_hash = %s")
                params.append(payload["passwordHash"])
            params.append(user_id)
            cur.execute(f"UPDATE store_users SET {', '.join(fields)} WHERE id = %s", tuple(params))
            if payload['status'] != old_user['status'] or payload['email'] != old_user['email'] or (payload.get('passwordHash') and payload['passwordHash'] != old_user['password_hash']):
                cur.execute("UPDATE store_sessions SET revoked_at=clock_timestamp() WHERE store_user_id=%s AND revoked_at IS NULL", (user_id,))
        conn.commit()
    return get_store_user_by_id(user_id, include_password_hash=True)




def delete_store_user(user_id: int) -> bool:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM store_users WHERE id = %s RETURNING id", (user_id,))
            deleted = cur.fetchone() is not None
        conn.commit()
    return deleted


def create_admin_session(user_id: int) -> str:
    import security_core, sys
    return security_core.new_session(sys.modules[__name__], 'admin', user_id)


def get_admin_user_by_session_token(token: str) -> dict[str, Any] | None:
    import security_core, sys
    row = security_core.session(sys.modules[__name__], 'admin', token)
    if not row: return None
    return _build_user_dict(row, include_password_hash=False, company_name=False)


def delete_admin_session(token: str) -> None:
    import security_core, sys
    security_core.revoke(sys.modules[__name__], 'admin', token=token)


def delete_admin_sessions_for_user(user_id: int) -> None:
    import security_core, sys
    security_core.revoke(sys.modules[__name__], 'admin', user_id=user_id)


def list_orders(
    *, user_id: int | None = None, limit: int | None = None, order_ids: list[int] | None = None,
    include_weight: bool = False, include_stock: bool = False, include_version: bool = False,
) -> list[dict[str, Any]]:
    weight_column = ", psp.weight_grams AS current_weight_grams" if include_weight else ""
    stock_column = ", psp.stock AS current_stock" if include_stock else ""
    version_column = ", o.updated_at::text AS version" if include_version else ""
    weight_join = "LEFT JOIN product_size_prices psp ON psp.product_id=p.id AND psp.size_code=oi.size_code AND oi.size_code<>''" if include_weight or include_stock else ""
    query = f"""
        SELECT
          o.id,
          o.order_no,
          o.secondary_order_no,
          o.currency,
          o.exchange_rate,
          wp.printed_at AS warehouse_printed_at,
          wp.printed_by_name AS warehouse_printed_by_name,
          o.created_at,
          o.updated_at{version_column},
          o.status,
          o.cancelled_from_status,
          {inventory_policy.ORDER_STOCK_ON_PAYMENT_SQL} AS stock_on_payment,
          cr.cancel_request,
          o.store_user_id,
          o.owner_admin_id,
          o.created_by_admin_id,
          o.order_source,
          (SELECT name FROM admin_users WHERE id=o.owner_admin_id) AS owner_admin_name,
          su.name AS user_name,
          su.company_name,
          su.email AS user_email,
          o.contact_email,
          o.marketing_opt_in,
          o.first_name,
          o.last_name,
          oi.product_id,
          oi.product_name,
          oi.sku,
          oi.size_code,
          oi.quantity{weight_column}{stock_column},
          oi.price_source,
          oi.reference_price_usd,
          oi.unit_price,
          oi.total_price,
          p.product_code,
          p.color_group,
          pc.category_key,
          pct.label AS category_label,
          o.total_amount,
          o.contact_name,
          o.phone,
          o.country,
          o.address_line1,
          o.apartment,
          o.city,
          o.state,
          o.postal_code,
          o.tracking_no,
          o.payment_link,
          o.shipping_fee,
          o.label_pdf_url,
          o.label_image_urls,
          o.shipped_at,
          o.completed_at,
          o.shipping_address,
          o.note,
          o.cancellation_note,
          p.main_image_url
        FROM orders o
        JOIN store_users su ON su.id = o.store_user_id
        LEFT JOIN order_warehouse_prints wp ON wp.order_id = o.id
        LEFT JOIN LATERAL (SELECT to_jsonb(r) AS cancel_request FROM order_cancellation_requests r
          WHERE r.order_id=o.id ORDER BY r.id DESC LIMIT 1) cr ON TRUE
        LEFT JOIN order_items oi ON oi.order_id = o.id
        LEFT JOIN products p ON p.id = oi.product_id
        {weight_join}
        LEFT JOIN product_categories pc ON pc.id = p.category_id
        LEFT JOIN product_category_translations pct ON pct.category_id = pc.id AND pct.lang_code = %s
    """
    params: list[Any] = [DEFAULT_LANG]
    where = []
    if order_ids is not None:
        where.append("o.id = ANY(%s)")
        params.append(order_ids)
    if user_id is not None:
        where.append("o.store_user_id = %s")
        params.append(user_id)
    if where:
        query += " WHERE " + " AND ".join(where)
    query += " ORDER BY o.id DESC, oi.id ASC"
    rows = _fetch_all(query, tuple(params))
    grouped: dict[int, dict[str, Any]] = {}
    for row in rows:
        order_id = int(row["id"])
        if order_id not in grouped:
            grouped[order_id] = {
                "id": order_id,
                "orderNo": row["order_no"],
                "secondaryOrderNo": row["secondary_order_no"] or "",
                "currency": row.get("currency") or "USD",
                "exchangeRate": str(row["exchange_rate"]) if row["exchange_rate"] is not None else None,
                "warehousePrinted": row["warehouse_printed_at"] is not None,
                "warehousePrintedAt": _iso(row["warehouse_printed_at"]) if row["warehouse_printed_at"] else None,
                "warehousePrintedBy": row["warehouse_printed_by_name"] or "",
                "createdAt": _iso(row["created_at"]),
                "updatedAt": _iso(row["updated_at"]),
                **({"version": row["version"]} if include_version else {}),
                "status": row["status"],
                **order_cancel_policy.presentation(row['status'],row['cancelled_from_status'],row['cancel_request']),
                "stockOnPaymentEnabled": row['stock_on_payment'],
                "cancelReturnsStock": inventory_policy.order_stock_deducted(
                    row['status'], on_payment=row['stock_on_payment'],
                ),
                "cancelNote": row["cancellation_note"] if row["status"] == 'cancelled' else '',
                "ownerAdminId": row["owner_admin_id"],
                "ownerAdminName": row["owner_admin_name"] or "未分配",
                "createdByAdminId": row["created_by_admin_id"],
                "orderSource": row["order_source"],
                "userId": int(row["store_user_id"]),
                "userName": row["user_name"],
                "companyName": row["company_name"] or "",
                "userEmail": row["user_email"],
                "contactName": row["contact_name"],
                "contactValue": row.get("contact_email") or "",
                "phone": row["phone"],
                "country": row["country"] or "",
                "address": row.get("address_line1") or "",
                "apartment": row.get("apartment") or "",
                "city": row.get("city") or "",
                "state": row.get("state") or "",
                "zip": row.get("postal_code") or "",
                "shippingAddress": row["shipping_address"],
                "note": row["note"] or "",
                "totalAmount": _num(row["total_amount"]),
                "trackingNo": row.get("tracking_no") or "",
                "paymentLink": row.get("payment_link") or "",
                "shippingFee": _num(row.get("shipping_fee") or 0),
                "labelPdfUrl": row.get("label_pdf_url") or "",
                "labelImageUrls": _parse_label_image_urls(row),
                "shippedAt": _iso(row["shipped_at"]) if row.get("shipped_at") else "",
                "completedAt": _iso(row["completed_at"]) if row.get("completed_at") else "",
                "marketingOptIn": bool(row.get("marketing_opt_in")),
                "itemCount": 0,
                "items": [],
            }
        if row["product_id"] is not None:
            quantity = int(row["quantity"])
            grouped[order_id]["itemCount"] += quantity
            grouped[order_id]["items"].append(
                {
                    "productId": int(row["product_id"]),
                    "productName": row["product_name"] or "",
                    "sku": row["sku"] or "",
                    "productCode": row.get("product_code") or "",
                    "colorGroup": row.get("color_group") or "",
                    "categoryKey": row.get("category_key") or "",
                    "categoryLabel": row.get("category_label") or "",
                    "sizeCode": row["size_code"] or "",
                    **({"currentStock": row["current_stock"]} if include_stock else {}),
                    **({"unitWeightGrams": row["current_weight_grams"],
                        "lineWeightGrams": str(int(row["current_weight_grams"]) * quantity) if row["current_weight_grams"] is not None else None} if include_weight else {}),
                    "quantity": quantity,
                    "unitPrice": _num(row["unit_price"]) if row["unit_price"] is not None else 0,
                    "totalPrice": _num(row["total_price"]) if row["total_price"] is not None else 0,
                    "priceSource": row["price_source"],
                    "referencePriceUsd": _num(row["reference_price_usd"]) if row["reference_price_usd"] is not None else None,
                    "image": row.get("main_image_url") or "",
                }
            )
    items = list(grouped.values())
    if include_weight:
        for item in items:
            item.update(product_weights.summary(item["items"]))
    if limit is not None:
        items = items[:limit]
    return items


def get_order_by_id(order_id: int, *, include_weight: bool = False, include_stock: bool = False) -> dict[str, Any] | None:
    items = list_orders(order_ids=[order_id], include_weight=include_weight, include_stock=include_stock)
    return next((item for item in items if item["id"] == order_id), None)


def create_order(payload: dict[str, Any]) -> dict[str, Any]:
    quantity = _parse_non_negative_int(payload.get('quantity'), '商品数量')
    if quantity <= 0:
        raise ValueError('商品数量必须大于零')
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, company_name, email, status, linked_admin_user_id
                FROM store_users
                WHERE id = %s
                FOR SHARE
                """,
                (payload["userId"],),
            )
            user = cur.fetchone()
            if not user or user["status"] != "active":
                raise ValueError("Store user not found")

            size_code = str(payload.get("sizeCode", "")).strip()
            cur.execute(
                """
                SELECT p.id, p.sku, p.price, p.stock, pt.name
                FROM products p
                JOIN product_translations pt
                  ON pt.product_id = p.id AND pt.lang_code = %s
                WHERE p.id = %s AND p.is_active = TRUE
                FOR UPDATE
                """,
                (DEFAULT_LANG, payload["productId"]),
            )
            product = cur.fetchone()
            if not product:
                raise LookupError("Product not found")
            cur.execute('SELECT 1 FROM product_size_prices WHERE product_id=%s LIMIT 1', (payload['productId'],))
            if cur.fetchone() and not size_code:
                raise ValueError('请选择有效尺码')
            if not size_code and quantity > product['stock']:
                raise RuntimeError('Insufficient stock')

            if size_code:
                cur.execute(
                    """
                    SELECT price, stock
                    FROM product_size_prices
                    WHERE product_id = %s AND size_code = %s
                    FOR UPDATE
                    """,
                    (payload["productId"], size_code),
                )
                size_row = cur.fetchone()
                if not size_row:
                    raise LookupError("Size price not found")
                if int(payload["quantity"]) > int(size_row["stock"]):
                    raise RuntimeError("Insufficient stock")
                base_price = size_row["price"]
            else:
                base_price = product["price"]

            quantity = int(payload["quantity"])
            unit_price = base_price
            total_price = unit_price * quantity

            inventory_policy.adjust_stock(cur, inventory_policy.order_stock_changes(
                cur, None, 'pending_payment', {}, {(int(payload['productId']), size_code): quantity}))
            cur.execute(
                """
                INSERT INTO orders (
                  order_no, store_user_id, owner_admin_id, status, contact_name, phone, country,
                  shipping_address, note, label_pdf_url, label_image_urls, total_amount, created_at, updated_at
                )
                VALUES (
                  %s, %s, %s, 'pending_payment', %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW()
                )
                RETURNING id, created_at, contact_name
                """,
                (
                    f"TEMP-{secrets.token_hex(16)}",
                    payload["userId"],
                    user["linked_admin_user_id"],
                    payload["contactName"],
                    payload["phone"],
                    payload.get("country", ""),
                    payload["shippingAddress"],
                    payload.get("note", ""),
                    payload.get("labelPdfUrl", ""),
                    _serialize_label_image_urls(payload.get("labelImageUrls"), payload.get("labelPdfUrl", "")),
                    total_price,
                ),
            )
            order_row = cur.fetchone()
            order_id = int(order_row["id"])
            cur.execute(
                "UPDATE orders SET order_no = %s,secondary_order_no=%s WHERE id = %s",
                (order_numbering.make_order_number(order_id, order_row['created_at'], order_row['contact_name']),
                 order_numbering.secondary_order_number(payload.get('secondaryOrderNo')), order_id),
            )
            cur.execute(
                """
                INSERT INTO order_items (order_id, product_id, product_name, sku, size_code, quantity, unit_price, total_price, price_source, reference_price_usd)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    order_id,
                    payload["productId"],
                    product["name"],
                    product["sku"],
                    size_code,
                    quantity,
                    unit_price,
                    total_price,
                    "catalog", unit_price,
                ),
            )
        conn.commit()
    return get_order_by_id(order_id)  # type: ignore[return-value]


def validate_admin_order_transition(previous, next_status, cancelled_from=None, *, approved=False):
    # All admin entry points share the same forward-only and approval rules.
    if next_status not in ORDER_STATUSES:
        raise ValueError('订单状态无效')
    order_cancel_policy.validate_transition(previous,next_status,cancelled_from,approved=approved)


def update_order_status(
    order_id: int, status: str, tracking_no: str = "", payment_link: str = "", shipping_fee: Any = 0,
    cancel_note=order_cancellation.MISSING,
    approved_request_id=None,
    *, stock_managed=False,
) -> dict[str, Any] | None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT status,total_amount,currency,cancellation_note,cancelled_from_status FROM orders WHERE id=%s FOR UPDATE', (order_id,))
            previous = cur.fetchone()
            if not previous:
                return None
            order_cancel_policy.assert_mutable(cur,order_id,approval_id=approved_request_id)
            validate_admin_order_transition(previous['status'], status,previous['cancelled_from_status'],approved=approved_request_id is not None)
            cancellation_note = order_cancellation.next_note(previous['status'], status, cancel_note, previous['cancellation_note'])
            if not stock_managed and previous['status'] != status:
                on_payment = (inventory_policy.order_stock_on_payment_enabled(cur)
                              if 'pending_payment' in (previous['status'], status) else False)
                before_deducted = inventory_policy.order_stock_deducted(previous['status'], on_payment=on_payment)
                after_deducted = inventory_policy.order_stock_deducted(status, on_payment=on_payment)
                if before_deducted != after_deducted:
                    quantities = inventory_policy.order_quantities(cur, order_id)
                    inventory_policy.adjust_stock(cur, {
                        key: quantity * (int(before_deducted) - int(after_deducted))
                        for key, quantity in quantities.items()})
            if previous['status'] != 'cancelled' and status == 'cancelled':
                cur.execute('UPDATE orders SET cancelled_from_status=%s WHERE id=%s',(previous['status'],order_id))
            shipping_fee_decimal = _safe_decimal(shipping_fee)
            cur.execute("SELECT COALESCE(SUM(total_price), 0) AS subtotal FROM order_items WHERE order_id = %s", (order_id,))
            subtotal_row = cur.fetchone()
            subtotal = _safe_decimal(subtotal_row["subtotal"] if subtotal_row else 0)
            next_total = subtotal + shipping_fee_decimal
            if order_pricing.financial_changed(previous, next_total, previous['currency']):
                payment_link = ''
            if status == "shipped":
                cur.execute(
                    """
                    UPDATE orders
                    SET status = %s,
                        tracking_no = %s,
                        payment_link = %s,
                        shipping_fee = %s,
                        total_amount = %s,
                        shipped_at = COALESCE(shipped_at, NOW()),
                        completed_at = NULL,
                        updated_at = NOW()
                    WHERE id = %s
                    RETURNING id
                    """,
                    (status, tracking_no, payment_link, shipping_fee_decimal, next_total, order_id),
                )
            elif status == "completed":
                cur.execute(
                    """
                    UPDATE orders
                    SET status = %s,
                        tracking_no = CASE WHEN %s <> '' THEN %s ELSE tracking_no END,
                        payment_link = %s,
                        shipping_fee = %s,
                        total_amount = %s,
                        completed_at = COALESCE(completed_at, NOW()),
                        updated_at = NOW()
                    WHERE id = %s
                    RETURNING id
                    """,
                    (status, tracking_no, tracking_no, payment_link, shipping_fee_decimal, next_total, order_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE orders
                    SET status = %s,
                        tracking_no = CASE WHEN %s <> '' THEN %s ELSE tracking_no END,
                        payment_link = %s,
                        shipping_fee = %s,
                        total_amount = %s,
                        completed_at = NULL,
                        updated_at = NOW()
                    WHERE id = %s
                    RETURNING id
                    """,
                    (status, tracking_no, tracking_no, payment_link, shipping_fee_decimal, next_total, order_id),
                )
            if not cur.fetchone():
                return None
            if cancellation_note != previous['cancellation_note']:
                cur.execute('UPDATE orders SET cancellation_note=%s,updated_at=NOW() WHERE id=%s', (cancellation_note,order_id))
        conn.commit()
    return get_order_by_id(order_id)


def update_order_cancel_note(order_id, value):
    """Note-only branch: never recalculates money or touches inventory."""
    note = order_cancellation.normalize(value)
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT status,cancellation_note FROM orders WHERE id=%s FOR UPDATE',(order_id,))
        row = cur.fetchone()
        if not row:
            return None
        order_cancel_policy.assert_mutable(cur,order_id)
        if row['status'] != 'cancelled':
            raise ValueError('仅已取消订单可填写取消备注')
        if row['cancellation_note'] != note:
            cur.execute('UPDATE orders SET cancellation_note=%s,updated_at=NOW() WHERE id=%s',(note,order_id))
    return get_order_by_id(order_id)


def delete_orders(order_ids: list[int]) -> dict[str, Any]:
    ids = sorted({int(i) for i in order_ids if int(i) > 0})
    if not ids:
        return {'deletedIds': [], 'deletedCount': 0}
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT id,status FROM orders WHERE id=ANY(%s) ORDER BY id FOR UPDATE', (ids,))
            rows = cur.fetchall()
            for row in rows:
                order_cancel_policy.assert_mutable(cur,row['id'])
                if row['status'] in order_cancel_policy.PROTECTED:
                    raise ValueError('已配货及后续状态订单须先通过取消审批，不能直接删除。')
            on_payment = (inventory_policy.order_stock_on_payment_enabled(cur)
                          if any(row['status'] == 'pending_payment' for row in rows) else False)
            restore = [row['id'] for row in rows
                       if inventory_policy.order_stock_deducted(row['status'], on_payment=on_payment)]
            if restore:
                inventory_policy.return_order_stock(cur, restore)
            cur.execute('DELETE FROM orders WHERE id=ANY(%s) RETURNING id', ([r['id'] for r in rows],))
            deleted = [r['id'] for r in cur.fetchall()]
        conn.commit()
    return {'deletedIds': deleted, 'deletedCount': len(deleted)}


def count_orders() -> int:
    row = _fetch_one("SELECT COUNT(*) AS total FROM orders")
    return int(row["total"]) if row else 0







def validate_defective_reservation(defective, inspection, size_code=''):
    defective = _parse_non_negative_int(defective, '次品')
    inspection = _parse_non_negative_int(inspection, '待验货')
    if defective > inspection:
        raise ValueError(f'{size_code} 次品不能超过待验货；已保存次品须预留，不能转为合格')


IMPORT_FIELDS = {
    'stock': ('originalStock', 'stock', '现货'),
    'contractPending': ('originalContractPending', 'contract_pending', '合同未送'),
    'pendingInspection': ('originalPendingInspection', 'pending_inspection', '待验货'),
    'pendingInbound': ('originalPendingInbound', 'pending_inbound', '合格'),
    'temporaryStock': ('originalTemporaryStock', 'temporary_stock', '临时库存'),
    'temporaryInbound': ('originalTemporaryInbound', 'temporary_inbound', '临时待入库'),
}
IMPORT_STAGES = ('contractPending','pendingInspection','pendingInbound')


def inventory_import_changes(row, current):
    """Preview and confirm evaluate only the workbook's original edit intent."""
    edits = {k:row[k] for k,(original,_,_) in IMPORT_FIELDS.items() if k in row and row[k] != row[original]}
    changes = {}
    stage_edits = {k:v for k,v in edits.items() if k in IMPORT_STAGES}
    markers = None
    if 'temporaryStock' in edits or 'temporaryInbound' in edits:
        # Conflict-check both sides of a transfer. Older files have no source column.
        for key in ('temporaryStock', 'temporaryInbound'):
            original, field, label = IMPORT_FIELDS[key]
            if original in row and current[field] != row[original]:
                raise ValueError(f'{label}已变化，请重新导出')
        base = edits.pop('temporaryStock', current['temporary_stock'])
        target = edits.pop('temporaryInbound', current['temporary_inbound'])
        remaining = temporary_balance(row['sizeCode'], base, current['temporary_inbound'], target)
        if remaining != current['temporary_stock']:
            changes['temporaryStock'] = remaining
        if target != current['temporary_inbound']:
            changes['temporaryInbound'] = target
    for key, value in edits.items():
        original, field, label = IMPORT_FIELDS[key]
        if current[field] not in (row[original],value):
            raise ValueError(f'{label}已变更，请重新导出')
        if current[field] != value:
            changes[key] = value
    if row.get('receiptExtra', 0) and not ({'pendingInspection','pendingInbound'} & stage_edits.keys()):
        raise ValueError('只有新增到货时可登记本次超收')
    if {'pendingInspection','pendingInbound'} & changes.keys():
        if any(current[IMPORT_FIELDS[k][1]] != row[IMPORT_FIELDS[k][0]] for k in IMPORT_STAGES):
            raise ValueError('库存阶段数量已变化，请重新导出')
        if 'receiptExtra' in row:
            stage_edits['receiptExtra'] = row['receiptExtra']
        pending, inspection, qualified, markers = inventory_overdelivery.transition(current, stage_edits)
        validate_defective_reservation(current['defective_pending'], inspection, row['sizeCode'])
        for key, value in zip(IMPORT_STAGES,(pending,inspection,qualified)):
            if current[IMPORT_FIELDS[key][1]] != value:
                changes[key] = value
    return changes, markers


def _bind_product_media(product_id, payload):
    from flask import has_request_context, current_app
    if not has_request_context(): return
    from private_media import file_id
    urls = [payload.get(k) for k in ('image','sizeChartImage','descriptionImage')] + list(payload.get('gallery') or [])
    current_app.extensions['media'].bind('product', product_id, [u for u in urls if file_id(u)])
