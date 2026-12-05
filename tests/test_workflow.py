"""端到端工作流测试（Flask test client + 临时 SQLite + 样车播种）。

覆盖题目要求的关键闭环：
1. 样车初始为“已确认合格 · 可交车”，原装车记录原样保留；
2. 补录一条使原配置超差的实测 -> 已确认配置自动暂停交车；
3. 调旋钮（系统零位偏移场景）-> 拒绝越限确认 -> 按新横移重新确认 -> 恢复交车；
4. 倍率不匹配场景 -> 建议换转接器 -> 换 AD-185 确认 -> 恢复交车；
5. 表单校验与页面/API 基本可用性。
"""

from __future__ import annotations

import json

from conftest import adapter_id, add_measurement, api_report, confirm  # type: ignore


# ---------------------------------------------------------------------------
# 0. 样车与基础页面
# ---------------------------------------------------------------------------

def test_sample_bike_seeded_healthy_and_original_record_kept(client, bike_id, db_conn):
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text
    assert "拉线转接器试配台" in html
    assert "样车 S-07" in html
    assert "可交车" in html  # 播种的 AD-200 @0 确认记录合格

    report = api_report(client, bike_id)
    assert report["delivery"]["status"] == "confirmed"
    assert report["delivery"]["installation_id"] == 1
    assert len(report["reports"]) == 3

    records = client.get(f"/records?bike_id={bike_id}")
    assert records.status_code == 200
    assert "原装车记录" in records.text
    assert "换手柄前" in records.text

    # 原装车记录只有种子那一条，且不被任何流程改动
    n_original = db_conn.execute("SELECT COUNT(*) c FROM original_records").fetchone()["c"]
    assert n_original == 1
    payload = json.loads(
        db_conn.execute("SELECT payload_json p FROM original_records WHERE id=1").fetchone()["p"]
    )
    assert payload["更换前手柄"].startswith("原车 7 速")

    health = client.get("/healthz")
    assert health.status_code == 200 and health.get_json()["ok"] is True


# ---------------------------------------------------------------------------
# 1. 补测使“原设定失准” -> 自动暂停交车，历史记录照留
# ---------------------------------------------------------------------------

def test_measurement_makes_confirmed_setting_paused(client, bike_id, db_conn):
    report = api_report(client, bike_id)
    ad200 = adapter_id(report, "AD-200")

    # 第 4 挡齿片目标 15.60mm；补测零位位置 20.00mm -> 原确认 x=0 误差 +4.40mm
    resp = add_measurement(client, bike_id, ad200, gear=4, pos=20.0)
    assert resp.status_code == 200
    assert "暂停交车" in resp.text
    assert "第 4 挡" in resp.text

    fresh = api_report(client, bike_id)
    assert fresh["delivery"]["status"] == "paused"
    assert "第 4 挡" in fresh["delivery"]["pause_reason"]

    inst = db_conn.execute("SELECT * FROM installations WHERE id=1").fetchone()
    assert inst["status"] == "paused"
    assert inst["pause_reason"] is not None and "4.40" in inst["pause_reason"]

    events = db_conn.execute(
        "SELECT event FROM delivery_events WHERE installation_id=1 ORDER BY id"
    ).fetchall()
    assert "confirmed" in [e["event"] for e in events]
    assert "paused" in [e["event"] for e in events]

    # 装车历史与原装车记录都还在
    assert db_conn.execute("SELECT COUNT(*) c FROM installations").fetchone()["c"] == 1
    assert db_conn.execute("SELECT COUNT(*) c FROM original_records").fetchone()["c"] == 1

    records = client.get(f"/records?bike_id={bike_id}")
    assert "暂停交车" in records.text and "20.00" in records.text


# ---------------------------------------------------------------------------
# 2. 调旋钮可以修正（系统零位偏移 +1.2mm）-> 重新确认恢复交车
# ---------------------------------------------------------------------------

