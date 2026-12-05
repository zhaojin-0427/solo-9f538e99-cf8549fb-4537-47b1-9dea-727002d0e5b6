#!/usr/bin/env python3
"""端到端自测演练（不依赖 pytest，直接用 Flask test client + 临时 SQLite）。

演练题目要求的闭环：
  情形 A：补测使“原设定”失准 -> 已确认装车记录自动暂停交车（含逐挡快照）；
  情形 B：调旋钮（系统零位偏移）-> 拒绝越限确认 -> 按新横移重新确认 -> 恢复交车；
  情形 C：补测暴露旧转接器斜率失准 -> 录入并更换倍率正确的新转接器 -> 确认 -> 恢复交车；
  情形 D：补测与确认并发交叠 -> 写事务串行化，超差配置绝不会被标成可交车；
  情形 E：确认期间同车新值先保存（版本落后）-> 引导用新值复验或刷新；
  情形 F：复核中断回滚 + 进程重启恢复 -> 沿用上一份完整结果；
  附带：原装车记录全程保留。

用法：python3 scripts/selftest_scenarios.py
（也可用任意装有 Flask 的 Python 运行；脚本会把仓库根目录加入 sys.path。）
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db as dbmod  # noqa: E402
from app import service  # noqa: E402
from app.main import create_app  # noqa: E402

PASS = 0
FAIL = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  ✅ {label}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  ❌ {label}" + (f" — {detail}" if detail else ""))


def report(client, bike_id):
    r = client.get(f"/api/bikes/{bike_id}/report")
    assert r.status_code == 200
    return r.get_json()


def aid(rep, part):
    for r in rep["reports"]:
        if part in r["adapter"]["name"]:
            return r["adapter"]["id"], r
    raise RuntimeError(f"adapter {part} not found")


def meas(client, bike_id, adapter, gear, pos):
    return client.post(
        f"/bikes/{bike_id}/measurements",
        data={"adapter_id": str(adapter), "gear_index": str(gear),
              "measured_pos_mm": f"{pos:.2f}", "note": "演练补测"},
        follow_redirects=True,
    )


def confirm(client, bike_id, adapter, x, version=None, use_latest=False):
    data = {"adapter_id": str(adapter), "knob_x_mm": f"{x:.3f}"}
    if version is not None:
        data["data_version"] = str(version)
    if use_latest:
        data["use_latest"] = "1"
    return client.post(
        f"/bikes/{bike_id}/confirm", data=data,
        follow_redirects=False,
    )


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="fit-selftest-")
    db_path = os.path.join(tmpdir, "scenario.db")
    app = create_app(db_path=db_path)
    client = app.test_client()
    conn = dbmod.connect(db_path)
    bike_id = conn.execute("SELECT id FROM bikes ORDER BY id LIMIT 1").fetchone()["id"]

    print("=" * 78)
    print("拉线转接器试配台 · 六情形自测演练（含并发交叠 / 版本冲突 / 重启恢复）")
    print(f"临时数据库：{db_path}")
    print("=" * 78)

    rep = report(client, bike_id)
    ad200, r200 = aid(rep, "AD-200 标准比")
    print(f"\n[初始样车] {rep['bike']['name']}")
    print(f"  容差 ±{rep['params']['tolerance_mm']}mm，旋钮范围 "
          f"[{rep['params']['knob_min_mm']}, {rep['params']['knob_max_mm']}]mm")
    print(f"  种子交车状态：{rep['delivery']['status']}（装车记录 #{rep['delivery']['installation_id']}）")
    check("样车初始为可交车", rep["delivery"]["status"] == "confirmed")
    n_original = conn.execute("SELECT COUNT(*) c FROM original_records").fetchone()["c"]
    check("原装车记录已随样车写入且只读保留", n_original == 1, f"{n_original} 条")

    # ---------------- 情形 A：单挡补测使原设定失准 ----------------
    print("\n[情形 A] 补录 AD-200 第 4 挡零位实测 20.00mm（估值 15.60mm）")
    resp = meas(client, bike_id, ad200, 4, 20.0)
    rep = report(client, bike_id)
    check("补测后原确认 #1 自动暂停交车", rep["delivery"]["status"] == "paused",
          rep["delivery"]["pause_reason"])
    check("页面提示暂停交车", "暂停交车" in resp.text)
    inst1 = conn.execute("SELECT status FROM installations WHERE id=1").fetchone()["status"]
    check("数据库中装车记录 #1 状态=paused", inst1 == "paused")
    check("原装车记录仍在", conn.execute("SELECT COUNT(*) c FROM original_records").fetchone()["c"] == 1)

    # ---------------- 情形 B：调旋钮修正系统偏移 ----------------
    print("\n[情形 B] 为 AD-200 补全 7 挡实测，均为估值 +1.20mm（零位整体偏移）")
    rep0 = report(client, bike_id)
    for g in rep0["gears"]:
        meas(client, bike_id, ad200, g["index"], 2.0 * g["cable_pull_mm"] + 1.2)
    rep = report(client, bike_id)
    _, r200 = aid(rep, "AD-200 标准比")
    check("AD-200 仍存在可行横移区间", r200["feasible"] is True,
          f"区间 [{r200['knob_window_mm'][0]:.2f}, {r200['knob_window_mm'][1]:.2f}]")
    check("推荐横移 ≈ -1.20mm（与偏移抵消）", abs(r200["recommended_x_mm"] + 1.2) < 1e-6,
          f"x_rec={r200['recommended_x_mm']:.3f}")

    rejected = client.post(
        f"/bikes/{bike_id}/confirm",
        data={"adapter_id": str(ad200), "knob_x_mm": "0.000"},
        follow_redirects=True,
    )
    n_inst_before = conn.execute("SELECT COUNT(*) c FROM installations").fetchone()["c"]
    check("仍按旧旋钮 x=0 确认被服务端拒绝", "确认被拒绝" in rejected.text)
    check("被拒绝时不写入新装车记录", n_inst_before == 1, f"记录数={n_inst_before}")

    ok = client.post(
        f"/bikes/{bike_id}/confirm",
        data={"adapter_id": str(ad200), "knob_x_mm": "-1.200"},
        follow_redirects=True,
    )
    rep = report(client, bike_id)
    check("按 x=-1.20 重新确认成功并恢复交车", "已确认合格配置" in ok.text
          and rep["delivery"]["status"] == "confirmed",
          f"最新记录 #{rep['delivery']['installation_id']}")
    rows = conn.execute("SELECT id, status, knob_x_mm FROM installations ORDER BY id").fetchall()
    check("历史记录照留：#1 paused、#2 confirmed",
          [(r["id"], r["status"]) for r in rows] == [(1, "paused"), (2, "confirmed")],
          str([(r["id"], r["status"], r["knob_x_mm"]) for r in rows]))

    # ---------------- 情形 C：换转接器修正斜率失准 ----------------
    print("\n[情形 C] 新临时库重演：旧 AD-200 实测斜率仅 1.80，录入倍率 2.00 的新件")
    app2 = create_app(db_path=os.path.join(tmpdir, "scenario_c.db"))
    c2 = app2.test_client()
    conn2 = dbmod.connect(os.path.join(tmpdir, "scenario_c.db"))
    bid2 = conn2.execute("SELECT id FROM bikes ORDER BY id LIMIT 1").fetchone()["id"]
    rep = report(c2, bid2)
    old_id, _ = aid(rep, "AD-200 标准比")
    for g in rep["gears"]:
        meas(c2, bid2, old_id, g["index"], 1.80 * g["cable_pull_mm"])
    rep = report(c2, bid2)
    old_rep = next(r for r in rep["reports"] if r["adapter"]["id"] == old_id)
    check("旧 AD-200 区间不可行", old_rep["feasible"] is False,
          f"所需横移极差 {old_rep['spread_mm']:.2f}mm")
    check("旧确认自动暂停", rep["delivery"]["status"] == "paused")

    save = c2.post(
        f"/bikes/{bid2}/spec",
        data={
            "tolerance_mm": "0.8", "knob_min_mm": "-6", "knob_max_mm": "6", "current_knob_mm": "0",
            "cog_pos": [str(g["cog_pos_mm"]) for g in rep["gears"]],
            "cable_pull": [str(g["cable_pull_mm"]) for g in rep["gears"]],
            "adapter_id": [str(r["adapter"]["id"]) for r in rep["reports"]] + [""],
            "adapter_name": [r["adapter"]["name"] for r in rep["reports"]] + ["AD-200R 换新件"],
            "adapter_ratio": [str(r["adapter"]["ratio"]) for r in rep["reports"]] + ["2.00"],
        },
        follow_redirects=True,
    )
    check("新转接器录入并保存成功", "已保存试配参数" in save.text)
    rep = report(c2, bid2)
    new_rep = next(r for r in rep["reports"] if "AD-200R" in r["adapter"]["name"])
    check("新件区间可行且推荐 x≈0", new_rep["feasible"] and abs(new_rep["recommended_x_mm"]) < 1e-9)
    check("建议标记为更换转接器", rep["plan"]["switch_adapter"] is True
          and "AD-200R" in rep["plan"]["chosen_adapter_name"], rep["plan"]["reason"][:60])

    done = c2.post(
        f"/bikes/{bid2}/confirm",
        data={"adapter_id": str(new_rep["adapter"]["id"]), "knob_x_mm": "0.000"},
        follow_redirects=True,
    )
    rep = report(c2, bid2)
    new_inst = conn2.execute("SELECT switch_adapter, status, adapter_name FROM installations ORDER BY id DESC LIMIT 1").fetchone()
    check("确认新件后恢复交车", "已确认合格配置" in done.text
          and rep["delivery"]["status"] == "confirmed",
          f"最新：{rep['delivery']['adapter_name']}")
    check("装车记录标明换件=是", new_inst["switch_adapter"] == 1 and new_inst["status"] == "confirmed")
    check("旧失准记录保留为 paused",
          conn2.execute("SELECT status FROM installations WHERE id=1").fetchone()["status"] == "paused")

    conn2.close()

    # ---------------- 情形 D：补测与确认并发交叠 ----------------
    print("\n[情形 D] 独立临时库：确认持锁期间另一连接补测同车（确定性交叠）")
    appd = create_app(db_path=os.path.join(tmpdir, "scenario_d.db"))
    cd = appd.test_client()
    path_d = os.path.join(tmpdir, "scenario_d.db")
    connd = dbmod.connect(path_d)
    bidd = connd.execute("SELECT id FROM bikes ORDER BY id LIMIT 1").fetchone()["id"]
    add_id = aid(report(cd, bidd), "AD-200 标准比")[0]

    enter = threading.Event()
    release = threading.Event()
    measure_finished = threading.Event()
    measure_err: list = []

    def confirm_hook(c, bid):
        enter.set()
        release.wait(timeout=10)

    service.HOOKS.on_confirm_txn_entered = confirm_hook

    def measure_worker():
        mc = dbmod.connect(path_d)
        try:
            enter.wait(timeout=10)
            with dbmod.write_tx(mc):
                mc.execute(
                    """INSERT INTO measurements
                       (bike_id, adapter_id, gear_index, measured_pos_mm, note)
                       VALUES (?, ?, 4, 20.0, '并发补测')""",
                    (bidd, add_id),
                )
                service.bump_data_version(mc, bidd)
                service.reevaluate_bike(mc, bidd)
            measure_finished.set()
        except Exception as exc:  # pragma: no cover
            measure_err.append(repr(exc))
            release.set()
        finally:
            mc.close()

    def confirm_worker():
        return cd.post(
            f"/bikes/{bidd}/confirm",
            data={"adapter_id": str(add_id), "knob_x_mm": "0.000",
                  "data_version": "1"},
        )

    tm = threading.Thread(target=measure_worker)
    tc = threading.Thread(target=confirm_worker)
    tc.start()
    enter.wait(timeout=10)
    tm.start()
    assert not measure_finished.wait(timeout=1.0), "补测应被确认持有的写锁挡住"
    release.set()
    tc.join(timeout=15)
    tm.join(timeout=15)
    service.HOOKS.on_confirm_txn_entered = lambda c, b: None

    check("补测事务未报锁错误", not measure_err, str(measure_err))
    repd = report(cd, bidd)
    check("交叠后最新交车状态为暂停（超差配置未被标成可交车）",
          repd["delivery"]["status"] == "paused", repd["delivery"].get("pause_reason", ""))
    check("数据版本推进到 v2", repd["data_version"] == 2)
    bad_confirmed = connd.execute(
        """SELECT COUNT(*) c FROM installations i
           WHERE i.bike_id=? AND i.status='confirmed'""",
        (bidd,),
    ).fetchone()["c"]
    # 最新一条必为 paused；任何仍 confirmed 的记录在最新读数下都必须合格
    latest_status = connd.execute(
        "SELECT status FROM installations ORDER BY id DESC LIMIT 1"
    ).fetchone()["status"]
    check("最新装车记录为 paused", latest_status == "paused")
    check("暂停记录留存了逐挡快照",
          connd.execute(
              "SELECT pause_snapshot_json s FROM installations ORDER BY id DESC LIMIT 1"
          ).fetchone()["s"] is not None)
    connd.close()

    # ---------------- 情形 E：确认期间同车新值先保存（版本落后） ----------------
    print("\n[情形 E] 确认页基于 v1，提交前同车补测先保存 -> 版本落后处理")
    appe = create_app(db_path=os.path.join(tmpdir, "scenario_e.db"))
    ce = appe.test_client()
    path_e = os.path.join(tmpdir, "scenario_e.db")
    conne = dbmod.connect(path_e)
    bide = conne.execute("SELECT id FROM bikes ORDER BY id LIMIT 1").fetchone()["id"]
    ae = aid(report(ce, bide), "AD-200 标准比")[0]
    with dbmod.write_tx(conne):
        conne.execute(
            """INSERT INTO measurements
               (bike_id, adapter_id, gear_index, measured_pos_mm, note)
               VALUES (?, ?, 1, 0.10, '确认期间先保存')""",
            (bide, ae),
        )
        service.bump_data_version(conne, bide)
        service.reevaluate_bike(conne, bide)
    stale = ce.post(
        f"/bikes/{bide}/confirm",
        data={"adapter_id": str(ae), "knob_x_mm": "0.000", "data_version": "1"},
        follow_redirects=False,
    )
    check("旧版本确认被 302 引导且不落库",
          stale.status_code == 302 and "stale=1" in stale.headers["Location"])
    n_inst = conne.execute("SELECT COUNT(*) c FROM installations").fetchone()["c"]
    check("版本落后期间未新增装车记录", n_inst == 1)
    reused = ce.post(
        f"/bikes/{bide}/confirm",
        data={"adapter_id": str(ae), "knob_x_mm": "0.000",
              "data_version": "1", "use_latest": "1"},
        follow_redirects=True,
    )
    repe = report(ce, bide)
    check("用新值复验原设定通过并恢复交车",
          "已确认合格配置" in reused.text and repe["delivery"]["status"] == "confirmed",
          f"最新记录 #{repe['delivery']['installation_id']}")
    check("事件流记录了“用最新读数复验”",
          "用最新读数复验原设定" in conne.execute(
              "SELECT detail d FROM delivery_events WHERE event='confirmed' "
              "ORDER BY id DESC LIMIT 1").fetchone()["d"])
    conne.close()

    # ---------------- 情形 F：复核中断回滚 + 重启恢复 ----------------
    print("\n[情形 F] 复核中途失败回滚；进程重启后启动恢复补齐")
    appf = create_app(db_path=os.path.join(tmpdir, "scenario_f.db"))
    cf = appf.test_client()
    path_f = os.path.join(tmpdir, "scenario_f.db")
    connf = dbmod.connect(path_f)
    bidf = connf.execute("SELECT id FROM bikes ORDER BY id LIMIT 1").fetchone()["id"]
    af = aid(report(cf, bidf), "AD-200 标准比")[0]

    class Boom(RuntimeError):
        pass

    def boom(c, b):
        raise Boom("模拟复核前进程被杀")

    service.HOOKS.on_measurement_inserted = boom
    resp500 = cf.post(
        f"/bikes/{bidf}/measurements",
        data={"adapter_id": str(af), "gear_index": "4",
              "measured_pos_mm": "20.000", "note": "中断演练"},
    )
    service.HOOKS.on_measurement_inserted = lambda c, b: None
    check("中断的补测请求返回 500 且事务回滚", resp500.status_code == 500)
    check("回滚后沿用上一份完整结果（仍 v1 / confirmed）",
          report(cf, bidf)["data_version"] == 1
          and report(cf, bidf)["delivery"]["status"] == "confirmed")
    check("回滚后无 20.00 实测残留",
          connf.execute(
              "SELECT COUNT(*) c FROM measurements WHERE measured_pos_mm=20.0"
          ).fetchone()["c"] == 0)

    # 模拟“未处理完”的外部写入后重启
    with dbmod.write_tx(connf):
        connf.execute(
            """INSERT INTO measurements
               (bike_id, adapter_id, gear_index, measured_pos_mm, note)
               VALUES (?, ?, 4, 20.0, '待恢复')""",
            (bidf, af),
        )
        service.bump_data_version(connf, bidf)
    recovered = service.recover_pending_rechecks(path_f)
    check("启动恢复把失准记录暂停", bidf in recovered
          and recovered[bidf][0]["installation_id"] == 1)
    check("恢复后最新状态 paused 且带暂停快照",
          connf.execute("SELECT status FROM installations WHERE id=1").fetchone()["status"] == "paused"
          and connf.execute(
              "SELECT pause_snapshot_json s FROM installations WHERE id=1"
          ).fetchone()["s"] is not None)
    again = service.recover_pending_rechecks(path_f)
    check("恢复逻辑幂等（再次重启不重复暂停）", again == {})
    connf.close()

    conn.close()
    print("\n" + "=" * 78)
    print(f"演练结果：{PASS} 项通过，{FAIL} 项失败")
    print("=" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
