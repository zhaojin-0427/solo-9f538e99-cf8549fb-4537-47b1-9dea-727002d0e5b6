"""样车数据播种。

首次启动（bikes 表为空）时写入一套自洽的样车数据，让试配页打开即可用：

* 样车：旧车更换 7 速新手变；
* 7 个齿片位置（齿距约 5.2mm）与各挡累计拉线量（每挡 2.6mm）；
* 三个候选转接器倍率 2.00 / 1.85 / 2.10；
* 两条 AD-200 零位补测（带真实感的小偏差，仍在 ±0.8mm 容差内）；
* 一条师傅已确认的 AD-200 @ 旋钮 0mm 装车记录（合格、可交车）；
* 一条“原装车记录”（换手柄前存档，只读保留）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from . import fit

SAMPLE_BIKE_NAME = "样车 S-07｜旧车换 7 速新手变"

# 齿片轴向位置 mm（第 1 挡为基准 0，齿距 5.2mm）
SAMPLE_COG_POS = [0.0, 5.2, 10.4, 15.6, 20.8, 26.0, 31.2]
# 新手柄各挡累计拉线量 mm（每挡累计 2.6mm）
SAMPLE_PULL = [0.0, 2.6, 5.2, 7.8, 10.4, 13.0, 15.6]

SAMPLE_TOL = 0.8
SAMPLE_KNOB_MIN = -6.0
SAMPLE_KNOB_MAX = 6.0
SAMPLE_CURRENT_KNOB = 0.0

# (名称, 倍率, 是否当前在装, 备注)
SAMPLE_ADAPTERS = [
    ("AD-200 标准比", 2.00, 1, "倍率 2.00，理论上每挡 2.6×2.00=5.20mm，与齿距匹配"),
    ("AD-185 小倍率", 1.85, 0, "倍率 1.85，每挡后拨行程约 4.81mm，偏密"),
    ("AD-210 大倍率", 2.10, 0, "倍率 2.10，每挡后拨行程约 5.46mm，偏疏"),
]

# AD-200 在旋钮零位的两条补测：(挡位, 实测后拨位置 mm, 备注)
SAMPLE_MEASUREMENTS = [
    (2, 5.35, "样车补测：第 2 挡零位实测，较估值 +0.15mm"),
    (6, 25.80, "样车补测：第 6 挡零位实测，较估值 −0.20mm"),
]

ORIGINAL_RECORD = {
    "记录类型": "原装车记录（换手柄前存档，只读保留）",
    "车辆": "样车 S-07 旧车",
    "更换前手柄": "原车 7 速老款指拨（已拆除，数据留档）",
    "原车飞轮": "7 速，齿片中心距约 5.2mm",
    "原车各挡累计拉线量_mm": [0.0, 3.0, 6.0, 9.0, 12.0, 15.0, 18.0],
    "原车后拨/转接": "原车直装后拨，拉线传动比约 1.73",
    "存档时间": datetime.now().strftime("%Y-%m-%d %H:%M"),
    "说明": "本记录仅用于历史追溯，不参与新手柄试配计算；任何补测与确认都不会覆盖它。",
}


def seed_if_empty(conn: sqlite3.Connection) -> bool:
    """若库中没有车辆则写入样车数据；返回是否执行了播种。

    用 ``BEGIN IMMEDIATE`` 把“判空 + 播种”包成原子写事务，
    避免 gunicorn 多 worker / 多进程首次启动时重复播种。
    （连接已关闭隐式事务，显式 BEGIN/COMMIT 管理。）
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        owned_tx = True
    else:
        owned_tx = False
    count = conn.execute("SELECT COUNT(*) AS c FROM bikes").fetchone()["c"]
    if count:
        if owned_tx:
            conn.commit()
        return False
    try:
        _seed_sample(conn)
        if owned_tx:
            conn.commit()
    except Exception:
        if owned_tx:
            conn.rollback()
        raise
    return True


def _snapshot(report: fit.Report, params: fit.Params, x: float) -> dict:
    return {
        "kind": "installation-confirmation",
        "confirmed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "params": {
            "tolerance_mm": params.tolerance,
            "knob_min_mm": params.knob_min,
            "knob_max_mm": params.knob_max,
            "knob_x_mm": x,
            "x_before_mm": params.current_x,
        },
        "interval": {
            "raw_low_mm": report.raw_low,
            "raw_high_mm": report.raw_high,
            "win_low_mm": report.win_low,
            "win_high_mm": report.win_high,
            "recommended_x_mm": report.x_rec,
            "worst_error_at_recommended_mm": report.worst_at_rec,
        },
        "gears": [
            {
                "gear_index": e.index,
                "cog_pos_mm": e.cog_pos,
                "cable_pull_mm": e.pull,
                "model_baseline_mm": e.model_baseline,
                "measured_mm": e.measured,
                "baseline_mm": e.baseline,
                "source": e.source,
                "required_x_mm": e.required_x,
                "error_at_confirmed_x_mm": e.baseline + x - e.cog_pos,
            }
            for e in report.gears
        ],
    }


