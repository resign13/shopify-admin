# 库存管理：月末快照

选择「实时库存」或已有的月末，原库存表、汇总、关键词、分类和库存筛选共用。历史模式仅查看及导出，导出为全部筛选结果的明细报表，不能当作实时库存编辑模板导入。记录包括当时的商品标识、标题、分类、图片地址（不复制图片文件）及每个尺码的七项余额。商品范围沿用内部库存管理，不额外纳入没有待处理数量的停用商品。

- 北京时间每月 1 日 00:00 触发。以数据库实际读取时间为准，单条 SQL 取得一致视图，归到上一日。重试可能包含零点至采集时刻间已提交的变动，页面展示实际采集时间。不是任意日期的库存回放。
- 每月一行，主键为期末日期；重复执行不覆盖。仅接受月初 00:00 至 00:05 前的读取。错过窗口报错并留空，不以最新库存补历史。
- 后台授权会话：GET /api/admin/inventory/snapshots 列出已有月份。在原库存查询或导出路径加 snapshotMonth=YYYY-MM。查询和导出均不使用当下商品信息重算历史。不对客户或外部商品 API 开放。

- 历史还原由迁移角色在独立审批的操作中写入，source 为 reconstructed-from-audit，captured_at 留空；recorded_at 是实际落库时间。页面和文件明示“操作记录还原”，不混充自动采集。无公开历史补录接口。

## 导出

- 两种导出都包含「颜色 SKU 汇总」，每个颜色 SKU 一行，按全部筛选结果汇总。现货余额按真实尺码求和；只加正数得到可用现货，负数取绝对值相加得到欠货件数。例：19 件、−12 件分别对应两个尺码，汇总为余额 7、可用 19、欠货 12。合同未送、待验货、次品、合格、临时库存、临时待入库各列单独统计。
- 实时导出第一张「库存数据」仍使用 inventory-v8 的 A:AA；后附可用现货、欠货件数、款号。新增列和汇总页是导出时的只读值，不随编辑重算，导入也不读取。
- 历史导出两张表均注明期末日期，只读取该月保存的商品和尺码数据。

## 首次上线（需单独安排）

1. 在发布包中用迁移角色执行 db/postgres/inventory_monthly_snapshots.sql。确认后台运行角色仅有该表的 SELECT 和 INSERT(month_end,captured_at,items) 权限，撤销默认的 UPDATE、DELETE 等额外权限；商城与对接只读角色不授予快照权限。不要为此重置数据库角色密码。
2. 切换后台后确认前端和库存查询正常，未有记录时下拉框应只有实时库存可选。核对服务文件的工作目录、环境文件、运行用户和 --expected-db 与该环境一致。
3. 安装定时单元（按部署环境执行）；只启用 timer，不手工启动 service。

```sh
cd /opt/smawell/current/admin
install -m 0644 scripts/systemd/gingtto-inventory-month.service scripts/systemd/gingtto-inventory-month.timer /etc/systemd/system/
systemctl daemon-reload
systemd-analyze calendar '*-*-01 00:00:00 Asia/Shanghai'
systemctl enable --now gingtto-inventory-month.timer
systemctl list-timers gingtto-inventory-month.timer
```

4. 首个跨月后检查 `journalctl -u gingtto-inventory-month.service` 的 saved / already_saved 和期末日期，并对照页面及导出。失败重试间隔 20 秒，最多 5 次启动；outside_window 或库名不符不再重试。若回滚到不含脚本的版本，先 `systemctl disable --now gingtto-inventory-month.timer`，保留归档表。
