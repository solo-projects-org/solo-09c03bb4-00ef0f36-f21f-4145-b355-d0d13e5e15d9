"""共用吃水零点偏移核查（只读交接快照，不写任何业务表）。

背景：计量员发现水尺计重与独立复秤对不上，想验证“同一条船各航次共用一个
吃水零点偏移 δ（厘米）”能否解释差异。把同一个 δ 同时加到每趟交接快照的
卸前、卸后吃水上，按各快照**自己的表版、实测密度与非货物总重**重算卸货量：

    d'_phase = d_phase + δ          （δ 内部以米计算，页面输入为厘米）
    D0(d')   = 表内线性插值（不做外推；任一舷吃水越界则该 δ 对本趟不适用）
    D(d')    = D0(d') × ρm / ρ0
    Q_i(δ)   = (D(d'_前) − W_前) − (D(d'_后) − W_后)     # 试算卸货量（吨）

要求 |Q_i(δ) − 复秤吨数_i| ≤ 共用吨数容差。

Q_i(δ) 是分段线性函数，分界点来自表内相邻吃水点（断点）与每趟自身的表界
端点。本模块把所有分界点并成一张全局网格：每个网格单元内所有 Q_i 都是线性
的，容差不等式 |a·δ+b − r| ≤ t 在单元内退化为线性区间求解；网格顶点逐一
判定。这样可精确保留“单点解、区间解以及它们之间的空档”，不做任何采样近似。

本模块只通过 SELECT 读取 handovers / table_versions / table_rows / voyages，
不修改数据库任何内容；批次输入与复秤参照保存在 Flask 会话中。
"""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from . import core

# 米，端点/空档判定容差：仅用于消除十进制浮点误差，不改变业务口径
EPS = 1e-9
# 偏移范围（厘米）的合理上限，防止异常输入造成过大网格
MAX_RANGE_CM = 1000.0
# 单批最多选择的已交接航次数
MAX_VOYAGES = 50
MIN_VOYAGES = 2


class OffsetCheckError(core.MetroError):
    """核查输入/流程错误。"""


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class VoyageCheck:
    """一趟交接航次在本批次中的固定参照（全部来自交接快照）。"""
    handover_id: int
    voyage_id: int
    voyage_code: str
    ship_name: str
    version_no: str
    table_id: int
    density_cal: float
    rows: list[tuple[float, float]]
    pre_draft: float
    post_draft: float
    pre_density: float
    post_density: float
    pre_non_cargo: float
    post_non_cargo: float
    snapshot_discharge: float
    reweigh: float
    # 运行结果
    domain: tuple[float, float] = (0.0, 0.0)
    own_ranges: list[list[float]] = field(default_factory=list)
    own_feasible: bool = False
    range_error: str | None = None


# ---------------------------------------------------------------------------
# 输入校验
# ---------------------------------------------------------------------------
def parse_cm(value: Any, label: str) -> float:
    """解析厘米输入（有限数即可，允许负值——零点偏移可正可负）。"""
    num = core.parse_float(value, label)
    if abs(num) > MAX_RANGE_CM + 1e-6:
        raise OffsetCheckError(f"{label}超出允许范围（±{MAX_RANGE_CM:g} 厘米）")
    return num


def parse_tolerance(value: Any) -> float:
    """吨数容差：有限且非负。"""
    num = core.parse_float(value, "共用吨数容差(吨)")
    if num < 0:
        raise OffsetCheckError("共用吨数容差不能为负数")
    return num


def parse_reweigh(value: Any, voyage_code: str) -> float:
    """复秤吨数：必须为有限且非负的数字。"""
    num = core.parse_float(value, f"航次 {voyage_code} 的复秤吨数")
    if num < 0:
        raise OffsetCheckError(f"航次 {voyage_code} 的复秤吨数不能为负数")
    return num


def validate_range(lo_cm: float, hi_cm: float) -> tuple[float, float]:
    if hi_cm <= lo_cm:
        raise OffsetCheckError("待查偏移范围的上限必须大于下限")
    return lo_cm / 100.0, hi_cm / 100.0


