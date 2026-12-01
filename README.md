# 清运磅单核销系统

清运月报只给各转运站的**站月核定总量**，数据员用补到的逐车磅单把净重
归到来源区。本系统用 Flask + SQLite 实现：

- 固定的站月核定总量导入（同站月以新值覆盖）；
- 逐车磅单 CSV 批量上传，字段：票号、转运站、月份、来源区、净重
  （非负整数千克）；
- 批内票号不得重复；同号用新单替换，**可改转运站或月份（跨站月更正）**；
- 核准只看整批改完后的结果：涉及站月缺核定总量、或入账后净重合计
  超出核定总量，**整批退回**，正式数据不变；
- 同批的核准与作废**以先提交（先拿到 SQLite 写锁）的处置为准**，
  迟到或重复请求不再报错或重复入账，只提示批次当前状态；
- **入账凭据**与正式磅单、来源区小计、核准状态在同一事务提交，
  逐行记录核准时实际替换的旧票站月/来源区/净重，并标清当时没有
  旧票的行；退回或写入失败时整体回滚，不留任何凭据；
- 批次页永久保留上传预览（作废也不删明细），凭据事后不改写，
  回查只读取据表，不重扫正式磅单、不重放其他批次；
- 并发批次按实际入账顺序（拿到 SQLite 写锁的顺序）校验，磅单替换与
  来源区小计在同一事务内一起生效；
- 按站月查各区净重与“总量中尚未归属的差额”，取数只读两张汇总表，
  不重扫整组磅单。

## 一、启动（Docker Compose）

```bash
docker compose up --build
# 网页：http://localhost:8000
```

SQLite 数据库保存在命名卷 `qingyun-data`（容器内 `/data/app.db`），
容器重建不丢数据。健康检查：`GET /healthz`。

本地无 Docker 时的等价启动方式：

```bash
python -m pip install -r requirements.txt
DATABASE_PATH=./data/app.db python run.py        # 开发服务器
# 或与容器一致的多进程方式：
gunicorn --bind 0.0.0.0:8000 --workers 2 run:app
```

## 二、CSV 格式

UTF-8（含 BOM）或 GBK 编码均可，表头支持中文/英文列名。

核定总量 `samples/01_totals.csv`：

```
转运站,月份,核定总量
东站,2026-10,100000
```

磅单（`月份` 固定 `YYYY-MM`，`净重` 为非负整数千克）：

```
票号,转运站,月份,来源区,净重
T001,东站,2026-11,朝阳区,30000
```

## 三、跨站月更正样例（`samples/`）

| 文件 | 内容 |
| --- | --- |
| `01_totals.csv` | 东/西站 2026-10、2026-11 四个站月核定总量 |
| `02_waybills_initial.csv` | 首批 4 车磅单 |
| `03_waybills_cross_station_month_correction.csv` | T001 东站→西站（跨站）、T003 11月→10月（跨月）、新增 T005 |
| `04_waybills_reject_demo.csv` | 南站缺总量 + 东站11月超限，核准整批退回 |
| `05_waybills_duplicate_ticket.csv` | 批内 T100 重复，上传即拒收 |
| `demo.sh` | 以上流程的 curl 一键演示：`bash samples/demo.sh` |

更正前（首批核准后），东站 2026-11：朝阳区 55000、海淀区 20000，
合计 75000 / 核定 120000，差额 45000。

更正批次核准后（同号替换、小计按差额增量更新）：

| 站月 | 来源区净重 | 已归属 | 核定 | 尚未归属差额 |
| --- | --- | --- | --- | --- |
| 东站 2026-11 | 朝阳区 25000（T002） | 25000 | 120000 | 95000 |
| 东站 2026-10 | 海淀区 20000（T003 调入） | 20000 | 100000 | 80000 |
| 西站 2026-11 | 丰台区 55000、朝阳区 30000 | 85000 | 90000 | 5000 |

## 四、HTTP 接口

页面表单与 JSON API 共用同一套服务逻辑。

