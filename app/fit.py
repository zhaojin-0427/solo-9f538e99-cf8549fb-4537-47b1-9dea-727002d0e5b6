"""拉线转接器试配的核心计算（纯函数，不依赖 Flask / SQLite）。

坐标与符号约定（所有位移均为毫米 mm）：

* 挡位按录入顺序编号 ``1..N``；``cog_pos[i]`` 是第 i 挡齿片（飞轮片）
  沿花鼓轴向的目标位置，即后拨导轮需要对准的位置。
* ``pull[i]`` 是变速手柄在第 i 挡的**累计拉线量**（相对第 1 挡零位）。
* 转接器位移倍率为 ``r`` 时，旋钮零位下估算的后拨位置为
  ``b_i = r * pull[i]``。
* 若补录了某转接器在**旋钮零位**测得的第 i 挡后拨位置 ``m_i``，
  则该挡直接用 ``b_i = m_i`` 替换倍率估算（“实测替换估值”）。
* 旋钮横移量 ``x`` 对所有挡叠加同一个平移：
  ``y_i(x) = b_i + x``。
* 第 i 挡误差 ``e_i(x) = y_i(x) - cog_pos[i]``，合格条件
  ``|e_i(x)| <= tolerance``。

由此，每挡各自要求的旋钮横移为 ``q_i = cog_pos[i] - b_i``，
即 ``|x - q_i| <= tol``；所有挡公共可行区间是各挡区间的交集，
再与旋钮物理调节范围取交。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping, Sequence

# 浮点比较容差（mm）
EPS = 1e-7


@dataclass(frozen=True)
class Gear:
    """一挡的录入数据。"""

    index: int
    cog_pos: float
    pull: float


@dataclass(frozen=True)
class Adapter:
    """一个候选拉线转接器。"""

    id: int | None
    name: str
    ratio: float
    is_current: bool = False


@dataclass(frozen=True)
class Params:
    """全局试配参数。"""

    tolerance: float
    knob_min: float
    knob_max: float
    current_x: float = 0.0


@dataclass
class GearEval:
    """单挡在某个转接器下的估算/实测与误差几何量。"""

    index: int
    cog_pos: float
    pull: float
    model_baseline: float
    measured: float | None
    baseline: float
    source: str  # "measured" | "model"
    required_x: float  # q_i：该挡恰好对准所需的旋钮横移


@dataclass
class Report:
    """单个转接器的完整区间分析结果。"""

    adapter: Adapter
    gears: list[GearEval]
    q_min: float
    q_max: float
    spread: float
    raw_low: float
    raw_high: float
    raw_feasible: bool
    win_low: float
    win_high: float
    feasible: bool
    x_opt: float  # 最小化最大绝对误差的横移（q 区间中点）
    x_rec: float | None  # 落在旋钮范围内可行区间上的推荐值
    worst_at_rec: float | None  # 推荐设置下的最大各挡误差


@dataclass
class Plan:
    """一套可执行的调整建议。"""

    feasible: bool
    switch_adapter: bool
    chosen: Report | None
    x_before: float
    x_after: float | None
    delta: float | None
    worst_error: float | None
    reason: str
    candidates: list[Report] = field(default_factory=list)


def gear_evaluations(
    gears: Sequence[Gear],
    ratio: float,
    measured: Mapping[int, float] | None = None,
) -> list[GearEval]:
    """计算各挡零位基线：有实测用实测，否则用倍率估算。"""
    measured = measured or {}
    result: list[GearEval] = []
    for gear in gears:
        model_baseline = ratio * gear.pull
        m = measured.get(gear.index)
        if m is not None:
            baseline = float(m)
            source = "measured"
        else:
            baseline = model_baseline
            source = "model"
        result.append(
            GearEval(
                index=gear.index,
                cog_pos=float(gear.cog_pos),
                pull=float(gear.pull),
                model_baseline=float(model_baseline),
                measured=float(m) if m is not None else None,
                baseline=float(baseline),
                source=source,
                required_x=float(gear.cog_pos - baseline),
            )
        )
    return result


def evaluate_adapter(
    adapter: Adapter,
    gears: Sequence[Gear],
    params: Params,
    measured: Mapping[int, float] | None = None,
) -> Report:
    """求一个转接器能让所有挡同时不超差的旋钮横移区间。"""
    evals = gear_evaluations(gears, adapter.ratio, measured)
    qs = [e.required_x for e in evals]
    q_min, q_max = min(qs), max(qs)
    spread = q_max - q_min

    tol = params.tolerance
    # 不加旋钮范围时的交集：max(q_i - tol) .. min(q_i + tol)
    raw_low = q_max - tol
    raw_high = q_min + tol
    raw_feasible = raw_low <= raw_high + EPS

    # 与旋钮调节范围取交（实际可拧到的横移区间）
    win_low = max(raw_low, params.knob_min)
    win_high = min(raw_high, params.knob_max)
    feasible = win_low <= win_high + EPS

    x_opt = (q_max + q_min) / 2.0
    x_rec: float | None = None
    worst_at_rec: float | None = None
    if feasible:
        # 离 minimax 点最近的可行点（被旋钮范围截断时也给出可落地值）
        x_rec = min(max(x_opt, win_low), win_high)
        worst_at_rec = max(
            abs(e.baseline + x_rec - e.cog_pos) for e in evals
        )

    return Report(
        adapter=adapter,
        gears=evals,
        q_min=q_min,
        q_max=q_max,
        spread=spread,
        raw_low=raw_low,
        raw_high=raw_high,
        raw_feasible=raw_feasible,
        win_low=win_low,
        win_high=win_high,
        feasible=feasible,
        x_opt=x_opt,
        x_rec=x_rec,
        worst_at_rec=worst_at_rec,
    )


def evaluate_all(
    gears: Sequence[Gear],
    adapters: Sequence[Adapter],
    params: Params,
    measurements: Mapping[int, Mapping[int, float]] | None = None,
) -> list[Report]:
    """对每个转接器分别做区间分析。``measurements`` 按 adapter_id 索引。"""
    measurements = measurements or {}
    reports = []
    for adapter in adapters:
        reports.append(
            evaluate_adapter(
                adapter,
                gears,
                params,
                measurements.get(adapter.id) if adapter.id is not None else None,
            )
        )
    return reports


def check_configuration(
    gears: Sequence[Gear],
    adapter: Adapter,
    params: Params,
    measured: Mapping[int, float] | None,
    knob_x: float,
) -> tuple[bool, list[tuple[int, float]]]:
    """校验某个已确认/拟确认配置在最新读数下是否每挡都不超限。

    返回 ``(是否合格, [(挡位, 误差 mm), ...])``，误差为
    ``后拨位置 - 齿片位置``（正=偏 + 方向）。
    """
    if not (params.knob_min - EPS <= knob_x <= params.knob_max + EPS):
        return False, [(0, knob_x)]  # 0 号表示旋钮设置本身越界
    evals = gear_evaluations(gears, adapter.ratio, measured)
    violations: list[tuple[int, float]] = []
    for e in evals:
        err = e.baseline + knob_x - e.cog_pos
        if abs(err) > params.tolerance + EPS:
            violations.append((e.index, err))
    return not violations, violations


def build_plan(
    reports: Sequence[Report],
    current_adapter_id: int | None,
    current_x: float,
    params: Params | None = None,
) -> Plan:
    """在所有可行转接器中给出一套调整建议。

    规则：
    1. 当前车上安装的转接器若存在可行区间 -> 不换件，只调旋钮；
    2. 否则在可行转接器中选对齐质量最好（推荐点最大误差最小，
       并列时离当前旋钮位置最近）的一个 -> 建议换转接器；
    3. 没有任何可行方案 -> 返回不可行并附原因。
    """
    feasible = [r for r in reports if r.feasible]
    current = next(
        (r for r in reports if r.adapter.id == current_adapter_id), None
    )

    if current is not None and current.feasible and current.x_rec is not None:
        return Plan(
            feasible=True,
            switch_adapter=False,
            chosen=current,
            x_before=current_x,
            x_after=current.x_rec,
            delta=current.x_rec - current_x,
            worst_error=current.worst_at_rec,
            reason="当前转接器存在公共可行横移区间，无需更换转接器，只需调整旋钮。",
            candidates=list(reports),
        )

    if feasible:
        chosen = sorted(
            feasible,
            key=lambda r: (
                r.worst_at_rec if r.worst_at_rec is not None else 1e9,
                abs((r.x_rec or 0.0) - current_x),
            ),
        )[0]
        assert chosen.x_rec is not None
        if current is not None and not current.feasible:
            reason = (
                f"当前转接器「{current.adapter.name}」在旋钮调节范围内"
                "无法让全部挡位同时达标，建议更换为可行转接器。"
            )
        else:
            reason = "当前未指定可用的在装转接器，从候选中选择对齐质量最好的方案。"
        return Plan(
            feasible=True,
            switch_adapter=True,
            chosen=chosen,
            x_before=current_x,
            x_after=chosen.x_rec,
            delta=chosen.x_rec - current_x,
            worst_error=chosen.worst_at_rec,
            reason=reason,
            candidates=list(reports),
        )

    # 无可⾏方案：给出诊断线索
    if not reports:
        reason = "尚未录入任何转接器倍率。"
    else:
        tol = params.tolerance if params is not None else None
        kmin = params.knob_min if params is not None else None
        kmax = params.knob_max if params is not None else None
        details = []
        for r in reports:
            if not r.raw_feasible:
                tol_txt = f"{2 * tol:.2f}mm" if tol is not None else "2×容许误差"
                details.append(
                    f"「{r.adapter.name}」各挡所需横移极差 {r.spread:.2f}mm "
                    f"> {tol_txt}（倍率不匹配）"
                )
            else:
                range_txt = (
                    f"[{kmin:.2f}, {kmax:.2f}]mm"
                    if kmin is not None and kmax is not None
                    else "旋钮范围"
                )
                details.append(
                    f"「{r.adapter.name}」理论区间 "
                    f"[{r.raw_low:.2f}, {r.raw_high:.2f}]mm 与旋钮范围 "
                    f"{range_txt} 无交集（旋钮行程不足）"
                )
        reason = "没有任何转接器能在旋钮范围内让全部挡位误差不超限：" + "；".join(details) + "。"
    return Plan(
        feasible=False,
        switch_adapter=False,
        chosen=None,
        x_before=current_x,
        x_after=None,
        delta=None,
        worst_error=None,
        reason=reason,
        candidates=list(reports),
    )


def format_violations(violations: Sequence[tuple[int, float]], tol: float) -> str:
    """把超限列表格式化成中文原因。"""
    if not violations:
        return "全部挡位合格"
    parts = []
    for idx, err in violations:
        if idx == 0:
            parts.append(f"旋钮横移 {err:.2f}mm 超出调节范围")
        else:
            direction = "偏 + 方向" if err > 0 else "偏 − 方向"
            parts.append(f"第 {idx} 挡误差 {err:+.2f}mm（{direction}，限 ±{tol:.2f}mm）")
    return "；".join(parts)
