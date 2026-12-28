"""One immutable stock reading per Beijing month. Never join history to live products."""
from datetime import date
from io import BytesIO
import re

from openpyxl import Workbook

import db
import inventory_excel
import inventory_policy
import safe_excel
import style_catalog
import workbench


def capture(*, test_time=None):
    """One statement snapshot for all SKUs, including their labels and size balances."""
    if test_time is not None and not (db.DB_HOST == '127.0.0.1' and db.DB_NAME.endswith('_test')):
        raise ValueError('Simulated capture time requires a local test database')
    visible, params = workbench.product_where({}, include_inactive=True)
    result = db._fetch_one(f"""
        WITH tick AS (
            SELECT COALESCE(%s::timestamptz, statement_timestamp()) AS captured_at
        ), beijing AS (
            SELECT captured_at, captured_at AT TIME ZONE 'Asia/Shanghai' AS local_time FROM tick
        ), boundary AS (
            SELECT *, EXTRACT(DAY FROM local_time)=1 AND local_time::time < TIME '00:05' AS in_window
            FROM beijing
        ), saved AS (
            INSERT INTO inventory_monthly_snapshots (month_end, captured_at, items)
            SELECT local_time::date - 1, captured_at, (
                SELECT COALESCE(jsonb_agg(jsonb_build_object(
                    'id', p.id, 'isActive', p.is_active, 'styleCode', {style_catalog.style_sql()},
                    'sku', p.sku, 'productCode', p.product_code, 'colorName', p.color_name,
                    'colorGroup', p.color_group, 'image', p.main_image_url, 'stock', p.stock,
                    'name', (SELECT jsonb_object_agg(t.lang_code,t.name) FROM product_translations t
                             WHERE t.product_id=p.id),
                    'categoryKey', pc.category_key, 'categoryLabel', COALESCE(pct.label, pc.category_key),
                    'categoryId', pc.id, 'categorySortOrder', pc.sort_order,
                    'sizePrices', COALESCE((
                        SELECT jsonb_agg(jsonb_build_object(
                            'sizeCode', s.size_code, 'stock', s.stock, 'contractPending', s.contract_pending,
                            'pendingInspection', s.pending_inspection, 'defectivePending', s.defective_pending,
                            'pendingInbound', s.pending_inbound, 'temporaryStock', s.temporary_stock,
                            'temporaryInbound', s.temporary_inbound
                        ) ORDER BY s.sort_order, s.id)
                        FROM product_size_prices s WHERE s.product_id=p.id
                    ), '[]'::jsonb)
                ) ORDER BY pc.sort_order, pc.id, p.updated_at DESC, p.id DESC), '[]'::jsonb)
                FROM products p
                JOIN product_categories pc ON pc.id=p.category_id
                LEFT JOIN product_category_translations pct ON pct.category_id=pc.id AND pct.lang_code='zh'
                WHERE {visible}
            )
            FROM boundary WHERE in_window
            ON CONFLICT (month_end) DO NOTHING
            RETURNING month_end, jsonb_array_length(items) AS sku_count
        )
        SELECT b.captured_at, s.month_end, s.sku_count, b.in_window
        FROM boundary b LEFT JOIN saved s ON TRUE
    """, (test_time, *params))
    if not result['in_window']:
        return {'status': 'outside_window'}
    if result['month_end'] is None:
        return {'status': 'already_saved'}
    return {'status': 'saved', 'monthEnd': result['month_end'].isoformat(),
            'capturedAt': db._iso(result['captured_at']), 'skuCount': result['sku_count']}


def months():
    rows = db._fetch_all('SELECT month_end FROM inventory_monthly_snapshots ORDER BY month_end DESC')
    return [r['month_end'].isoformat()[:7] for r in rows]


def matches(item, args):
    if args.get('category') not in (None, '', 'all', item['categoryKey']):
        return False
    stock = args.get('stock')
    if stock == 'backordered' and not item['shortageUnits']:
        return False
    if stock in ('available', 'empty') and (stock == 'available') != bool(item['availableStock']):
        return False
    keyword = args.get('keyword', '').strip().casefold()
    fields = [item[k] for k in ('sku', 'productCode', 'styleCode', 'colorName', 'colorGroup')]
    return not keyword or any(keyword in (v or '').casefold() for v in [*fields, *(item['name'] or {}).values()])


def read(args):
    """Both the list and the Excel report consume the same unpaginated selection."""
    month = args['snapshotMonth']
    if not re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', month) or month.startswith('0000'):
        raise ValueError('请选择有效的快照月份')
    row = db._fetch_one("""
        SELECT month_end, captured_at, source, items FROM inventory_monthly_snapshots
        WHERE month_end=(%s::date + INTERVAL '1 month - 1 day')::date
    """, (date.fromisoformat(month + '-01'),))
    if row is None:
        return None
    items, categories = [], {}
    for item in row['items']:
        categories[item['categoryKey']] = item['categoryLabel']
        values = [s['stock'] for s in item['sizePrices']]
        item.update(inventory_policy.stock_metrics(values or [item['stock']]))
        if matches(item, args):
            items.append(item)
    if args.get('sort') == 'stock':
        items.sort(key=lambda p: (p['stock'], p['id']), reverse=args.get('direction') != 'asc')
        items.sort(key=lambda p: (p['categorySortOrder'], p['categoryId']))
    return {'items': items, 'monthEnd': row['month_end'].isoformat(), 'source': row['source'],
            'capturedAt': db._iso(row['captured_at']) if row['captured_at'] else None,
            'categories': [{'key': k, 'labels': {'zh': v}} for k, v in categories.items()]}


def page(data, args):
    number, size = workbench.paging(args)
    items = data['items']
    sizes = [s for item in items for s in item['sizePrices']]
    summary = {key: sum(item[key] for item in items)
               for key in ('stock', 'availableStock', 'shortageUnits', 'shortageSizeCount')}
    summary.update({key: sum(s[key] for s in sizes) for key in inventory_excel.STAGES})
    summary.update(zeroSizes=sum(s['stock'] == 0 for s in sizes), monthEnd=data['monthEnd'],
                   capturedAt=data['capturedAt'], source=data['source'], categories=data['categories'])
    return {'items': items[(number-1)*size:number*size], 'total': len(items),
            'page': number, 'pageSize': size, 'summary': summary}


def export(data):
    # A report, not an inventory-v8 editing template. Importing it must never restore old balances.
    book = Workbook()
    sheet = book.active
    sheet.title = '库存快照 ' + data['monthEnd']
    if data.get('source') == 'reconstructed-from-audit':
        sheet.title += '（操作记录还原）'
    inventory_excel.write_report(sheet, data['items'], month_end=data['monthEnd'], by_size=True)
    inventory_excel.write_report(book.create_sheet("颜色 SKU 汇总"), data['items'], month_end=data['monthEnd'])
    output = BytesIO()
    safe_excel.prepare(book).save(output)
    output.seek(0)
    return output
