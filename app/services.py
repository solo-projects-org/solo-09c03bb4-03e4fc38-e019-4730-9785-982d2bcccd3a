"""业务逻辑层：核定总量、磅单批次、站月归属查询。

不变量（每次提交事务后均成立）：
1. 任一站月的 district_subtotals 之和 <= station_month_totals 核定总量；
2. district_subtotals 与 waybills 按 (站,月,区) 聚合完全一致；
3. 所有生效磅单的票号唯一。

并发：核准在单条 ``BEGIN IMMEDIATE`` 事务内完成，SQLite 的写锁让
并发批次按实际拿到锁的顺序（即实际入账顺序）串行校验、串行生效；
磅单替换与小计增减在同一事务内原子提交，不存在中间态。
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

from .csv_parser import TotalRow, WaybillRow


class ServiceError(ValueError):
    """业务规则错误（整批退回、状态冲突等）。"""


@dataclass
class UploadResult:
    batch_id: int
    row_count: int
    new_count: int
    replaced_count: int
    cross_refs: list[dict] = field(default_factory=list)  # 跨站月更正预览


# ---------------------------------------------------------------- 核定总量

def import_totals(conn: sqlite3.Connection, rows: list[TotalRow]) -> dict:
    """导入/更新站月核定总量（同站月以新值覆盖）。

    新值不得小于该站月当前已归属的小计之和，否则整份导入退回，
    以保证“已归属重量 <= 核定总量”的不变量不被破坏。
    """
    merged: dict[tuple[str, str], int] = {}
    for r in rows:
        merged[(r.station, r.month)] = r.total_net_kg  # 文件内同站月后者覆盖

    conn.execute("BEGIN IMMEDIATE")
    try:
        for (station, month), total_kg in merged.items():
            allocated = conn.execute(
                "SELECT COALESCE(SUM(net_kg),0) AS s FROM district_subtotals "
                "WHERE station=? AND month=?",
                (station, month),
            ).fetchone()["s"]
            if total_kg < allocated:
                raise ServiceError(
                    f"{station} {month} 新核定总量 {total_kg}kg 小于已归属重量 "
                    f"{allocated}kg，整份导入退回"
                )
            conn.execute(
                "INSERT INTO station_month_totals(station, month, total_net_kg) "
                "VALUES(?,?,?) "
                "ON CONFLICT(station, month) DO UPDATE SET "
                "total_net_kg=excluded.total_net_kg, updated_at=datetime('now')",
                (station, month, total_kg),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"imported": len(merged)}


# ---------------------------------------------------------------- 批次上传

def upload_batch(
    conn: sqlite3.Connection, rows: list[WaybillRow], note: str | None = None
) -> UploadResult:
    """登记一个待核准批次。

    - 批内票号重复 => 整批拒收（不产生批次记录）；
    - 同号已存在 => 标记为替换单，记录旧值，核准前不改动正式磅单。
    """
    seen: set[str] = set()
    duplicates: list[str] = []
    for r in rows:
        if r.ticket_no in seen:
            duplicates.append(r.ticket_no)
        seen.add(r.ticket_no)
    if duplicates:
        raise ServiceError(
            "批内票号不得重复，重复票号：" + "、".join(sorted(set(duplicates)))
        )

    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO batches(status, note) VALUES('PENDING', ?)", (note,)
        )
        batch_id = cur.lastrowid

        replaced = 0
        cross_refs: list[dict] = []
        for r in rows:
            old = conn.execute(
                "SELECT station, month, source_district, net_kg "
                "FROM waybills WHERE ticket_no=?",
                (r.ticket_no,),
            ).fetchone()
            is_replace = old is not None
            if is_replace:
                replaced += 1
                if (old["station"], old["month"]) != (r.station, r.month):
                    cross_refs.append(
                        {
                            "ticket_no": r.ticket_no,
                            "from": f'{old["station"]}/{old["month"]}/{old["source_district"]}',
                            "to": f"{r.station}/{r.month}/{r.source_district}",
                            "old_net_kg": old["net_kg"],
                            "new_net_kg": r.net_kg,
                        }
                    )
            conn.execute(
                "INSERT INTO batch_items(batch_id, ticket_no, station, month, "
                "source_district, net_kg, replaced, old_station, old_month, "
                "old_district, old_net_kg) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    batch_id, r.ticket_no, r.station, r.month, r.source_district,
                    r.net_kg, 1 if is_replace else 0,
                    old["station"] if old else None,
                    old["month"] if old else None,
                    old["source_district"] if old else None,
                    old["net_kg"] if old else None,
                ),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return UploadResult(
        batch_id=batch_id,
        row_count=len(rows),
        new_count=len(rows) - replaced,
        replaced_count=replaced,
        cross_refs=cross_refs,
    )


# ---------------------------------------------------------------- 整批核准

def _mark_rejected(conn: sqlite3.Connection, batch_id: int, reason: str) -> None:
    conn.execute(
        "UPDATE batches SET status='REJECTED', reject_reason=? WHERE id=?",
        (reason, batch_id),
    )


def _already_disposed(status: str, batch_id: int) -> dict:
    """迟到/重复请求：不动任何数据，只回当前状态（同批先提交的处置为准）。"""
    labels = {
        "APPROVED": "已核准入账",
        "REJECTED": "已整批退回",
        "DISCARDED": "已作废",
    }
    return {
        "batch_id": batch_id,
        "status": status,
        "skipped": True,
        "message": f"批次 {batch_id} {labels.get(status, status)}，"
                   "本次请求未执行（同批以先提交的处置为准）",
    }


def approve_batch(conn: sqlite3.Connection, batch_id: int) -> dict:
    """核准并原子入账。任何规则不满足 => 整批退回，正式数据不变。

    处置顺序：先取写锁、锁内复查批次状态。若批次已被先到的请求处置
    （核准/退回/作废），本次为迟到或重复请求，直接返回当前状态，
    不重复入账、不冲掉后续已入账的更正。
    入账凭据与正式磅单、来源区小计、核准状态在同一事务提交；
    退回或写入失败时事务回滚，原账照旧，且不留任何凭据。
    """
    exists = conn.execute(
        "SELECT 1 FROM batches WHERE id=?", (batch_id,)
    ).fetchone()
    if exists is None:
        raise ServiceError(f"批次 {batch_id} 不存在")

    # 关键：立即拿写锁，并发处置在此排队，按实际入账顺序处理
    conn.execute("BEGIN IMMEDIATE")
    try:
        batch = conn.execute(
            "SELECT id, status FROM batches WHERE id=?", (batch_id,)
        ).fetchone()
        if batch["status"] != "PENDING":
            conn.execute("ROLLBACK")
            return _already_disposed(batch["status"], batch_id)

        items = conn.execute(
            "SELECT * FROM batch_items WHERE batch_id=? ORDER BY id", (batch_id,)
        ).fetchall()
        if not items:
            _mark_rejected(conn, batch_id, "批次为空")
            conn.execute("COMMIT")
            return {"batch_id": batch_id, "status": "REJECTED"}

        # 锁内以最新正式磅单为准重算每张票的差额，并快照核准时的旧票
        # （防止上传后被别的批次抢先替换；凭据记录的必须是实际替换的旧票）
        deltas: dict[tuple[str, str, str], int] = defaultdict(int)
        old_snapshots: dict[str, sqlite3.Row | None] = {}
        missing_total: list[str] = []
        total_keys = {(it["station"], it["month"]) for it in items}
        totals = {
            (r["station"], r["month"]): r["total_net_kg"]
            for r in conn.execute(
                "SELECT station, month, total_net_kg FROM station_month_totals"
            ).fetchall()
        }
        for key in sorted(total_keys):
            if key not in totals:
                missing_total.append(f"{key[0]} {key[1]}")

        for it in items:
            new_key = (it["station"], it["month"], it["source_district"])
            deltas[new_key] += it["net_kg"]
            old = conn.execute(
                "SELECT station, month, source_district, net_kg "
                "FROM waybills WHERE ticket_no=?",
                (it["ticket_no"],),
            ).fetchone()
            old_snapshots[it["ticket_no"]] = old
            if old is not None:
                old_key = (
                    old["station"], old["month"], old["source_district"]
                )
                deltas[old_key] -= old["net_kg"]

        # 规则 1：涉及的站月必须都有核定总量
        if missing_total:
            reason = (
                "整批退回：以下站月缺少核定总量——" + "；".join(missing_total)
            )
            _mark_rejected(conn, batch_id, reason)
            conn.execute("COMMIT")
            return {"batch_id": batch_id, "status": "REJECTED", "reason": reason}

        # 规则 2：应用本批后，各站月小计合计不得超出核定总量
        affected_sm = {
            (station, month) for station, month, _district in deltas
        }
        current_sum: dict[tuple[str, str], int] = {
            (r["station"], r["month"]): r["s"]
            for r in conn.execute(
                "SELECT station, month, COALESCE(SUM(net_kg),0) AS s "
                "FROM district_subtotals GROUP BY station, month"
            ).fetchall()
        }
        sm_delta: dict[tuple[str, str], int] = defaultdict(int)
        for (station, month, _d), delta in deltas.items():
            sm_delta[(station, month)] += delta

        over: list[str] = []
        for key in sorted(affected_sm):
            after = current_sum.get(key, 0) + sm_delta[key]
            if after > totals[key]:
                over.append(
                    f"{key[0]} {key[1]}：入账后 {after}kg > 核定 {totals[key]}kg"
                )
        if over:
            reason = "整批退回：净重合计超出核定总量——" + "；".join(over)
            _mark_rejected(conn, batch_id, reason)
            conn.execute("COMMIT")
            return {"batch_id": batch_id, "status": "REJECTED", "reason": reason}

        # 全部通过：磅单 upsert/替换 + 小计增量更新，同一事务一起生效
        before_subtotals: dict[tuple[str, str, str], int] = {}
        for key in deltas:
            row = conn.execute(
                "SELECT net_kg FROM district_subtotals "
                "WHERE station=? AND month=? AND source_district=?",
                key,
            ).fetchone()
            before_subtotals[key] = row["net_kg"] if row else 0

        for it in items:
            conn.execute(
                "INSERT INTO waybills(ticket_no, station, month, source_district, "
                "net_kg, batch_id, updated_at) "
                "VALUES(?,?,?,?,?,?,datetime('now')) "
                "ON CONFLICT(ticket_no) DO UPDATE SET "
                "station=excluded.station, month=excluded.month, "
                "source_district=excluded.source_district, net_kg=excluded.net_kg, "
                "batch_id=excluded.batch_id, updated_at=datetime('now')",
                (
                    it["ticket_no"], it["station"], it["month"],
                    it["source_district"], it["net_kg"], batch_id,
                ),
            )
        for (station, month, district), delta in deltas.items():
            if delta == 0:
                continue
            row = conn.execute(
                "SELECT net_kg FROM district_subtotals "
                "WHERE station=? AND month=? AND source_district=?",
                (station, month, district),
            ).fetchone()
            new_val = (row["net_kg"] if row else 0) + delta
            assert new_val >= 0, "小计出现负数，说明差额计算有误"
            if new_val == 0:
                conn.execute(
                    "DELETE FROM district_subtotals "
                    "WHERE station=? AND month=? AND source_district=?",
                    (station, month, district),
                )
            elif row is None:
                conn.execute(
                    "INSERT INTO district_subtotals(station, month, source_district, net_kg) "
                    "VALUES(?,?,?,?)",
                    (station, month, district, new_val),
                )
            else:
                conn.execute(
                    "UPDATE district_subtotals SET net_kg=? "
                    "WHERE station=? AND month=? AND source_district=?",
                    (new_val, station, month, district),
                )

        conn.execute(
            "UPDATE batches SET status='APPROVED', approved_at=datetime('now') "
            "WHERE id=?",
            (batch_id,),
        )

        # 入账凭据：与上面所有写入同一事务。逐行记录核准时实际替换的
        # 旧票站月/来源区/净重；had_old=0 标清当时没有旧票的行。
        replaced_count = sum(1 for o in old_snapshots.values() if o is not None)
        voucher_cur = conn.execute(
            "INSERT INTO posting_vouchers(batch_id, row_count, new_count, "
            "replaced_count, legacy_unverified) VALUES(?,?,?,?,0)",
            (batch_id, len(items), len(items) - replaced_count, replaced_count),
        )
        voucher_id = voucher_cur.lastrowid
        for it in items:
            old = old_snapshots[it["ticket_no"]]
            conn.execute(
                "INSERT INTO voucher_entries(voucher_id, ticket_no, new_station, "
                "new_month, new_district, new_net_kg, had_old, old_station, "
                "old_month, old_district, old_net_kg, old_verified) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
                (
                    voucher_id, it["ticket_no"], it["station"], it["month"],
                    it["source_district"], it["net_kg"],
                    0 if old is None else 1,
                    None if old is None else old["station"],
                    None if old is None else old["month"],
                    None if old is None else old["source_district"],
                    None if old is None else old["net_kg"],
                ),
            )
        for key in sorted(deltas):
            station, month, district = key
            before = before_subtotals[key]
            conn.execute(
                "INSERT INTO voucher_subtotal_effects(voucher_id, station, month, "
                "source_district, delta_kg, before_kg, after_kg) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    voucher_id, station, month, district, deltas[key],
                    before, before + deltas[key],
                ),
            )

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return {
        "batch_id": batch_id,
        "status": "APPROVED",
        "rows": len(items),
        "new_count": len(items) - replaced_count,
        "replaced_count": replaced_count,
        "voucher_id": voucher_id,
        "affected_station_months": sorted(affected_sm),
    }


def discard_batch(conn: sqlite3.Connection, batch_id: int) -> dict:
    """作废一个尚未核准的批次。

    同样先取写锁、锁内复查状态：若批次已被先到的请求处置（例如已经
    核准入账），本次作废只回当前状态，绝不删除明细、绝不改批次状态。
    上传预览（batch_items）永久保留，作废后仍可在批次页回查。
    """
    exists = conn.execute(
        "SELECT 1 FROM batches WHERE id=?", (batch_id,)
    ).fetchone()
    if exists is None:
        raise ServiceError(f"批次 {batch_id} 不存在")

    conn.execute("BEGIN IMMEDIATE")
    try:
        batch = conn.execute(
            "SELECT id, status FROM batches WHERE id=?", (batch_id,)
        ).fetchone()
        if batch["status"] != "PENDING":
            conn.execute("ROLLBACK")
            return _already_disposed(batch["status"], batch_id)
        conn.execute(
            "UPDATE batches SET status='DISCARDED' WHERE id=?", (batch_id,)
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"batch_id": batch_id, "status": "DISCARDED"}


# ---------------------------------------------------------------- 查询

def get_batch(conn: sqlite3.Connection, batch_id: int) -> dict | None:
    batch = conn.execute(
        "SELECT * FROM batches WHERE id=?", (batch_id,)
    ).fetchone()
    if batch is None:
        return None
    items = conn.execute(
        "SELECT * FROM batch_items WHERE batch_id=? ORDER BY id", (batch_id,)
    ).fetchall()
    voucher_row = conn.execute(
        "SELECT * FROM posting_vouchers WHERE batch_id=?", (batch_id,)
    ).fetchone()
    voucher = None
    if voucher_row is not None:
        entries = conn.execute(
            "SELECT * FROM voucher_entries WHERE voucher_id=? ORDER BY id",
            (voucher_row["id"],),
        ).fetchall()
        effects = conn.execute(
            "SELECT * FROM voucher_subtotal_effects WHERE voucher_id=? "
            "ORDER BY station, month, source_district",
            (voucher_row["id"],),
        ).fetchall()
        voucher = {
            **dict(voucher_row),
            "entries": [dict(r) for r in entries],
            "effects": [dict(r) for r in effects],
        }
    return {
        "batch": dict(batch),
        "items": [dict(r) for r in items],
        "voucher": voucher,
    }


def list_batches(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT b.*, COUNT(bi.id) AS row_count, "
        "(pv.id IS NOT NULL) AS has_voucher "
        "FROM batches b "
        "LEFT JOIN batch_items bi ON bi.batch_id=b.id "
        "LEFT JOIN posting_vouchers pv ON pv.batch_id=b.id "
        "GROUP BY b.id ORDER BY b.id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def station_month_view(conn: sqlite3.Connection, station: str, month: str) -> dict:
    """按站月查各区净重与尚未归属的差额。

    数据全部来自 station_month_totals 与 district_subtotals 两张
    汇总表（O(区数)），不重扫 waybills。
    """
    total_row = conn.execute(
        "SELECT total_net_kg FROM station_month_totals WHERE station=? AND month=?",
        (station, month),
    ).fetchone()
    districts = conn.execute(
        "SELECT source_district, net_kg FROM district_subtotals "
        "WHERE station=? AND month=? ORDER BY source_district",
        (station, month),
    ).fetchall()
    allocated = sum(r["net_kg"] for r in districts)
    total = total_row["total_net_kg"] if total_row else None
    return {
        "station": station,
        "month": month,
        "total_net_kg": total,
        "allocated_kg": allocated,
        "unallocated_kg": None if total is None else total - allocated,
        "districts": [dict(r) for r in districts],
        "has_total": total_row is not None,
    }


def dashboard(conn: sqlite3.Connection) -> dict:
    """首页概览：直接读两张汇总表，不扫磅单明细。"""
    station_months = conn.execute(
        "SELECT t.station, t.month, t.total_net_kg, "
        "COALESCE(s.allocated, 0) AS allocated_kg "
        "FROM station_month_totals t "
        "LEFT JOIN (SELECT station, month, SUM(net_kg) AS allocated "
        "           FROM district_subtotals GROUP BY station, month) s "
        "ON s.station=t.station AND s.month=t.month "
        "ORDER BY t.month DESC, t.station"
    ).fetchall()
    stats = conn.execute(
        "SELECT "
        "(SELECT COUNT(*) FROM waybills) AS waybill_count, "
        "(SELECT COUNT(*) FROM batches WHERE status='PENDING') AS pending_batches, "
        "(SELECT COUNT(*) FROM batches WHERE status='APPROVED') AS approved_batches, "
        "(SELECT COUNT(*) FROM batches WHERE status='REJECTED') AS rejected_batches"
    ).fetchone()
    return {
        "station_months": [dict(r) for r in station_months],
        "stats": dict(stats),
    }


def list_waybills(
    conn: sqlite3.Connection, station: str | None = None, month: str | None = None,
    limit: int = 200,
) -> list[dict]:
    """磅单明细钻取（走 waybills(station, month, district) 索引）。"""
    sql = "SELECT * FROM waybills WHERE 1=1"
    params: list = []
    if station:
        sql += " AND station=?"
        params.append(station)
    if month:
        sql += " AND month=?"
        params.append(month)
    sql += " ORDER BY ticket_no LIMIT ?"
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]
