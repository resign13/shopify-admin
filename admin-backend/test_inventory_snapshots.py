"""Use the guarded workbench fixtures, never a live inventory database."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
import unittest

from openpyxl import load_workbook

import test_workbench as fixtures
import inventory_snapshots


db = fixtures.db
PATH = 'inventory/snapshots'
LIST = 'inventory?page=1&snapshotMonth='
EXPORT = 'inventory/export?snapshotMonth='


def capture(instant):
    return inventory_snapshots.capture(test_time=datetime.fromisoformat(instant))


class InventorySnapshotsTest(unittest.TestCase):
    call = fixtures.WorkbenchTest.call
    upload = fixtures.WorkbenchTest.upload

    def setUp(self):
        fixtures.WorkbenchTest.setUp(self)
        with db.get_connection() as conn:
            conn.execute('TRUNCATE inventory_monthly_snapshots')

    def test_beijing_boundary_and_history(self):
        self.assertEqual(self.call(PATH).json, {'months': []})
        for t in ('2024-02-29T15:59:59+00:00', '2024-03-01T00:05:00+08:00', '2024-03-15T00:00:00+08:00'):
            self.assertEqual(capture(t)['status'], 'outside_window')
        self.assertEqual(capture('2024-02-29T16:00:00+00:00')['monthEnd'], '2024-02-29')
        self.assertEqual(capture('2025-01-01T00:00:20+08:00')['monthEnd'], '2024-12-31')
        self.assertEqual(capture('2025-03-01T00:00:00+08:00')['monthEnd'], '2025-02-28')
        self.assertEqual(self.call(PATH).json['months'], ['2025-02', '2024-12', '2024-02'])
        self.assertEqual(self.call(LIST+'2024-02').json['summary']['monthEnd'], '2024-02-29')
        for path in (LIST, EXPORT):
            self.assertEqual(self.call(path+'2024-04').status_code, 404)
            self.assertEqual(self.call(path+'2024-13').status_code, 400)

    def test_imported_month_is_identified_and_never_overwritten(self):
        with db.get_connection() as conn:
            conn.execute("""INSERT INTO inventory_monthly_snapshots(month_end,source,items)
                            VALUES ('2026-11-30','reconstructed-from-audit','[]')""")
        self.assertEqual(capture('2026-12-01T00:00:01+08:00')['status'], 'already_saved')
        restored = self.call(LIST+'2026-11').json['summary']
        self.assertEqual(restored['source'], 'reconstructed-from-audit')
        self.assertIsNone(restored['capturedAt'])
        self.assertIn('操作记录还原', load_workbook(BytesIO(self.call(EXPORT+'2026-11').data)).active.title)
        capture('2027-01-01T00:00:00+08:00')
        actual = self.call(LIST+'2026-12').json['summary']
        self.assertEqual(actual['source'], 'automatic')
        self.assertIsNotNone(actual['capturedAt'])

    def test_snapshot_is_immutable_and_does_not_change_live_stock(self):
        with db.get_connection() as conn:
            conn.execute("UPDATE products SET stock=17,style_code='GT-Original' WHERE id=1")
            conn.execute("""UPDATE product_size_prices SET stock=-3,temporary_stock=20,temporary_inbound=8,
                            defective_pending=2 WHERE product_id=1 AND size_code='M'""")
            conn.execute("UPDATE products SET is_active=FALSE WHERE id IN (2,3)")
            conn.execute("""UPDATE product_size_prices SET contract_pending=0, pending_inspection=0,
                          pending_inbound=0,stock=0 WHERE product_id=3""")
            conn.execute('UPDATE products SET stock=0 WHERE id=3')
        live = self.call('inventory?page=1').json
        instant = '2026-12-01T00:00:01+08:00'
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(capture, [instant, instant]))
        self.assertCountEqual([r['status'] for r in results], ['saved', 'already_saved'])
        self.assertEqual(self.call('inventory?page=1').json['summary'], live['summary'])
        saved = self.call(LIST+'2026-11').json
        self.assertEqual({r['id'] for r in saved['items']}, {1, 2})
        for field, value in live['summary'].items():
            self.assertEqual(saved['summary'][field], value, field)
        with db.get_connection() as conn:
            conn.execute("UPDATE products SET style_code='GT-Changed',sku='NEW',stock=30 WHERE id=1")
            conn.execute('UPDATE product_size_prices SET stock=10,temporary_stock=0 WHERE product_id=1')
            conn.execute("UPDATE product_category_translations SET label='改名' WHERE lang_code='zh'")
        self.assertEqual(capture(instant)['status'], 'already_saved')
        capture('2027-01-01T00:00:00+08:00')
        self.assertEqual(self.call(LIST+'2026-11').json, saved)
        self.assertEqual(self.call(LIST+'2026-12&keyword=NEW').json['total'], 1)
        self.assertEqual(self.call(LIST+'2026-11&stock=empty').json['total'], 0)
        self.assertEqual(self.call(LIST+'2026-11&category=outerwear').json['total'], 0)
        query = '2026-11&keyword=gt-original&category=denim&stock=backordered'
        report = self.call(LIST+query).json
        self.assertEqual(report['total'], 1)
        self.assertEqual(report['summary']['availableStock'], 20)
        self.assertEqual(report['summary']['shortageUnits'], 3)
        response = self.call(EXPORT+query+'&page=2&pageSize=25')
        self.assertIn('inventory_snapshot_2026-11-30.xlsx', response.headers['Content-Disposition'])
        book = load_workbook(BytesIO(response.data))
        self.assertEqual(book.active.max_row, 4)
        rows = list(book.active.values)[1:]
        m = next(row for row in rows if row[6]=='M')
        self.assertEqual((m[0],m[1],m[3],m[5],m[7],m[-2],m[-1]),
                         ('2026-11-30','GT-Original','GT-2026-1','牛仔系列',-3,20,8))
        self.assertEqual(sum(r[7] for r in rows), report['summary']['stock'])
        self.assertEqual(self.upload('preview', response.data).status_code, 400)
        live_export = self.call('inventory/export?view=workbench&keyword=NEW')
        self.assertEqual(load_workbook(BytesIO(live_export.data)).active['A2'].value, 'inventory-v8')

    def test_snapshot_export_matches_all_pages_and_preserves_removed_skus(self):
        with db.get_connection() as conn:
            conn.execute("""INSERT INTO products (category_id,slug,sku,price,stock,main_image_url)
                SELECT pc.id, 'old-'||n, 'OLD-'||n, 0, n, '/uploads/fixture.jpg'
                FROM generate_series(1,26) AS seq(n) CROSS JOIN product_categories pc
                WHERE pc.category_key='outerwear'""")
        capture('2026-12-01T00:00:00+08:00')
        with db.get_connection() as conn:
            conn.execute("DELETE FROM products WHERE sku='OLD-26'")
        query = '2026-11&keyword=old-&category=outerwear&stock=available&sort=stock&direction=asc'
        page = self.call('inventory?page=2&pageSize=25&snapshotMonth=' + query).json
        self.assertEqual(page['total'], 26)
        self.assertEqual([r['sku'] for r in page['items']], ['OLD-26'])
        self.assertEqual(page['summary']['stock'], sum(range(1, 27)))
        result = self.call(EXPORT + query + '&page=2&pageSize=25')
        book = load_workbook(BytesIO(result.data))
        self.assertEqual(book["颜色 SKU 汇总"].max_row, 27)
        rows = list(book.active.values)[1:]
        self.assertEqual([r[7] for r in rows], list(range(1, 27)))
        self.assertEqual(rows[-1][3], 'OLD-26')

    def test_exports_keep_availability_and_debt_separate_per_size(self):
        # Screenshot example: a net balance of 7 does not mean just 7 pieces are available.
        with db.get_connection() as conn:
            conn.execute("""UPDATE products SET stock=7,style_code='CS3801',sku='CS3801-棕'
                            WHERE id=1""")
            conn.execute("""UPDATE product_size_prices SET
                stock=CASE size_code WHEN 'M' THEN -12 WHEN 'L' THEN 19 ELSE 0 END,
                contract_pending=CASE WHEN size_code='M' THEN 815 ELSE 0 END,
                pending_inspection=CASE WHEN size_code='M' THEN 5 ELSE 0 END,
                defective_pending=CASE WHEN size_code='M' THEN 5 ELSE 0 END,
                pending_inbound=0,temporary_stock=2,temporary_inbound=3 WHERE product_id=1""")
        capture('2026-12-01T00:00:00+08:00')
        live = load_workbook(BytesIO(self.call('inventory/export?view=workbench&stock=backordered').data))
        self.assertEqual(live.active.title, '库存数据')
        self.assertEqual([live.active[c].value for c in ('A2','H2','Z2','AA2','AB2','AC2','AD2')],
                         ['inventory-v8', -12, 2, 3, 0, 12, 'CS3801'])
        for col in ('AB', 'AC'):
            live.active[col+'2'] = 999
        report = live['颜色 SKU 汇总']
        self.assertEqual(report.max_row, 2)
        self.assertEqual([c.value for c in report[1]][-9:],
                         ['现货余额','可用现货','欠货件数','合同未送','待验货','次品','合格','临时库存','临时待入库'])
        self.assertEqual([c.value for c in report[2]][-10:], [3, 7, 19, 12, 815, 5, 5, 0, 6, 9])
        self.assertEqual(report['C2'].value, 'CS3801-棕')
        report['G2'] = 999
        # Summary and appended display fields are not part of the stock update request.
        for original_v8 in (False, True):
            if original_v8:
                live.remove(report)
                live.active.delete_cols(28, 3)
            raw = BytesIO()
            live.save(raw)
            preview = self.upload('preview', raw.getvalue())
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.json['errors'], [])
            self.assertEqual(preview.json['summary']['changedRowCount'], 0)
        with db.get_connection() as conn:
            conn.execute('UPDATE products SET stock=30 WHERE id=1')
            conn.execute('UPDATE product_size_prices SET stock=10 WHERE product_id=1')
        historical = load_workbook(BytesIO(self.call(EXPORT+'2026-11&stock=backordered').data))
        summary = historical['颜色 SKU 汇总']
        self.assertEqual(summary.max_row, 2)
        self.assertEqual(summary['A2'].value, '2026-11-30')
        self.assertEqual([c.value for c in summary[2]][-10:], [3, 7, 19, 12, 815, 5, 5, 0, 6, 9])
        detail = list(historical.active.values)[1:]
        self.assertEqual([row[7:10] for row in detail], [(-12,0,12), (19,19,0), (0,0,0)])
        self.assertEqual([sum(row[i] for row in detail) for i in range(7, 16)],
                         [c.value for c in summary[2]][-9:])

    def test_internal_inventory_only(self):
        capture('2026-12-01T00:00:00+08:00')
        for path in (PATH, LIST+'2026-11', EXPORT+'2026-11'):
            for role in ('admin','warehouse','sales'):
                self.assertEqual(self.call(path,role=role).status_code, 200)
            self.assertEqual(self.call(path,role='customer').status_code, 403)
        with db.get_connection() as conn:
            conn.execute("""UPDATE admin_users SET permissions='["orders"]' WHERE role='sales'""")
        for path in (PATH, LIST+'2026-11', EXPORT+'2026-11'):
            self.assertEqual(self.call(path,role='sales').status_code, 403)