# ---------------------------------------------------------------------------
# 快照装载（只读）
# ---------------------------------------------------------------------------
def load_check_voyage(
    conn: sqlite3.Connection, handover_id: int, reweigh: float
) -> VoyageCheck:
    """从交接快照装载一趟核查参照；表行按快照锁定的 table_id 读取。"""
    h = conn.execute(
        """
        SELECT h.*, v.voyage_code, v.ship_name
        FROM handovers h JOIN voyages v ON v.id = h.voyage_id
        WHERE h.id = ?
        """,
        (handover_id,),
    ).fetchone()
    if h is None:
        raise OffsetCheckError(f"交接记录 #{handover_id} 不存在，无法纳入核查")
    table = core.get_table(conn, h["table_id"])
    if table is None:
        raise OffsetCheckError(
            f"航次 {h['voyage_code']} 快照引用的表版 #{h['table_id']} 已不存在，无法复核"
        )
    rows = core.table_rows(conn, table["id"])
    if len(rows) < 2:
        raise OffsetCheckError(f"表版 {table['version_no']} 数据行不足，无法插值复核")
    return VoyageCheck(
        handover_id=h["id"],
        voyage_id=h["voyage_id"],
        voyage_code=h["voyage_code"],
        ship_name=h["ship_name"],
        version_no=h["version_no"],
        table_id=table["id"],
        density_cal=table["density_cal"],
        rows=rows,
        pre_draft=float(h["pre_draft"]),
        post_draft=float(h["post_draft"]),
        pre_density=float(h["pre_density"]),
        post_density=float(h["post_density"]),
        pre_non_cargo=float(h["pre_non_cargo"]),
        post_non_cargo=float(h["post_non_cargo"]),
        snapshot_discharge=float(h["discharge"]),
        reweigh=float(reweigh),
    )


def applicable_domain(vc: VoyageCheck) -> tuple[float, float]:
    """该趟两舷吃水都不越界的 δ 闭区间（米）：表界减去原始吃水后取交集。"""
    d_min, d_max = vc.rows[0][0], vc.rows[-1][0]
    lo = max(d_min - vc.pre_draft, d_min - vc.post_draft)
    hi = min(d_max - vc.pre_draft, d_max - vc.post_draft)
    if hi < lo - EPS:
        # 理论上不会出现（快照本身可算，δ=0 必在域内），防御性处理
        raise OffsetCheckError(
            f"航次 {vc.voyage_code} 的两舷吃水无法同时落在表界内，本趟无适用偏移"
        )
    return lo, hi


def trial_discharge(vc: VoyageCheck, delta_m: float) -> float:
    """在偏移 δ（米）下按快照表版/密度/非货物重重算卸货量；越界抛 CalcError。"""
    pre = core.compute_reading(
        vc.rows, vc.density_cal,
        vc.pre_draft + delta_m, vc.pre_density, vc.pre_non_cargo,
    )
    post = core.compute_reading(
        vc.rows, vc.density_cal,
        vc.post_draft + delta_m, vc.post_density, vc.post_non_cargo,
    )
    return pre["cargo_weight"] - post["cargo_weight"]


# ---------------------------------------------------------------------------
# 网格与分段线性求解
# ---------------------------------------------------------------------------
def build_grid(
    voyages: list[VoyageCheck], search_lo: float, search_hi: float
) -> list[float]:
    """构造全局网格点（米，升序去重）：

    - 待查范围端点；
    - 每趟适用域端点（越界/不越界的分界）；
    - 每趟表内相邻吃水点平移到 δ 轴的位置（Q_i 的斜率分界）。
    """
    pts: set[float] = {search_lo, search_hi}
    for vc in voyages:
        d_lo, d_hi = applicable_domain(vc)
        vc.domain = (d_lo, d_hi)
        pts.add(d_lo)
        pts.add(d_hi)
        for draft, _disp in vc.rows:
            pts.add(draft - vc.pre_draft)
            pts.add(draft - vc.post_draft)
    grid = sorted(p for p in pts if search_lo - EPS <= p <= search_hi + EPS)
    # 夹住范围并去重（浮点近似）。注意只能整体丢弃范围外的点，
    # 不能把它们夹到端点，否则不同的点会被错误合并、抹平折点。
    clipped: list[float] = []
    for p in grid:
        if p < search_lo:
            p = search_lo
        elif p > search_hi:
            p = search_hi
        if not clipped or abs(p - clipped[-1]) > EPS:
            clipped.append(p)
    return clipped


