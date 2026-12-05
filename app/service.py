"""业务服务层：从 SQLite 装载试配上下文、按最新读数复核装车记录。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from . import fit


# ---------------------------------------------------------------------------
# 装载
# ---------------------------------------------------------------------------

def list_bikes(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM bikes ORDER BY id").fetchall()


def get_bike(conn: sqlite3.Connection, bike_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM bikes WHERE id=?", (bike_id,)).fetchone()


def load_params(conn: sqlite3.Connection, bike_id: int) -> fit.Params:
    row = conn.execute(
        "SELECT * FROM bike_params WHERE bike_id=?", (bike_id,)
    ).fetchone()
    if row is None:
        return fit.Params(tolerance=0.8, knob_min=-6.0, knob_max=6.0, current_x=0.0)
    return fit.Params(
        tolerance=row["tolerance_mm"],
        knob_min=row["knob_min_mm"],
        knob_max=row["knob_max_mm"],
        current_x=row["current_knob_mm"],
    )


def load_gears(conn: sqlite3.Connection, bike_id: int) -> list[fit.Gear]:
    rows = conn.execute(
        "SELECT gear_index, cog_pos_mm, cable_pull_mm FROM gear_specs "
        "WHERE bike_id=? ORDER BY gear_index",
        (bike_id,),
    ).fetchall()
    return [
        fit.Gear(
            index=r["gear_index"],
            cog_pos=float(r["cog_pos_mm"]),
            pull=float(r["cable_pull_mm"]),
        )
        for r in rows
    ]


def load_adapters(conn: sqlite3.Connection, bike_id: int) -> list[fit.Adapter]:
    rows = conn.execute(
        "SELECT id, name, ratio, is_current FROM adapters "
        "WHERE bike_id=? ORDER BY id",
        (bike_id,),
    ).fetchall()
    return [
        fit.Adapter(
            id=r["id"],
            name=r["name"],
            ratio=float(r["ratio"]),
            is_current=bool(r["is_current"]),
        )
        for r in rows
    ]


def latest_measurement_map(
    conn: sqlite3.Connection, bike_id: int
) -> dict[int, dict[int, float]]:
    """返回 ``{adapter_id: {gear_index: 最新实测位置 mm}}``（按最大 id 取最新）。"""
    rows = conn.execute(
        """
        SELECT m.adapter_id, m.gear_index, m.measured_pos_mm
        FROM measurements m
        JOIN (
            SELECT adapter_id, gear_index, MAX(id) AS max_id
            FROM measurements WHERE bike_id=?
            GROUP BY adapter_id, gear_index
        ) t ON m.id = t.max_id
        """,
        (bike_id,),
    ).fetchall()
    out: dict[int, dict[int, float]] = {}
    for r in rows:
        out.setdefault(r["adapter_id"], {})[r["gear_index"]] = float(
            r["measured_pos_mm"]
        )
    return out


def latest_measurement_rows(
    conn: sqlite3.Connection, bike_id: int, limit: int | None = 50
) -> list[sqlite3.Row]:
    sql = """
        SELECT m.*, a.name AS adapter_name
        FROM measurements m JOIN adapters a ON a.id = m.adapter_id
        WHERE m.bike_id=? ORDER BY m.id DESC
    """
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql, (bike_id,)).fetchall()


def list_installations(
    conn: sqlite3.Connection, bike_id: int, limit: int | None = 50
) -> list[sqlite3.Row]:
    sql = "SELECT * FROM installations WHERE bike_id=? ORDER BY id DESC"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql, (bike_id,)).fetchall()


def list_events(conn: sqlite3.Connection, bike_id: int, limit: int = 30) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM delivery_events WHERE bike_id=? ORDER BY id DESC LIMIT ?",
        (bike_id, limit),
    ).fetchall()


def list_original_records(conn: sqlite3.Connection, bike_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM original_records WHERE bike_id=? ORDER BY id",
        (bike_id,),
    ).fetchall()


def latest_delivery(conn: sqlite3.Connection, bike_id: int) -> sqlite3.Row | None:
    """该车最新一条装车记录决定当前交车状态。"""
    return conn.execute(
        "SELECT * FROM installations WHERE bike_id=? ORDER BY id DESC LIMIT 1",
        (bike_id,),
    ).fetchone()


# ---------------------------------------------------------------------------
# 试配上下文
# ---------------------------------------------------------------------------

def build_context(conn: sqlite3.Connection, bike_id: int) -> dict[str, Any]:
    bike = get_bike(conn, bike_id)
    params = load_params(conn, bike_id)
    gears = load_gears(conn, bike_id)
    adapters = load_adapters(conn, bike_id)
    meas_map = latest_measurement_map(conn, bike_id)

    reports = fit.evaluate_all(gears, adapters, params, meas_map)
    current_id = next((a.id for a in adapters if a.is_current), None)
    if current_id is None and adapters:
        current_id = adapters[0].id
    plan = fit.build_plan(reports, current_id, params.current_x, params)

    delivery = latest_delivery(conn, bike_id)
    return {
        "bike": bike,
        "bikes": list_bikes(conn),
        "params": params,
        "gears": gears,
        "adapters": adapters,
        "reports": reports,
        "plan": plan,
        "meas_map": meas_map,
        "latest_meas": latest_measurement_rows(conn, bike_id, limit=8),
        "delivery": delivery,
        "recent_installations": list_installations(conn, bike_id, limit=5),
        "original_records": list_original_records(conn, bike_id),
        "events": list_events(conn, bike_id),
    }


# ---------------------------------------------------------------------------
# 最新读数复核：已确认配置失准 -> 暂停交车
# ---------------------------------------------------------------------------

def reevaluate_bike(
    conn: sqlite3.Connection, bike_id: int
) -> list[dict[str, Any]]:
    """用当前最新齿片/拉线/参数与最新实测，复核所有 ``confirmed`` 装车记录。

    任一已确认配置在最新读数下不再满足每挡误差限，就把该记录置为
    ``paused`` 并写事件。返回本次被暂停的记录信息列表。
    """
    params = load_params(conn, bike_id)
    gears = load_gears(conn, bike_id)
    adapters = {a.id: a for a in load_adapters(conn, bike_id)}
    meas_map = latest_measurement_map(conn, bike_id)

    paused: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT * FROM installations WHERE bike_id=? AND status='confirmed' ORDER BY id",
        (bike_id,),
    ).fetchall()
    for inst in rows:
        adapter = adapters.get(inst["adapter_id"])
        if adapter is None:
            reason = f"装车记录 #{inst['id']} 引用的转接器已不存在，暂停交车以便核对。"
            ok = False
            violations: list[tuple[int, float]] = [(0, inst["knob_x_mm"])]
        else:
            ok, violations = fit.check_configuration(
                gears,
                adapter,
                params,
                meas_map.get(adapter.id, {}),
                float(inst["knob_x_mm"]),
            )
            reason = fit.format_violations(violations, params.tolerance)
        if not ok:
            conn.execute(
                """UPDATE installations
                   SET status='paused', pause_reason=?,
                       status_changed_at=datetime('now', 'localtime')
                   WHERE id=?""",
                (reason, inst["id"]),
            )
            conn.execute(
                """INSERT INTO delivery_events (bike_id, installation_id, event, detail)
                   VALUES (?, ?, 'paused', ?)""",
                (bike_id, inst["id"], f"最新读数复核失准：{reason}"),
            )
            paused.append(
                {
                    "installation_id": inst["id"],
                    "adapter_name": inst["adapter_name"],
                    "knob_x": inst["knob_x_mm"],
                    "reason": reason,
                }
            )
    conn.commit()
    return paused


def snapshot_for_confirmation(
    conn: sqlite3.Connection,
    bike_id: int,
    adapter: fit.Adapter,
    x_after: float,
    x_before: float,
) -> dict[str, Any]:
    """确认装车时生成的快照（以当时最新读数为准的完整计算结果）。"""
    params = load_params(conn, bike_id)
    gears = load_gears(conn, bike_id)
    meas_map = latest_measurement_map(conn, bike_id)
    report = fit.evaluate_adapter(adapter, gears, params, meas_map.get(adapter.id, {}))
    return {
        "kind": "installation-confirmation",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "reading_basis": "确认时刻数据库中的最新录入参数与最新补测读数",
        "params": {
            "tolerance_mm": params.tolerance,
            "knob_min_mm": params.knob_min,
            "knob_max_mm": params.knob_max,
            "current_knob_before_mm": x_before,
            "confirmed_knob_x_after_mm": x_after,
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
                "error_at_confirmed_x_mm": e.baseline + x_after - e.cog_pos,
            }
            for e in report.gears
        ],
    }


def parse_payload_json(row: sqlite3.Row) -> dict[str, Any]:
    try:
        return json.loads(row["payload_json"])
    except (TypeError, json.JSONDecodeError):
        return {}
