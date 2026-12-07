"""Internal workbench queries, transaction boundary and audit integration."""
import json
import hashlib
import uuid
from datetime import datetime, timedelta, timezone, date
from decimal import Decimal
from typing import NamedTuple

from flask import g, jsonify, request, make_response
from psycopg.types.json import Jsonb
import db
import inventory_policy
import inventory_overdelivery
import catalog_order
import style_catalog
import sales_ownership

SHANGHAI = timezone(timedelta(hours=8))


def filter_values(args, key):
    raw = args.get(key) or ''
    values = raw if isinstance(raw, (list, tuple)) else str(raw).split(',')
    result = list(dict.fromkeys(str(v).strip() for v in values if str(v).strip() not in {'', 'all'}))
    if key == 'statuses' and any(v not in db.ORDER_STATUSES for v in result):
        raise ValueError('订单状态无效')
    return result


def _style_code_sql(alias: str = "p") -> str:
    """SQL expression shared by dashboard aggregations and product filters."""
    return f"""
      COALESCE(
        NULLIF(BTRIM({alias}.style_code), ''),
        CASE
          WHEN NULLIF(BTRIM({alias}.color_group), '') IS NOT NULL
               AND LOWER(BTRIM({alias}.color_group)) <> LOWER(BTRIM({alias}.product_code))
            THEN BTRIM({alias}.color_group)
          ELSE COALESCE(
            NULLIF(regexp_replace(BTRIM(COALESCE(NULLIF({alias}.product_code, ''), NULLIF({alias}.sku, ''))), '[-_－][^-_－]+$', ''), ''),
            NULLIF(BTRIM({alias}.product_code), ''),
            NULLIF(BTRIM({alias}.sku), ''),
            '未归类'
          )
        END
      )
    """


class _DateWindow(NamedTuple):
    start: date
    end: date

    @property
    def days(self):
        return (self.end - self.start).days + 1

    def as_dict(self):
        return {'dateFrom': self.start.isoformat(), 'dateTo': self.end.isoformat(), 'days': self.days}


def _style_today():
    return datetime.now(SHANGHAI).date()


def _style_windows(args):
    today = _style_today()
    end = date.fromisoformat(args['dateTo']) if args.get('dateTo') else today
    start = date.fromisoformat(args['dateFrom']) if args.get('dateFrom') else end - timedelta(days=29)
    if start > end:
        raise ValueError('开始日期不能晚于结束日期')
    if (end - start).days > 1095:
        raise ValueError('查询时间不能超过三年')
    days = int(args.get('velocityWindow', 7) or 7)
    if days not in {7, 30}:
        raise ValueError('周转计算窗口只支持近 7 天或近 30 天')
    return _DateWindow(start, end), _DateWindow(today - timedelta(days=days - 1), today)


def _style_history_exists(args, start, end):
    where, params = _style_sales_join(args, start, end)
    return (f"EXISTS(SELECT 1 FROM order_items h JOIN orders o ON o.id=h.order_id WHERE h.product_id=p.id AND {where})", params)


def _style_catalog_parts(args, sales, velocity, style_code: str | None = None):
    style_sql = _style_code_sql('p')
    inventory_visible = '(p.is_active = TRUE OR EXISTS(SELECT 1 FROM product_size_prices debt WHERE debt.product_id=p.id AND (debt.stock<0 OR debt.contract_pending>0 OR debt.pending_inspection>0 OR debt.pending_inbound>0 OR debt.temporary_stock>0 OR debt.temporary_inbound>0 OR debt.defective_pending>0)))'
    history, report_params = _style_history_exists(args, *sales)
    recent_history, recent_params = _style_history_exists(args, *velocity)
    where, params = [], []
    if styles := filter_values(args, 'style'):
        where.append(f"({style_sql}=ANY(%s) OR COALESCE(NULLIF(p.product_code,''),p.sku)=ANY(%s))")
        params.extend([styles] * 2)
    if args.get('category') and args.get('category') != 'all':
        where.append('pc.category_key=%s')
        params.append(args['category'])
    if args.get('keyword'):
        where.append(
            f"({style_sql} ILIKE %s OR concat_ws(' ',p.sku,p.product_code,p.color_name,p.color_group) ILIKE %s "
            "OR COALESCE(NULLIF(pt.name,''),NULLIF(pte.name,''),p.product_code,p.sku,'') ILIKE %s)"
        )
        params.extend([f"%{args['keyword']}%"] * 3)
    if style_code:
        where.append(f"{style_sql}=%s")
        params.append(style_code)
    cte = f"""
      matching_products AS (
        SELECT
          p.id,
          {inventory_visible} AS inventory_visible,
          {style_sql} AS style_code,
          p.product_code,
          p.sku,
          p.color_name,
          p.color_hex,
          p.main_image_url,
          p.stock AS product_stock,
          pc.category_key,
          pc.id AS category_id,
          pc.sort_order AS category_sort_order,
          COALESCE(NULLIF(pt.name,''),NULLIF(pte.name,''),p.product_code,p.sku,'') AS name
        FROM products p
        JOIN product_categories pc ON pc.id=p.category_id
        LEFT JOIN product_translations pt ON pt.product_id=p.id AND pt.lang_code='zh'
        LEFT JOIN product_translations pte ON pte.product_id=p.id AND pte.lang_code='en'
        WHERE {' AND '.join(where) or 'TRUE'}
      ),
      product_catalog AS (
        SELECT p.* FROM matching_products p
        WHERE p.inventory_visible OR {history}
           OR ({recent_history} AND EXISTS (
             SELECT 1 FROM matching_products live WHERE live.style_code=p.style_code AND live.inventory_visible
           ))
      )
    """
    # Recent sales of a retired color still count toward a live style's turnover.
    # They do not bring back a fully retired style with no sales in the report.
    return cte, [*params, *report_params, *recent_params]


def _style_sales_join(args, start: date, end: date):
    clauses = [
        "o.status <> 'cancelled'",
        "o.created_at >= %s",
        "o.created_at < %s",
    ]
    params = [datetime.combine(start, datetime.min.time(), SHANGHAI),
              datetime.combine(end + timedelta(days=1), datetime.min.time(), SHANGHAI)]
    if args.get('country') and args.get('country') != 'all':
        clauses.append('o.country=%s')
        params.append(args['country'])
    if statuses := filter_values(args, 'statuses'):
        clauses.append('o.status=ANY(%s)'); params.append(statuses)
    owner_clause, owner_params = sales_ownership.clause(args.get('_ownerId'))
    clauses.append(owner_clause); params.extend(owner_params)
    return ' AND '.join(clauses), params


def _style_row(row):
    result = dict(row)
    for key in ('units', 'velocityUnits', 'orders', 'customers', 'stock', 'contractPending',
                'pendingInspection', 'pendingInbound', 'temporaryStock', 'temporaryInbound', 'defectivePending', 'colorSkuCount', 'sizeCount', 'emptySizeCount', 'availableStock', 'shortageUnits', 'shortageSizeCount'):
        if key in result:
            result[key] = int(result[key] or 0)
    for key in ('amount', 'averageDailyUnits'):
        if key in result:
            result[key] = round(float(result[key] or 0), 2)
    if 'estimatedDays' in result:
        result['estimatedDays'] = round(float(result['estimatedDays']), 1) if result['estimatedDays'] is not None else None
    if isinstance(result.get('lastSoldAt'), datetime):
        result['lastSoldAt'] = db._iso(result['lastSoldAt'])
    if 'velocityUnits' in result:
        result['risk'] = ('historical' if result.get('historicalOnly') else
                          'backordered' if result.get('shortageUnits', 0) > 0 else
                          'out_of_stock' if result.get('availableStock', result['stock']) <= 0 else
                          'no_sales' if result['velocityUnits'] == 0 else
                          'critical' if result['estimatedDays'] <= 7 else
                          'warning' if result['estimatedDays'] <= 30 else 'healthy')
    return result