def _linear_roots(
    a: float, b: float, lo: float, hi: float,
    cell_lo: float, cell_hi: float,
) -> list[list[float]]:
    """在单个网格单元 [cell_lo, cell_hi] 内求解 lo ≤ a·x + b ≤ hi。

    a 为 Q 在单元内的斜率（吨/米），b 为截距，x 为真实偏移 δ（米）。
    返回闭区间列表；空列表占位 [] 表示整个单元都满足（常量情形）。
    """
    if abs(a) < 1e-12:
        if lo - EPS <= b <= hi + EPS:
            return [[]]  # 整个单元满足，[] 占位为“开单元”，端点另行处理
        return []
    x1 = (lo - b) / a
    x2 = (hi - b) / a
    xl, xr = min(x1, x2), max(x1, x2)
    if xr < cell_lo - EPS or xl > cell_hi + EPS:
        return []
    return [[max(cell_lo, xl), min(cell_hi, xr)]]


def merge_intervals(intervals: list[list[float]]) -> list[list[float]]:
    """合并相交/相接的闭区间；保留真正的空档与单点。

    入参/出参均为 [lo, hi]（米）；lo == hi 表示单点。
    两个区间仅当 lo 间距大于 EPS 时才视为存在空档，不做合并。
    """
    if not intervals:
        return []
    ordered = sorted(([float(a), float(b)] for a, b in intervals), key=lambda x: x[0])
    out: list[list[float]] = [ordered[0]]
    for lo, hi in ordered[1:]:
        last_lo, last_hi = out[-1]
        if lo <= last_hi + EPS:
            if hi > last_hi:
                out[-1][1] = hi
        else:
            out.append([lo, hi])
    # 区间长度被浮点误差压没的，归一为单点
    for item in out:
        if abs(item[1] - item[0]) <= EPS:
            item[0] = item[1] = round(item[0], 10)
    return out


def intersect_intervals(
    a: list[list[float]], b: list[list[float]]
) -> list[list[float]]:
    """两个闭区间集合（均已排序、互不重叠）的交集，保留空档与单点。"""
    out: list[list[float]] = []
    i = j = 0
    while i < len(a) and j < len(b):
        lo = max(a[i][0], b[j][0])
        hi = min(a[i][1], b[j][1])
        if lo <= hi + EPS:
            lo = min(lo, hi)
            if abs(hi - lo) <= EPS:
                out.append([hi, hi])
            else:
                out.append([lo, hi])
        if a[i][1] < b[j][1] - EPS:
            i += 1
        elif b[j][1] < a[i][1] - EPS:
            j += 1
        else:
            i += 1
            j += 1
    return merge_intervals(out)


def voyage_feasible_ranges(
    vc: VoyageCheck, grid: list[float], tol: float
) -> list[list[float]]:
    """计算单趟在全局网格上的可行 δ 闭区间集合（米）。"""
    d_lo, d_hi = vc.domain
    r = vc.reweigh
    found: list[list[float]] = []

    for idx, gx in enumerate(grid):
        # ---- 顶点：必须在适用域内，直接试算 ----
        if d_lo - EPS <= gx <= d_hi + EPS:
            gx_c = min(max(gx, d_lo), d_hi)
            try:
                q = trial_discharge(vc, gx_c)
            except core.CalcError:
                q = None
            if q is not None and abs(q - r) <= tol + 1e-7:
                found.append([gx_c, gx_c])

        # ---- 单元内部：(gx, gx+1) ----
        if idx + 1 >= len(grid):
            continue
        gx2 = grid[idx + 1]
        if gx2 - gx <= EPS:
            continue
        # 单元与适用域的交集（端点处 Q 连续，内部不会跨越表界）
        cell_lo = max(gx, d_lo)
        cell_hi = min(gx2, d_hi)
        if cell_hi <= cell_lo + EPS:
            continue
        # 单元内 Q 线性：用两端点函数值反推斜率与截距
        try:
            q_left = trial_discharge(vc, cell_lo)
            q_right = trial_discharge(vc, cell_hi)
        except core.CalcError as exc:  # 防御：理论上域内不会越界
            vc.range_error = str(exc)
            continue
        slope = (q_right - q_left) / (cell_hi - cell_lo)
        intercept = q_left - slope * cell_lo
        for part in _linear_roots(
            slope, intercept, r - tol, r + tol, cell_lo, cell_hi
        ):
            if not part:  # 整段满足（常量情形）
                found.append([cell_lo, cell_hi])
            else:
                lo_d, hi_d = part
                # 开单元端点已在顶点步骤单独判定
                if hi_d - lo_d <= EPS:
                    found.append([lo_d, lo_d])
                else:
                    found.append([lo_d, hi_d])
    return merge_intervals(found)


