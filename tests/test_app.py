"""端到端测试：关键业务规则 + 多线程并发核准 + 汇总/磅单对账。

运行：PYTHONPATH=/tmp/pylibs python -m unittest discover -s tests -v
"""
from __future__ import annotations

import io
import os
import sqlite3
import tempfile
import threading
import unittest

_tmpdir = tempfile.mkdtemp(prefix="qingyun-test-")
os.environ["DATABASE_PATH"] = os.path.join(_tmpdir, "test.db")
os.environ.setdefault("PYTHONPATH", "")

from app import create_app  # noqa: E402

TOTALS_CSV = (
    "转运站,月份,核定总量\n"
    "东站,2026-10,100000\n"
    "西站,2026-10,80000\n"
    "东站,2026-11,120000\n"
    "西站,2026-11,90000\n"
).encode("utf-8")

INITIAL_CSV = (
    "票号,转运站,月份,来源区,净重\n"
    "T001,东站,2026-11,朝阳区,30000\n"
    "T002,东站,2026-11,朝阳区,25000\n"
    "T003,东站,2026-11,海淀区,20000\n"
    "T004,西站,2026-11,丰台区,40000\n"
).encode("utf-8")

CORRECTION_CSV = (
    "票号,转运站,月份,来源区,净重\n"
    "T001,西站,2026-11,朝阳区,30000\n"      # 跨站更正
    "T003,东站,2026-10,海淀区,20000\n"      # 跨月更正
    "T005,西站,2026-11,丰台区,15000\n"
).encode("utf-8")


def upload(client, csv_bytes: bytes, note: str = ""):
    return client.post(
        "/batches/upload",
        data={"file": (io.BytesIO(csv_bytes), "b.csv"), "note": note},
        content_type="multipart/form-data",
    )


