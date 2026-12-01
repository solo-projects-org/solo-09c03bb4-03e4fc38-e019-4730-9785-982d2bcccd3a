"""SQLite 连接与建表。

并发要点：
- WAL 模式允许读不阻塞写；所有写操作统一通过 ``BEGIN IMMEDIATE``
  在事务一开始就获取保留锁（RESERVED），从而把并发批次按实际
  入账顺序串行化，后到的批次在锁上等待（busy_timeout）。
- 每个请求/线程使用独立连接（check_same_thread=False 只是放开
  线程限制，连接仍存放在线程本地的 flask.g 中）。
"""
from __future__ import annotations

import os
import sqlite3

from flask import Flask, g

SCHEMA = """
-- 站月核定总量（固定权威数据，按月度清运转运站维护）
CREATE TABLE IF NOT EXISTS station_month_totals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    station      TEXT    NOT NULL,
    month        TEXT    NOT NULL,           -- YYYY-MM
    total_net_kg INTEGER NOT NULL CHECK (total_net_kg >= 0),
    updated_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (station, month)
);

-- 逐车磅单（票号唯一；同号重传=用新单替换，可改站/月/来源区/重量）
CREATE TABLE IF NOT EXISTS waybills (
    ticket_no    TEXT    PRIMARY KEY,
    station      TEXT    NOT NULL,
    month        TEXT    NOT NULL,           -- YYYY-MM
    source_district TEXT NOT NULL,
    net_kg       INTEGER NOT NULL CHECK (net_kg >= 0),
    batch_id     INTEGER,                    -- 最近一次入账的批次（溯源）
    updated_at   TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_waybills_sm_d
    ON waybills (station, month, source_district);

-- 站月 × 来源区 已入账小计（增量维护，取数时不重扫磅单）
CREATE TABLE IF NOT EXISTS district_subtotals (
    station         TEXT    NOT NULL,
    month           TEXT    NOT NULL,
    source_district TEXT    NOT NULL,
    net_kg          INTEGER NOT NULL CHECK (net_kg >= 0),
    PRIMARY KEY (station, month, source_district)
);

-- 批次
CREATE TABLE IF NOT EXISTS batches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    status       TEXT    NOT NULL DEFAULT 'PENDING'
                 CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'DISCARDED')),
    note         TEXT,
    reject_reason TEXT,
    created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    approved_at  TEXT
);

-- 批次逐行明细（上传时原样落库；作废/退回也不删除，永久保留为“上传预览”）
CREATE TABLE IF NOT EXISTS batch_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id        INTEGER NOT NULL REFERENCES batches(id),
    ticket_no       TEXT    NOT NULL,
    station         TEXT    NOT NULL,
    month           TEXT    NOT NULL,
    source_district TEXT    NOT NULL,
    net_kg          INTEGER NOT NULL CHECK (net_kg >= 0),
    replaced        INTEGER NOT NULL DEFAULT 0,  -- 上传时是否已存在同号磅单（预览口径）
    old_station     TEXT,
    old_month       TEXT,
    old_district    TEXT,
    old_net_kg      INTEGER,
    UNIQUE (batch_id, ticket_no)
);
CREATE INDEX IF NOT EXISTS idx_batch_items_batch ON batch_items (batch_id);

-- 入账凭据：只在核准成功的同一事务内写入，每批至多一份，之后永不改写。
-- 回查批次只需读本表及其明细，不重扫正式磅单、不重放其他批次。
CREATE TABLE IF NOT EXISTS posting_vouchers (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id       INTEGER NOT NULL UNIQUE REFERENCES batches(id),
    created_at     TEXT    NOT NULL DEFAULT (datetime('now')),
    row_count      INTEGER NOT NULL,
    new_count      INTEGER NOT NULL,            -- 核准时实际无旧票的行数
    replaced_count INTEGER NOT NULL,            -- 核准时实际替换旧票的行数
    legacy_unverified INTEGER NOT NULL DEFAULT 0  -- 1=历史批次补录，核准前旧票无法核实
);

-- 凭据逐行：新票（本次入账的正式值）+ 核准时锁内快照到的旧票
CREATE TABLE IF NOT EXISTS voucher_entries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id   INTEGER NOT NULL REFERENCES posting_vouchers(id),
    ticket_no    TEXT    NOT NULL,
    new_station  TEXT    NOT NULL,
    new_month    TEXT    NOT NULL,
    new_district TEXT    NOT NULL,
    new_net_kg   INTEGER NOT NULL CHECK (new_net_kg >= 0),
    had_old      INTEGER NOT NULL DEFAULT 0,    -- 0=核准时没有旧票（纯新增）
    old_station  TEXT,
    old_month    TEXT,
    old_district TEXT,
    old_net_kg   INTEGER,
    old_verified INTEGER NOT NULL DEFAULT 1     -- 0=历史补录，旧票信息无法核实
);
CREATE INDEX IF NOT EXISTS idx_voucher_entries_voucher
    ON voucher_entries (voucher_id);

-- 凭据的小计变更：每条受影响的（站,月,区）变更前/增减/变更后
CREATE TABLE IF NOT EXISTS voucher_subtotal_effects (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id      INTEGER NOT NULL REFERENCES posting_vouchers(id),
    station         TEXT    NOT NULL,
    month           TEXT    NOT NULL,
    source_district TEXT    NOT NULL,
    delta_kg        INTEGER NOT NULL,
    before_kg       INTEGER NOT NULL CHECK (before_kg >= 0),
    after_kg        INTEGER NOT NULL CHECK (after_kg >= 0)
);
CREATE INDEX IF NOT EXISTS idx_voucher_effects_voucher
    ON voucher_subtotal_effects (voucher_id);
"""


