"""Flask 试配台：页面路由、表单录入、补测、装车确认与交车状态流转。

事务边界（交车复核正确性的关键）：

* 所有读路由（试配页/记录页/报告接口）在 ``db.snapshot_read`` 内装载
  上下文，保证一次响应里的试配数据与交车状态来自同一时点；
* 所有写路由（补测、参数保存、在装切换、确认、手动复核）在
  ``db.write_tx``（``BEGIN IMMEDIATE``）单事务内完成“写新值 →
  最新读数复核 → 状态/快照/事件/版本号”，同车写操作被数据库串行化。
"""

from __future__ import annotations

import json
import math
import os

from flask import (
    Blueprint,
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from . import db, fit, seed, service

bp = Blueprint("main", __name__)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _parse_float(raw: str, label: str, errors: list[str], *,
                 positive: bool = False, nonnegative: bool = False) -> float | None:
    text = (raw or "").strip()
    if text == "":
        errors.append(f"「{label}」不能为空")
        return None
    try:
        value = float(text)
    except ValueError:
        errors.append(f"「{label}」必须是数字，当前输入为 {text!r}")
        return None
    if not math.isfinite(value):
        errors.append(f"「{label}」必须是有限数字")
        return None
    if positive and value <= 0:
        errors.append(f"「{label}」必须大于 0 mm" if label.endswith("mm") or "倍率" in label
                      else f"「{label}」必须大于 0")
    if nonnegative and value < 0:
        errors.append(f"「{label}」不能为负数")
    return value


def _serialize_report(report: fit.Report) -> dict:
    return {
        "adapter": {
            "id": report.adapter.id,
            "name": report.adapter.name,
            "ratio": report.adapter.ratio,
            "is_current": report.adapter.is_current,
        },
        "q_min_mm": report.q_min,
        "q_max_mm": report.q_max,
        "spread_mm": report.spread,
        "raw_interval_mm": [report.raw_low, report.raw_high],
        "raw_feasible": report.raw_feasible,
        "knob_window_mm": [report.win_low, report.win_high],
        "feasible": report.feasible,
        "recommended_x_mm": report.x_rec,
        "minimax_x_mm": report.x_opt,
        "worst_error_at_recommended_mm": report.worst_at_rec,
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
            }
            for e in report.gears
        ],
    }


# ---------------------------------------------------------------------------
# 页面（一致快照读）
# ---------------------------------------------------------------------------

@bp.route("/healthz")
def healthz():
    return jsonify({"ok": True, "service": "cable-adapter-fit"})


@bp.route("/")
def index():
    conn = db.get_db()
    with db.snapshot_read(conn):
        bikes = service.list_bikes(conn)
        if not bikes:
            return render_template("index.html", empty=True, bikes=[], ctx=None,
                                   draft=None, form_error=None)
        bike_id = request.args.get("bike_id", type=int) or bikes[0]["id"]
        if service.get_bike(conn, bike_id) is None:
            bike_id = bikes[0]["id"]
        ctx = service.build_context(conn, bike_id)
        stale_prompt = _stale_prompt_from_args(ctx)
        return render_template("index.html", empty=False, ctx=ctx, bikes=bikes,
                               draft=None, form_error=None, stale_prompt=stale_prompt)


@bp.route("/records")
def records():
    conn = db.get_db()
    with db.snapshot_read(conn):
        bikes = service.list_bikes(conn)
        if not bikes:
            return render_template("records.html", empty=True, bikes=[], ctx=None)
        bike_id = request.args.get("bike_id", type=int) or bikes[0]["id"]
        if service.get_bike(conn, bike_id) is None:
            bike_id = bikes[0]["id"]
        ctx = service.build_context(conn, bike_id)
        # 与上下文同一个快照事务内取全量明细，保证同一时点
        meas_rows = service.latest_measurement_rows(conn, bike_id, limit=None)
        inst_rows = service.list_installations(conn, bike_id, limit=None)
        events = service.list_events(conn, bike_id, limit=50)
        return render_template(
            "records.html",
            empty=False,
            ctx=ctx,
            bikes=bikes,
            meas_rows=meas_rows,
            inst_rows=inst_rows,
            events=events,
            parse_payload=service.parse_payload_json,
        )