def reconcile(db_path: str) -> dict:
    """独立连接重算 waybills 聚合，与小计表、核定总量逐站月对账。"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        from_waybills = {
            (r["station"], r["month"], r["source_district"]): r["s"]
            for r in conn.execute(
                "SELECT station, month, source_district, SUM(net_kg) AS s "
                "FROM waybills GROUP BY 1,2,3"
            ).fetchall()
        }
        subtotals = {
            (r["station"], r["month"], r["source_district"]): r["net_kg"]
            for r in conn.execute(
                "SELECT station, month, source_district, net_kg "
                "FROM district_subtotals"
            ).fetchall()
        }
        totals = {
            (r["station"], r["month"]): r["total_net_kg"]
            for r in conn.execute(
                "SELECT station, month, total_net_kg FROM station_month_totals"
            ).fetchall()
        }
        return {"from_waybills": from_waybills, "subtotals": subtotals,
                "totals": totals}
    finally:
        conn.close()


class QingyunTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_path = os.environ["DATABASE_PATH"]
        if os.path.exists(cls.db_path):
            os.remove(cls.db_path)
        cls.app = create_app()

    def client(self):
        return self.app.test_client()

    def _approve(self, client, batch_id):
        resp = client.post(f"/batches/{batch_id}/approve")
        self.assertEqual(resp.status_code, 302)
        detail = client.get(f"/batches/{batch_id}")
        return detail

    def test_01_full_flow_and_correction(self):
        c = self.client()

        # 1) 导入核定总量
        resp = c.post(
            "/totals/import",
            data={"file": (io.BytesIO(TOTALS_CSV), "t.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 302)

        # 2) 首批磅单核准
        resp = upload(c, INITIAL_CSV, "首批")
        self.assertEqual(resp.status_code, 302)
        b1 = 1
        self._approve(c, b1)

        view = c.get("/api/station-month?station=东站&month=2026-11").get_json()
        self.assertEqual(view["allocated_kg"], 75000)
        self.assertEqual(view["total_net_kg"], 120000)
        self.assertEqual(view["unallocated_kg"], 45000)
        districts = {d["source_district"]: d["net_kg"] for d in view["districts"]}
        self.assertEqual(districts, {"朝阳区": 55000, "海淀区": 20000})

        # 3) 跨站月更正批次：上传时应识别两张替换单（走 JSON 入口）
        api_resp = c.post(
            "/api/batches/upload",
            data={"file": (io.BytesIO(CORRECTION_CSV), "b.csv")},
            content_type="multipart/form-data",
            headers={"Accept": "application/json"},
        )
        payload = api_resp.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["replaced_count"], 2)
        self.assertEqual(payload["new_count"], 1)
        refs = payload["cross_station_month_refs"]
        self.assertEqual(len(refs), 2)
        moved = {r["ticket_no"] for r in refs}
        self.assertEqual(moved, {"T001", "T003"})
        # 待核准期间正式数据不变
        view_before = c.get(
            "/api/station-month?station=东站&month=2026-11"
        ).get_json()
        self.assertEqual(view_before["allocated_kg"], 75000)

        # 4) 核准更正批次
        batch_id = payload["batch_id"]
        self._approve(c, batch_id)

        # 5) 逐站月核对更正结果
        east11 = c.get("/api/station-month?station=东站&month=2026-11").get_json()
        self.assertEqual(east11["allocated_kg"], 25000)       # T002
        self.assertEqual(east11["unallocated_kg"], 95000)

        east10 = c.get("/api/station-month?station=东站&month=2026-10").get_json()
        self.assertEqual(east10["allocated_kg"], 20000)       # T003 跨月调入
        self.assertEqual(east10["unallocated_kg"], 80000)

        west11 = c.get("/api/station-month?station=西站&month=2026-11").get_json()
        self.assertEqual(west11["allocated_kg"], 85000)       # T004+T005+T001
        self.assertEqual(west11["unallocated_kg"], 5000)
        wd = {d["source_district"]: d["net_kg"] for d in west11["districts"]}
        self.assertEqual(wd, {"丰台区": 55000, "朝阳区": 30000})

        # 6) 对账：小计表 == 磅单实时聚合，且不超核定
        rec = reconcile(self.db_path)
        self.assertEqual(rec["from_waybills"], rec["subtotals"])
        sm_sum: dict = {}
        for (s, m, _d), kg in rec["subtotals"].items():
            sm_sum[(s, m)] = sm_sum.get((s, m), 0) + kg
        for key, kg in sm_sum.items():
            self.assertLessEqual(kg, rec["totals"][key])

        # 7) 票号唯一
        conn = sqlite3.connect(self.db_path)
        dup = conn.execute(
            "SELECT ticket_no, COUNT(*) c FROM waybills GROUP BY ticket_no HAVING c>1"
        ).fetchall()
        conn.close()
        self.assertEqual(dup, [])

    def test_02_reject_missing_total_and_over_capacity(self):
        c = self.client()
        bad_csv = (
            "票号,转运站,月份,来源区,净重\n"
            "T006,东站,2026-11,朝阳区,100000\n"   # 东站11月仅剩 95000 差额 → 超限
            "T007,南站,2026-11,朝阳区,1000\n"      # 南站无核定总量
        ).encode("utf-8")
        resp = upload(c, bad_csv)
        self.assertEqual(resp.status_code, 302)
        # 找到刚登记的待核准批次（编号最大的 PENDING）
        batches = c.get("/api/batches").get_json()["batches"]
        bid = max(b["id"] for b in batches if b["status"] == "PENDING")
        self._approve(c, bid)
        detail = c.get(f"/api/batches/{bid}").get_json()
        self.assertEqual(detail["batch"]["status"], "REJECTED")
        self.assertIn("缺少核定总量", detail["batch"]["reject_reason"])

        # 单独的超限批次（站月存在但超量）
        over_csv = (
            "票号,转运站,月份,来源区,净重\n"
            "T008,西站,2026-11,丰台区,10000\n"     # 西站11月仅剩 5000
        ).encode("utf-8")
        upload(c, over_csv)
        batches = c.get("/api/batches").get_json()["batches"]
        bid2 = max(b["id"] for b in batches if b["status"] == "PENDING")
        self._approve(c, bid2)
        detail = c.get(f"/api/batches/{bid2}").get_json()
        self.assertEqual(detail["batch"]["status"], "REJECTED")
        self.assertIn("超出核定总量", detail["batch"]["reject_reason"])

        # 退回后正式数据完全不变
        rec = reconcile(self.db_path)
        self.assertEqual(rec["from_waybills"], rec["subtotals"])
        west11 = c.get("/api/station-month?station=西站&month=2026-11").get_json()
        self.assertEqual(west11["allocated_kg"], 85000)

    def test_03_duplicate_ticket_in_batch_rejected(self):
        c = self.client()
        dup_csv = (
            "票号,转运站,月份,来源区,净重\n"
            "T100,东站,2026-11,朝阳区,1000\n"
            "T101,西站,2026-11,丰台区,2000\n"
            "T100,东站,2026-11,海淀区,3000\n"
        ).encode("utf-8")
        resp = upload(c, dup_csv)
        self.assertEqual(resp.status_code, 302)  # 重定向回上一页（flash 报错）
        # 不应产生新批次
        batches = c.get("/api/batches").get_json()["batches"]
        self.assertFalse(any(b["status"] == "PENDING" for b in batches))

    def test_04_invalid_net_weight(self):
        c = self.client()
        bad = (
            "票号,转运站,月份,来源区,净重\n"
            "T200,东站,2026-11,朝阳区,-5\n"
        ).encode("utf-8")
        resp = upload(c, bad)
        self.assertEqual(resp.status_code, 302)
        bad2 = (
            "票号,转运站,月份,来源区,净重\n"
            "T201,东站,2026-11,朝阳区,12.5\n"
        ).encode("utf-8")
        self.assertEqual(upload(c, bad2).status_code, 302)

    def test_05_total_cannot_shrink_below_allocated(self):
        c = self.client()
        shrink = "转运站,月份,核定总量\n东站,2026-11,10000\n".encode("utf-8")
        resp = c.post(
            "/totals/import",
            data={"file": (io.BytesIO(shrink), "t.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 302)
        east11 = c.get("/api/station-month?station=东站&month=2026-11").get_json()
        self.assertEqual(east11["total_net_kg"], 120000)  # 原值不变

    def test_06_discard_pending_batch(self):
        c = self.client()
        csv_b = (
            "票号,转运站,月份,来源区,净重\n"
            "T300,东站,2026-10,朝阳区,100\n"
        ).encode("utf-8")
        upload(c, csv_b)
        batches = c.get("/api/batches").get_json()["batches"]
        bid = next(b["id"] for b in batches if b["status"] == "PENDING")
        resp = c.post(f"/batches/{bid}/discard")
        self.assertEqual(resp.status_code, 302)
        detail = c.get(f"/api/batches/{bid}").get_json()
        self.assertEqual(detail["batch"]["status"], "DISCARDED")
        # 已核准批次不能作废
        resp = c.post("/batches/1/discard")
        self.assertEqual(resp.status_code, 302)

    def test_07_concurrent_capacity_race(self):
        """两个批次同时核准，容量只够一个：恰好一个通过、一个退回。"""
        # 用一个干净的新库隔离本测试
        path = os.path.join(_tmpdir, "conc.db")
        if os.path.exists(path):
            os.remove(path)
        os.environ["DATABASE_PATH"] = path
        app2 = create_app()
        try:
            c = app2.test_client()
            c.post(
                "/totals/import",
                data={"file": (io.BytesIO(
                    "转运站,月份,核定总量\n北站,2026-11,10000\n".encode()
                ), "t.csv")},
                content_type="multipart/form-data",
            )

            def make_batch(prefix, kg):
                csv_x = (
                    "票号,转运站,月份,来源区,净重\n"
                    f"{prefix}1,北站,2026-11,甲区,{kg}\n"
                ).encode()
                r = upload(c, csv_x)
                self.assertIn(r.status_code, (200, 302))

            make_batch("A", 7000)
            make_batch("B", 6000)
            rows = c.get("/api/batches").get_json()["batches"]
            pending = sorted(b["id"] for b in rows if b["status"] == "PENDING")
            self.assertEqual(len(pending), 2)

            barrier = threading.Barrier(2)
            results = []

            def worker(bid, kg):
                barrier.wait()
                cl = app2.test_client()
                cl.post(f"/batches/{bid}/approve")
                d = cl.get(f"/api/batches/{bid}").get_json()
                results.append((bid, kg, d["batch"]["status"],
                                d["batch"].get("reject_reason")))

            t1 = threading.Thread(target=worker, args=(pending[0], 7000))
            t2 = threading.Thread(target=worker, args=(pending[1], 6000))
            t1.start(); t2.start(); t1.join(); t2.join()

            statuses = sorted(s for _b, _k, s, _r in results)
            self.assertEqual(statuses, ["APPROVED", "REJECTED"])
            # 实际入账顺序决定谁通过：先拿锁者全额入账，后拿锁者整批退回
            winner = next(r for r in results if r[2] == "APPROVED")
            loser = next(r for r in results if r[2] == "REJECTED")
            self.assertIn("超出核定总量", loser[3])
            view = c.get("/api/station-month?station=北站&month=2026-11").get_json()
            self.assertEqual(view["allocated_kg"], winner[1])
            self.assertIn(view["allocated_kg"], (6000, 7000))
            rec = reconcile(path)
            self.assertEqual(rec["from_waybills"], rec["subtotals"])
        finally:
            os.environ["DATABASE_PATH"] = self.db_path

    def test_08_concurrent_same_ticket_replace(self):
        """两个批次同时替换同一票号，最终状态必须自洽。"""
        path = os.path.join(_tmpdir, "conc2.db")
        if os.path.exists(path):
            os.remove(path)
        os.environ["DATABASE_PATH"] = path
        app3 = create_app()
        try:
            c = app3.test_client()
            c.post(
                "/totals/import",
                data={"file": (io.BytesIO(
                    "转运站,月份,核定总量\n东站,2026-11,50000\n".encode()
                ), "t.csv")},
                content_type="multipart/form-data",
            )
            upload(c, "票号,转运站,月份,来源区,净重\nX1,东站,2026-11,甲区,1000\n".encode())
            first = c.get("/api/batches").get_json()["batches"]
            c.post(f"/batches/{first[0]['id']}/approve")

            upload(c, "票号,转运站,月份,来源区,净重\nX1,东站,2026-11,乙区,2000\n".encode())
            upload(c, "票号,转运站,月份,来源区,净重\nX1,东站,2026-11,丙区,3000\n".encode())
            pending = sorted(
                b["id"] for b in c.get("/api/batches").get_json()["batches"]
                if b["status"] == "PENDING"
            )
            barrier = threading.Barrier(2)
            outcomes = []

            def worker(bid):
                barrier.wait()
                cl = app3.test_client()
                cl.post(f"/batches/{bid}/approve")
                outcomes.append(
                    cl.get(f"/api/batches/{bid}").get_json()["batch"]["status"]
                )

            threads = [threading.Thread(target=worker, args=(b,)) for b in pending]
            for t in threads: t.start()
            for t in threads: t.join()

            # 两批都应能成功（后入账者基于锁内最新值重算差额），
            # 最终 X1 归属哪个区取决于实际入账顺序，但数据必须自洽
            self.assertEqual(sorted(outcomes), ["APPROVED", "APPROVED"])
            rec = reconcile(path)
            self.assertEqual(rec["from_waybills"], rec["subtotals"])
            # 最终只剩一张 X1，重量为后入账批次的值（2000 或 3000），无负值残留
            self.assertEqual(len(rec["from_waybills"]), 1)
            self.assertIn(list(rec["from_waybills"].values())[0], (2000, 3000))
            all_nonneg = all(v >= 0 for v in rec["subtotals"].values())
            self.assertTrue(all_nonneg)
        finally:
            os.environ["DATABASE_PATH"] = self.db_path

    def test_09_query_uses_subtotals_only(self):
        """站月查询返回字段完整，差额 = 总量 - 小计，无需磅单参与。"""
        c = self.client()
        view = c.get("/api/station-month?station=东站&month=2026-10").get_json()
        self.assertTrue(view["ok"])
        self.assertEqual(
            view["unallocated_kg"], view["total_net_kg"] - view["allocated_kg"]
        )
        missing = c.get("/api/station-month?station=幽灵站&month=2026-11").get_json()
        self.assertFalse(missing["has_total"])
        self.assertIsNone(missing["unallocated_kg"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