def get_db_path() -> str:
    return os.environ.get(
        "DATABASE_PATH", os.path.join(os.getcwd(), "data", "app.db")
    )


def get_db() -> sqlite3.Connection:
    conn = getattr(g, "_db", None)
    if conn is None:
        conn = sqlite3.connect(
            get_db_path(),
            detect_types=sqlite3.PARSE_DECLTYPES,
            isolation_level=None,  # 关闭 Python 自动事务，手动 BEGIN/COMMIT
            timeout=30,           # 写锁等待，配合 BEGIN IMMEDIATE 排队
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        g._db = conn
    return conn


def close_db(_exc: BaseException | None = None) -> None:
    conn = getattr(g, "_db", None)
    if conn is not None:
        conn.close()
        g._db = None


def backfill_legacy_vouchers(conn: sqlite3.Connection) -> int:
    """为升级前已核准、却没有入账凭据的老批次补录凭据。

    沿用现有 SQLite 数据卷：老批次的 batch_items 只记录了上传预览，
    而正式磅单可能已被后续批次替换，核准那一刻的旧票已无法核实，
    因此补录凭据一律标记 ``legacy_unverified=1``、逐行 ``old_verified=0``；
    小计变更同样无法复原，不写 voucher_subtotal_effects，页面会明示。
    幂等：已有凭据的批次跳过。
    """
    rows = conn.execute(
        "SELECT b.id AS batch_id, COALESCE(bi.row_count, 0) AS row_count, "
        "COALESCE(bi.replaced_count, 0) AS replaced_count "
        "FROM batches b "
        "LEFT JOIN ("
        "  SELECT batch_id, COUNT(*) AS row_count, "
        "         SUM(COALESCE(replaced, 0)) AS replaced_count "
        "  FROM batch_items GROUP BY batch_id"
        ") bi ON bi.batch_id = b.id "
        "LEFT JOIN posting_vouchers pv ON pv.batch_id = b.id "
        "WHERE b.status='APPROVED' AND pv.id IS NULL "
        "ORDER BY b.id"
    ).fetchall()
    backfilled = 0
    for r in rows:
        cur = conn.execute(
            "INSERT INTO posting_vouchers(batch_id, row_count, new_count, "
            "replaced_count, legacy_unverified) VALUES(?,?,?,?,1)",
            (r["batch_id"], r["row_count"],
             r["row_count"] - (r["replaced_count"] or 0),
             r["replaced_count"] or 0),
        )
        voucher_id = cur.lastrowid
        for it in conn.execute(
            "SELECT * FROM batch_items WHERE batch_id=? ORDER BY id",
            (r["batch_id"],),
        ).fetchall():
            conn.execute(
                "INSERT INTO voucher_entries(voucher_id, ticket_no, new_station, "
                "new_month, new_district, new_net_kg, had_old, old_station, "
                "old_month, old_district, old_net_kg, old_verified) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                (
                    voucher_id, it["ticket_no"], it["station"], it["month"],
                    it["source_district"], it["net_kg"], it["replaced"],
                    it["old_station"], it["old_month"], it["old_district"],
                    it["old_net_kg"],
                ),
            )
        backfilled += 1
    return backfilled


def init_app(app: Flask) -> None:
    app.teardown_appcontext(close_db)
    db_path = get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.executescript(SCHEMA)
        backfill_legacy_vouchers(conn)
    finally:
        conn.close()
