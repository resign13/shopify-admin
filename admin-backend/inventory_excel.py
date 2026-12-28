"""Inventory report columns shared by live exports and month-end snapshots."""
from typing import Any

from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill

import inventory_policy


STAGES = {'contractPending': '合同未送', 'pendingInspection': '待验货', 'defectivePending': '次品',
          'pendingInbound': '合格', 'temporaryStock': '临时库存', 'temporaryInbound': '临时待入库'}


def inventory_item_title(item: dict[str, Any]) -> str:
    names = item.get("name")
    if isinstance(names, dict):
        return str(names.get("zh") or names.get("en") or next(iter(names.values()), "") or "").strip()
    return str(names or item.get("productCode") or item.get("sku") or "").strip()


def stock_columns(values):
    # Split by real size before summing: +19 and -12 mean 7 net, 19 available, 12 short.
    metrics = inventory_policy.stock_metrics(values)
    return [sum(values), metrics['availableStock'], metrics['shortageUnits']]


def write_report(sheet, items, *, month_end=None, by_size=False):
    """Read-only SKU totals, or the size-level breakdown of a historical report."""
    sheet.sheet_view.showGridLines = False
    sheet.freeze_panes = 'E2' if month_end else 'D2'
    date = [month_end] if month_end else []
    headers = ['期末日期'] if month_end else []
    headers += ['款号', '商品标题', '颜色 SKU', '颜色', '分类', '尺码' if by_size else '尺码数',
                '现货余额', '可用现货', '欠货件数', *STAGES.values()]
    widths = ([16] if month_end else []) + [20, 36, 24, 16, 20, 14, 14, 14, 14, 14, 14, 12, 12, 16, 18]
    sheet.append(headers)
    sheet.row_dimensions[1].height = 24
    for cell, width in zip(sheet[1], widths, strict=True):
        temporary = cell.value in ('临时库存', '临时待入库')
        cell.font = Font(bold=True, color='906000' if temporary else 'FFFFFF')
        cell.fill = PatternFill('solid', fgColor='FEF3C7' if temporary else '6F4E37')
        cell.alignment = Alignment(horizontal='center', vertical='center')
        sheet.column_dimensions[cell.column_letter].width = width
    if not month_end:
        sheet['A1'].comment = Comment('仅供查看导出时的余额，不随填表联动。导入只读取第一张「库存数据」表。', 'GINGTTO')

    for item in items:
        identity = [*date, item.get('styleCode'), inventory_item_title(item), item['sku'],
                    item.get('colorName'), item.get('categoryLabel') or item.get('categoryKey')]
        sizes = item.get('sizePrices') or []
        if by_size:
            for size in sizes or [{'stock': item['stock'], 'sizeCode': '无尺码'}]:
                sheet.append([*identity, size['sizeCode'], *stock_columns([size['stock']]),
                              *(size.get(k, 0) for k in STAGES)])
        else:
            values = [size['stock'] for size in sizes] or [item['stock']]
            sheet.append([*identity, len(sizes), *stock_columns(values),
                          *(sum(size.get(k, 0) for size in sizes) for k in STAGES)])
    sheet.auto_filter.ref = sheet.dimensions
    yellow = PatternFill('solid', fgColor='FFFBEB')
    for row in sheet.iter_rows(min_row=2, min_col=len(headers)-1, max_col=len(headers)):
        for cell in row:
            cell.fill = yellow