@bp.route("/api/bikes/<int:bike_id>/report")
def api_report(bike_id: int):
    conn = db.get_db()
    with db.snapshot_read(conn):
        if service.get_bike(conn, bike_id) is None:
            return jsonify({"error": "bike not found"}), 404
        ctx = service.build_context(conn, bike_id)
        delivery = ctx["delivery"]
        return jsonify(
            {
                "bike": {"id": ctx["bike"]["id"], "name": ctx["bike"]["name"]},
                "data_version": ctx["data_version"],
                "params": {
                    "tolerance_mm": ctx["params"].tolerance,
                    "knob_min_mm": ctx["params"].knob_min,
                    "knob_max_mm": ctx["params"].knob_max,
                    "current_knob_mm": ctx["params"].current_x,
                },
                "gears": [
                    {"index": g.index, "cog_pos_mm": g.cog_pos, "cable_pull_mm": g.pull}
                    for g in ctx["gears"]
                ],
                "reports": [_serialize_report(r) for r in ctx["reports"]],
                "plan": {
                    "feasible": ctx["plan"].feasible,
                    "switch_adapter": ctx["plan"].switch_adapter,
                    "reason": ctx["plan"].reason,
                    "x_before_mm": ctx["plan"].x_before,
                    "x_after_mm": ctx["plan"].x_after,
                    "delta_mm": ctx["plan"].delta,
                    "worst_error_mm": ctx["plan"].worst_error,
                    "chosen_adapter_id": ctx["plan"].chosen.adapter.id if ctx["plan"].chosen else None,
                    "chosen_adapter_name": ctx["plan"].chosen.adapter.name if ctx["plan"].chosen else None,
                },
                "delivery": (
                    {
                        "installation_id": delivery["id"],
                        "status": delivery["status"],
                        "adapter_name": delivery["adapter_name"],
                        "knob_x_mm": delivery["knob_x_mm"],
                        "pause_reason": delivery["pause_reason"],
                        "created_at": delivery["created_at"],
                    }
                    if delivery
                    else None
                ),
            }
        )


def _stale_prompt_from_args(ctx) -> dict | None:
    """确认期间数据已更新时，从重定向参数构造“复验/刷新”提示。"""
    args = request.args
    if args.get("stale") != "1":
        return None
    try:
        adapter_id = int(args.get("adapter_id", ""))
        knob_x = float(args.get("knob_x_mm", ""))
        expected = int(args.get("expected_version", ""))
    except (TypeError, ValueError):
        return None
    return {
        "adapter_id": adapter_id,
        "knob_x_mm": knob_x,
        "expected_version": expected,
        "current_version": ctx["data_version"],
    }


# ---------------------------------------------------------------------------
# 车辆
# ---------------------------------------------------------------------------

@bp.post("/bikes")
def create_bike():
    conn = db.get_db()
    with db.write_tx(conn):
        name = request.form.get("name", "").strip()
        if not name:
            from datetime import datetime

            name = f"新车辆 {datetime.now().strftime('%m-%d %H:%M')}"
        cur = conn.execute("INSERT INTO bikes (name, note) VALUES (?, ?)", (name, "手工新建车辆"))
        bike_id = cur.lastrowid
        conn.execute(
            "INSERT INTO bike_params (bike_id) VALUES (?)", (bike_id,)
        )
        conn.execute(
            "INSERT INTO bike_data_versions (bike_id, data_version) VALUES (?, 1)",
            (bike_id,),
        )
    flash(f"已新建车辆「{name}」，请录入齿片位置、拉线量与转接器倍率。", "success")
    return redirect(url_for("main.index", bike_id=bike_id))


# ---------------------------------------------------------------------------
# 试配参数录入（保存 + 重算 + 复核，单事务原子生效）
# ---------------------------------------------------------------------------

