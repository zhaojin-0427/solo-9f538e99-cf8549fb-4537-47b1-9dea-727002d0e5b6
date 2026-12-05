"""业务服务层：从 SQLite 装载试配上下文、按最新读数复核装车记录。

本层所有写操作都设计为在调用方开启的 :func:`app.db.write_tx` 写事务内
执行（不自行 commit），从而保证“新读数/新参数 → 复核 → 交车状态 →
逐挡快照 → 流转事件 → 数据版本号”在同一事务里一起生效。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from . import fit


# ---------------------------------------------------------------------------
# 并发时序钩子（生产为空操作；测试可 monkeypatch 以确定性地制造交叠）
# ---------------------------------------------------------------------------

class _Hooks:
    """测试钩子：默认全部空操作，业务代码在关键事务位置调用。

    * ``on_measurement_inserted``：补测行已写入写事务、复核开始之前；
    * ``on_confirm_txn_entered``：确认写事务已拿到车辆行锁、复验之前。
    """

    def on_measurement_inserted(self, conn: sqlite3.Connection, bike_id: int) -> None:
        return None

    def on_confirm_txn_entered(self, conn: sqlite3.Connection, bike_id: int) -> None:
        return None


HOOKS = _Hooks()


# ---------------------------------------------------------------------------
# 装载
# ---------------------------------------------------------------------------

def list_bikes(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM bikes ORDER BY id").fetchall()


def get_bike(conn: sqlite3.Connection, bike_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM bikes WHERE id=?", (bike_id,)).fetchone()


def get_data_version(conn: sqlite3.Connection, bike_id: int) -> int:
    """返回车辆当前试配数据版本（无记录时按 1 处理并补行）。"""
    row = conn.execute(
        "SELECT data_version FROM bike_data_versions WHERE bike_id=?",
        (bike_id,),
    ).fetchone()
    if row is not None:
        return int(row["data_version"])
    conn.execute(
        "INSERT OR IGNORE INTO bike_data_versions (bike_id, data_version) VALUES (?, 1)",
        (bike_id,),
    )
    return 1


def bump_data_version(conn: sqlite3.Connection, bike_id: int) -> int:
    """试配数据发生变化时把版本号 +1（须在写事务内调用），返回新版本。"""
    conn.execute(
        """INSERT INTO bike_data_versions (bike_id, data_version) VALUES (?, 1)
           ON CONFLICT(bike_id) DO UPDATE SET
             data_version = bike_data_versions.data_version + 1""",
        (bike_id,),
    )
    return int(
        conn.execute(
            "SELECT data_version FROM bike_data_versions WHERE bike_id=?",
            (bike_id,),
        ).fetchone()["data_version"]
    )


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
# 试配上下文（一致快照：调用方应在 db.snapshot_read 内调用）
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
        "data_version": get_data_version(conn, bike_id),
    }


# ---------------------------------------------------------------------------
# 快照
# ---------------------------------------------------------------------------

def _per_gear_snapshot(
    adapter: fit.Adapter,
    gears: list[fit.Gear],
    params: fit.Params,
    measured: dict[int, float] | None,
    x: float,
    moment: str,
    basis: str,
    *,
    error_key: str = "error_at_knob_x_mm",
) -> dict[str, Any]:
    """生成某时点、某旋钮横移下的完整逐挡快照（确认与暂停共用）。"""
    report = fit.evaluate_adapter(adapter, gears, params, measured)
    return {
        "kind": "installation-confirmation",
        "created_at": moment,
        "reading_basis": basis,
        "params": {
            "tolerance_mm": params.tolerance,
            "knob_min_mm": params.knob_min,
            "knob_max_mm": params.knob_max,
            "confirmed_knob_x_mm": x,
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
                error_key: e.baseline + x - e.cog_pos,
                "within_tolerance": abs(e.baseline + x - e.cog_pos) <= params.tolerance + fit.EPS,
            }
            for e in report.gears
        ],
    }


def snapshot_for_confirmation(
    conn: sqlite3.Connection,
    bike_id: int,
    adapter: fit.Adapter,
    x_after: float,
    x_before: float,
) -> dict[str, Any]:
    """确认装车时生成的快照（以写事务内当时最新读数为准的完整计算结果）。"""
    params = load_params(conn, bike_id)
    gears = load_gears(conn, bike_id)
    meas_map = latest_measurement_map(conn, bike_id)
    snap = _per_gear_snapshot(
        adapter,
        gears,
        params,
        meas_map.get(adapter.id, {}),
        x_after,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "确认事务内数据库中的最新录入参数与最新补测读数",
        error_key="error_at_confirmed_x_mm",
    )
    snap["params"]["current_knob_before_mm"] = x_before
    return snap


def pause_snapshot_for(
    conn: sqlite3.Connection,
    bike_id: int,
    inst: sqlite3.Row,
    adapter: fit.Adapter | None,
) -> dict[str, Any] | None:
    """暂停交车时留存“当时最新读数 + 原确认旋钮设定”的逐挡快照。"""
    params = load_params(conn, bike_id)
    gears = load_gears(conn, bike_id)
    meas_map = latest_measurement_map(conn, bike_id)
    x = float(inst["knob_x_mm"])
    if adapter is None:
        return {
            "kind": "pause-snapshot",
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "reading_basis": "暂停事务内的最新读数；原确认引用的转接器已不存在",
            "knob_x_mm": x,
            "gears": [],
            "note": "装车记录引用的转接器已被删除，无法重算逐挡误差。",
        }
    return _per_gear_snapshot(
        adapter,
        gears,
        params,
        meas_map.get(adapter.id, {}),
        x,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "暂停事务内数据库中的最新录入参数与最新补测读数（原确认旋钮设定保持不变）",
    )


# ---------------------------------------------------------------------------
# 最新读数复核：已确认配置失准 -> 暂停交车（不自行 commit）
# ---------------------------------------------------------------------------

def reevaluate_bike(
    conn: sqlite3.Connection,
    bike_id: int,
    *,
    log_recheck_event: bool = False,
) -> list[dict[str, Any]]:
    """用当前最新齿片/拉线/参数与最新实测，复核所有 ``confirmed`` 装车记录。

    必须在写事务内调用：任一已确认配置在最新读数下不再满足每挡误差限，
    就把该记录置为 ``paused``、写入暂停原因与**当时的逐挡快照**并写事件，
    与触发复核的补测/参数保存一起提交。复核合格则维持原状态不变——
    这样复核本身失败或进程中断时，事务回滚，沿用上一份完整结果。

    返回本次被暂停的记录信息列表。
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
        if ok:
            continue
        pause_snapshot = pause_snapshot_for(conn, bike_id, inst, adapter)
        conn.execute(
            """UPDATE installations
               SET status='paused', pause_reason=?, pause_snapshot_json=?,
                   status_changed_at=datetime('now', 'localtime')
               WHERE id=?""",
            (reason, json.dumps(pause_snapshot, ensure_ascii=False), inst["id"]),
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
                "pause_snapshot": pause_snapshot,
            }
        )

    if log_recheck_event:
        if paused:
            detail = (
                "手动复核发现失准并暂停交车："
                + "；".join(f"#{p['installation_id']}：{p['reason']}" for p in paused)
            )
        else:
            detail = "手动复核完成：所有已确认装车配置在最新读数下均合格，维持当前交车状态。"
        conn.execute(
            """INSERT INTO delivery_events (bike_id, installation_id, event, detail)
               VALUES (?, NULL, 'recheck', ?)""",
            (bike_id, detail),
        )
    return paused