def test_adjust_knob_fixes_offset_and_reconfirm_resumes(client, bike_id, db_conn):
    report = api_report(client, bike_id)
    ad200 = adapter_id(report, "AD-200")

    # 用 API 中的拉线量构造“实测 = 倍率估值 + 1.2”的系统性零位偏移
    for g in report["gears"]:
        measured = 2.0 * g["cable_pull_mm"] + 1.2
        add_measurement(client, bike_id, ad200, g["index"], measured)

    fresh = api_report(client, bike_id)
    assert fresh["delivery"]["status"] == "paused"  # x=0 下每挡 +1.2 > 0.8

    r200 = next(r for r in fresh["reports"] if r["adapter"]["id"] == ad200)
    assert r200["feasible"] is True
    assert abs(r200["recommended_x_mm"] - (-1.2)) < 1e-6
    assert abs(r200["worst_error_at_recommended_mm"]) < 1e-6

    # 仍按旧旋钮 x=0 确认必须被服务端拒绝，且不新增装车记录
    rejected = confirm(client, bike_id, ad200, 0.0)
    assert "确认被拒绝" in rejected.text
    assert db_conn.execute("SELECT COUNT(*) c FROM installations").fetchone()["c"] == 1

    # 按推荐横移 -1.20mm 重新确认 -> 新记录 #2，交车恢复
    ok = confirm(client, bike_id, ad200, -1.2)
    assert "已确认合格配置" in ok.text
    assert "调节前 0.00mm → 调节后 -1.20mm" in ok.text

    delivery = api_report(client, bike_id)["delivery"]
    assert delivery["status"] == "confirmed"
    assert delivery["installation_id"] == 2

    rows = db_conn.execute("SELECT id, status, knob_x_mm, switch_adapter FROM installations ORDER BY id").fetchall()
    assert [r["status"] for r in rows] == ["paused", "confirmed"]  # 旧记录照留
    assert rows[1]["knob_x_mm"] == -1.2 and rows[1]["switch_adapter"] == 0

    snap = json.loads(db_conn.execute(
        "SELECT snapshot_json s FROM installations WHERE id=2").fetchone()["s"])
    assert all(g["source"] == "measured" for g in snap["gears"])  # 确认以最新读数为准
    assert max(abs(g["error_at_confirmed_x_mm"]) for g in snap["gears"]) < 1e-6

    # 记录页展示恢复状态
    records = client.get(f"/records?bike_id={bike_id}")
    assert "可交车" in records.text


# ---------------------------------------------------------------------------
# 3. 换转接器可以修正（AD-200 实测斜率实为 1.85）-> 换 AD-185 确认恢复
# ---------------------------------------------------------------------------

def test_swap_adapter_fixes_ratio_mismatch(client, bike_id, db_conn):
    report = api_report(client, bike_id)
    ad200 = adapter_id(report, "AD-200")

    # 在旧 AD-200 零位补全 7 挡实测，实测斜率只有 1.80（标称 2.00 的旧件失准）
    for g in report["gears"]:
        add_measurement(client, bike_id, ad200, g["index"], 1.80 * g["cable_pull_mm"])

    fresh = api_report(client, bike_id)
    old_report = next(r for r in fresh["reports"] if r["adapter"]["id"] == ad200)
    assert old_report["feasible"] is False
    assert fresh["delivery"]["status"] == "paused"  # 旧确认 #1 自动暂停

    # 师傅换了一个倍率正确的新转接器，在试配页录入新件（保留原有三行与 id）
    save_data = {
        "tolerance_mm": str(fresh["params"]["tolerance_mm"]),
        "knob_min_mm": str(fresh["params"]["knob_min_mm"]),
        "knob_max_mm": str(fresh["params"]["knob_max_mm"]),
        "current_knob_mm": "0",
        "cog_pos": [str(g["cog_pos_mm"]) for g in fresh["gears"]],
        "cable_pull": [str(g["cable_pull_mm"]) for g in fresh["gears"]],
        "adapter_id": [str(r["adapter"]["id"]) for r in fresh["reports"]] + [""],
        "adapter_name": [r["adapter"]["name"] for r in fresh["reports"]] + ["AD-200R 换新件 2.00"],
        "adapter_ratio": [str(r["adapter"]["ratio"]) for r in fresh["reports"]] + ["2.00"],
    }
    saved = client.post(f"/bikes/{bike_id}/spec", data=save_data, follow_redirects=True)
    assert saved.status_code == 200 and "已保存试配参数" in saved.text

    after_save = api_report(client, bike_id)
    new_ad = next(r for r in after_save["reports"] if "AD-200R" in r["adapter"]["name"])
    assert new_ad["feasible"] is True
    assert abs(new_ad["recommended_x_mm"]) < 1e-9

    plan = after_save["plan"]
    assert plan["feasible"] is True
    assert plan["switch_adapter"] is True
    assert "AD-200R" in plan["chosen_adapter_name"]
    assert abs(plan["x_after_mm"]) < 1e-9

    # 试配页建议卡明确标出“更换转接器”与调节前后横移量
    page = client.get(f"/?bike_id={bike_id}").text
    assert "更换转接器" in page
    assert "调节前横移量" in page and "调节后横移量" in page
    assert "AD-200R 换新件 2.00" in page

    # 确认新转接器、旋钮 0 -> 新装车记录 #2，交车恢复，且记录标明换件
    done = confirm(client, bike_id, new_ad["adapter"]["id"], 0.0)
    assert "已确认合格配置" in done.text

    delivery = api_report(client, bike_id)["delivery"]
    assert delivery["status"] == "confirmed"
    assert "AD-200R" in delivery["adapter_name"]

    new_inst = db_conn.execute("SELECT * FROM installations ORDER BY id DESC LIMIT 1").fetchone()
    assert new_inst["adapter_id"] == new_ad["adapter"]["id"]
    assert new_inst["switch_adapter"] == 1  # 明确记录本次换了转接器
    assert new_inst["status"] == "confirmed"
    # 原 AD-200 失准记录仍保留为 paused
    old = db_conn.execute("SELECT status FROM installations WHERE id=1").fetchone()
    assert old["status"] == "paused"