@bp.post("/bikes/<int:bike_id>/spec")
def save_spec(bike_id: int):
    conn = db.get_db()
    # 表单解析与校验不需要事务；先取一份快照用于出错回显与归属校验
    with db.snapshot_read(conn):
        bike = service.get_bike(conn, bike_id)
        if bike is None:
            return redirect(url_for("main.index"))
        view_ctx = service.build_context(conn, bike_id)
        view_bikes = service.list_bikes(conn)
        owned_adapter_ids = {
            r["id"]
            for r in conn.execute(
                "SELECT id FROM adapters WHERE bike_id=?", (bike_id,)
            ).fetchall()
        }

    form = request.form
    errors: list[str] = []

    tolerance = _parse_float(form.get("tolerance_mm", ""), "容许误差", errors, positive=True)
    knob_min = _parse_float(form.get("knob_min_mm", ""), "旋钮最小横移", errors)
    knob_max = _parse_float(form.get("knob_max_mm", ""), "旋钮最大横移", errors)
    current_x = _parse_float(form.get("current_knob_mm", ""), "当前旋钮横移", errors)
    if knob_min is not None and knob_max is not None and knob_min >= knob_max:
        errors.append("旋钮调节范围的最小值必须小于最大值（单位 mm）")
    if current_x is None:
        current_x = 0.0

    # ---- 挡位行（平行列表，按录入顺序即挡位号）----
    cog_raws = form.getlist("cog_pos")
    pull_raws = form.getlist("cable_pull")
    gear_rows: list[tuple[float, float]] = []
    draft_gears: list[dict] = []
    gear_warnings: list[str] = []
    for i in range(max(len(cog_raws), len(pull_raws))):
        c_raw = cog_raws[i] if i < len(cog_raws) else ""
        p_raw = pull_raws[i] if i < len(pull_raws) else ""
        draft_gears.append({"cog_pos": c_raw, "cable_pull": p_raw})
        if c_raw.strip() == "" and p_raw.strip() == "":
            continue  # JS 新增后留空的行，忽略
        cog_v = _parse_float(c_raw, f"第 {i + 1} 挡齿片位置", errors)
        pull_v = _parse_float(p_raw, f"第 {i + 1} 挡累计拉线量", errors, nonnegative=True)
        if cog_v is not None and pull_v is not None:
            gear_rows.append((cog_v, pull_v))

    if not gear_rows and not any(
        (g["cog_pos"].strip() or g["cable_pull"].strip()) for g in draft_gears
    ):
        errors.append("请至少录入 1 个挡位的齿片位置与累计拉线量")

    # 单调性软提示（不阻止保存）
    cog_seq = [c for c, _ in gear_rows]
    pull_seq = [p for _, p in gear_rows]
    if len(cog_seq) > 1 and any(cog_seq[i] >= cog_seq[i + 1] for i in range(len(cog_seq) - 1)):
        gear_warnings.append("齿片位置未随挡位严格递增，请确认挡位顺序与坐标方向一致。")
    if len(pull_seq) > 1 and any(pull_seq[i] > pull_seq[i + 1] + 1e-9 for i in range(len(pull_seq) - 1)):
        gear_warnings.append("累计拉线量未随挡位递增，请确认录入的是“累计”拉线量。")

    # ---- 转接器行 ----
    id_raws = form.getlist("adapter_id")
    name_raws = form.getlist("adapter_name")
    ratio_raws = form.getlist("adapter_ratio")
    adapter_rows: list[dict] = []
    draft_adapters: list[dict] = []
    seen_names: set[str] = set()
    for i in range(max(len(id_raws), len(name_raws), len(ratio_raws))):
        id_raw = id_raws[i] if i < len(id_raws) else ""
        name_raw = name_raws[i] if i < len(name_raws) else ""
        ratio_raw = ratio_raws[i] if i < len(ratio_raws) else ""
        draft_adapters.append({"id": id_raw, "name": name_raw, "ratio": ratio_raw})
        if id_raw.strip() == "" and name_raw.strip() == "" and ratio_raw.strip() == "":
            continue
        name = name_raw.strip()
        if not name:
            errors.append(f"第 {i + 1} 个转接器缺少名称")
        elif name in seen_names:
            errors.append(f"转接器名称重复：{name}（名称需唯一，实测记录按转接器归档）")
        else:
            seen_names.add(name)
        ratio_v = _parse_float(ratio_raw, f"转接器「{name or i + 1}」位移倍率", errors, positive=True)
        aid: int | None = None
        if id_raw.strip():
            try:
                aid = int(id_raw.strip())
            except ValueError:
                errors.append(f"转接器「{name}」的内部编号无效")
        if name and ratio_v is not None and aid is not None:
            if aid not in owned_adapter_ids:
                errors.append(f"转接器「{name}」不属于当前车辆，已拒绝保存")
                aid = None
        if name and ratio_v is not None:
            adapter_rows.append({"id": aid, "name": name, "ratio": ratio_v})

    if not adapter_rows:
        errors.append("请至少录入 1 个转接器（名称与位移倍率）")

    draft = {"params": form, "gears": draft_gears, "adapters": draft_adapters}

    if errors:
        return render_template(
            "index.html",
            empty=False,
            ctx=view_ctx,
            bikes=view_bikes,
            draft=draft,
            form_error="；".join(errors),
            gear_warnings=gear_warnings,
            stale_prompt=None,
            status=400,
        ), 400

    # ---- 单事务落库 + 复核 + 版本号，一起生效 ----
    with db.write_tx(conn):
        conn.execute(
            """INSERT INTO bike_params (bike_id, tolerance_mm, knob_min_mm, knob_max_mm, current_knob_mm, updated_at)
               VALUES (?, ?, ?, ?, ?, datetime('now','localtime'))
               ON CONFLICT(bike_id) DO UPDATE SET
                 tolerance_mm=excluded.tolerance_mm,
                 knob_min_mm=excluded.knob_min_mm,
                 knob_max_mm=excluded.knob_max_mm,
                 current_knob_mm=excluded.current_knob_mm,
                 updated_at=datetime('now','localtime')""",
            (bike_id, tolerance, knob_min, knob_max, current_x),
        )

        # ---- 挡位（整表按录入顺序重写；挡位号即顺序号）----
        conn.execute("DELETE FROM gear_specs WHERE bike_id=?", (bike_id,))
        for idx, (cog_v, pull_v) in enumerate(gear_rows, start=1):
            conn.execute(
                "INSERT INTO gear_specs (bike_id, gear_index, cog_pos_mm, cable_pull_mm)"
                " VALUES (?, ?, ?, ?)",
                (bike_id, idx, cog_v, pull_v),
            )

        # ---- 转接器（按稳定 id upsert；缺失行在有记录时保留）----
        submitted_ids: set[int] = set()
        for row in adapter_rows:
            if row["id"] is not None:
                conn.execute(
                    "UPDATE adapters SET name=?, ratio=? WHERE id=? AND bike_id=?",
                    (row["name"], row["ratio"], row["id"], bike_id),
                )
                submitted_ids.add(row["id"])
            else:
                cur = conn.execute(
                    "INSERT INTO adapters (bike_id, name, ratio) VALUES (?, ?, ?)",
                    (bike_id, row["name"], row["ratio"]),
                )
                row["id"] = cur.lastrowid
                submitted_ids.add(cur.lastrowid)

        kept_notices: list[str] = []
        existing = service.load_adapters(conn, bike_id)
        for ad in existing:
            if ad.id not in submitted_ids:
                used = conn.execute(
                    "SELECT 1 FROM measurements WHERE adapter_id=? LIMIT 1", (ad.id,)
                ).fetchone()
                used_inst = conn.execute(
                    "SELECT 1 FROM installations WHERE adapter_id=? LIMIT 1", (ad.id,)
                ).fetchone()
                if used or used_inst:
                    kept_notices.append(
                        f"转接器「{ad.name}」已有实测或装车记录，按记录留存要求未删除"
                    )
                else:
                    conn.execute("DELETE FROM adapters WHERE id=?", (ad.id,))

        # 保证有一个“当前在装”转接器
        current = conn.execute(
            "SELECT id FROM adapters WHERE bike_id=? AND is_current=1", (bike_id,)
        ).fetchone()
        if current is None:
            first = conn.execute(
                "SELECT id FROM adapters WHERE bike_id=? ORDER BY id LIMIT 1", (bike_id,)
            ).fetchone()
            if first:
                conn.execute("UPDATE adapters SET is_current=1 WHERE id=?", (first["id"],))

        # 新参数与复核结论、版本号在同一事务内生效
        new_version = service.bump_data_version(conn, bike_id)
        paused = service.reevaluate_bike(conn, bike_id)

    msg = (
        f"已保存试配参数（数据版本 v{new_version}）：{len(gear_rows)} 个挡位、"
        f"{len(adapter_rows)} 个转接器，容差 ±{tolerance:.2f}mm，"
        f"旋钮范围 [{knob_min:.2f}, {knob_max:.2f}]mm。区间已按最新数据重新计算。"
    )
    for notice in kept_notices:
        msg += " " + notice + "。"
    if paused:
        msg += " 复核发现已确认配置失准，已自动暂停交车：" + "；".join(
            f"#{p['installation_id']}（{p['adapter_name']}）{p['reason']}" for p in paused
        )
    flash(msg, "warning" if paused else "success")
    return redirect(url_for("main.index", bike_id=bike_id))