| 方法/路径 | 说明 |
| --- | --- |
| `POST /totals/import` | 导入核定总量（multipart 字段 `file`） |
| `POST /batches/upload` | 登记待核准磅单批次，返回新单/替换单数与跨站月更正预览 |
| `POST /batches/<id>/approve` | 整批核准；退回时状态置 `REJECTED` 并记录原因；迟到/重复请求返回 `skipped:true` 与当前状态 |
| `POST /batches/<id>/discard` | 作废待核准批次（保留上传预览，不删明细）；迟到请求同样 `skipped:true` |
| `GET  /station-month?station=&month=` | 网页：各区净重、差额、磅单钻取 |
| `GET  /api/station-month?station=&month=` | JSON：同上汇总（不读磅单表） |
| `GET  /api/batches`、`/api/batches/<id>` | 批次列表/明细（详情含 `voucher` 入账凭据，列表含 `has_voucher`） |
| `POST /api/...` | 上述写操作均有 `/api` 前缀的 JSON 版本 |

示例：

```bash
curl -X POST localhost:8000/api/batches/upload -F "file=@03_waybills_cross_station_month_correction.csv"
curl -X POST localhost:8000/api/batches/2/approve
curl -sG localhost:8000/api/station-month --data-urlencode "station=西站" --data-urlencode "month=2026-11"
```

## 五、数据模型与并发设计

```
station_month_totals(station, month, total_net_kg, UNIQUE(station,month))
waybills(ticket_no PRIMARY KEY, station, month, source_district, net_kg, batch_id)
district_subtotals(station, month, source_district, net_kg,
                   PRIMARY KEY(station,month,source_district))
batches(id, status[PENDING|APPROVED|REJECTED|DISCARDED], reject_reason, ...)
batch_items(batch_id, ticket_no, ..., replaced, old_station, old_month, ...)  -- 上传预览，永不删除
posting_vouchers(batch_id UNIQUE, row_count, new_count, replaced_count,
                 legacy_unverified)                      -- 每批至多一份入账凭据
voucher_entries(voucher_id, ticket_no, new_*, had_old, old_*, old_verified)
voucher_subtotal_effects(voucher_id, station, month, source_district,
                         delta_kg, before_kg, after_kg)
```

- **入账凭据**：`posting_vouchers`/`voucher_entries`/`voucher_subtotal_effects`
  只在核准成功的同一事务内写入。逐行的 `old_*` 是锁内快照到的、
  **核准时实际被替换的旧票**（站月、来源区、净重），`had_old=0` 标清
  当时没有旧票的纯新增行；后续更正只生成新凭据，永不改写旧凭据。
  批次页回查只读取据三表，不重扫 `waybills`、不重放其他批次。
- **老数据卷迁移**：沿用现有 SQLite 命名卷启动时，自动给升级前已核准
  却没有凭据的批次补录一份（`legacy_unverified=1`，逐行 `old_verified=0`），
  页面明示“核准前的旧票无法核实”；补录幂等，重启不重复。
- **不重扫磅单**：`district_subtotals` 在核准时按每张票的新旧归属
  增量增减；站月查询只 `SEARCH ... USING INDEX` 两张汇总表。
- **并发串行化**：SQLite 开 WAL，所有写事务 `BEGIN IMMEDIATE`
  立即取保留锁，`busy_timeout=30s` 让后到处置排队；**状态复查在锁内
  完成**，因此同批核准与作废并发时，先提交者生效，后到者仅返回
  `skipped:true` 和当前状态——不会出现已入账批次被作废、明细被清空，
  也不会让迟到的重复核准冲掉后来已入账的更正。
- **原子性**：磅单 upsert、小计增减、批次状态、入账凭据在同一事务
  提交；规则不通过时 `ROLLBACK` 并把批次标记为 `REJECTED`，写入中途
  失败同样整体回滚，原账照旧且不留凭据。
- **不变量**：任一站月小计合计 ≤ 核定总量；小计与磅单聚合恒等；
  票号唯一。核定总量下调到已归属重量以下时整份导入退回。

## 六、测试

```bash
python -m unittest discover -s tests -v
```

19 个用例覆盖：完整流程与跨站月更正、缺总量/超限整批退回、批内重复
票号拒收、非法净重/月份、总量下调保护、批次作废（预览保留）、
双线程并发容量竞争、双线程并发同票号替换、汇总查询与独立对账；
以及入账凭据的旧票快照/无旧票标注、退回与写入失败不留凭据、
迟到重复请求只回状态、核准与作废 12 轮并发竞争、老数据卷补录与
凭据不改写等专项场景（`tests/test_voucher.py`）。