# ---------------------------------------------------------------------------
# 批次核查主流程
# ---------------------------------------------------------------------------
def run_check(
    voyages: list[VoyageCheck],
    tol: float,
    search_lo_m: float,
    search_hi_m: float,
) -> dict[str, Any]:
    """对整批航次执行偏移核查。

    返回：
      common_ranges   全部航次都满足的 δ 闭区间集合（米；含单点，保留空档）
      per_voyage      每趟的适用域、自身可行区间、δ=0 试算量等明细
      drop_ones       无共同解时，逐趟去掉该趟复秤参照后的可行范围
    """
    if not (MIN_VOYAGES <= len(voyages) <= MAX_VOYAGES):
        raise OffsetCheckError(
            f"每批需选择 {MIN_VOYAGES}～{MAX_VOYAGES} 个已交接航次"
        )
    grid = build_grid(voyages, search_lo_m, search_hi_m)

    per_voyage: list[dict[str, Any]] = []
    common: list[list[float]] | None = None
    for vc in voyages:
        ranges = voyage_feasible_ranges(vc, grid, tol)
        vc.own_ranges = ranges
        vc.own_feasible = bool(ranges)
        q0 = None
        try:
            q0 = trial_discharge(vc, 0.0)
        except core.CalcError:
            q0 = None
        per_voyage.append({
            "handover_id": vc.handover_id,
            "voyage_id": vc.voyage_id,
            "voyage_code": vc.voyage_code,
            "ship_name": vc.ship_name,
            "version_no": vc.version_no,
            "reweigh": vc.reweigh,
            "snapshot_discharge": vc.snapshot_discharge,
            "q_at_zero": q0,
            "gap_at_zero": (None if q0 is None else q0 - vc.reweigh),
            "domain": vc.domain,
            "own_ranges": ranges,
            "own_feasible": vc.own_feasible,
            "range_error": vc.range_error,
        })
        common = ranges if common is None else intersect_intervals(common, ranges)

    common = merge_intervals(common or [])

    drop_ones: list[dict[str, Any]] = []
    if not common:
        # 无共同解：逐趟剔除一个复秤参照后重判交集
        for skip in voyages:
            sub: list[list[float]] | None = None
            members: list[str] = []
            for vc in voyages:
                if vc.handover_id == skip.handover_id:
                    continue
                members.append(vc.voyage_code)
                sub = vc.own_ranges if sub is None else intersect_intervals(sub, vc.own_ranges)
            sub = merge_intervals(sub or [])
            drop_ones.append({
                "handover_id": skip.handover_id,
                "voyage_code": skip.voyage_code,
                "ship_name": skip.ship_name,
                "version_no": skip.version_no,
                "reweigh": skip.reweigh,
                "ranges": sub,
                "feasible": bool(sub),
                "remaining_members": members,
            })

    return {
        "tol": tol,
        "search_range_m": (search_lo_m, search_hi_m),
        "grid_size": len(grid),
        "common_ranges": common,
        "has_common_solution": bool(common),
        "per_voyage": per_voyage,
        "drop_ones": drop_ones,
    }


# ---------------------------------------------------------------------------
# 展示辅助
# ---------------------------------------------------------------------------
def cm(value_m: float) -> float:
    """米 → 厘米（数值，页面再做四舍五入展示）。"""
    return value_m * 100.0


def describe_ranges_cm(ranges: list[list[float]], digits: int = 2) -> list[dict[str, float | bool]]:
    """把米制闭区间集合转成厘米展示结构，并标注单点。"""
    out: list[dict[str, float | bool]] = []
    for lo_m, hi_m in ranges:
        is_point = abs(hi_m - lo_m) <= EPS
        lo_cm = round(cm(lo_m), digits)
        hi_cm = round(cm(hi_m), digits)
        if is_point:
            hi_cm = lo_cm
        out.append({
            "lo": lo_cm,
            "hi": hi_cm,
            "point": is_point or lo_cm == hi_cm,
        })
    return out