# ---------------------------------------------------------------------------
# 4. 表单校验与参数保存
# ---------------------------------------------------------------------------

def test_spec_validation_rejects_bad_inputs(client, bike_id):
    bad = client.post(
        f"/bikes/{bike_id}/spec",
        data={
            "tolerance_mm": "0",
            "knob_min_mm": "-6",
            "knob_max_mm": "6",
            "current_knob_mm": "0",
            "cog_pos": ["0", "5.2"],
            "cable_pull": ["0", "2.6"],
            "adapter_id": ["1"],
            "adapter_name": ["AD-200"],
            "adapter_ratio": ["2.0"],
        },
    )
    assert bad.status_code == 400
    assert "输入有误" in bad.text
    report = api_report(client, bike_id)
    assert report["params"]["tolerance_mm"] == 0.8  # 未被保存

    # 旋钮范围颠倒也要报错
    bad2 = client.post(
        f"/bikes/{bike_id}/spec",
        data={
            "tolerance_mm": "0.8",
            "knob_min_mm": "6",
            "knob_max_mm": "-6",
            "cog_pos": ["0"], "cable_pull": ["0"],
            "adapter_name": ["A"], "adapter_ratio": ["1"],
        },
    )
    assert bad2.status_code == 400 and "最小值必须小于最大值" in bad2.text


def test_valid_spec_save_updates_before_after_advice(client, bike_id):
    report = api_report(client, bike_id)
    data = {
        "tolerance_mm": "1.0",
        "knob_min_mm": "-6",
        "knob_max_mm": "6",
        "current_knob_mm": "1.5",
        "cog_pos": [str(g["cog_pos_mm"]) for g in report["gears"]],
        "cable_pull": [str(g["cable_pull_mm"]) for g in report["gears"]],
        "adapter_id": [str(r["adapter"]["id"]) for r in report["reports"]],
        "adapter_name": [r["adapter"]["name"] for r in report["reports"]],
        "adapter_ratio": [str(r["adapter"]["ratio"]) for r in report["reports"]],
    }
    resp = client.post(f"/bikes/{bike_id}/spec", data=data, follow_redirects=True)
    assert resp.status_code == 200
    assert "已保存试配参数" in resp.text

    fresh = api_report(client, bike_id)
    assert fresh["params"]["tolerance_mm"] == 1.0
    assert fresh["params"]["current_knob_mm"] == 1.5
    assert fresh["plan"]["x_before_mm"] == 1.5
    # 种子自带 2 条 AD-200 实测（+0.15 / -0.20），容差放到 1.0 后推荐点约 0.025
    assert abs(fresh["plan"]["x_after_mm"] - 0.025) < 1e-6
    assert abs(fresh["plan"]["delta_mm"] - (-1.475)) < 1e-6

    page = client.get(f"/?bike_id={bike_id}").text
    assert "调节前横移量（当前旋钮）" in page
    assert "+1.50" in page  # 调节前横移量以带符号格式展示


def test_measurement_requires_valid_gear(client, bike_id, db_conn):
    before = db_conn.execute("SELECT COUNT(*) c FROM measurements").fetchone()["c"]
    resp = client.post(
        f"/bikes/{bike_id}/measurements",
        data={"adapter_id": "1", "gear_index": "99", "measured_pos_mm": "1.0"},
        follow_redirects=True,
    )
    assert "挡位编号必须在 1.." in resp.text
    after = db_conn.execute("SELECT COUNT(*) c FROM measurements").fetchone()["c"]
    assert before == after