@bp.post("/bikes/<int:bike_id>/adapters/<int:adapter_id>/make-current")
def make_current(bike_id: int, adapter_id: int):
    conn = db.get_db()
    with db.write_tx(conn):
        ad = conn.execute(
            "SELECT * FROM adapters WHERE id=? AND bike_id=?", (adapter_id, bike_id)
        ).fetchone()
        if ad is None:
            flash("转接器不存在。", "error")
            return redirect(url_for("main.index", bike_id=bike_id))
        conn.execute("UPDATE adapters SET is_current=0 WHERE bike_id=?", (bike_id,))
        conn.execute("UPDATE adapters SET is_current=1 WHERE id=?", (adapter_id,))
        service.bump_data_version(conn, bike_id)
    flash(f"已把「{ad['name']}」标记为当前车上安装的转接器，调整建议将按它判断是否需要换件。", "success")
    return redirect(url_for("main.index", bike_id=bike_id) + "#advice")


# ---------------------------------------------------------------------------
# 补录零位单挡实测（写入 + 复核 + 暂停快照，单事务原子生效）
# ---------------------------------------------------------------------------

@bp.post("/bikes/<int:bike_id>/measurements")
def add_measurement(bike_id: int):
    conn = db.get_db()
    # 校验阶段用快照读，不拿写锁
    with db.snapshot_read(conn):
        if service.get_bike(conn, bike_id) is None:
            return redirect(url_for("main.index"))
        form = request.form
        errors: list[str] = []

        try:
            adapter_id = int(form.get("adapter_id", "").strip())
        except (ValueError, AttributeError):
            adapter_id = None
            errors.append("请选择要补测的转接器")
        adapter = None
        if adapter_id is not None:
            adapter = conn.execute(
                "SELECT * FROM adapters WHERE id=? AND bike_id=?", (adapter_id, bike_id)
            ).fetchone()
            if adapter is None:
                errors.append("所选转接器不属于当前车辆")

        try:
            gear_index = int(form.get("gear_index", "").strip())
        except (ValueError, AttributeError):
            gear_index = None
            errors.append("请选择补测挡位")
        gear_count = len(service.load_gears(conn, bike_id))
        if gear_index is not None and not (1 <= gear_index <= max(gear_count, 1)):
            errors.append(f"挡位编号必须在 1..{gear_count} 之间")
        if gear_count == 0:
            errors.append("请先在上方录入至少一挡齿片位置与拉线量，再补测")

        pos = _parse_float(form.get("measured_pos_mm", ""), "零位实测后拨位置", errors)
        note = form.get("note", "").strip()
        measured_at = form.get("measured_at", "").strip().replace("T", " ")

    if errors:
        for e in errors:
            flash(e, "error")
        return redirect(url_for("main.index", bike_id=bike_id) + "#measure")

    # 补测写入与复核在同一写事务：新值、暂停状态、逐挡快照、事件、版本号一起生效
    with db.write_tx(conn):
        conn.execute(
            """INSERT INTO measurements
               (bike_id, adapter_id, gear_index, measured_pos_mm, measured_at, note)
               VALUES (?, ?, ?, ?, COALESCE(NULLIF(?, ''), datetime('now','localtime')), ?)""",
            (bike_id, adapter_id, gear_index, pos, measured_at, note or None),
        )
        service.HOOKS.on_measurement_inserted(conn, bike_id)
        new_version = service.bump_data_version(conn, bike_id)
        paused = service.reevaluate_bike(conn, bike_id)

    base = (
        f"已补录「{adapter['name']}」第 {gear_index} 挡在旋钮零位的实测后拨位置 "
        f"{pos:.2f} mm（数据版本 v{new_version}）——该挡估值已用实测替换，"
        "区间已重算（后续记录以最新读数为准）。"
    )
    if paused:
        flash(
            base + " 最新读数复核：原已确认配置失准，已暂停交车并留存当时逐挡快照——"
            + "；".join(f"#{p['installation_id']}：{p['reason']}" for p in paused),
            "error",
        )
    else:
        flash(base + " 现有确认配置在最新读数下仍合格。", "success")
    return redirect(url_for("main.index", bike_id=bike_id) + "#measure")