def _seed_sample(conn: sqlite3.Connection) -> None:
    cur = conn.execute(
        "INSERT INTO bikes (name, note) VALUES (?, ?)",
        (SAMPLE_BIKE_NAME, "内置样车：用于演示试配、补测替换、暂停交车与重新确认流程"),
    )
    bike_id = cur.lastrowid

    # 试配数据版本从 v1 开始；任何补测/参数保存都会在同一写事务内 +1
    conn.execute(
        "INSERT INTO bike_data_versions (bike_id, data_version) VALUES (?, 1)",
        (bike_id,),
    )

    conn.execute(
        """INSERT INTO bike_params
           (bike_id, tolerance_mm, knob_min_mm, knob_max_mm, current_knob_mm)
           VALUES (?, ?, ?, ?, ?)""",
        (bike_id, SAMPLE_TOL, SAMPLE_KNOB_MIN, SAMPLE_KNOB_MAX, SAMPLE_CURRENT_KNOB),
    )

    gears = []
    for i, (cog, pull) in enumerate(zip(SAMPLE_COG_POS, SAMPLE_PULL), start=1):
        conn.execute(
            "INSERT INTO gear_specs (bike_id, gear_index, cog_pos_mm, cable_pull_mm)"
            " VALUES (?, ?, ?, ?)",
            (bike_id, i, cog, pull),
        )
        gears.append(fit.Gear(i, cog, pull))

    adapter_ids: dict[str, int] = {}
    for name, ratio, is_current, note in SAMPLE_ADAPTERS:
        cur = conn.execute(
            "INSERT INTO adapters (bike_id, name, ratio, is_current, note)"
            " VALUES (?, ?, ?, ?, ?)",
            (bike_id, name, ratio, is_current, note),
        )
        adapter_ids[name] = cur.lastrowid

    ad200_id = adapter_ids["AD-200 标准比"]
    measured_map: dict[int, float] = {}
    for gear_idx, pos, note in SAMPLE_MEASUREMENTS:
        conn.execute(
            """INSERT INTO measurements
               (bike_id, adapter_id, gear_index, measured_pos_mm, note)
               VALUES (?, ?, ?, ?, ?)""",
            (bike_id, ad200_id, gear_idx, pos, note),
        )
        measured_map[gear_idx] = pos

    conn.execute(
        "INSERT INTO original_records (bike_id, title, payload_json, note)"
        " VALUES (?, ?, ?, ?)",
        (
            bike_id,
            "原装车记录：换新手变前的原车配置",
            json.dumps(ORIGINAL_RECORD, ensure_ascii=False, indent=2),
            "历史存档，只读保留",
        ),
    )

    params = fit.Params(
        tolerance=SAMPLE_TOL,
        knob_min=SAMPLE_KNOB_MIN,
        knob_max=SAMPLE_KNOB_MAX,
        current_x=SAMPLE_CURRENT_KNOB,
    )
    ad200 = fit.Adapter(ad200_id, "AD-200 标准比", 2.00, True)
    report = fit.evaluate_adapter(ad200, gears, params, measured_map)
    confirmed_x = 0.0  # 样车初始确认时旋钮在零位
    ok, violations = fit.check_configuration(
        gears, ad200, params, measured_map, confirmed_x
    )
    assert ok, f"样车播种配置应合格，但出现超限：{violations}"

    snapshot = _snapshot(report, params, confirmed_x)
    cur = conn.execute(
        """INSERT INTO installations
           (bike_id, adapter_id, adapter_name, ratio, x_before_mm, knob_x_mm,
            tolerance_mm, knob_min_mm, knob_max_mm, switch_adapter,
            snapshot_json, status, confirmed_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', '修车师傅')""",
        (
            bike_id,
            ad200_id,
            ad200.name,
            ad200.ratio,
            SAMPLE_CURRENT_KNOB,
            confirmed_x,
            SAMPLE_TOL,
            SAMPLE_KNOB_MIN,
            SAMPLE_KNOB_MAX,
            0,
            json.dumps(snapshot, ensure_ascii=False),
        ),
    )
    inst_id = cur.lastrowid
    conn.execute(
        """INSERT INTO delivery_events (bike_id, installation_id, event, detail)
           VALUES (?, ?, 'confirmed', ?)""",
        (
            bike_id,
            inst_id,
            "样车初始化：师傅确认 AD-200 标准比 @ 旋钮横移 0.00mm，"
            "全部 7 挡误差不超过 ±0.80mm（含 2 条零位实测替换），准予交车。",
        ),
    )
