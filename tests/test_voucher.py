"""入账凭据与同批处置竞争修复的专项测试。

覆盖：
1. 核准成功生成凭据：实际替换的旧票站月/来源区/净重、无旧票行标注；
2. 退回不留凭据，正式账不变；
3. 作废保留上传预览、不留凭据；
4. 迟到/重复核准只回当前状态，不冲掉后续更正；
5. 核准与作废并发：先提交的处置生效，后到者只提示，明细不被清空；
6. 写入失败（触发器模拟）整体回滚，原账照旧且不留凭据；
7. 老数据卷迁移：早期已核准批次补录凭据并标明旧票无法核实；
8. 后续更正不改写历史凭据，回查只读取据三表。

运行：PYTHONPATH=/tmp/pylibs python -m unittest discover -s tests -v
"""
from __future__ import annotations

import io
import os
import sqlite3
import tempfile
import threading
import unittest

_tmpdir = tempfile.mkdtemp(prefix="qingyun-voucher-")
os.environ["DATABASE_PATH"] = os.path.join(_tmpdir, "voucher.db")

from app import create_app  # noqa: E402
from app import services  # noqa: E402
from app.db import get_db  # noqa: E402

TOTALS = (
    "转运站,月份,核定总量\n"
    "东站,2026-10,100000\n"
    "东站,2026-11,120000\n"
    "西站,2026-11,90000\n"
).encode("utf-8")

INITIAL = (
    "票号,转运站,月份,来源区,净重\n"
    "T001,东站,2026-11,朝阳区,30000\n"
    "T002,东站,2026-11,海淀区,20000\n"
).encode("utf-8")


def upload(client, csv_bytes: bytes, note: str = ""):
    return client.post(
        "/batches/upload",
        data={"file": (io.BytesIO(csv_bytes), "b.csv"), "note": note},
        content_type="multipart/form-data",
    )


class VoucherTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_path = os.environ["DATABASE_PATH"]
        if os.path.exists(cls.db_path):
            os.remove(cls.db_path)
        cls.app = create_app()

    def client(self):
        return self.app.test_client()

    def _raw(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def test_01_voucher_records_actual_old_tickets_and_new_rows(self):
        c = self.client()
        c.post(
            "/totals/import",
            data={"file": (io.BytesIO(TOTALS), "t.csv")},
            content_type="multipart/form-data",
        )
        upload(c, INITIAL, "首批")
        bid = c.get("/api/batches").get_json()["batches"][0]["id"]
        resp = c.post(f"/api/batches/{bid}/approve").get_json()
        self.assertEqual(resp["status"], "APPROVED")
        self.assertIn("voucher_id", resp)
        self.assertEqual(resp["new_count"], 2)
        self.assertEqual(resp["replaced_count"], 0)

        detail = c.get(f"/api/batches/{bid}").get_json()
        v = detail["voucher"]
        self.assertFalse(v["legacy_unverified"])
        self.assertEqual(v["new_count"], 2)
        self.assertEqual(v["replaced_count"], 0)
        self.assertTrue(all(e["had_old"] == 0 for e in v["entries"]))
        # 小计变更凭据：两个新增区，变更前 0、变更后等于净重
        effects = {(e["station"], e["source_district"]): e for e in v["effects"]}
        self.assertEqual(effects[("东站", "朝阳区")]["before_kg"], 0)
        self.assertEqual(effects[("东站", "朝阳区")]["after_kg"], 30000)
        self.assertEqual(effects[("东站", "朝阳区")]["delta_kg"], 30000)

        # 第二批：T001 跨站替换 + 新增 T003
        correction = (
            "票号,转运站,月份,来源区,净重\n"
            "T001,西站,2026-11,丰台区,30000\n"
            "T003,西站,2026-11,丰台区,10000\n"
        ).encode("utf-8")
        up = c.post(
            "/api/batches/upload",
            data={"file": (io.BytesIO(correction), "b.csv")},
            content_type="multipart/form-data",
        ).get_json()
        bid2 = up["batch_id"]
        r2 = c.post(f"/api/batches/{bid2}/approve").get_json()
        self.assertEqual(r2["replaced_count"], 1)
        self.assertEqual(r2["new_count"], 1)

        v2 = c.get(f"/api/batches/{bid2}").get_json()["voucher"]
        entries = {e["ticket_no"]: e for e in v2["entries"]}
        old = entries["T001"]
        self.assertEqual(old["had_old"], 1)
        self.assertEqual(old["old_station"], "东站")
        self.assertEqual(old["old_month"], "2026-11")
        self.assertEqual(old["old_district"], "朝阳区")
        self.assertEqual(old["old_net_kg"], 30000)
        self.assertEqual((old["new_station"], old["new_district"]), ("西站", "丰台区"))
        self.assertTrue(old["old_verified"])
        self.assertEqual(entries["T003"]["had_old"], 0)
        # 东站朝阳区的小计应从 30000 减到 0（凭据里留痕）
        eff = {
            (e["station"], e["month"], e["source_district"]): e
            for e in v2["effects"]
        }
        key = ("东站", "2026-11", "朝阳区")
        self.assertEqual(eff[key]["before_kg"], 30000)
        self.assertEqual(eff[key]["delta_kg"], -30000)
        self.assertEqual(eff[key]["after_kg"], 0)

    def test_02_reject_leaves_no_voucher_and_ledger_intact(self):
        c = self.client()
        bad = (
            "票号,转运站,月份,来源区,净重\n"
            "T900,幽灵站,2026-11,朝阳区,1000\n"
        ).encode("utf-8")
        upload(c, bad)
        bid = max(
            b["id"] for b in c.get("/api/batches").get_json()["batches"]
            if b["status"] == "PENDING"
        )
        r = c.post(f"/api/batches/{bid}/approve").get_json()
        self.assertEqual(r["status"], "REJECTED")
        detail = c.get(f"/api/batches/{bid}").get_json()
        self.assertIsNone(detail["voucher"])
        # 退回后磅单表里没有 T900
        conn = self._raw()
        try:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM waybills WHERE ticket_no='T900'"
                ).fetchone()
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) c FROM posting_vouchers"
                ).fetchone()["c"],
                2,  # 只有前两个已核准批次的凭据
            )
        finally:
            conn.close()

    def test_03_discard_keeps_preview_and_has_no_voucher(self):
        c = self.client()
        upload(c, "票号,转运站,月份,来源区,净重\nT300,东站,2026-10,朝阳区,100\n".encode())
        bid = next(
            b["id"] for b in c.get("/api/batches").get_json()["batches"]
            if b["status"] == "PENDING"
        )
        r = c.post(f"/api/batches/{bid}/discard").get_json()
        self.assertEqual(r["status"], "DISCARDED")
        detail = c.get(f"/api/batches/{bid}").get_json()
        self.assertEqual(detail["batch"]["status"], "DISCARDED")
        # 上传预览仍在
        self.assertEqual(len(detail["items"]), 1)
        self.assertEqual(detail["items"][0]["ticket_no"], "T300")
        self.assertIsNone(detail["voucher"])
        conn = self._raw()
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) c FROM batch_items WHERE batch_id=?", (bid,)
                ).fetchone()["c"],
                1,
            )
        finally:
            conn.close()

    def test_04_late_duplicate_approve_reports_status_and_keeps_correction(self):
        c = self.client()
        # T002 更正：海淀 20000 -> 朝阳 5000
        corr = (
            "票号,转运站,月份,来源区,净重\n"
            "T002,东站,2026-11,朝阳区,5000\n"
        ).encode("utf-8")
        upload(c, corr)
        bid = next(
            b["id"] for b in c.get("/api/batches").get_json()["batches"]
            if b["status"] == "PENDING"
        )
        first = c.post(f"/api/batches/{bid}/approve").get_json()
        self.assertEqual(first["status"], "APPROVED")
        # 重复核准：不报错、不重复入账
        second = c.post(f"/api/batches/{bid}/approve").get_json()
        self.assertTrue(second["ok"])
        self.assertTrue(second["skipped"])
        self.assertEqual(second["status"], "APPROVED")
        self.assertIn("先提交", second["message"])
        # T002 仍是更正后的值，没有被任何重放冲掉
        conn = self._raw()
        try:
            row = conn.execute(
                "SELECT * FROM waybills WHERE ticket_no='T002'"
            ).fetchone()
            self.assertEqual((row["source_district"], row["net_kg"]), ("朝阳区", 5000))
            # 凭据仍只有一份
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) c FROM posting_vouchers WHERE batch_id=?", (bid,)
                ).fetchone()["c"],
                1,
            )
        finally:
            conn.close()
        # 已作废批次上的迟到核准同样只回状态
        upload(c, "票号,转运站,月份,来源区,净重\nT301,东站,2026-10,朝阳区,100\n".encode())
        bid_d = next(
            b["id"] for b in c.get("/api/batches").get_json()["batches"]
            if b["status"] == "PENDING"
        )
        c.post(f"/api/batches/{bid_d}/discard")
        late = c.post(f"/api/batches/{bid_d}/approve").get_json()
        self.assertTrue(late["skipped"])
        self.assertEqual(late["status"], "DISCARDED")
        # 已核准批次上的迟到作废也只回状态，且明细仍在
        late_discard = c.post(f"/api/batches/{bid}/discard").get_json()
        self.assertTrue(late_discard["skipped"])
        self.assertEqual(late_discard["status"], "APPROVED")

    def test_05_concurrent_approve_and_discard_first_disposition_wins(self):
        path = os.path.join(_tmpdir, "race.db")
        if os.path.exists(path):
            os.remove(path)
        old_env = os.environ["DATABASE_PATH"]
        os.environ["DATABASE_PATH"] = path
        app = create_app()
        try:
            c = app.test_client()
            c.post(
                "/totals/import",
                data={"file": (io.BytesIO(
                    "转运站,月份,核定总量\n东站,2026-11,50000\n".encode()
                ), "t.csv")},
                content_type="multipart/form-data",
            )
            upload(c, "票号,转运站,月份,来源区,净重\nR1,东站,2026-11,甲区,1000\n".encode())
            bid = c.get("/api/batches").get_json()["batches"][0]["id"]

            outcomes = []
            barrier = threading.Barrier(2)

            def do_approve():
                barrier.wait()
                cl = app.test_client()
                outcomes.append(("approve", cl.post(f"/api/batches/{bid}/approve").get_json()))

            def do_discard():
                barrier.wait()
                cl = app.test_client()
                outcomes.append(("discard", cl.post(f"/api/batches/{bid}/discard").get_json()))

            t1 = threading.Thread(target=do_approve)
            t2 = threading.Thread(target=do_discard)
            t1.start(); t2.start(); t1.join(); t2.join()

            final = c.get(f"/api/batches/{bid}").get_json()
            status = final["batch"]["status"]
            # 先提交的处置生效；后到者 skipped，只提示当前状态
            if status == "APPROVED":
                self.assertTrue(
                    any(o[1].get("skipped") and o[0] == "discard" for o in outcomes)
                )
                self.assertIsNotNone(final["voucher"])
                self.assertEqual(len(final["items"]), 1)  # 明细没有被清空
                conn = sqlite3.connect(path)
                try:
                    self.assertIsNotNone(
                        conn.execute(
                            "SELECT 1 FROM waybills WHERE ticket_no='R1'"
                        ).fetchone()
                    )
                finally:
                    conn.close()
            else:
                self.assertEqual(status, "DISCARDED")
                self.assertTrue(
                    any(o[1].get("skipped") and o[0] == "approve" for o in outcomes)
                )
                self.assertIsNone(final["voucher"])
                self.assertEqual(len(final["items"]), 1)  # 预览保留
        finally:
            os.environ["DATABASE_PATH"] = old_env

    def test_06_write_failure_rolls_back_everything_without_voucher(self):
        """用触发器模拟凭据写入失败：正式账回滚，且不留半张凭据。"""
        path = os.path.join(_tmpdir, "fail.db")
        if os.path.exists(path):
            os.remove(path)
        old_env = os.environ["DATABASE_PATH"]
        os.environ["DATABASE_PATH"] = path
        app = create_app()
        try:
            c = app.test_client()
            c.post(
                "/totals/import",
                data={"file": (io.BytesIO(
                    "转运站,月份,核定总量\n东站,2026-11,50000\n".encode()
                ), "t.csv")},
                content_type="multipart/form-data",
            )
            upload(c, "票号,转运站,月份,来源区,净重\nF1,东站,2026-11,甲区,1000\n".encode())
            bid = c.get("/api/batches").get_json()["batches"][0]["id"]

            # 在服务连接之外安装触发器：凭据主表插入即失败
            setup = sqlite3.connect(path)
            setup.execute(
                "CREATE TRIGGER fail_voucher BEFORE INSERT ON posting_vouchers "
                "BEGIN SELECT RAISE(ABORT, 'injected voucher write failure'); END"
            )
            setup.commit()
            setup.close()

            resp = c.post(f"/batches/{bid}/approve")
            self.assertEqual(resp.status_code, 500)

            conn = sqlite3.connect(path)
            conn.row_factory = sqlite3.Row
            try:
                # 批次仍待核准；正式磅单、小计、凭据全部没有写入
                self.assertEqual(
                    conn.execute(
                        "SELECT status FROM batches WHERE id=?", (bid,)
                    ).fetchone()["status"],
                    "PENDING",
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) c FROM waybills").fetchone()["c"], 0
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) c FROM district_subtotals"
                    ).fetchone()["c"],
                    0,
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) c FROM posting_vouchers"
                    ).fetchone()["c"],
                    0,
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) c FROM voucher_entries"
                    ).fetchone()["c"],
                    0,
                )
            finally:
                conn.close()

            # 去掉触发器后原批仍可正常核准（原账照旧，本次才留凭据）
            cleanup = sqlite3.connect(path)
            cleanup.execute("DROP TRIGGER fail_voucher")
            cleanup.commit()
            cleanup.close()
            ok = c.post(f"/api/batches/{bid}/approve").get_json()
            self.assertEqual(ok["status"], "APPROVED")
            self.assertIn("voucher_id", ok)
        finally:
            os.environ["DATABASE_PATH"] = old_env

    def test_07_legacy_volume_backfill_marks_old_tickets_unverifiable(self):
        """模拟升级前的老数据卷：已核准批次只有 batch_items，没有凭据。"""
        path = os.path.join(_tmpdir, "legacy.db")
        if os.path.exists(path):
            os.remove(path)
        old_env = os.environ["DATABASE_PATH"]
        os.environ["DATABASE_PATH"] = path

        # 先用当前应用建表造数据
        app = create_app()
        c = app.test_client()
        c.post(
            "/totals/import",
            data={"file": (io.BytesIO(
                "转运站,月份,核定总量\n东站,2026-11,50000\n".encode()
            ), "t.csv")},
            content_type="multipart/form-data",
        )
        upload(c, "票号,转运站,月份,来源区,净重\nL1,东站,2026-11,甲区,1000\n".encode())
        bid = c.get("/api/batches").get_json()["batches"][0]["id"]
        c.post(f"/api/batches/{bid}/approve")

        # 手工删掉凭据，伪装成升级前的老库
        tamper = sqlite3.connect(path)
        tamper.execute("DELETE FROM voucher_subtotal_effects")
        tamper.execute("DELETE FROM voucher_entries")
        tamper.execute("DELETE FROM posting_vouchers")
        tamper.commit()
        tamper.close()

        # 重新初始化应用 => 触发老数据补录
        app2 = create_app()
        try:
            detail = app2.test_client().get(f"/api/batches/{bid}").get_json()
            v = detail["voucher"]
            self.assertIsNotNone(v)
            self.assertEqual(v["legacy_unverified"], 1)
            self.assertEqual(v["replaced_count"], 0)
            self.assertEqual(v["new_count"], 1)
            self.assertEqual(v["effects"], [])  # 小计变更无法复原
            e = v["entries"][0]
            self.assertEqual(e["ticket_no"], "L1")
            self.assertEqual(e["old_verified"], 0)
            # 再初始化一次不重复补录
            create_app()
            conn = sqlite3.connect(path)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) c FROM posting_vouchers WHERE batch_id=?", (bid,)
                ).fetchone()[0],
                1,
            )
            conn.close()
        finally:
            os.environ["DATABASE_PATH"] = old_env

    def test_08_later_correction_never_rewrites_historical_voucher(self):
        c = self.client()
        # 首批凭据 ID 已知；再做一次 T001 更正
        first_detail = c.get("/api/batches/1").get_json()
        first_voucher = first_detail["voucher"]
        snapshot = [dict(e) for e in first_voucher["entries"]]

        again = (
            "票号,转运站,月份,来源区,净重\n"
            "T001,东站,2026-11,朝阳区,12000\n"
        ).encode("utf-8")
        up = c.post(
            "/api/batches/upload",
            data={"file": (io.BytesIO(again), "b.csv")},
            content_type="multipart/form-data",
        ).get_json()
        c.post(f"/api/batches/{up['batch_id']}/approve")

        after = c.get("/api/batches/1").get_json()["voucher"]
        self.assertEqual(
            [dict(e) for e in after["entries"]], snapshot
        )
        self.assertEqual(after["id"], first_voucher["id"])

    def test_08b_legacy_approved_batch_with_wiped_preview_still_backfilled(self):
        """老缺陷可能已清空已核准批次的明细：补录仍须生成凭据（0 行、无法核实）。"""
        path = os.path.join(_tmpdir, "legacy2.db")
        if os.path.exists(path):
            os.remove(path)
        old_env = os.environ["DATABASE_PATH"]
        os.environ["DATABASE_PATH"] = path
        app = create_app()
        try:
            c = app.test_client()
            c.post(
                "/totals/import",
                data={"file": (io.BytesIO(
                    "转运站,月份,核定总量\n东站,2026-11,50000\n".encode()
                ), "t.csv")},
                content_type="multipart/form-data",
            )
            upload(c, "票号,转运站,月份,来源区,净重\nW1,东站,2026-11,甲区,1000\n".encode())
            bid = c.get("/api/batches").get_json()["batches"][0]["id"]
            c.post(f"/api/batches/{bid}/approve")

            # 模拟老缺陷：凭据表不存在 + 明细被清空，但批次状态仍是 APPROVED
            tamper = sqlite3.connect(path)
            tamper.execute("DELETE FROM voucher_subtotal_effects")
            tamper.execute("DELETE FROM voucher_entries")
            tamper.execute("DELETE FROM posting_vouchers")
            tamper.execute("DELETE FROM batch_items WHERE batch_id=?", (bid,))
            tamper.commit()
            tamper.close()

            app2 = create_app()
            detail = app2.test_client().get(f"/api/batches/{bid}").get_json()
            v = detail["voucher"]
            self.assertIsNotNone(v)
            self.assertEqual(v["legacy_unverified"], 1)
            self.assertEqual(v["row_count"], 0)
            self.assertEqual(v["entries"], [])
            self.assertEqual(v["effects"], [])
        finally:
            os.environ["DATABASE_PATH"] = old_env

    def test_09_voucher_reads_do_not_touch_waybills_table(self):
        """回查批次详情只依赖凭据三表：删掉正式磅单后凭据仍完整可读。"""
        c = self.client()
        detail = c.get("/api/batches/1").get_json()
        self.assertIsNotNone(detail["voucher"])
        conn = self._raw()
        try:
            conn.execute("DELETE FROM waybills")
            conn.commit()
        finally:
            conn.close()
        again = c.get("/api/batches/1").get_json()
        self.assertTrue(again["ok"])
        self.assertEqual(len(again["voucher"]["entries"]), 2)
        self.assertTrue(again["voucher"]["effects"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