# ---------------------------------------------------------------------------
# 装车确认（单事务：版本检查 → 最新读数复验 → 快照 + 记录 + 事件）
# ---------------------------------------------------------------------------

@bp.post("/bikes/<int:bike_id>/confirm")
def confirm_installation(bike_id: int):
    conn = db.get_db()
    with db.snapshot_read(conn):
        if service.get_bike(conn, bike_id) is None:
            return redirect(url_for("main.index"))

    form = request.form
    errors: list[str] = []
    try:
        adapter_id = int(form.get("adapter_id", "").strip())
    except (ValueError, AttributeError):
        adapter_id = None
        errors.append("请选择要确认的转接器方案")
    x_after = _parse_float(form.get("knob_x_mm", ""), "确认旋钮横移量", errors)
    raw_expected = form.get("data_version", "").strip()
    expected_version: int | None = None
    if raw_expected:
        try:
            expected_version = int(raw_expected)
        except ValueError:
            expected_version = None
    use_latest = form.get("use_latest", "") in ("1", "true", "yes", "on")

    if errors:
        for e in errors:
            flash(e, "error")
        return redirect(url_for("main.index", bike_id=bike_id) + "#advice")

    try:
        with db.write_tx(conn):
            result = service.confirm_installation(
                conn,
                bike_id,
                adapter_id,
                x_after,
                expected_version=expected_version,
                use_latest=use_latest,
            )
    except service.StaleDataError as exc:
        # 确认期间同车新值已先保存：请师傅刷新，或明确用新值复验原设定
        flash(
            f"确认未提交：你打开页面后该车试配数据已更新"
            f"（页面版本 v{exc.expected_version} → 当前 v{exc.current_version}）。"
            "可在下方用最新读数复验当前设定，或刷新页面核对后再确认。",
            "warning",
        )
        target = (
            url_for("main.index", bike_id=bike_id, stale=1)
            + f"&adapter_id={adapter_id}&knob_x_mm={x_after}"
            + f"&expected_version={exc.expected_version}#advice"
        )
        return redirect(target)
    except service.ConfirmationRejected as exc:
        flash(f"确认被拒绝：{exc}", "error")
        return redirect(url_for("main.index", bike_id=bike_id) + "#advice")

    stale_note = "（检测到确认期间数据更新，已按你选择用最新读数复验通过）" if result["stale_reused"] else ""
    flash(
        f"✅ 已确认合格配置并写入装车记录 #{result['installation_id']}："
        f"{result['adapter'].name}，旋钮横移调节前 {result['x_before']:.2f}mm → "
        f"调节后 {result['x_after']:.2f}mm（最大误差 {result['max_err']:.2f}mm "
        f"≤ ±{result['tolerance']:.2f}mm，数据版本 v{result['data_version']}）。"
        f"交车已恢复。{stale_note}",
        "success",
    )
    return redirect(url_for("main.records", bike_id=bike_id) + "#installations")