def style_performance(args, *, paginate=True):
    if args.get('_ownerId') is not None:
        args = {**dict(args), 'risk':'', 'sort':args.get('sort') if args.get('sort') not in {'stock','estimatedDays'} else 'units'}
    sales, velocity = _style_windows(args)
    page = int(args.get('page', 1) or 1) if paginate else 1
    page_size = int(args.get('pageSize', 10) or 10) if paginate else 10
    if page < 1 or page_size not in {10, 25, 50}:
        raise ValueError('款号分页参数无效')
    catalog_cte, catalog_params = _style_catalog_parts(args, sales, velocity)
    window_join, window_params = _style_sales_join(args, *sales)
    velocity_join, velocity_params = _style_sales_join(args, *velocity)
    metrics_sql = f"""
      WITH {catalog_cte},
      style_catalog AS (
        SELECT pc.style_code, MAX(pc.name) AS name, NOT BOOL_OR(pc.inventory_visible) AS historical_only,
               COUNT(DISTINCT pc.id) AS color_sku_count,
               COUNT(psp.id) AS size_count,
               COUNT(*) FILTER (WHERE psp.stock=0) AS empty_size_count,
               COALESCE(SUM(psp.stock),0) AS stock,
               COALESCE(SUM(GREATEST(psp.stock,0)),0) AS available_stock,
               COALESCE(SUM(GREATEST(-psp.stock::bigint,0)),0) AS shortage_units,
               COUNT(*) FILTER (WHERE psp.stock<0) AS shortage_size_count,
               COALESCE(SUM(psp.contract_pending),0) AS contract_pending,
               COALESCE(SUM(psp.pending_inspection),0) AS pending_inspection,
               COALESCE(SUM(psp.pending_inbound),0) AS pending_inbound,
               COALESCE(SUM(psp.temporary_stock),0) AS temporary_stock,
               COALESCE(SUM(psp.temporary_inbound),0) AS temporary_inbound,
               COALESCE(SUM(psp.defective_pending),0) AS defective_pending
        FROM product_catalog pc
        LEFT JOIN product_size_prices psp ON psp.product_id=pc.id AND pc.inventory_visible
        GROUP BY pc.style_code
      ),
      window_sales AS (
        SELECT pc.style_code, SUM(i.quantity) AS units, SUM(CASE WHEN o.currency='CNY' THEN ROUND(i.total_price/o.exchange_rate,2) ELSE i.total_price END) AS amount,
               COUNT(DISTINCT o.id) AS orders, COUNT(DISTINCT o.store_user_id) AS customers,
               MAX(o.created_at) AS last_sold_at
        FROM product_catalog pc
        JOIN order_items i ON i.product_id=pc.id
        JOIN orders o ON o.id=i.order_id
        WHERE {window_join}
        GROUP BY pc.style_code
      ),
      velocity_sales AS (
        SELECT pc.style_code, SUM(i.quantity) AS units
        FROM product_catalog pc
        JOIN order_items i ON i.product_id=pc.id
        JOIN orders o ON o.id=i.order_id
        WHERE {velocity_join}
        GROUP BY pc.style_code
      ),
      metrics AS (
        SELECT c.style_code, c.name, c.color_sku_count, c.size_count, c.empty_size_count, c.historical_only,
               c.stock, c.available_stock, c.shortage_units, c.shortage_size_count, c.contract_pending, c.pending_inspection, c.pending_inbound, c.temporary_stock, c.temporary_inbound, c.defective_pending,
               COALESCE(w.units,0) AS units, COALESCE(w.amount,0) AS amount,
               COALESCE(w.orders,0) AS orders, COALESCE(w.customers,0) AS customers,
               COALESCE(v.units,0) AS velocity_units, w.last_sold_at,
               ROUND(COALESCE(w.units,0)::numeric / %s, 2) AS average_daily_units,
               CASE WHEN COALESCE(v.units,0)=0 OR c.available_stock=0 THEN NULL
                    ELSE ROUND(c.available_stock::numeric / (v.units::numeric / %s), 1) END AS estimated_days
        FROM style_catalog c
        LEFT JOIN window_sales w ON w.style_code=c.style_code
        LEFT JOIN velocity_sales v ON v.style_code=c.style_code
      )
      SELECT style_code AS "styleCode", name, units, amount, orders, customers, historical_only AS "historicalOnly",
             velocity_units AS "velocityUnits", average_daily_units AS "averageDailyUnits",
             estimated_days AS "estimatedDays", stock, available_stock AS "availableStock", shortage_units AS "shortageUnits", shortage_size_count AS "shortageSizeCount", contract_pending AS "contractPending",
             pending_inspection AS "pendingInspection", pending_inbound AS "pendingInbound", temporary_stock AS "temporaryStock", temporary_inbound AS "temporaryInbound", defective_pending AS "defectivePending",
             color_sku_count AS "colorSkuCount", size_count AS "sizeCount",
             empty_size_count AS "emptySizeCount", last_sold_at AS "lastSoldAt",
             CASE WHEN historical_only THEN 'historical'
                  WHEN shortage_units>0 THEN 'backordered'
                  WHEN available_stock=0 THEN 'out_of_stock'
                  WHEN velocity_units=0 THEN 'no_sales'
                  WHEN estimated_days <= 7 THEN 'critical'
                  WHEN estimated_days <= 30 THEN 'warning'
                  ELSE 'healthy' END AS risk
      FROM metrics
    """
    base_params = [*catalog_params, *window_params, *velocity_params, sales.days, velocity.days]
    risk = str(args.get('risk') or '').strip()
    risk_filter = ''
    risk_params = []
    if risk and risk not in {'backordered', 'out_of_stock', 'no_sales', 'critical', 'warning', 'healthy'}:
        raise ValueError('库存状态无效')
    if risk:
        risk_filter = ' WHERE risk=%s'
        risk_params = [risk]
    summary = db._fetch_one(
        f"SELECT COUNT(*) AS total, COALESCE(SUM(units),0) AS units, COALESCE(SUM(amount),0) AS amount, "
        f'COALESCE(SUM("availableStock"),0) AS available_stock, COALESCE(SUM("shortageUnits"),0) AS shortage_units, COALESCE(SUM("shortageSizeCount"),0) AS shortage_size_count, COALESCE(SUM(stock),0) AS stock, COALESCE(SUM("contractPending"),0) AS contract_pending, '
        f'COALESCE(SUM("pendingInspection"),0) AS pending_inspection, '
        f'COALESCE(SUM("pendingInbound"),0) AS pending_inbound, COALESCE(SUM("temporaryStock"),0) AS temporary_stock, COALESCE(SUM("temporaryInbound"),0) AS temporary_inbound, COALESCE(SUM("defectivePending"),0) AS defective_pending FROM ({metrics_sql}) q{risk_filter}',
        tuple([*base_params, *risk_params]),
    )
    sort_map = {
        'units': 'units', 'amount': 'amount', 'stock': 'stock',
        'estimatedDays': '"estimatedDays"', 'lastSoldAt': '"lastSoldAt"',
        'styleCode': '"styleCode"', 'velocityUnits': '"velocityUnits"',
    }
    order = sort_map.get(args.get('sort'), 'units')
    direction = 'ASC' if args.get('direction') == 'asc' else 'DESC'
    total = int(summary['total'] or 0)
    page = min(page, max(1, (total + page_size - 1) // page_size))
    rows = db._fetch_all(
        f'SELECT * FROM ({metrics_sql}) q{risk_filter} ORDER BY {order} {direction} NULLS LAST, "styleCode" ASC'
        + (' LIMIT %s OFFSET %s' if paginate else ''),
        tuple([*base_params, *risk_params] + ([page_size, (page - 1) * page_size] if paginate else [])),
    )
    return {
        'items': [_style_row(row) for row in rows],
        'total': total,
        'page': page,
        'pageSize': page_size,
        'summary': {
            'styleCount': int(summary['total'] or 0),
            'units': int(summary['units'] or 0),
            'amount': float(summary['amount'] or 0),
            'stock': int(summary['stock'] or 0),
            'availableStock': int(summary['available_stock']), 'shortageUnits': int(summary['shortage_units']), 'shortageSizeCount': int(summary['shortage_size_count']),
            'contractPending': int(summary['contract_pending'] or 0),
            'pendingInspection': int(summary['pending_inspection'] or 0),
            'pendingInbound': int(summary['pending_inbound'] or 0),
            'temporaryStock': int(summary['temporary_stock'] or 0),
            'temporaryInbound': int(summary['temporary_inbound'] or 0),
            'defectivePending': int(summary['defective_pending'] or 0),
        },
        'salesWindow': sales.as_dict(),
        'velocityWindow': velocity.as_dict(),
        'updatedAt': datetime.now(timezone.utc).isoformat(),
    }


def _style_detail_rows(args, style_code, sales, velocity):
    catalog_cte, catalog_params = _style_catalog_parts(args, sales, velocity, style_code)
    window_join, window_params = _style_sales_join(args, *sales)
    velocity_join, velocity_params = _style_sales_join(args, *velocity)
    sql = f"""
      WITH {catalog_cte},
      color_catalog AS (
        SELECT pc.id, pc.style_code, pc.product_code, pc.sku, pc.color_name, pc.color_hex,
               pc.main_image_url, pc.name, pc.category_id, pc.category_sort_order, NOT pc.inventory_visible AS historical_only, COUNT(psp.id) AS size_count,
               COUNT(*) FILTER (WHERE psp.stock=0) AS empty_size_count,
               COALESCE(SUM(psp.stock),0) AS stock,
               COALESCE(SUM(GREATEST(psp.stock,0)),0) AS available_stock,
               COALESCE(SUM(GREATEST(-psp.stock::bigint,0)),0) AS shortage_units,
               COUNT(*) FILTER (WHERE psp.stock<0) AS shortage_size_count,
               COALESCE(SUM(psp.contract_pending),0) AS contract_pending,
               COALESCE(SUM(psp.pending_inspection),0) AS pending_inspection,
               COALESCE(SUM(psp.pending_inbound),0) AS pending_inbound,
               COALESCE(SUM(psp.temporary_stock),0) AS temporary_stock,
               COALESCE(SUM(psp.temporary_inbound),0) AS temporary_inbound,
               COALESCE(SUM(psp.defective_pending),0) AS defective_pending
        FROM product_catalog pc
        LEFT JOIN product_size_prices psp ON psp.product_id=pc.id AND pc.inventory_visible
        GROUP BY pc.id,pc.style_code,pc.product_code,pc.sku,pc.color_name,pc.color_hex,pc.main_image_url,pc.name,pc.category_id,pc.category_sort_order,pc.inventory_visible
      ),
      window_sales AS (
        SELECT pc.id, SUM(i.quantity) AS units, SUM(CASE WHEN o.currency='CNY' THEN ROUND(i.total_price/o.exchange_rate,2) ELSE i.total_price END) AS amount,
               COUNT(DISTINCT o.id) AS orders, MAX(o.created_at) AS last_sold_at
        FROM product_catalog pc JOIN order_items i ON i.product_id=pc.id JOIN orders o ON o.id=i.order_id
        WHERE {window_join}
        GROUP BY pc.id
      ),
      velocity_sales AS (
        SELECT pc.id, SUM(i.quantity) AS units
        FROM product_catalog pc JOIN order_items i ON i.product_id=pc.id JOIN orders o ON o.id=i.order_id
        WHERE {velocity_join}
        GROUP BY pc.id
      )
      SELECT c.id AS "productId", c.product_code AS "productCode", c.sku, c.color_name AS "colorName",
             c.color_hex AS "colorHex", c.main_image_url AS image, c.name, c.size_count AS "sizeCount", c.historical_only AS "historicalOnly",
             c.empty_size_count AS "emptySizeCount", c.stock, c.available_stock AS "availableStock", c.shortage_units AS "shortageUnits", c.shortage_size_count AS "shortageSizeCount", c.contract_pending AS "contractPending",
             c.pending_inspection AS "pendingInspection", c.pending_inbound AS "pendingInbound", c.temporary_stock AS "temporaryStock", c.temporary_inbound AS "temporaryInbound", c.defective_pending AS "defectivePending",
             COALESCE(w.units,0) AS units, COALESCE(w.amount,0) AS amount, COALESCE(w.orders,0) AS orders,
             COALESCE(v.units,0) AS "velocityUnits", w.last_sold_at AS "lastSoldAt",
             ROUND(COALESCE(w.units,0)::numeric / %s, 2) AS "averageDailyUnits",
             CASE WHEN COALESCE(v.units,0)=0 OR c.available_stock=0 THEN NULL
                  ELSE ROUND(c.available_stock::numeric / (v.units::numeric / %s), 1) END AS "estimatedDays"
      FROM color_catalog c
      LEFT JOIN window_sales w ON w.id=c.id
      LEFT JOIN velocity_sales v ON v.id=c.id
      ORDER BY c.category_sort_order,c.category_id,c.id
    """
    params = [*catalog_params, *window_params, *velocity_params, sales.days, velocity.days]
    return db._fetch_all(sql, tuple(params))


def style_detail(args):
    style_code = str(args.get('styleCode') or '').strip()
    if not style_code:
        raise ValueError('缺少款号')
    sales, velocity = _style_windows(args)
    rows = _style_detail_rows(args, style_code, sales, velocity)
    if not rows:
        raise LookupError('款号不存在')
    sizes_by_product = {}
    for size in _style_size_rows(args, style_code, sales, velocity):
        sizes_by_product.setdefault(size['productId'], []).append(size)
    items = []
    for row in rows:
        item = _style_row(row)
        item['sizes'] = sizes_by_product.get(row['productId'], [])
        items.append(item)
    return {
        'styleCode': style_code,
        'items': items,
        'salesWindow': sales.as_dict(),
        'velocityWindow': velocity.as_dict(),
        'updatedAt': datetime.now(timezone.utc).isoformat(),
    }


def _style_size_rows(args, style_code, sales, velocity, product_id: int | None = None):
    window_join, window_params = _style_sales_join(args, *sales)
    velocity_join, velocity_params = _style_sales_join(args, *velocity)
    catalog_cte, catalog_params = _style_catalog_parts(args, sales, velocity, style_code)
    product_filter = ' WHERE p.id=%s' if product_id is not None else ''
    sql = f"""
      WITH {catalog_cte},
      window_sales AS (
        SELECT i.product_id, COALESCE(i.size_code,'') AS size_code, SUM(i.quantity) AS units, SUM(CASE WHEN o.currency='CNY' THEN ROUND(i.total_price/o.exchange_rate,2) ELSE i.total_price END) AS amount
        FROM product_catalog pc JOIN order_items i ON i.product_id=pc.id JOIN orders o ON o.id=i.order_id
        WHERE {window_join} GROUP BY i.product_id,COALESCE(i.size_code,'')
      ),
      velocity_sales AS (
        SELECT i.product_id, COALESCE(i.size_code,'') AS size_code, SUM(i.quantity) AS units
        FROM product_catalog pc JOIN order_items i ON i.product_id=pc.id JOIN orders o ON o.id=i.order_id
        WHERE {velocity_join} GROUP BY i.product_id,COALESCE(i.size_code,'')
      ),
      size_keys AS (
        SELECT s.product_id,s.size_code FROM product_size_prices s JOIN product_catalog pc ON pc.id=s.product_id AND pc.inventory_visible
        UNION SELECT product_id,size_code FROM window_sales
        UNION SELECT product_id,size_code FROM velocity_sales
      )
      SELECT p.id AS "productId", p.product_code AS "productCode", p.color_name AS "colorName",
             k.size_code AS "sizeCode", s.id IS NULL AS "historicalOnly", s.stock, GREATEST(s.stock,0) AS "availableStock", GREATEST(-s.stock::bigint,0) AS "shortageUnits", (s.stock<0)::int AS "shortageSizeCount", s.contract_pending AS "contractPending",
             s.pending_inspection AS "pendingInspection", s.pending_inbound AS "pendingInbound", s.temporary_stock AS "temporaryStock", s.temporary_inbound AS "temporaryInbound", s.defective_pending AS "defectivePending",
             COALESCE(w.units,0) AS units, COALESCE(w.amount,0) AS amount,
             COALESCE(v.units,0) AS "velocityUnits",
             ROUND(COALESCE(w.units,0)::numeric / %s, 2) AS "averageDailyUnits",
             CASE WHEN COALESCE(v.units,0)=0 OR COALESCE(s.stock,0)<=0 THEN NULL
                  ELSE ROUND(s.stock::numeric / (v.units::numeric / %s), 1) END AS "estimatedDays"
      FROM product_catalog p
      JOIN size_keys k ON k.product_id=p.id
      LEFT JOIN product_size_prices s ON s.product_id=p.id AND s.size_code=k.size_code AND p.inventory_visible
      LEFT JOIN window_sales w ON w.product_id=p.id AND w.size_code=k.size_code
      LEFT JOIN velocity_sales v ON v.product_id=p.id AND v.size_code=k.size_code
      {product_filter}
      ORDER BY p.category_sort_order,p.category_id,p.id,s.sort_order,s.id,k.size_code
    """
    params = [*catalog_params, *window_params, *velocity_params, sales.days, velocity.days]
    if product_id is not None:
        params.append(product_id)
    return [_style_row(row) for row in db._fetch_all(sql, tuple(params))]


def style_size_detail(args, style_code: str | None = None, product_id: int | None = None):
    style_code = style_code or str(args.get('styleCode') or '').strip()
    product_id = product_id or int(args.get('productId') or 0)
    if not style_code or product_id <= 0:
        raise ValueError('缺少款号或商品')
    sales, velocity = _style_windows(args)
    return {
        'styleCode': style_code,
        'productId': product_id,
        'items': _style_size_rows(args, style_code, sales, velocity, product_id),
        'salesWindow': sales.as_dict(),
        'velocityWindow': velocity.as_dict(),
    }


def migrate(cur):
    import contracts
    contracts.migrate(cur)
    import customer_templates
    customer_templates.migrate(cur)
    import order_drafts
    order_drafts.migrate(cur)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS admin_order_requests (
          request_id UUID PRIMARY KEY, actor_id BIGINT NOT NULL, payload_hash TEXT NOT NULL,
          order_id BIGINT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS inventory_receipts (
          request_id UUID PRIMARY KEY, actor_id BIGINT NOT NULL, product_id BIGINT NOT NULL,
          request_hash TEXT NOT NULL, result JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS inventory_import_receipts (
          file_hash TEXT PRIMARY KEY, result JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS inventory_registration_logs (
          id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          product_id BIGINT NOT NULL,
          sku TEXT NOT NULL,
          actor JSONB NOT NULL,
          changes JSONB NOT NULL CHECK (jsonb_typeof(changes)='array'),
          occurred_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
        );
        CREATE INDEX IF NOT EXISTS idx_inventory_registration_product_time
          ON inventory_registration_logs (product_id, occurred_at DESC, id DESC);
        CREATE TABLE IF NOT EXISTS admin_audit_logs (
          id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          occurred_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
          actor JSONB NOT NULL, module TEXT NOT NULL, action TEXT NOT NULL,
          entity_table TEXT NOT NULL, object_id TEXT NOT NULL, batch_id TEXT NOT NULL,
          before_data JSONB, after_data JSONB
        );
        CREATE INDEX IF NOT EXISTS idx_admin_audit_time ON admin_audit_logs (occurred_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_admin_audit_object ON admin_audit_logs (module, object_id);
        CREATE INDEX IF NOT EXISTS idx_admin_audit_order_operations
          ON admin_audit_logs (object_id, batch_id, occurred_at DESC, id DESC)
          WHERE entity_table IN ('orders', 'order_items');
        CREATE INDEX IF NOT EXISTS idx_orders_created_id ON orders (created_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_products_updated_id ON products (updated_at DESC, id DESC);
        CREATE OR REPLACE FUNCTION capture_admin_audit() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE a text; old_data jsonb; new_data jsonb; obj text;
        BEGIN
          a := current_setting('gingtto.actor', true);
          IF a IS NULL OR a = '' THEN RETURN NULL; END IF;
          IF TG_OP <> 'INSERT' THEN old_data := to_jsonb(OLD); END IF;
          IF TG_OP <> 'DELETE' THEN new_data := to_jsonb(NEW); END IF;
          IF TG_OP = 'UPDATE' AND (old_data - 'updated_at') = (new_data - 'updated_at') THEN RETURN NULL; END IF;
          obj := COALESCE(new_data->>'product_id', old_data->>'product_id', new_data->>'category_id', old_data->>'category_id', new_data->>'id', old_data->>'id');
          IF TG_TABLE_NAME = 'products' THEN obj := COALESCE(new_data->>'id',old_data->>'id'); END IF;
          IF TG_TABLE_NAME = 'order_items' THEN obj := COALESCE(new_data->>'order_id', old_data->>'order_id'); END IF;
          IF COALESCE(old_data->>'password_hash','') IS DISTINCT FROM COALESCE(new_data->>'password_hash','') AND TG_OP <> 'DELETE' THEN
            new_data := new_data || '{"passwordChanged":true}'::jsonb;
          END IF;
          old_data := old_data - ARRAY['password_hash','token','payment_link','contact_email','phone','shipping_address','address_line1','postal_code','customer_info'];
          new_data := new_data - ARRAY['password_hash','token','payment_link','contact_email','phone','shipping_address','address_line1','postal_code','customer_info'];
          INSERT INTO admin_audit_logs(actor,module,action,entity_table,object_id,batch_id,before_data,after_data)
          VALUES(a::jsonb,current_setting('gingtto.module',true),TG_OP,TG_TABLE_NAME,obj,
            current_setting('gingtto.batch',true),old_data,new_data);
          RETURN NULL;
        END $$;
    """)
    for table in ['products', 'product_size_prices', 'product_translations', 'product_images',
                  'product_sizes', 'orders', 'order_items', 'presale_configs', 'homepage_configs', 'product_categories',
                  'product_category_translations', 'admin_users', 'store_users', 'banners', 'purchase_contracts', 'order_customer_templates', 'inventory_overdelivery']:
        cur.execute(f'DROP TRIGGER IF EXISTS admin_audit ON {table}')
        cur.execute(f'CREATE TRIGGER admin_audit AFTER INSERT OR UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION capture_admin_audit()')
    import order_cancel_policy
    order_cancel_policy.migrate(cur)


class Conflict(Exception):
    pass


def version(table, object_id):
    row = db._fetch_one(f'SELECT updated_at::text AS version FROM {table} WHERE id=%s', (object_id,))
    return row['version'] if row else 'missing'


def check_versions(payload):
    path = request.path.split('/')
    # Customer presets use their own revision checks, not an order ID/version.
    if len(path) > 4 and path[3] == 'orders' and path[4] in {'templates', 'drafts', 'cancellation-requests'}:
        return
    module = 'home-config' if path[3] == 'activity-config' else path[3]
    if module not in {'products', 'inventory', 'orders', 'home-config'}:
        return
    table = {'products': 'products', 'inventory': 'products', 'orders': 'orders', 'home-config': 'homepage_configs'}[module]
    expected = payload.get('versions', {})
    if 'version' in payload:
        object_id = 1 if module == 'home-config' else int(path[4])
        expected = {str(object_id): payload['version']}
    if not isinstance(expected, dict):
        raise ValueError('无效的版本信息')
    if module == 'home-config':
        db._fetch_one('SELECT pg_advisory_xact_lock(7192026)')
    for object_id, previous in sorted(expected.items(), key=lambda pair: int(pair[0])):
        row = db._fetch_one(f'SELECT updated_at::text AS version FROM {table} WHERE id=%s FOR UPDATE', (int(object_id),))
        current = row['version'] if row else 'missing'
        if previous != current:
            raise Conflict('数据已被其他操作更新。当前草稿已保留，请读取最新数据并核对后保存。')


def atomic_admin_call(func, args, kwargs):
    """All helpers and audit triggers commit together, including legacy multi-step routes."""
    from order_reorder import PriceChanged
    from order_cancel_policy import Conflict as CancellationConflict
    with db._connect() as conn:
        token = db.REQUEST_CONNECTION.set(conn)
        try:
            actor = {key: g.current_user.get(key) for key in ('id', 'name', 'role')}
            for key, value in {'actor': json.dumps(actor), 'module': request.path.split('/')[3], 'batch': str(uuid.uuid4())}.items():
                conn.execute('SELECT set_config(%s,%s,true)', (f'gingtto.{key}', value))
            module = request.path.split('/')[3]
            # Ownership edits take the identity lock before any order/version
            # locks. Account linking takes the same lock before customer/order
            # rows, so linking an unassigned order cannot deadlock its editor.
            if module == 'admin-users' or (
                module == 'store-users' and 'linkedAdminId' in (request.get_json(silent=True) or {})
            ) or (module == 'orders' and (
                request.path == '/api/admin/orders' and request.method == 'POST'
                or request.path.endswith('/details')
            )):
                conn.execute('SELECT pg_advisory_xact_lock(7192027)')
            # Recheck inside the transaction; lock the actor through commit.
            import module_permissions
            current = conn.execute('SELECT id,name,email,role,status,permissions FROM admin_users WHERE id=%s FOR SHARE',(g.current_user['id'],)).fetchone()
            identity = getattr(g,'current_session',None)
            valid = identity and conn.execute('SELECT 1 FROM admin_sessions WHERE id=%s AND revoked_at IS NULL AND expires_at>clock_timestamp()',(identity['session_id'],)).fetchone()
            if not current or current['status']!='active' or not valid:
                return jsonify({'code':'session_invalid','message':'Please sign in again.'}),401
            if not module_permissions.allows_request(current,request.path,request.method):
                return jsonify({'message':'Forbidden'}),403
            g.current_user = {**g.current_user,**current}
            if kwargs.get('order_id') and request.path.startswith('/api/admin/orders/'):
                sales_ownership.assert_access(kwargs['order_id'], lock=True)
            # Inventory registration checks its required version under the product lock.
            if request.endpoint != 'update_inventory_route' and not request.path.endswith('/receive') and not (request.path.startswith('/api/admin/inventory/') and request.path.endswith('/defective/return')):
                check_versions(request.get_json(silent=True) or {})
            response = make_response(func(*args, **kwargs))
            if response.status_code >= 400:
                conn.rollback()
            else:
                conn.commit()
            return response
        except PriceChanged as exc:
            conn.rollback()
            return jsonify({'message': str(exc), 'code': 'reorder_price_changed', 'changes': exc.changes}), 409
        except CancellationConflict as exc:
            conn.rollback()
            return jsonify({'message':str(exc),'code':'cancellation_conflict'}),409
        except Conflict as exc:
            conn.rollback()
            return jsonify({'message': str(exc), 'code': 'version_conflict'}), 409
        except ValueError as exc:
            conn.rollback()
            return jsonify({'message': str(exc)}), 400
        finally:
            db.REQUEST_CONNECTION.reset(token)


def snapshot_admin_call(func, args, kwargs):
    """Keep detail fields and their edit version in one MVCC snapshot."""
    with db._connect() as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        token = db.REQUEST_CONNECTION.set(conn)
        try:
            if kwargs.get('order_id') and request.path.startswith('/api/admin/orders/'):
                sales_ownership.assert_access(kwargs['order_id'])
            return func(*args, **kwargs)
        finally:
            db.REQUEST_CONNECTION.reset(token)


def paging(args):
    page, size = int(args.get('page', 1)), int(args.get('pageSize', 25))
    if page < 1 or size not in {25, 50, 100}:
        raise ValueError('分页参数无效')
    return page, size


def product_where(args, include_inactive=False):
    conditions, params = ['(p.is_active=TRUE OR EXISTS(SELECT 1 FROM product_size_prices debt WHERE debt.product_id=p.id AND (debt.stock<0 OR debt.contract_pending>0 OR debt.pending_inspection>0 OR debt.pending_inbound>0 OR debt.temporary_stock>0 OR debt.temporary_inbound>0 OR debt.defective_pending>0)))' if include_inactive else 'p.is_active=TRUE'], []
    status = args.get('status', 'active')
    if not include_inactive and status != 'active':
        if status not in {'inactive', 'all'}:
            raise ValueError('商品状态无效')
        conditions[0] = 'p.is_active=FALSE' if status == 'inactive' else 'TRUE'
    if args.get('styleCode'):
        conditions.append(style_catalog.style_sql() + '=%s'); params.append(args['styleCode'])
    if args.get('category') and args['category'] != 'all':
        conditions.append('pc.category_key=%s'); params.append(args['category'])
    if args.get('keyword'):
        conditions.append("(concat_ws(' ',p.sku,p.product_code,p.color_name,p.color_group) ILIKE %s OR EXISTS (SELECT 1 FROM product_translations t WHERE t.product_id=p.id AND t.name ILIKE %s))")
        params.extend([f"%{args['keyword']}%"] * 2)
    if args.get('stock') in {'available', 'empty'}:
        conditions.append(inventory_policy.available_sql('p') + (' > 0' if args['stock'] == 'available' else ' = 0'))
    if args.get('stock') == 'backordered':
        if getattr(g, 'current_user', {}).get('role') == 'customer':
            raise ValueError('不支持此库存筛选')
        conditions.append('EXISTS(SELECT 1 FROM product_size_prices debt WHERE debt.product_id=p.id AND debt.stock<0)')
    if args.get('featured') in {'true', 'false'}:
        conditions.append('p.featured=%s'); params.append(args['featured'] == 'true')
    if args.get('ids'):
        ids = [int(value) for value in args['ids'].split(',') if value]
        conditions.append('p.id=ANY(%s)'); params.append(ids)
    if args.get('colorGroup'):
        conditions.append('p.color_group=%s'); params.append(args['colorGroup'])
    return ' AND '.join(conditions), params


def products_page(args, pending=False):
    page, size = paging(args)
    where, params = product_where(args, include_inactive=pending)
    base = ' FROM products p JOIN product_categories pc ON pc.id=p.category_id WHERE ' + where
    summary = db._fetch_one('SELECT COUNT(*) AS total,COALESCE(SUM(p.stock),0) AS stock,COALESCE(SUM(' + inventory_policy.available_sql('p') + '),0) AS available_stock' + base, tuple(params))
    sizes = db._fetch_one('SELECT COALESCE(SUM(GREATEST(-s.stock::bigint,0)),0) AS shortage_units,COUNT(*) FILTER(WHERE s.stock<0) AS shortage_sizes,COALESCE(SUM(s.contract_pending),0) AS pending,COALESCE(SUM(s.pending_inbound),0) AS inbound,COALESCE(SUM(s.pending_inspection),0) AS inspection,COALESCE(SUM(s.temporary_stock),0) AS "temporaryStock",COALESCE(SUM(s.temporary_inbound),0) AS "temporaryInbound",COALESCE(SUM(s.defective_pending),0) AS "defectivePending",COUNT(*) FILTER(WHERE s.stock=0) AS empty FROM product_size_prices s JOIN products p ON p.id=s.product_id JOIN product_categories pc ON pc.id=p.category_id WHERE '+where, tuple(params))
    sorts = {'id': 'p.id', 'stock': 'p.stock', 'price': 'p.price', 'updatedAt': 'p.updated_at', 'sku': 'p.sku'}
    # Category priority always precedes LIMIT/OFFSET, even for older cached
    # table sorts. The explicit category mode retains the former intra-category
    # default (latest update first) and never reverses the configured categories.
    sort = args.get('sort', 'category')
    order = sorts.get(sort, 'p.updated_at')
    direction = 'ASC' if args.get('direction') == 'asc' else 'DESC'
    if sort == 'category':
        direction = 'DESC'
    if sort == 'configured' and args.get('ids'):
        order = 'array_position(ARRAY[' + ','.join(str(int(v)) for v in args['ids'].split(',') if v) + ']::bigint[], p.id)'
        direction = 'ASC'
    rows = db._fetch_all(db._product_base_query().replace('p.id,', 'p.id,p.updated_at::text AS version,') +
                        f' WHERE {where} ORDER BY {catalog_order.category_sql()}, {order} {direction},p.id DESC LIMIT %s OFFSET %s',
                        tuple(['zh', *params, size, (page-1)*size]))
    items = db._build_product_result(rows, include_contract_pending=pending)
    for item, row in zip(items, rows):
        item.update(version=row['version'], updatedAt=row['version'], isActive=row['is_active'])
    totals = {'stock': int(summary['stock']), 'availableStock': int(summary['available_stock']), 'shortageUnits': int(sizes['shortage_units']), 'shortageSizeCount': int(sizes['shortage_sizes']), 'zeroSizes': sizes['empty']}
    if pending:
        totals['contractPending'] = int(sizes['pending'])
        totals['pendingInbound'] = int(sizes['inbound'])
        totals['pendingInspection'] = int(sizes['inspection'])
        totals['temporaryStock'] = int(sizes['temporaryStock'])
        totals['temporaryInbound'] = int(sizes['temporaryInbound'])
        totals['defectivePending'] = int(sizes['defectivePending'])
    return {'items': items, 'total': summary['total'], 'page': page, 'pageSize': size, 'summary': totals}


def product_detail(product_id, pending=False, *, include_weight=False):
    item = db.get_product_by_id(product_id, include_contract_pending=pending, include_inactive=True, include_weight=include_weight)
    if item:
        item['version'] = version('products', product_id)
        item['updatedAt'] = item['version']
    return item


def products_for_export(args):
    where, params = product_where(args, include_inactive=True)
    rows = db._fetch_all(db._product_base_query()+' WHERE '+where+' ORDER BY '+catalog_order.category_sql()+', p.id',tuple(['zh',*params]))
    return db._build_product_result(rows,include_contract_pending=True)


def category_order_version(items):
    return hashlib.sha256(json.dumps(sorted((int(c['id']), int(c['sortOrder'])) for c in items)).encode()).hexdigest()


def reorder_categories(payload):
    ids = payload.get('categoryIds')
    if not isinstance(ids, list) or not ids or any(type(value) is not int or value <= 0 for value in ids) or len(ids) != len(set(ids)):
        raise ValueError('请提交完整且不重复的分类编号列表')
    db._fetch_one('SELECT pg_advisory_xact_lock(%s)', (catalog_order.CATEGORY_ORDER_LOCK,))
    current = db.list_categories()
    if payload.get('orderVersion') != category_order_version(current):
        raise Conflict('分类顺序已被其他操作更新，请刷新后重试。')
    if set(ids) != {c['id'] for c in current}:
        raise ValueError('分类编号列表与当前有效分类不一致')
    for index, category_id in enumerate(ids):
        db._fetch_one('UPDATE product_categories SET sort_order=%s WHERE id=%s RETURNING id', (index, category_id))
    items = db.list_categories()
    return {'items': items, 'orderVersion': category_order_version(items)}


def receive_inventory(product_id, payload, *, source='normal'):
    if source not in {'normal', 'temporary'}:
        raise ValueError('入库来源无效')
    request_id = str(uuid.UUID(str(payload.get('requestId',''))))
    if not payload.get('version'):
        raise ValueError('请重新读取商品后再入库')
    actor_id = g.current_user['id']
    fingerprint = {'productId':product_id, 'version':payload['version']}
    if source == 'temporary': fingerprint['source'] = source
    request_hash = hashlib.sha256(json.dumps(fingerprint,sort_keys=True).encode()).hexdigest()
    db._fetch_one('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))', (request_id,))
    existing = db._fetch_one('SELECT * FROM inventory_receipts WHERE request_id=%s', (request_id,))
    if existing:
        if existing['actor_id'] != actor_id or existing['request_hash'] != request_hash:
            raise ValueError('此入库请求编号已用于其他操作')
        return {**existing['result'], 'replayed':True}
    check_versions({'versions': {str(product_id): payload['version']}})
    item = db._fetch_one('SELECT id FROM products WHERE id=%s FOR UPDATE',(product_id,))
    if not item:
        raise ValueError('商品不存在')
    rows = db._fetch_all('SELECT size_code,stock,contract_pending,pending_inspection,pending_inbound,temporary_stock,temporary_inbound FROM product_size_prices WHERE product_id=%s ORDER BY size_code FOR UPDATE',(product_id,))
    field = 'temporary_inbound' if source == 'temporary' else 'pending_inbound'
    if source == 'temporary' and not any(row[field] for row in rows):
        raise ValueError('没有可处理的临时待入库数量')
    for row in rows:
        inventory_policy.parse_stock(row['stock'] + row[field])
    inventory_policy.parse_stock(sum(row['stock'] + row[field] for row in rows), '入库后的库存总数')
    changes=[]
    for row in rows:
        amount=row[field]
        if not amount: continue
        db._fetch_one(f'UPDATE product_size_prices SET stock=stock+{field},{field}=0 WHERE product_id=%s AND size_code=%s RETURNING id',(product_id,row['size_code']))
        if source == 'normal':
            db._fetch_one('UPDATE inventory_overdelivery SET qualified=0 WHERE product_id=%s AND size_code=%s AND qualified<>0 RETURNING product_id', (product_id, row['size_code']))
        changes.append({'sizeCode':row['size_code'],'quantity':amount,'stockBefore':row['stock'],'stockAfter':row['stock']+amount,
                        'contractBefore':row['contract_pending'],'contractAfter':row['contract_pending'],
                        'inspectionBefore':row['pending_inspection'],'inspectionAfter':row['pending_inspection'],
                        'pendingInboundBefore':row['pending_inbound'],'pendingInboundAfter':0 if source=='normal' else row['pending_inbound'],
                        'temporaryStockBefore':row['temporary_stock'],'temporaryStockAfter':row['temporary_stock'],
                        'temporaryInboundBefore':row['temporary_inbound'],'temporaryInboundAfter':0 if source=='temporary' else row['temporary_inbound']})
    if changes:
        db._fetch_one('UPDATE products SET stock=(SELECT COALESCE(SUM(stock),0) FROM product_size_prices WHERE product_id=%s),updated_at=clock_timestamp() WHERE id=%s RETURNING id',(product_id,product_id))
    result={'receivedUnits':sum(row['quantity'] for row in changes),'receivedSizes':len(changes),'changes':changes,'productId':product_id,'source':source}
    db._fetch_one('INSERT INTO inventory_receipts(request_id,actor_id,product_id,request_hash,result) VALUES(%s,%s,%s,%s,%s) RETURNING request_id',(request_id,actor_id,product_id,request_hash,Jsonb(result)))
    return result


def return_defective_inventory(product_id, payload):
    """Saved rejects only: atomically return inspection to contract without stock movement."""
    request_id = str(uuid.UUID(str(payload.get('requestId', ''))))
    if not payload.get('version'):
        raise ValueError('请重新读取商品后再打回')
    actor_id = g.current_user['id']
    fingerprint = {'productId': product_id, 'version': payload['version'], 'source': 'defective-return'}
    request_hash = hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode()).hexdigest()
    db._fetch_one('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))', (request_id,))
    existing = db._fetch_one('SELECT * FROM inventory_receipts WHERE request_id=%s', (request_id,))
    if existing:
        if existing['actor_id'] != actor_id or existing['request_hash'] != request_hash:
            raise ValueError('此请求编号已用于其他操作')
        return {**existing['result'], 'replayed': True}
    check_versions({'versions': {str(product_id): payload['version']}})
    if not db._fetch_one('SELECT id FROM products WHERE id=%s FOR UPDATE', (product_id,)):
        raise ValueError('商品不存在')
    rows = db._fetch_all('SELECT size_code,contract_pending,pending_inspection,pending_inbound,defective_pending FROM product_size_prices WHERE product_id=%s ORDER BY size_code FOR UPDATE', (product_id,))
    with db.get_connection() as conn, conn.cursor() as cur:
        ledger = inventory_overdelivery.states(cur, [product_id])
    rows = [inventory_overdelivery.attach(r, ledger.get((product_id,r['size_code']))) for r in rows]
    if not any(row['defective_pending'] for row in rows):
        raise ValueError('没有待打回的次品')
    before = db.get_product_by_id(product_id, include_contract_pending=True, include_inactive=True)
    known_sizes = set(before['sizes'])
    for row in rows:
        if row['size_code'] not in known_sizes: raise ValueError('次品尺码无效')
        db.validate_defective_reservation(row['defective_pending'], row['pending_inspection'], row['size_code'])
        inventory_policy.parse_stock(inventory_overdelivery.return_preview(row, row['defective_pending'])['contractAfter'], '打回后的合同未送')
    changes = []
    for row in rows:
        amount = row['defective_pending']
        if not amount: continue
        preview = inventory_overdelivery.return_preview(row, amount)
        db._fetch_one('UPDATE product_size_prices SET contract_pending=%s,pending_inspection=%s,defective_pending=0 WHERE product_id=%s AND size_code=%s RETURNING id', (preview['contractAfter'], preview['inspectionAfter'], product_id, row['size_code']))
        with db.get_connection() as conn, conn.cursor() as cur:
            inventory_overdelivery.save(cur, product_id, row['size_code'], preview)
        changes.append({'sizeCode': row['size_code'], 'quantity': amount,
                        'inspectionBefore': row['pending_inspection'], 'inspectionAfter': row['pending_inspection']-amount,
                        'contractBefore': row['contract_pending'], 'contractAfter': preview['contractAfter'], 'extraReturned': preview['extraReturned'],
                        'defectiveBefore': amount, 'defectiveAfter': 0})
    db._fetch_one('UPDATE products SET updated_at=clock_timestamp() WHERE id=%s RETURNING id', (product_id,))
    after = db.get_product_by_id(product_id, include_contract_pending=True, include_inactive=True)
    record_inventory_registration(before, after, operation='defective_return')
    result = {'returnedUnits': sum(row['quantity'] for row in changes), 'returnedSizes': len(changes),
              'changes': changes, 'productId': product_id, 'source': 'defective-return'}
    db._fetch_one('INSERT INTO inventory_receipts(request_id,actor_id,product_id,request_hash,result) VALUES(%s,%s,%s,%s,%s) RETURNING request_id', (request_id, actor_id, product_id, request_hash, Jsonb(result)))
    return result


INVENTORY_BATCH_SOURCES = {'normal': 'pendingInbound', 'temporary': 'temporaryInbound', 'defective': 'defectivePending'}


def inventory_batch_ids(ids):
    if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != len(ids):
        raise ValueError('请选择 1 至 500 个不重复的商品')
    return sorted(ids)


def inventory_batch_preview(args):
    source = args.get('source', 'normal')
    if source not in INVENTORY_BATCH_SOURCES: raise ValueError('库存操作来源无效')
    try: ids = inventory_batch_ids([int(i) for i in args.get('ids', '').split(',')])
    except (TypeError, ValueError): raise ValueError('请选择有效且不重复的商品')
    items = []
    for product_id in ids:
        item = product_detail(product_id, pending=True)
        if item is None: raise ValueError('所选商品已不存在，请刷新后重新勾选')
        items.append(item)
    field = INVENTORY_BATCH_SOURCES[source]
    return {'items': items, 'source': source, 'selectedProducts': len(items),
            'processableProducts': sum(any(s.get(field, 0) for s in p['sizePrices']) for p in items),
            'units': sum(s.get(field, 0) for p in items for s in p['sizePrices'])}


def process_inventory_batch(payload, *, source):
    """One selected snapshot, one transaction; receipts and SKU logs roll back together."""
    if source not in INVENTORY_BATCH_SOURCES: raise ValueError('库存操作来源无效')
    if not isinstance(payload, dict): raise ValueError('批量操作格式错误')
    request_id = str(uuid.UUID(str(payload.get('requestId', ''))))
    items = payload.get('items')
    if not isinstance(items, list) or any(not isinstance(p, dict) for p in items): raise ValueError('请选择商品')
    ids = inventory_batch_ids([p.get('productId') for p in items])
    if any(not isinstance(p.get('version'), str) or not p['version'] for p in items): raise ValueError('请重新预览商品版本')
    versions = {str(p['productId']): p['version'] for p in items}
    fingerprint = {'source': 'batch-' + source, 'versions': versions}
    request_hash = hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode()).hexdigest()
    actor_id = g.current_user['id']
    db._fetch_one('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))', (request_id,))
    existing = db._fetch_one('SELECT * FROM inventory_receipts WHERE request_id=%s', (request_id,))
    if existing:
        if existing['actor_id'] != actor_id or existing['request_hash'] != request_hash:
            raise ValueError('此批量请求编号已用于其他操作')
        return {**existing['result'], 'replayed': True}
    # Lock every child request before products, matching single-SKU receipt order.
    child_ids = {i: str(uuid.uuid5(uuid.UUID(request_id), f'{source}:{i}')) for i in ids}
    for child_id in sorted(child_ids.values()):
        db._fetch_one('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))', (child_id,))
    check_versions({'versions': versions})  # sorted product locks, including zero-quantity SKUs
    results, skipped = [], []
    field = INVENTORY_BATCH_SOURCES[source]
    for product_id in ids:
        product = db.get_product_by_id(product_id, include_contract_pending=True, include_inactive=True)
        if not product: raise ValueError('所选商品不存在')
        if not any(s.get(field, 0) for s in product['sizePrices']):
            skipped.append(product_id)
            continue
        body = {'version': versions[str(product_id)], 'requestId': child_ids[product_id]}
        result = return_defective_inventory(product_id, body) if source == 'defective' else receive_inventory(product_id, body, source=source)
        results.append(result)
    if not results: raise ValueError('所选商品没有已保存的可处理数量')
    unit_key = 'returnedUnits' if source == 'defective' else 'receivedUnits'
    size_key = 'returnedSizes' if source == 'defective' else 'receivedSizes'
    result = {'source': source, 'selectedProducts': len(ids), 'processedProducts': len(results),
              'skippedProductIds': skipped, 'units': sum(r[unit_key] for r in results),
              'sizes': sum(r[size_key] for r in results), 'results': results}
    db._fetch_one('INSERT INTO inventory_receipts(request_id,actor_id,product_id,request_hash,result) VALUES(%s,%s,%s,%s,%s) RETURNING request_id',
                  (request_id, actor_id, ids[0], request_hash, Jsonb(result)))
    return result


INVENTORY_REGISTRATION_FIELDS = ('stock', 'contractPending', 'pendingInspection', 'pendingInbound', 'temporaryStock', 'temporaryInbound', 'defectivePending', 'overdeliveryUsed', 'overdeliveryInspection', 'overdeliveryQualified')


def record_inventory_registration(before, after, *, operation='registration'):
    """One successful registration save, committed atomically with stock and audit."""
    previous = {s['sizeCode']: s for s in before['sizePrices']}
    changes = []
    for size in after['sizePrices']:
        old = previous[size['sizeCode']]
        fields = [{'field': key, 'before': int(old.get(key) or 0), 'after': int(size.get(key) or 0),
                   'delta': int(size.get(key) or 0) - int(old.get(key) or 0)}
                  for key in INVENTORY_REGISTRATION_FIELDS
                  if int(old.get(key) or 0) != int(size.get(key) or 0)]
        if fields:
            change = {'sizeCode': size['sizeCode'], 'fields': fields}
            if operation != 'registration': change['operation'] = operation
            changes.append(change)
    actor = {key: g.current_user.get(key) for key in ('id', 'name', 'role')}
    db._fetch_one('INSERT INTO inventory_registration_logs(product_id,sku,actor,changes) VALUES(%s,%s,%s,%s) RETURNING id',
                  (after['id'], after.get('sku') or '', Jsonb(actor), Jsonb(changes)))


def inventory_registrations_page(product_id, args):
    page, size = int(args.get('page', 1)), int(args.get('pageSize', 10))
    if not 1 <= page <= 2147483647 or size not in {10, 25, 50}:
        raise ValueError('登记记录分页参数无效')
    if not db._fetch_one('SELECT id FROM products WHERE id=%s', (product_id,)):
        return None
    total = db._fetch_one('SELECT COUNT(*) AS total FROM inventory_registration_logs WHERE product_id=%s', (product_id,))['total']
    rows = db._fetch_all('SELECT id,sku,actor,changes,occurred_at FROM inventory_registration_logs WHERE product_id=%s ORDER BY occurred_at DESC,id DESC LIMIT %s OFFSET %s',
                         (product_id, size, (page-1)*size))
    return {'items': [{**{key: row[key] for key in ('id', 'sku', 'actor', 'changes')}, 'occurredAt': db._iso(row['occurred_at'])} for row in rows],
            'total': total, 'page': page, 'pageSize': size}


def order_weight_preview(payload):
    """Read current real-size weights in one statement; never persist draft orders."""
    import product_weights
    if not isinstance(payload, dict) or not isinstance(payload.get('items'), list) or len(payload['items']) > 500:
        raise ValueError('重量预览须提交最多 500 个商品尺码行')
    items, seen = [], set()
    for item in payload['items']:
        if not isinstance(item, dict):
            raise ValueError('重量预览商品行无效')
        product_id, size_code, quantity = item.get('productId'), item.get('sizeCode'), item.get('quantity')
        if type(product_id) is not int or not 1 <= product_id <= 9223372036854775807:
            raise ValueError('重量预览商品编号无效')
        if not isinstance(size_code, str) or len(size_code) > 200:
            raise ValueError('重量预览尺码无效')
        if type(quantity) is not int or not 0 <= quantity <= 2147483647:
            raise ValueError('重量预览数量须为范围内的非负整数')
        if quantity == 0:
            continue
        key = (product_id, size_code)
        if key in seen:
            raise ValueError('重量预览商品尺码不能重复')
        seen.add(key)
        items.append({'product_id': product_id, 'size_code': size_code, 'quantity': quantity})
    rows = db._fetch_all('''
        SELECT r.product_id, r.size_code, r.quantity, p.sku, s.weight_grams AS "unitWeightGrams"
        FROM jsonb_to_recordset(%s::jsonb) AS r(product_id BIGINT, size_code TEXT, quantity INTEGER)
        LEFT JOIN products p ON p.id=r.product_id
        LEFT JOIN product_size_prices s ON s.product_id=p.id AND s.size_code=r.size_code AND r.size_code<>''
    ''', (json.dumps(items),)) if items else []
    missing = [{'productId': row['product_id'], 'sku': row['sku'] or f"商品 #{row['product_id']}",
                'sizeCode': row['size_code'], 'quantity': row['quantity']}
               for row in rows if row['unitWeightGrams'] is None]
    return {**product_weights.summary(rows), 'missingItems': missing}


def order_where(args, status=True, owner_id=None):
    where, params = ['TRUE'], []
    if owner_id is None: owner_id = args.get('_ownerId')
    owner_clause, owner_params = sales_ownership.clause(owner_id)
    where.append(owner_clause); params.extend(owner_params)
    if status and args.get('status') not in {None, '', 'all'}:
        where.append('o.status=%s'); params.append(args['status'])
    if status and (statuses := filter_values(args, 'statuses')):
        where.append('o.status=ANY(%s)'); params.append(statuses)
    keyword = str(args.get('keyword') or '').strip()
    if keyword:
        # EXISTS keeps one row per order even when several sizes/colors match.
        # The item SKU is a historical snapshot; retain matches after SKU edits.
        where.append("(concat_ws(' ',o.order_no,o.secondary_order_no,o.contact_name,su.name,su.email,su.company_name,o.tracking_no) ILIKE %s "
                     "OR EXISTS(SELECT 1 FROM order_items ki LEFT JOIN products kp ON kp.id=ki.product_id "
                     "WHERE ki.order_id=o.id AND concat_ws(' ',ki.sku,kp.sku,kp.product_code,"
                     + _style_code_sql('kp') + ") ILIKE %s))")
        params.extend([f'%{keyword}%'] * 2)
    if args.get('country') not in {None, '', 'all'}:
        where.append('o.country=%s'); params.append(args['country'])
    product_conditions = []
    if args.get('category') not in {None, '', 'all'}:
        product_conditions.append('c.category_key=%s')
        params.append(args['category'])
    if styles := filter_values(args, 'style'):
        product_conditions.append(f"({_style_code_sql('p')}=ANY(%s) OR COALESCE(NULLIF(p.product_code,''),i.sku)=ANY(%s))")
        params.extend([styles] * 2)
    if product_conditions:
        where.append('EXISTS(SELECT 1 FROM order_items i JOIN products p ON p.id=i.product_id '
                     'JOIN product_categories c ON c.id=p.category_id WHERE i.order_id=o.id AND '
                     + ' AND '.join(product_conditions) + ')')
    for field, op, extra in [('dateFrom', '>=', 0), ('dateTo', '<', 1)]:
        if args.get(field):
            day = date.fromisoformat(args[field]) + timedelta(days=extra)
            where.append(f'o.created_at {op} %s'); params.append(datetime.combine(day, datetime.min.time(), SHANGHAI))
    if args.get('orderIds'):
        where.append('o.id=ANY(%s)'); params.append([int(x) for x in args['orderIds'].split(',') if x])
    return ' AND '.join(where), params


def order_ids(args, limit=None, offset=0, status=True, owner_id=None):
    where, params = order_where(args, status, owner_id)
    sort = {'createdAt': 'o.created_at', 'totalAmount': "(CASE WHEN o.currency='CNY' THEN o.total_amount/o.exchange_rate ELSE o.total_amount END)", 'id': 'o.id'}.get(args.get('sort'), 'o.created_at')
    direction = 'ASC' if args.get('direction') == 'asc' else 'DESC'
    query = f'SELECT o.id FROM orders o JOIN store_users su ON su.id=o.store_user_id WHERE {where} ORDER BY {sort} {direction},o.id DESC'
    if limit is not None:
        query += ' LIMIT %s OFFSET %s'; params.extend([limit, offset])
    return [row['id'] for row in db._fetch_all(query, tuple(params))]


def _order_status_counts(args, owner_id=None):
    where, params = order_where(args, status=False, owner_id=owner_id)
    counts = db._fetch_all('SELECT o.status,COUNT(*) AS count FROM orders o JOIN store_users su ON su.id=o.store_user_id WHERE '+where+' GROUP BY o.status', tuple(params))
    return {row['status']: row['count'] for row in counts}


def _order_page_items(args, limit, offset=0, owner_id=None):
    ids = order_ids(args, limit, offset, owner_id=owner_id)
    if not ids:
        return []
    # Keep the optimistic-lock token in the same read as the order data.
    items = db.list_orders(order_ids=ids, include_version=True)
    positions = {v:i for i,v in enumerate(ids)}
    items.sort(key=lambda item: positions[item['id']])
    for item in items:
        item['goodsAmount'] = round(sum(float(row['totalPrice']) for row in item['items']), 2)
    return items


def orders_page(args, owner_id=None):
    page, size = paging(args)
    status_counts = _order_status_counts(args, owner_id=owner_id)
    total = status_counts.get(args['status'], 0) if args.get('status') not in {None,'','all'} else sum(status_counts.values())
    if statuses := filter_values(args, 'statuses'):
        total = sum(n for key,n in status_counts.items() if key in statuses and (args.get('status') in {None,'','all'} or key == args['status']))
    items = _order_page_items(args, size, (page-1)*size, owner_id=owner_id)
    return {'items': items, 'total': total, 'page': page, 'pageSize': size, 'statusCounts': status_counts}


def users_page(args, admin=False):
    page, size = paging(args)
    table = 'admin_users' if admin else 'store_users'
    where, params = ['TRUE'], []
    if args.get('keyword'):
        fields = "concat_ws(' ',name,email)" if admin else "concat_ws(' ',name,email,company_name)"
        where.append(fields+' ILIKE %s'); params.append('%'+args['keyword']+'%')
    for field in (['status', 'role'] if admin else ['status']):
        if args.get(field):
            where.append(f'{field}=%s'); params.append(args[field])
    clause = ' AND '.join(where)
    total = db._fetch_one(f'SELECT COUNT(*) AS total FROM {table} WHERE {clause}', tuple(params))['total']
    sort = {'name':'name', 'createdAt':'created_at', 'id':'id'}.get(args.get('sort'), 'id')
    direction = 'ASC' if args.get('direction') == 'asc' else 'DESC'
    fields = 'id,name,email,status,created_at,' + ('role,permissions' if admin else 'company_name,linked_admin_user_id,(SELECT name FROM admin_users WHERE id=store_users.linked_admin_user_id) AS linked_admin_name')
    rows = db._fetch_all(f'SELECT {fields} FROM {table} WHERE {clause} ORDER BY {sort} {direction},id LIMIT %s OFFSET %s', tuple([*params,size,(page-1)*size]))
    items = [db._build_user_dict(row, include_password_hash=False, company_name=not admin) for row in rows]
    return {'items':items,'total':total,'page':page,'pageSize':size}


def audit_page(args):
    page, size = paging(args)
    where, params = ['TRUE'], []
    for key, expression in [('module','module'),('action','action'),('objectId','object_id'),('batchId','batch_id')]:
        if args.get(key):
            where.append(expression+'=%s'); params.append(args[key])
    if args.get('keyword'):
        where.append("(actor->>'name' ILIKE %s OR object_id ILIKE %s)"); params.extend(['%'+args['keyword']+'%']*2)
    for field, op, extra in [('dateFrom','>=',0),('dateTo','<',1)]:
        if args.get(field):
            where.append(f'occurred_at {op} %s'); params.append(datetime.combine(date.fromisoformat(args[field])+timedelta(days=extra),datetime.min.time(),SHANGHAI))
    clause=' AND '.join(where)
    total=db._fetch_one('SELECT COUNT(*) AS total FROM admin_audit_logs WHERE '+clause,tuple(params))['total']
    rows=db._fetch_all('SELECT id,occurred_at,actor,module,action,entity_table,object_id,batch_id FROM admin_audit_logs WHERE '+clause+' ORDER BY occurred_at DESC,id DESC LIMIT %s OFFSET %s',tuple([*params,size,(page-1)*size]))
    return {'items':[serialize_audit(row) for row in rows], 'total':total,'page':page,'pageSize':size}


def serialize_audit(row):
    return {('occurredAt' if k=='occurred_at' else 'objectId' if k=='object_id' else 'batchId' if k=='batch_id' else 'entityTable' if k=='entity_table' else 'before' if k=='before_data' else 'after' if k=='after_data' else k):
            (db._iso(v) if isinstance(v,datetime) else v) for k,v in row.items()}


def dashboard(args):
    end=date.fromisoformat(args.get('dateTo') or datetime.now(SHANGHAI).date().isoformat())
    start=date.fromisoformat(args.get('dateFrom') or (end-timedelta(days=29)).isoformat())
    if start>end:
        raise ValueError('开始日期不能晚于结束日期')
    if (end-start).days>1095:
        raise ValueError('查询时间不能超过三年')
    span=(end-start).days+1
    def period(a,b):
        where, params=order_where({**dict(args),'dateFrom':a.isoformat(),'dateTo':b.isoformat()})
        line_clause=''
        if styles := filter_values(args, 'style'):
            line_clause += f" AND ({_style_code_sql('p')}=ANY(%s) OR COALESCE(NULLIF(p.product_code,''),i.sku)=ANY(%s))"
            params.extend([styles] * 2)
        if args.get('category') not in {None,'','all'}:
            line_clause += ' AND EXISTS(SELECT 1 FROM product_categories c WHERE c.id=p.category_id AND c.category_key=%s)'
            params.append(args['category'])
        base=f''' FROM orders o JOIN store_users su ON su.id=o.store_user_id JOIN order_items i ON i.order_id=o.id
                  JOIN products p ON p.id=i.product_id WHERE {where} AND o.status <> 'cancelled' {line_clause}'''
        metrics=db._fetch_one("SELECT COUNT(DISTINCT o.id) AS orders,COUNT(DISTINCT o.store_user_id) AS customers,COALESCE(SUM(i.quantity),0) AS units,COALESCE(SUM(CASE WHEN o.currency='CNY' THEN ROUND(i.total_price/o.exchange_rate,2) ELSE i.total_price END),0) AS amount"+base,tuple(params))
        metrics={k:float(v) if isinstance(v,Decimal) else v for k,v in metrics.items()}
        metrics['average']=round(metrics['amount']/metrics['orders'],2) if metrics['orders'] else 0
        return base,params,metrics
    base,params,metrics=period(start,end)
    _,_,previous=period(start-timedelta(days=span),start-timedelta(days=1))
    trend=db._fetch_all("SELECT (o.created_at AT TIME ZONE 'Asia/Shanghai')::date AS day,COUNT(DISTINCT o.id) AS orders,SUM(CASE WHEN o.currency='CNY' THEN ROUND(i.total_price/o.exchange_rate,2) ELSE i.total_price END) AS amount"+base+' GROUP BY day ORDER BY day',tuple(params))
    indexed={row['day']:row for row in trend}
    points=[{'date':(d:=start+timedelta(days=n)).isoformat(),'orders':indexed.get(d,{}).get('orders',0),'amount':float(indexed.get(d,{}).get('amount',0))} for n in range(span)]
    top=db._fetch_all("SELECT COALESCE(NULLIF(p.product_code,''),i.sku) AS sku,MAX(i.product_name) AS name,SUM(i.quantity) AS units,SUM(CASE WHEN o.currency='CNY' THEN ROUND(i.total_price/o.exchange_rate,2) ELSE i.total_price END) AS amount"+base+' GROUP BY 1 ORDER BY units DESC,sku LIMIT 10',tuple(params))
    top_amount=db._fetch_all("SELECT COALESCE(NULLIF(p.product_code,''),i.sku) AS sku,MAX(i.product_name) AS name,SUM(i.quantity) AS units,SUM(CASE WHEN o.currency='CNY' THEN ROUND(i.total_price/o.exchange_rate,2) ELSE i.total_price END) AS amount"+base+' GROUP BY 1 ORDER BY amount DESC,sku LIMIT 10',tuple(params))
    countries=db._fetch_all("SELECT COALESCE(NULLIF(o.country,''),'未填写') AS country,COUNT(DISTINCT o.id) AS orders,SUM(CASE WHEN o.currency='CNY' THEN ROUND(i.total_price/o.exchange_rate,2) ELSE i.total_price END) AS amount"+base+' GROUP BY 1 ORDER BY orders DESC,country',tuple(params))
    owner_clause, owner_params = sales_ownership.clause(args.get('_ownerId'))
    global_counts=db._fetch_all('SELECT status,COUNT(*) AS count FROM orders o WHERE '+owner_clause+' GROUP BY status', tuple(owner_params))
    inventory={} if args.get('_ownerId') is not None else db._fetch_one('SELECT COALESCE(SUM(s.stock),0) AS stock,COALESCE(SUM(GREATEST(s.stock,0)),0) AS "availableStock",COALESCE(SUM(GREATEST(-s.stock::bigint,0)),0) AS "shortageUnits",COUNT(*) FILTER(WHERE s.stock<0) AS "shortageSizeCount",COALESCE(SUM(s.contract_pending),0) AS pending,COALESCE(SUM(s.pending_inspection),0) AS inspection,COALESCE(SUM(s.temporary_stock),0) AS "temporaryStock",COALESCE(SUM(s.temporary_inbound),0) AS "temporaryInbound",COALESCE(SUM(s.defective_pending),0) AS "defectivePending",COALESCE(SUM(s.pending_inbound),0) AS inbound,COUNT(*) FILTER(WHERE s.stock=0) AS empty FROM product_size_prices s JOIN products p ON p.id=s.product_id WHERE p.is_active=TRUE OR EXISTS(SELECT 1 FROM product_size_prices debt WHERE debt.product_id=p.id AND (debt.stock<0 OR debt.contract_pending>0 OR debt.pending_inspection>0 OR debt.pending_inbound>0 OR debt.temporary_stock>0 OR debt.temporary_inbound>0 OR debt.defective_pending>0))')
    recent_args={**dict(args),'dateFrom':start.isoformat(),'dateTo':end.isoformat()}
    status_counts=_order_status_counts(recent_args)
    recent_orders=_order_page_items(recent_args, 5)
    if statuses := filter_values(args, 'statuses'):
        status_counts = {k:v for k,v in status_counts.items() if k in statuses}
    history, history_params = _style_history_exists(args, start, end)
    return {'metrics':metrics,'previous':previous,'trend':points,
            'topProducts':[{**r,'amount':float(r['amount'])} for r in top],
            'topProductsByAmount':[{**r,'amount':float(r['amount'])} for r in top_amount],
            'countries':[{**r,'amount':float(r['amount'])} for r in countries],
            'recentOrders':recent_orders,'statusCounts':status_counts,
            'snapshot':{**{k:int(v) for k,v in inventory.items()},'statuses':{r['status']:r['count'] for r in global_counts}},
            'filters':{'countries':[r['country'] for r in db._fetch_all("SELECT DISTINCT country FROM orders o WHERE "+owner_clause+" AND country IS NOT NULL ORDER BY country",tuple(owner_params))],
                       'styles':[r['style'] for r in db._fetch_all(f"SELECT style FROM (SELECT DISTINCT ON ({_style_code_sql('p')}) {_style_code_sql('p')} AS style,pc.sort_order,pc.id AS category_id FROM products p JOIN product_categories pc ON pc.id=p.category_id WHERE p.is_active=TRUE OR {history} ORDER BY {_style_code_sql('p')},pc.sort_order,pc.id) ranked ORDER BY sort_order,category_id,style",tuple(history_params))],
                       'categories':[dict(r) for r in db._fetch_all("SELECT pc.category_key AS key,COALESCE(NULLIF(pct.label,''),pc.category_key) AS label FROM product_categories pc LEFT JOIN product_category_translations pct ON pct.category_id=pc.id AND pct.lang_code='zh' WHERE pc.is_active=TRUE ORDER BY pc.sort_order,pc.id")]},
            'dateFrom':start.isoformat(),'dateTo':end.isoformat(),'updatedAt':datetime.now(timezone.utc).isoformat()}
