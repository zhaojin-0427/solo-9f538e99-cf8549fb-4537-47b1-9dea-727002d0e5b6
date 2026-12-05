#!/usr/bin/env python3
"""三情形端到端自测演练（不依赖 pytest，直接用 Flask test client + 临时 SQLite）。

演练题目要求的闭环：
  情形 A：补测使“原设定”失准 -> 已确认装车记录自动暂停交车；
  情形 B：调旋钮（系统零位偏移）-> 拒绝越限确认 -> 按新横移重新确认 -> 恢复交车；
  情形 C：补测暴露旧转接器斜率失准 -> 录入并更换倍率正确的新转接器 -> 确认 -> 恢复交车；
  附带：原装车记录全程保留。

用法：/tmp/fitvenv/bin/python scripts/selftest_scenarios.py
（也可用任意装有 Flask 的 Python 运行；脚本会把仓库根目录加入 sys.path。）
"""

from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db as dbmod  # noqa: E402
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


def confirm(client, bike_id, adapter, x):
    return client.post(
        f"/bikes/{bike_id}/confirm",
        data={"adapter_id": str(adapter), "knob_x_mm": f"{x:.3f}"},
        follow_redirects=True,
    )


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="fit-selftest-")
    db_path = os.path.join(tmpdir, "scenario.db")
    app = create_app(db_path=db_path)
    client = app.test_client()
    conn = dbmod.connect(db_path)
    bike_id = conn.execute("SELECT id FROM bikes ORDER BY id LIMIT 1").fetchone()["id"]

    print("=" * 78)
    print("拉线转接器试配台 · 三情形自测演练")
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

    rejected = confirm(client, bike_id, ad200, 0.0)
    n_inst_before = conn.execute("SELECT COUNT(*) c FROM installations").fetchone()["c"]
    check("仍按旧旋钮 x=0 确认被服务端拒绝", "确认被拒绝" in rejected.text)
    check("被拒绝时不写入新装车记录", n_inst_before == 1, f"记录数={n_inst_before}")

    ok = confirm(client, bike_id, ad200, -1.2)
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

    done = confirm(c2, bid2, new_rep["adapter"]["id"], 0.0)
    rep = report(c2, bid2)
    new_inst = conn2.execute("SELECT switch_adapter, status, adapter_name FROM installations ORDER BY id DESC LIMIT 1").fetchone()
    check("确认新件后恢复交车", "已确认合格配置" in done.text
          and rep["delivery"]["status"] == "confirmed",
          f"最新：{rep['delivery']['adapter_name']}")
    check("装车记录标明换件=是", new_inst["switch_adapter"] == 1 and new_inst["status"] == "confirmed")
    check("旧失准记录保留为 paused",
          conn2.execute("SELECT status FROM installations WHERE id=1").fetchone()["status"] == "paused")

    conn.close()
    conn2.close()
    print("\n" + "=" * 78)
    print(f"演练结果：{PASS} 项通过，{FAIL} 项失败")
    print("=" * 78)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