@bp.post("/bikes/<int:bike_id>/recheck")
def recheck(bike_id: int):
    conn = db.get_db()
    with db.snapshot_read(conn):
        if service.get_bike(conn, bike_id) is None:
            return redirect(url_for("main.index"))
    with db.write_tx(conn):
        # 先对车辆行加锁，与并发的补测/保存串行
        conn.execute("SELECT id FROM bikes WHERE id=?", (bike_id,)).fetchone()
        paused = service.reevaluate_bike(conn, bike_id, log_recheck_event=True)
    if paused:
        flash(
            f"按最新读数复核完成，{len(paused)} 条已确认配置失准，已暂停交车："
            + "；".join(f"#{p['installation_id']}（{p['adapter_name']}）{p['reason']}" for p in paused),
            "error",
        )
    else:
        flash("按最新读数复核完成：所有已确认装车配置的各挡误差均在容许范围内，维持可交车。", "success")
    return redirect(url_for("main.records", bike_id=bike_id) + "#delivery")


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "local-dev-secret-change-me")
    app.config["DB_PATH"] = db_path or db.default_db_path()

    app.teardown_appcontext(db.close_db)
    app.register_blueprint(bp)

    @app.template_filter("mm")
    def fmt_mm(value, digits: int = 2) -> str:
        if value is None:
            return "—"
        try:
            return f"{float(value):.{digits}f}"
        except (TypeError, ValueError):
            return "—"

    @app.template_filter("signed_mm")
    def fmt_signed_mm(value, digits: int = 2) -> str:
        if value is None:
            return "—"
        try:
            v = float(value)
            return f"{v:+.{digits}f}"
        except (TypeError, ValueError):
            return "—"

    @app.template_filter("pretty_json")
    def pretty_json(raw: str) -> str:
        try:
            return json.dumps(json.loads(raw), ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            return raw or ""

    with app.app_context():
        db.init_db(app.config["DB_PATH"])
        conn = db.connect(app.config["DB_PATH"])
        try:
            seed.seed_if_empty(conn)
        finally:
            conn.close()
        # 崩溃恢复兜底：启动时把未处理完的复核补齐（合格记录不动、不留事件）
        service.recover_pending_rechecks(app.config["DB_PATH"])

    return app


# 供 `gunicorn app.main:app` / `flask --app app.main` 使用
app = create_app()
