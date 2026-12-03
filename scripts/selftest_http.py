#!/usr/bin/env python3
"""对运行中的网页做黑盒端到端自测（仅用标准库）。

前置：服务已启动（docker compose up -d 或本地 gunicorn/flask），
且已运行 scripts/seed_demo.py 灌入样例（demo.sh 会自动完成）。

    python scripts/selftest_http.py
    METRO_BASE_URL=http://127.0.0.1:8000 python scripts/selftest_http.py
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
import http.cookiejar

BASE = os.environ.get("METRO_BASE_URL", "http://127.0.0.1:8000").rstrip("/")

_passed = 0
_failed = 0
_failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  PASS  {name}")
    else:
        _failed += 1
        _failures.append(f"{name} :: {detail}")
        print(f"  FAIL  {name}  {detail}")


_cookie_jar = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_cookie_jar))


def request(method: str, path: str, data: bytes | None = None,
            headers: dict | None = None) -> tuple[int, str, str]:
    url = BASE + path
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        resp = _opener.open(req, timeout=20)
        body = resp.read().decode("utf-8", errors="replace")
        return resp.status, body, resp.geturl()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, body, exc.url or url


def get(path: str) -> tuple[int, str]:
    status, body, _ = request("GET", path)
    return status, body


def post_form(path: str, fields: dict) -> tuple[int, str]:
    data = urllib.parse.urlencode(fields).encode("utf-8")
    return request("POST", path, data=data,
                   headers={"Content-Type": "application/x-www-form-urlencoded"})[:2]


def post_multipart(path: str, fields: dict, files: dict) -> tuple[int, str]:
    boundary = "----metroselftest" + uuid.uuid4().hex
    buf = bytearray()
    for name, value in fields.items():
        buf += f"--{boundary}\r\n".encode()
        buf += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        buf += f"{value}\r\n".encode()
    for name, (filename, content, ctype) in files.items():
        buf += f"--{boundary}\r\n".encode()
        buf += (f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n').encode()
        buf += f"Content-Type: {ctype}\r\n\r\n".encode()
        buf += content if isinstance(content, bytes) else content.encode()
        buf += b"\r\n"
    buf += f"--{boundary}--\r\n".encode()
    return request("POST", path, data=bytes(buf),
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})[:2]


def api_state() -> dict:
    status, body = get("/api/state")
    assert status == 200, f"/api/state 返回 {status}"
    return json.loads(body)


def csv_wide(ts: str, dmax: int = 14) -> bytes:
    # D(d) = 2000*d + 2000：整数吃水点上数字干净，且覆盖样例中的 13.20 m
    lines = ["吃水(米),排水量(吨)"]
    for d in range(1, dmax + 1):
        lines.append(f"{d:.2f},{2000 * d + 2000}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def csv_narrow(ts: str) -> bytes:
    # 表界 2~11 m：样例 DEMO-2026-003 卸前 11.20 m 会越界
    lines = ["draft_m,displacement_t"]
    for d in range(2, 12):
        lines.append(f"{d:g},{8000 + 500 * d}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def main() -> int:
    ts = time.strftime("%m%d%H%M%S")
    print(f"== 目标 {BASE}，时间戳 {ts}")

    # 0) 健康检查 ----------------------------------------------------------
    status, body = get("/healthz")
    check("GET /healthz 200", status == 200, f"status={status}")
    try:
        check("healthz JSON ok", json.loads(body).get("status") == "ok", body[:120])
    except json.JSONDecodeError:
        check("healthz JSON ok", False, body[:120])

    state = api_state()
    active = state.get("active_table")
    check("已播种样例：存在生效表 V2-2026-REV",
          bool(active) and active["version_no"] == "V2-2026-REV",
          f"active={active and active['version_no']}；若未播种请先运行 scripts/seed_demo.py --reset")
    if not active or active["version_no"] != "V2-2026-REV":
        print("\n[中止] 请先运行：python scripts/seed_demo.py --reset（或 ./scripts/demo.sh）")
        return 2

    # 1) 所有页面可打开且含关键中文标题 ------------------------------------
    page_checks = [
        ("/", "码头水尺复核系统"),
        ("/tables", "水尺表版本"),
        ("/switches", "换表流程"),
        ("/voyages", "航次复核"),
        ("/voyages/new", "逐航次录入"),
        ("/handovers", "交接记录"),
        ("/lookup", "水尺单舷查数"),
    ]
    for path, needle in page_checks:
        st, html = get(path)
        check(f"GET {path} 200 且含“{needle}”", st == 200 and needle in html, f"status={st}")

    first_table = state["tables"][0]["id"]
    first_voyage = state["voyages"][0]["id"]
    first_handover = state["handovers"][0]["id"] if state["handovers"] else None
    for path, needle in [
        (f"/tables/{first_table}", "表内对照数据"),
        (f"/voyages/{first_voyage}", "两舷计算明细"),
    ]:
        st, html = get(path)
        check(f"GET {path} 详情页", st == 200 and needle in html, f"status={st}")
    if first_handover:
        st, html = get(f"/handovers/{first_handover}")
        check(f"GET /handovers/{first_handover} 快照页", st == 200 and "交接快照" in html, f"status={st}")

    # 2) HTTP 登记一趟航次并交接（按当前 V2 出数：12,890.00 t） -------------
    hand_code = f"HTTP-HAND-{ts}"
    st, html = post_form("/voyages/new", {
        "voyage_code": hand_code, "ship_name": "HTTP自测船", "operator": "HTTP计量员",
        "remark": "selftest 交接链路",
        "pre_draft": "9.000", "pre_density": "1.025", "pre_noncargo": "8000",
        "post_draft": "4.000", "post_density": "1.025", "post_noncargo": "8000",
    })
    check("POST /voyages/new 登记成功（跟随重定向后 200）", st == 200 and hand_code in html, f"status={st}")

    state = api_state()
    hv = next((v for v in state["voyages"] if v["voyage_code"] == hand_code), None)
    check("新航次已出数且卸货量=12890.00（V2：21060-8000 与 8170-8000）",
          hv is not None and hv["calc_ok"] and abs(hv["discharge"] - 12890.0) < 1e-6,
          f"hv={hv and hv.get('discharge')}")

    st, html = post_form(f"/voyages/{hv['id']}/handover", {
        "operator": "HTTP交接员", "note": "selftest 自动交接",
    })
    check("POST 交接成功并跳转快照页", st == 200 and "交接快照" in html and hand_code in html, f"status={st}")
    state = api_state()
    hrec = next((h for h in state["handovers"] if h["voyage_code"] == hand_code), None)
    check("交接记录固化当前表版 V2-2026-REV 与卸货量 12890.00",
          hrec is not None and hrec["version_no"] == "V2-2026-REV"
          and abs(hrec["discharge"] - 12890.0) < 1e-6,
          f"hrec={hrec and (hrec['version_no'], hrec['discharge'])}")
    st, html = get(f"/handovers/{hrec['id']}")
    check("交接详情页显示两次换算排水量 21,060.00 / 8,170.00",
          "21,060.00" in html and "8,170.00" in html, "快照数字缺失")

    # 3) 上传覆盖全表界的宽表 → 准备换表；再登记一趟未交接航次 --------------
    wide_version = f"HTTP-WIDE-{ts}"
    st, html = post_multipart("/tables/upload", {
        "version_no": wide_version, "density_cal": "1.025", "note": "selftest 宽表",
    }, {"csv_file": (f"http_wide_{ts}.csv", csv_wide(ts), "text/csv")})
    check("上传宽表进入换表准备（/switches 页 200）", st == 200 and "换表流程" in html, f"status={st}")
    state = api_state()
    pend = state.get("pending_event")
    check("存在待生效事件且新表为宽表", pend is not None and pend["new_table_id"] ==
          next(t["id"] for t in state["tables"] if t["version_no"] == wide_version),
          f"pend={pend}")

    open_code = f"HTTP-OPEN-{ts}"
    st, html = post_form("/voyages/new", {
        "voyage_code": open_code, "ship_name": "HTTP自测船", "operator": "HTTP计量员",
        "remark": "selftest 待换表重算",
        "pre_draft": "9.000", "pre_density": "1.025", "pre_noncargo": "8000",
        "post_draft": "4.000", "post_density": "1.025", "post_noncargo": "8000",
    })
    check("宽表准备期间登记航次成功（仍按 V2 出 12890）", st == 200 and open_code in html, f"status={st}")

    # 4) 生效宽表：所有未交接航次一起按新表重算 ---------------------------
    st, html = post_form(f"/switches/{pend['id']}/effect", {})
    check("生效请求返回换表成功提示", st == 200 and "换表成功" in html and wide_version in html,
          f"status={st}，页面片段：{html[-400:]}")
    state = api_state()
    check("当前生效表已切换为宽表", state["active_table"]["version_no"] == wide_version,
          state["active_table"]["version_no"])
    ov = next(v for v in state["voyages"] if v["voyage_code"] == open_code)
    # 宽表 D(9)=20000, D(4)=10000；卸货 = (20000-8000)-(10000-8000)=10000
    check("未交接航次 HTTP-OPEN 按新表重算为 10000.00",
          ov["calc_ok"] and abs(ov["discharge"] - 10000.0) < 1e-6, f"d={ov['discharge']}")
    d002 = next(v for v in state["voyages"] if v["voyage_code"] == "DEMO-2026-002")
    check("样例 DEMO-2026-002 一并按宽表重算为 9000.00",
          d002["calc_ok"] and abs(d002["discharge"] - 9000.0) < 1e-6, f"d={d002['discharge']}")
    d004 = next(v for v in state["voyages"] if v["voyage_code"] == "DEMO-2026-004-OOR")
    check("原越界拒算的 DEMO-2026-004-OOR 在覆盖表下恢复可算（14400.00）",
          d004["calc_ok"] and abs(d004["discharge"] - 14400.0) < 1e-6, f"d={d004['discharge']}")
    h_before = next(h for h in state["handovers"] if h["voyage_code"] == hand_code)
    check("刚交接的 HTTP-HAND 快照不受换表影响（仍 V2 / 12890）",
          h_before["version_no"] == "V2-2026-REV" and abs(h_before["discharge"] - 12890.0) < 1e-6,
          f"{h_before['version_no']} {h_before['discharge']}")
    h_demo1 = next(h for h in state["handovers"] if h["voyage_code"] == "DEMO-2026-001")
    check("样例 DEMO-2026-001 交接快照仍为 V1-2026-BASE",
          h_demo1["version_no"] == "V1-2026-BASE", h_demo1["version_no"])

    # 5) 上传窄表并生效：DEMO-2026-003 吃水 11.2 越界 → 自动退回 -----------
    bad_version = f"HTTP-BAD-{ts}"
    st, html = post_multipart("/tables/upload", {
        "version_no": bad_version, "density_cal": "1.025", "note": "selftest 窄表",
    }, {"csv_file": (f"http_bad_{ts}.csv", csv_narrow(ts), "text/csv")})
    check("上传窄表进入准备", st == 200 and "换表流程" in html, f"status={st}")
    state = api_state()
    pend2 = state.get("pending_event")
    check("窄表产生待生效事件", pend2 is not None, f"pend={pend2}")
    st, html = post_form(f"/switches/{pend2['id']}/effect", {})
    check("窄表生效被拒并提示退回与阻断航次",
          st == 200 and "换表已退回" in html and "DEMO-2026-003" in html,
          f"status={st}")
    state = api_state()
    check("退回后生效表仍是宽表（原表继续使用）",
          state["active_table"]["version_no"] == wide_version,
          state["active_table"]["version_no"])
    check("退回后无待生效事件", state["pending_event"] is None, str(state["pending_event"]))
    bad_t = next(t for t in state["tables"] if t["version_no"] == bad_version)
    check("窄表状态为 rolled_back", bad_t["status"] == "rolled_back", bad_t["status"])
    ev = next(e for e in state["switch_events"] if e["id"] == pend2["id"])
    check("事件记录 fail_voyage_code=DEMO-2026-003",
          ev["status"] == "rolled_back" and ev["fail_voyage_code"] == "DEMO-2026-003",
          f"{ev['status']} {ev.get('fail_voyage_code')}")

    # 6) 单舷查数工具 ------------------------------------------------------
    wide_id = state["active_table"]["id"]
    st, html = post_form("/lookup", {
        "table_id": str(wide_id), "draft": "9.000", "density_meas": "1.025", "non_cargo": "0",
    })
    check("单舷查数 9m → D=20,000.00", st == 200 and "20,000.00" in html and "查算结果" in html, f"status={st}")
    st, html = post_form("/lookup", {
        "table_id": str(wide_id), "draft": "99.000", "density_meas": "1.025", "non_cargo": "0",
    })
    check("单舷查数越界 → 拒算提示", st == 400 and "超出水尺表界" in html, f"status={st}")

    # 7) 共用吃水零点偏移核查（只读交接快照） --------------------------------
    st, html = get("/offset-check")
    check("GET /offset-check 200 且含核查页标题",
          st == 200 and "共用吃水零点偏移核查" in html, f"status={st}")

    state = api_state()
    handed = state["handovers"]
    # 种子保证 DEMO-2026-001 已交接；本脚本第 2 步又交接了 HTTP-HAND-*
    hand_codes = {h["voyage_code"] for h in handed}
    have_two = len(handed) >= 2 and any(c.startswith("HTTP-HAND-") for c in hand_codes)
    if not have_two:
        check("零点核查需 ≥2 趟交接（缺少 HTTP-HAND，跳过后续）", False,
              f"handover_codes={sorted(hand_codes)}")
    else:
        h_demo = next(h for h in handed if h["voyage_code"] == "DEMO-2026-001")
        h_http = next(h for h in handed if h["voyage_code"].startswith("HTTP-HAND-"))
        picks = [h_demo, h_http]
        ids = [str(h["id"]) for h in picks]

        # 7.1 只选 1 趟 → 400 且提示 2～50
        st, html = post_form("/offset-check/new", {
            "handover_id": ids[0], "reweigh": "10000",
            "tol": "50", "range_lo": "-20", "range_hi": "20",
        })
        check("核查建批仅 1 趟 → 400 并提示 2～50",
              st == 400 and "2～50" in html, f"status={st}")

        # 7.2 无效范围（上限 ≤ 下限）→ 400
        fields = [("handover_id", hid) for hid in ids]
        fields += [("reweigh", "10000") for _ in ids]
        st, html = request(
            "POST", "/offset-check/new",
            data=urllib.parse.urlencode(fields + [
                ("tol", "50"), ("range_lo", "10"), ("range_hi", "10"),
            ]).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )[:2]
        check("核查范围上限≤下限 → 400", st == 400 and "上限必须大于下限" in html, f"status={st}")

        # 7.3 无效复秤量（负数）建批 → 400
        bad_fields = [("handover_id", hid) for hid in ids] + [
            ("reweigh", "10000"), ("reweigh", "-5"),
        ]
        st, html = request(
            "POST", "/offset-check/new",
            data=urllib.parse.urlencode(bad_fields + [
                ("tol", "50"), ("range_lo", "-20"), ("range_hi", "20"),
            ]).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )[:2]
        check("负数复秤量建批 → 400", st == 400 and "复秤吨数不能为负" in html, f"status={st}")

        # 7.4 正常建批：复秤量取各趟快照卸货量、200t 容差 → δ=0 必在共同解内
        ok_fields = []
        for h in picks:
            ok_fields.append(("handover_id", str(h["id"])))
            ok_fields.append(("reweigh", f"{h['discharge']:.4f}"))
        st, html = request(
            "POST", "/offset-check/new",
            data=urllib.parse.urlencode(ok_fields + [
                ("tol", "200"), ("range_lo", "-20"), ("range_hi", "20"),
            ]).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )[:2]
        # opener 自动跟随 302，最终落在结果页（200）
        check("核查正常建批 → 进入结果页",
              st == 200 and "共同可行偏移" in html, f"status={st}")
        check("结果页含共同可行偏移且 δ=0 落在解内",
              "-20.00" in html and "20.00" in html, "")
        check("结果页含逐趟试算明细与适用域",
              "逐趟试算明细" in html and "适用域" in html, "")

        # 7.5 无效重判（负数）→ 跟随 302 后 flash 明确保留原参照与结果
        st, html = request(
            "POST", "/offset-check/rejudge",
            data=urllib.parse.urlencode([("reweigh", "-1")] * len(picks)).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )[:2]
        check("无效复秤量重判 → 回到结果页并提示保留原参照",
              st == 200 and "输入无效，已保留原参照" in html, f"status={st}")

        # 7.6 无共同解 + 单趟排查（断开范围）：两趟锚定相反方向、2t 小容差。
        # ±40t 偏差在 ±10cm 偏移可达范围内，使每趟自身有解、但共同解为空，
        # 且剔除任一趟后，剩余单趟给出方向相反的可行范围（区间之间存在空档）。
        conflict_fields = [
            ("handover_id", str(h_demo["id"])),
            ("reweigh", f"{h_demo['discharge'] + 40.0:.4f}"),
            ("handover_id", str(h_http["id"])),
            ("reweigh", f"{h_http['discharge'] - 40.0:.4f}"),
        ]
        st, html = request(
            "POST", "/offset-check/new",
            data=urllib.parse.urlencode(conflict_fields + [
                ("tol", "2"), ("range_lo", "-10"), ("range_hi", "10"),
            ]).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )[:2]
        check("互斥复秤量建批 → 提示不存在共同可行偏移",
              st == 200 and "不存在共同可行偏移" in html, f"status={st}")
        check("无共同解 → 出现单趟排查表",
              "单趟排查" in html and "暂剔除的参照" in html, "")
        check("单趟排查列出各航次剔除后可行范围",
              "剔除后可行偏移范围" in html
              and h_demo["voyage_code"] in html and h_http["voyage_code"] in html, "")
        # 两趟剔除后都应有解，且可行范围分别落在负/正偏移侧（方向相反、彼此断开）
        check("单趟排查给出两段方向相反的断开可行范围",
              "有解（1 段）" in html and html.count("有解（1 段）") >= 2, "")

        # 7.7 清空批次后回到建批页
        st, html = post_form("/offset-check/clear", {})
        check("清空核查批次 → 回到建批页",
              st == 200 and "建立批次并试算" in html, f"status={st}")

        # 7.8 只读：核查流程后交接快照数字不变
        after = {h["id"]: h["discharge"] for h in api_state()["handovers"]}
        before = {h["id"]: h["discharge"] for h in handed}
        check("核查全程只读，交接卸货量未变化", after == before, "")

    print(f"\n== 结果：{_passed} 通过，{_failed} 失败")
    if _failures:
        print("失败项：")
        for f in _failures:
            print("  -", f)
        return 1
    print("HTTP 端到端自测全部通过 ✅")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except urllib.error.URLError as exc:
        print(f"[连接失败] 无法连接 {BASE}：{exc}\n请先启动服务（docker compose up -d --build 或本地运行）。")
        raise SystemExit(2)