# ---------------------------------------------------------------------------
# 装车确认：单事务内“版本检查 → 最新读数复验 → 写记录/事件”
# ---------------------------------------------------------------------------

def confirm_installation(
    conn: sqlite3.Connection,
    bike_id: int,
    adapter_id: int,
    x_after: float,
    *,
    expected_version: int | None = None,
    use_latest: bool = False,
    confirmed_by: str = "修车师傅",
) -> dict[str, Any]:
    """在调用方的写事务内完成一次装车确认。

    流程（全部在同一 ``BEGIN IMMEDIATE`` 事务内，且先对车辆行加锁，
    与同车补测/参数保存严格串行）：

    1. 读取当前数据版本；若表单携带的版本落后（确认期间同车新值已先保存）：
       - ``use_latest=False`` → 抛出 :class:`StaleDataError`，路由请师傅
         刷新页面，或带 ``use_latest=True`` 用新值复验原设定；
       - ``use_latest=True`` → 直接用事务内最新读数复验原旋钮设定。
    2. 用事务内最新参数/齿片/拉线/实测对拟确认配置逐挡复验，超限则抛
       :class:`ConfirmationRejected`（不写任何记录，事务回滚）。
    3. 通过后写入带逐挡快照的 ``installations`` 与 ``confirmed`` 事件，
       与复核结论一起提交。
    """
    # 对车辆行加事务锁：本事务提交前，其他连接对同车的写事务只能等待
    bike = conn.execute("SELECT * FROM bikes WHERE id=?", (bike_id,)).fetchone()
    if bike is None:
        raise BikeNotFound(bike_id)

    current_version = get_data_version(conn, bike_id)
    stale = expected_version is not None and expected_version < current_version
    if stale and not use_latest:
        raise StaleDataError(expected_version or 0, current_version)

    HOOKS.on_confirm_txn_entered(conn, bike_id)

    adapter_row = conn.execute(
        "SELECT * FROM adapters WHERE id=? AND bike_id=?", (adapter_id, bike_id)
    ).fetchone()
    if adapter_row is None:
        raise ConfirmationRejected("所选转接器不存在或不属于当前车辆。")

    params = load_params(conn, bike_id)
    gears = load_gears(conn, bike_id)
    meas_map = latest_measurement_map(conn, bike_id)
    adapter = fit.Adapter(
        id=adapter_row["id"],
        name=adapter_row["name"],
        ratio=float(adapter_row["ratio"]),
        is_current=bool(adapter_row["is_current"]),
    )

    ok, violations = fit.check_configuration(
        gears, adapter, params, meas_map.get(adapter.id, {}), x_after
    )
    if not ok:
        raise ConfirmationRejected(
            "「{}」在旋钮横移 {:.2f}mm 下，按最新读数仍有挡位超限——{}。"
            "请按调整建议改到可行区间后再确认。".format(
                adapter.name,
                x_after,
                fit.format_violations(violations, params.tolerance),
            )
        )

    report = fit.evaluate_adapter(adapter, gears, params, meas_map.get(adapter.id, {}))
    snapshot = snapshot_for_confirmation(
        conn, bike_id, adapter, x_after, params.current_x
    )
    switch_adapter = 0 if adapter.is_current else 1
    max_err = max(abs(e.baseline + x_after - e.cog_pos) for e in report.gears)

    cur = conn.execute(
        """INSERT INTO installations
           (bike_id, adapter_id, adapter_name, ratio, x_before_mm, knob_x_mm,
            tolerance_mm, knob_min_mm, knob_max_mm, switch_adapter,
            snapshot_json, status, confirmed_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', ?)""",
        (
            bike_id,
            adapter.id,
            adapter.name,
            adapter.ratio,
            params.current_x,
            x_after,
            params.tolerance,
            params.knob_min,
            params.knob_max,
            switch_adapter,
            json.dumps(snapshot, ensure_ascii=False),
            confirmed_by,
        ),
    )
    inst_id = cur.lastrowid
    action = "更换转接器并确认" if switch_adapter else "确认当前转接器"
    stale_note = ""
    if stale:
        stale_note = (
            f"确认期间试配数据已更新（v{expected_version}→v{current_version}），"
            "已按师傅选择用最新读数复验原设定。"
        )
    conn.execute(
        """INSERT INTO delivery_events (bike_id, installation_id, event, detail)
           VALUES (?, ?, 'confirmed', ?)""",
        (
            bike_id,
            inst_id,
            f"师傅{action}：{adapter.name}（倍率 {adapter.ratio:.2f}），"
            f"旋钮横移 {params.current_x:.2f}mm → {x_after:.2f}mm，"
            f"最大各挡误差 {max_err:.2f}mm（限 ±{params.tolerance:.2f}mm）；"
            f"以确认事务内最新读数（数据版本 v{current_version}）为准，恢复交车。"
            + stale_note,
        ),
    )
    return {
        "installation_id": inst_id,
        "adapter": adapter,
        "x_before": params.current_x,
        "x_after": x_after,
        "max_err": max_err,
        "tolerance": params.tolerance,
        "switch_adapter": bool(switch_adapter),
        "data_version": current_version,
        "stale_reused": stale,
    }


