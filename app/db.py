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

-- 批次逐行明细（上传时原样落库；核准基于最新数据重新计算差额）
CREATE TABLE IF NOT EXISTS batch_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id        INTEGER NOT NULL REFERENCES batches(id),
    ticket_no       TEXT    NOT NULL,
    station         TEXT    NOT NULL,
    month           TEXT    NOT NULL,
    source_district TEXT    NOT NULL,
    net_kg          INTEGER NOT NULL CHECK (net_kg >= 0),
    replaced        INTEGER NOT NULL DEFAULT 0,  -- 上传时是否已存在同号磅单
    old_station     TEXT,
    old_month       TEXT,
    old_district    TEXT,
    old_net_kg      INTEGER,
    UNIQUE (batch_id, ticket_no)
);
CREATE INDEX IF NOT EXISTS idx_batch_items_batch ON batch_items (batch_id);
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


def init_app(app: Flask) -> None:
    app.teardown_appcontext(close_db)
    db_path = get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.executescript(SCHEMA)
    finally:
        conn.close()
