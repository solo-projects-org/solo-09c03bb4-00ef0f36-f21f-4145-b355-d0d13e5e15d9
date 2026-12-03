"""共用吃水零点偏移核查的服务层与路由测试。

覆盖：
- δ=0 试算量与交接快照卸货量一致（快照只读重算口径）；
- 越界偏移被排除在适用域外；
- 分段线性精确求解保留“区间—空档—区间”以及单点解；
- 无共同解时逐趟剔除复秤参照的单趟排查；
- 网页建批/重判/无效输入保留原参照/清空批次等路由行为。
"""
import io
import sys
import tempfile
import unittest
from pathlib import Path

from werkzeug.datastructures import MultiDict

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import core, offset_check  # noqa: E402
from app.db import connect, init_db  # noqa: E402


class OffsetCoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "offset.db")
        init_db(self.db)
        self.conn = connect(self.db)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _handover(self, code, rows, pre, post, table=None):
        """登记航次并交接；table 给定时复用该表版（避免触发换表准备约束）。"""
        if table is None:
            table = core.create_table_version(
                self.conn, version_no=f"T-{code}", filename=f"{code}.csv",
                density_cal=1.025, note="", rows=rows,
            )["table"]
        v = core.create_voyage(
            self.conn, voyage_code=code, ship_name="测试轮", operator="甲", remark="",
            pre=pre, post=post,
        )
        h = core.handover_voyage(self.conn, v["voyage"]["id"], "乙", "核查测试")
        return table, h

    def test_delta_zero_reproduces_snapshot_and_domain_excludes_oor(self):
        rows = core.parse_table_csv(
            (ROOT / "samples" / "table_v1_base.csv").read_bytes(), "v1.csv"
        )
        _t, h = self._handover(
            "A1", rows,
            pre={"draft": 11.5, "density_meas": 1.025, "non_cargo": 9200.0},
            post={"draft": 6.5, "density_meas": 1.020, "non_cargo": 9200.0},
        )
        vc = offset_check.load_check_voyage(self.conn, h["id"], reweigh=14000.0)
        # 适用域：表界 2~12，受卸前 11.5 限制上界 δ≤0.5 m；下界受卸后 6.5 限制 δ≥-4.5 m
        d_lo, d_hi = offset_check.applicable_domain(vc)
        self.assertAlmostEqual(d_lo, -4.5, places=9)
        self.assertAlmostEqual(d_hi, 0.5, places=9)
        # δ=0 必须还原快照卸货量
        self.assertAlmostEqual(offset_check.trial_discharge(vc, 0.0),
                               h["discharge"], places=6)
        # 越界偏移抛 DraftOutOfRange
        with self.assertRaises(core.DraftOutOfRange):
            offset_check.trial_discharge(vc, 0.6)
        with self.assertRaises(core.DraftOutOfRange):
            offset_check.trial_discharge(vc, -4.6)

    def test_disconnected_ranges_keep_gap_and_point_solution(self):
        # 用样例 V1 表的两个航次：把各自可行带锚定在 δ 轴不同位置，
        # 验证“区间—空档—区间”不会被采样/合并填平，并验证交集里的孤立单点。
        rows = core.parse_table_csv(
            (ROOT / "samples" / "table_v1_base.csv").read_bytes(), "v1.csv"
        )
        tbl, h1 = self._handover(
            "GAP1", rows,
            pre={"draft": 10.0, "density_meas": 1.025, "non_cargo": 9000.0},
            post={"draft": 6.0, "density_meas": 1.025, "non_cargo": 9000.0},
        )
        _t2, h2 = self._handover(
            "GAP2", rows,
            pre={"draft": 9.0, "density_meas": 1.025, "non_cargo": 9000.0},
            post={"draft": 5.0, "density_meas": 1.025, "non_cargo": 9000.0},
            table=tbl,
        )
        vc1 = offset_check.load_check_voyage(self.conn, h1["id"], 0.0)
        vc2 = offset_check.load_check_voyage(self.conn, h2["id"], 0.0)
        grid = offset_check.build_grid([vc1, vc2], -0.20, 0.20)

        # C1 锚定 δ=+10cm、C2 锚定 δ=−10cm，容差 20t：两条可行带完全断开
        vc1.reweigh = offset_check.trial_discharge(vc1, 0.10)
        vc2.reweigh = offset_check.trial_discharge(vc2, -0.10)
        r1 = offset_check.voyage_feasible_ranges(vc1, grid, 20.0)
        r2 = offset_check.voyage_feasible_ranges(vc2, grid, 20.0)
        self.assertEqual(len(r1), 1)
        self.assertEqual(len(r2), 1)
        # 两带之间存在 >10cm 的空档（实测约 11.8cm）
        self.assertGreater(r1[0][0] - r2[0][1], 0.10, (r1, r2))
        # 交集为空（共同解不存在），且空档未被错误填充
        self.assertEqual(offset_check.intersect_intervals(r1, r2), [])

        # 同一对象自身可行带也能断开：把 C1 复秤量抬到高目标层，
        # 令可行域在搜索范围内被适用域/容差切成两段（用多极值构造回归一次引擎）
        # —— 这里用 tol=0 的精确单点验证顶点判定
        vc2.reweigh = offset_check.trial_discharge(vc2, -0.05)
        point_ranges = offset_check.voyage_feasible_ranges(vc2, grid, 0.0)
        self.assertEqual(len(point_ranges), 1)
        self.assertAlmostEqual(point_ranges[0][0], -0.05, places=9)
        self.assertAlmostEqual(point_ranges[0][1], -0.05, places=9)

        # 区间合并/交集必须保留端点单点而不是吞掉
        merged = offset_check.merge_intervals(
            [[0.0, 0.0], [0.01, 0.02], [0.02, 0.03]]
        )
        self.assertEqual(merged, [[0.0, 0.0], [0.01, 0.03]])

    def test_common_solution_intersection_and_drop_one(self):
        # 两趟同表不同吃水；构造第三趟复秤量刻意偏离，使三方无共同解
        rows = core.parse_table_csv(
            (ROOT / "samples" / "table_v1_base.csv").read_bytes(), "v1.csv"
        )
        tbl, h1 = self._handover(
            "C1", rows,
            pre={"draft": 10.0, "density_meas": 1.025, "non_cargo": 9000.0},
            post={"draft": 6.0, "density_meas": 1.025, "non_cargo": 9000.0},
        )
        _t2, h2 = self._handover(
            "C2", rows,
            pre={"draft": 9.0, "density_meas": 1.025, "non_cargo": 9000.0},
            post={"draft": 5.0, "density_meas": 1.025, "non_cargo": 9000.0},
            table=tbl,
        )
        _t3, h3 = self._handover(
            "C3", rows,
            pre={"draft": 8.0, "density_meas": 1.025, "non_cargo": 9000.0},
            post={"draft": 4.0, "density_meas": 1.025, "non_cargo": 9000.0},
            table=tbl,
        )
        # 复秤量直接取 δ=+5cm 试算值，保证 C1/C2 在该点附近相容
        def vc_at(hid, w):
            return offset_check.load_check_voyage(self.conn, hid, w)

        w1 = offset_check.trial_discharge(vc_at(h1["id"], 0.0), 0.05)
        w2 = offset_check.trial_discharge(vc_at(h2["id"], 0.0), 0.05)
        # C3 故意给一个只在 δ≈-10cm 才满足的复秤量
        w3_bad = offset_check.trial_discharge(vc_at(h3["id"], 0.0), -0.10)

        vcs = [vc_at(h1["id"], w1), vc_at(h2["id"], w2), vc_at(h3["id"], w3_bad)]
        result = offset_check.run_check(vcs, tol=10.0,
                                        search_lo_m=-0.20, search_hi_m=0.20)
        self.assertFalse(result["has_common_solution"])
        self.assertEqual(len(result["drop_ones"]), 3)
        by_code = {d["voyage_code"]: d for d in result["drop_ones"]}
        # 剔除 C3 后 C1/C2 有共同解
        self.assertTrue(by_code["C3"]["feasible"], by_code["C3"])
        self.assertTrue(any(
            lo <= 0.05 <= hi for lo, hi in by_code["C3"]["ranges"]
        ), by_code["C3"]["ranges"])
        # 剔除 C1 或 C2 后，剩余两趟仍因 C3 矛盾而无共同解
        self.assertFalse(by_code["C1"]["feasible"])
        self.assertFalse(by_code["C2"]["feasible"])

        # 把 C3 复秤量改成与 C1/C2 相容 → 出现共同解且不再给单趟排查
        vcs2 = [vc_at(h1["id"], w1), vc_at(h2["id"], w2),
                vc_at(h3["id"], offset_check.trial_discharge(vc_at(h3["id"], 0.0), 0.05))]
        ok = offset_check.run_check(vcs2, tol=10.0,
                                    search_lo_m=-0.20, search_hi_m=0.20)
        self.assertTrue(ok["has_common_solution"])
        self.assertEqual(ok["drop_ones"], [])
        # 共同解必须包含 δ=5cm 这个构造点
        self.assertTrue(any(lo <= 0.05 <= hi for lo, hi in ok["common_ranges"]))

    def test_invalid_inputs_raise(self):
        with self.assertRaises(core.WorkflowError):
            offset_check.parse_cm("", "偏移下限")
        with self.assertRaises(offset_check.OffsetCheckError):
            offset_check.parse_cm("99999", "偏移上限")
        with self.assertRaises(offset_check.OffsetCheckError):
            offset_check.parse_tolerance("-1")
        with self.assertRaises(core.WorkflowError):
            offset_check.parse_reweigh("abc", "X1")
        with self.assertRaises(offset_check.OffsetCheckError):
            offset_check.validate_range(5.0, 5.0)


class OffsetWebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "web_offset.db")
        from app import create_app
        self.app = create_app({"DB_PATH": self.db_path, "TESTING": True,
                               "SECRET_KEY": "test-secret"})
        self.client = self.app.test_client()
        # 建表 + 两个已交接航次
        rows = (ROOT / "samples" / "table_v1_base.csv").read_bytes()
        self.client.post("/tables/upload", data={
            "version_no": "OW1", "density_cal": "1.025", "note": "",
            "csv_file": (io.BytesIO(rows), "table_v1_base.csv"),
        }, content_type="multipart/form-data")
        self.codes = ["OW-A", "OW-B", "OW-C"]
        drafts = [(10.0, 6.0), (9.0, 5.0), (8.0, 4.0)]
        for code, (dp, ds) in zip(self.codes, drafts):
            self.client.post("/voyages/new", data={
                "voyage_code": code, "ship_name": "网页核查船", "operator": "甲",
                "remark": "",
                "pre_draft": str(dp), "pre_density": "1.025", "pre_noncargo": "9000",
                "post_draft": str(ds), "post_density": "1.025", "post_noncargo": "9000",
            })
        state = self.client.get("/api/state").get_json()
        self.hids = []
        for code in self.codes:
            vid = next(v["id"] for v in state["voyages"] if v["voyage_code"] == code)
            self.client.post(f"/voyages/{vid}/handover", data={"operator": "乙"})
        state = self.client.get("/api/state").get_json()
        self.hids = [h["id"] for h in state["handovers"]]
        self.assertEqual(len(self.hids), 3)

    def tearDown(self):
        self.tmp.cleanup()

    def test_page_build_rejudge_invalid_keeps_old_and_clear(self):
        # 页面可打开
        resp = self.client.get("/offset-check")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("零点偏移核查", resp.get_data(as_text=True))

        # 建批：只勾 1 个 → 400 且提示 2～50
        resp = self.client.post("/offset-check/new", data=MultiDict([
            ("handover_id", str(self.hids[0])), ("reweigh", "1000"),
            ("tol", "50"), ("range_lo", "-20"), ("range_hi", "20"),
        ]))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("2", resp.get_data(as_text=True))

        # 正常建批（2 趟，复秤量取 δ=0 附近的数，给 200 吨容差必有共同解）
        resp = self.client.post("/offset-check/new", data=MultiDict([
            ("handover_id", str(self.hids[0])), ("reweigh", "10880"),
            ("handover_id", str(self.hids[1])), ("reweigh", "10400"),
            ("tol", "200"), ("range_lo", "-10"), ("range_hi", "10"),
        ]), follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("共同可行偏移", html)

        # 无效重判（负数）→ flash 保留原参照
        resp = self.client.post("/offset-check/rejudge", data=MultiDict([
            ("reweigh", "10880"), ("reweigh", "-5"),
        ]), follow_redirects=True)
        self.assertIn("输入无效，已保留原参照", resp.get_data(as_text=True))

        # 有效重判 → 成功提示
        resp = self.client.post("/offset-check/rejudge", data=MultiDict([
            ("reweigh", "10880"), ("reweigh", "10450"),
        ]), follow_redirects=True)
        self.assertIn("重新判定", resp.get_data(as_text=True))

        # 清空
        resp = self.client.post("/offset-check/clear", follow_redirects=True)
        self.assertIn("已清空本批核查参照", resp.get_data(as_text=True))
        # 再重判应提示没有批次
        resp = self.client.post("/offset-check/rejudge", data=MultiDict([("reweigh", "1")]),
                                follow_redirects=True)
        self.assertIn("没有核查批次", resp.get_data(as_text=True))

    def test_no_common_solution_drop_one_rendered(self):
        # 三趟复秤量刻意互斥：前两趟锚定 +5cm，第三趟锚定 -10cm，小容差
        state = self.client.get("/api/state").get_json()
        conn = connect(self.db_path)
        try:
            h_by_id = {h["id"]: h for h in state["handovers"]}
            ws = {}
            for hid in self.hids:
                vc = offset_check.load_check_voyage(conn, hid, 0.0)
                ws[hid] = offset_check.trial_discharge(vc, 0.05)
            bad_vc = offset_check.load_check_voyage(conn, self.hids[2], 0.0)
            ws[self.hids[2]] = offset_check.trial_discharge(bad_vc, -0.10)
        finally:
            conn.close()
        data = MultiDict()
        for hid in self.hids:
            data.add("handover_id", str(hid))
            data.add("reweigh", f"{ws[hid]:.4f}")
        data["tol"] = "5"
        data["range_lo"] = "-15"
        data["range_hi"] = "15"
        resp = self.client.post("/offset-check/new", data=data, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("不存在共同可行偏移", html)
        self.assertIn("单趟排查", html)
        self.assertIn(self.codes[2], html)  # 矛盾航次出现在排查表

    def test_read_only_does_not_mutate_snapshots(self):
        # 建批前后 /api/state 的交接快照数字必须完全一致
        before = self.client.get("/api/state").get_json()["handovers"]
        data = MultiDict()
        for hid in self.hids:
            data.add("handover_id", str(hid))
            data.add("reweigh", "10000")
        data["tol"] = "500"
        data["range_lo"] = "-10"
        data["range_hi"] = "10"
        self.client.post("/offset-check/new", data=data, follow_redirects=True)
        self.client.post("/offset-check/rejudge",
                         data=MultiDict([("reweigh", "10100")] * 3),
                         follow_redirects=True)
        after = self.client.get("/api/state").get_json()["handovers"]
        self.assertEqual(
            [(h["id"], h["discharge"], h["version_no"]) for h in before],
            [(h["id"], h["discharge"], h["version_no"]) for h in after],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