class ConfirmationError(Exception):
    """确认流程业务异常基类。"""


class BikeNotFound(ConfirmationError):
    def __init__(self, bike_id: int):
        super().__init__(f"车辆 {bike_id} 不存在")
        self.bike_id = bike_id


class StaleDataError(ConfirmationError):
    """确认表单基于的试配数据版本已落后（确认期间同车有新值先保存）。"""

    def __init__(self, expected: int, current: int):
        super().__init__(
            f"试配数据已更新（页面版本 v{expected}，当前版本 v{current}）"
        )
        self.expected_version = expected
        self.current_version = current


class ConfirmationRejected(ConfirmationError):
    """最新读数复验不通过，拒绝确认（不写记录）。"""


# ---------------------------------------------------------------------------
# 崩溃恢复：启动时对所有车做一次完整复核
# ---------------------------------------------------------------------------

def recover_pending_rechecks(db_path: str) -> dict[int, list[dict[str, Any]]]:
    """进程启动时调用：对每辆车重做一次最新读数复核。

    正常运行时所有写事务都是原子的，崩溃只会回滚未提交事务，库里始终
    是上一份完整结果。这里的启动复核是兜底：把“上次运行中未来得及处理”
    的失准状态补齐（例如外部直接写库、旧版本遗留的半完成状态）。
    复核合格的记录维持原状，不会产生事件；只有新暂停才写事件。
    """
    from . import db as dbmod

    conn = dbmod.connect(db_path)
    results: dict[int, list[dict[str, Any]]] = {}
    try:
        bike_ids = [r["id"] for r in conn.execute("SELECT id FROM bikes ORDER BY id").fetchall()]
        for bike_id in bike_ids:
            with dbmod.write_tx(conn):
                paused = reevaluate_bike(conn, bike_id)
            if paused:
                results[bike_id] = paused
    finally:
        conn.close()
    return results


def parse_payload_json(row: sqlite3.Row) -> dict[str, Any]:
    try:
        return json.loads(row["payload_json"])
    except (TypeError, json.JSONDecodeError):
        return {}
