"""交车复核的并发交叠、版本冲突与崩溃恢复测试。

覆盖题目点名的场景：
1. 正常确认一次（基线）；
2. 补测与确认交叠：旧实现会把超差配置标成可交车，新实现必须串行化；
3. 读取与补测交叠：读侧拿到的是同一时点快照，绝不会读到半成品；
4. 确认期间同车新值先保存（版本落后）：拒绝并支持“用新值复验原设定”；
5. 复核中断 / 重启：未提交事务回滚，沿用上一份完整结果；启动恢复补齐；
6. 暂停时留存当时的逐挡快照，且暂停状态/快照/事件/版本号同事务原子生效。
"""

from __future__ import annotations

import json
import threading

from app import db as dbmod
from app import service
from conftest import adapter_id, add_measurement, api_report, confirm  # type: ignore


def _ad200(client, bike_id: int) -> int:
    return adapter_id(api_report(client, bike_id), "AD-200")


def _bad_gear4_measurement(client, bike_id, ad200):
    # 第 4 挡齿片目标 15.60mm；零位实测 20.00mm -> x=0 时误差 +4.40mm，必超差
    return add_measurement(client, bike_id, ad200, gear=4, pos=20.0)


# ---------------------------------------------------------------------------
# 0. 正常确认一次（基线闭环）
# ---------------------------------------------------------------------------

def test_normal_confirmation_flow(client, bike_id, db_conn):
    ad200 = _ad200(client, bike_id)
    report = api_report(client, bike_id)
    assert report["delivery"]["status"] == "confirmed"
    assert report["data_version"] == 1

    # 用一条仍然合格的补测制造数据变化，再正常确认一次
    add_measurement(client, bike_id, ad200, gear=3, pos=10.45)  # 估值 10.40，+0.05
    report = api_report(client, bike_id)
    assert report["data_version"] == 2
    assert report["delivery"]["status"] == "confirmed"  # 仍在容差内

    resp = confirm(client, bike_id, ad200, 0.0)
    assert "已确认合格配置" in resp.text
    fresh = api_report(client, bike_id)
    assert fresh["delivery"]["status"] == "confirmed"
    assert fresh["delivery"]["installation_id"] == 2

    # 新记录带逐挡快照，且各挡误差都在容差内
    row = db_conn.execute(
        "SELECT snapshot_json s FROM installations WHERE id=2"
    ).fetchone()
    snap = json.loads(row["s"])
    assert len(snap["gears"]) == 7
    assert max(abs(g["error_at_confirmed_x_mm"]) for g in snap["gears"]) <= 0.8 + 1e-9

    # 确认/复核事件齐全
    events = [r["event"] for r in db_conn.execute(
        "SELECT event FROM delivery_events ORDER BY id").fetchall()]
    assert events.count("confirmed") == 2


# ---------------------------------------------------------------------------
# 1. 补测 × 确认交叠：两个独立连接同时操作同一辆车
# ---------------------------------------------------------------------------

def test_measurement_overlapping_confirmation_never_marks_bad_config_deliverable(
    app, client, bike_id, monkeypatch
):
    """确定性地制造“确认进行中补测先提交”的交叠。

    旧实现：确认请求先读旧数据校验通过，补测随后提交，确认仍写 confirmed
    —— 超差配置被标成可交车。新实现：确认在 BEGIN IMMEDIATE 事务内拿车辆
    行锁后才复验；补测事务必须等确认提交，然后在自己的事务内复核暂停它。
    """
    db_path = app.config["DB_PATH"]
    ad200 = _ad200(client, bike_id)

    enter = threading.Event()      # 确认事务已拿到锁
    release = threading.Event()    # 放行确认继续
    measure_done = threading.Event()

    measurement_result: dict = {}
    confirmation_result: dict = {}

    def delayed_confirm_hook(conn, bid):
        enter.set()
        # 等待补测线程尝试写入并被写锁挡住，再放行确认
        assert release.wait(timeout=10)

    monkeypatch.setattr(service.HOOKS, "on_confirm_txn_entered", delayed_confirm_hook)

    def measurement_worker():
        # 独立连接（独立线程，不用 Flask g 的请求级连接）
        c = dbmod.connect(db_path)
        try:
            enter.wait(timeout=10)
            # 此时确认事务持有写锁；写入会在 busy_timeout 内等待
            with dbmod.write_tx(c):
                c.execute(
                    """INSERT INTO measurements
                       (bike_id, adapter_id, gear_index, measured_pos_mm, note)
                       VALUES (?, ?, 4, 20.0, '并发补测')""",
                    (bike_id, ad200),
                )
                service.bump_data_version(c, bike_id)
                service.reevaluate_bike(c, bike_id)
            measure_done.set()
        except Exception as exc:  # pragma: no cover - 失败时记录异常
            measurement_result["error"] = repr(exc)
            enter.set()
            release.set()
        finally:
            c.close()

    def confirmation_worker():
        try:
            resp = client.post(
                f"/bikes/{bike_id}/confirm",
                data={"adapter_id": str(ad200), "knob_x_mm": "0.000",
                      "data_version": "1"},
            )
            confirmation_result["status_code"] = resp.status_code
        except Exception as exc:  # pragma: no cover
            confirmation_result["error"] = repr(exc)

    t_measure = threading.Thread(target=measurement_worker)
    t_confirm = threading.Thread(target=confirmation_worker)

    t_confirm.start()
    assert enter.wait(timeout=10)          # 确认先拿到写锁
    t_measure.start()
    # 给补测线程时间走到写锁等待处（它应被阻塞，measure_done 不会被置位）
    assert not measure_done.wait(timeout=1.0)
    release.set()                          # 放行确认
    t_confirm.join(timeout=10)
    t_measure.join(timeout=15)

    assert "error" not in confirmation_result, confirmation_result
    assert "error" not in measurement_result, measurement_result
    assert measure_done.is_set()

    # 最终状态：补测的复核必须把确认记录暂停（#2 若存在则为 paused），
    # 绝不能出现“含 20.00mm 补测的数据下仍 confirmed”的记录
    fresh = api_report(client, bike_id)
    assert fresh["delivery"]["status"] == "paused"
    assert fresh["data_version"] == 2
    assert "第 4 挡" in fresh["delivery"]["pause_reason"]

    # 直接核对库内不变式：所有 confirmed 记录在最新读数下必须逐挡合格
    conn = dbmod.connect(db_path)
    try:
        _assert_all_confirmed_still_valid(conn, bike_id)
        statuses = conn.execute(
            "SELECT id, status FROM installations ORDER BY id"
        ).fetchall()
        # 两种合法时序都接受，但最新一条必须 paused
        assert statuses[-1]["status"] == "paused", [dict(s) for s in statuses]
        latest = conn.execute(
            "SELECT * FROM installations ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert latest["pause_snapshot_json"] is not None
        pause_snap = json.loads(latest["pause_snapshot_json"])
        gear4 = next(g for g in pause_snap["gears"] if g["gear_index"] == 4)
        assert abs(gear4["error_at_knob_x_mm"] - 4.4) < 1e-9
        assert gear4["within_tolerance"] is False
    finally:
        conn.close()


def test_confirmation_blocked_by_inflight_measurement_then_rejects_stale_setting(
    app, client, bike_id, monkeypatch
):
    """反向交叠：补测先拿到写锁且保持打开，确认必须等待；

    补测提交后确认才拿到锁，并在事务内看到最新读数 -> 原 x=0 设定复验
    超限被拒（不写记录），绝不会按旧读数放行。
    """
    db_path = app.config["DB_PATH"]
    ad200 = _ad200(client, bike_id)

    measured = threading.Event()   # 补测事务已插入读数并持有写锁
    release = threading.Event()    # 放行补测事务继续复核并提交
    measure_error: list = []

    def hook(conn, bid):
        measured.set()
        assert release.wait(timeout=10)

    monkeypatch.setattr(service.HOOKS, "on_measurement_inserted", hook)

    def measurement_worker():
        c = dbmod.connect(db_path)
        try:
            with dbmod.write_tx(c):
                c.execute(
                    """INSERT INTO measurements
                       (bike_id, adapter_id, gear_index, measured_pos_mm, note)
                       VALUES (?, ?, 4, 20.0, '持锁补测')""",
                    (bike_id, ad200),
                )
                service.HOOKS.on_measurement_inserted(c, bike_id)
                service.bump_data_version(c, bike_id)
                service.reevaluate_bike(c, bike_id)
        except Exception as exc:  # pragma: no cover
            measure_error.append(repr(exc))
        finally:
            c.close()

    t_measure = threading.Thread(target=measurement_worker)
    t_measure.start()
    assert measured.wait(timeout=10)      # 补测已持锁，尚未提交

    # 此刻发起确认：写锁被占用，只能在 busy_timeout 内等待；
    # 用独立线程发起，主线程随后释放补测锁
    confirm_out: dict = {}

    def confirm_worker():
        confirm_out["resp"] = client.post(
            f"/bikes/{bike_id}/confirm",
            data={"adapter_id": str(ad200), "knob_x_mm": "0.000",
                  "data_version": "1"},
            follow_redirects=False,
        )

    t_confirm = threading.Thread(target=confirm_worker)
    t_confirm.start()
    release.set()                          # 补测继续复核并提交
    t_measure.join(timeout=15)
    t_confirm.join(timeout=20)

    assert not measure_error, measure_error
    assert "resp" in confirm_out
    resp = confirm_out["resp"]
    # 确认拿到锁后发现：补测已把版本推进到 v2，自己带的是 v1 ->
    # 按设计先返回“版本落后”引导（而不是默默用旧值放行）
    assert resp.status_code == 302
    assert "stale=1" in resp.headers["Location"]

    # 师傅选择“用最新读数复验原设定”：新读数下 x=0 超限 -> 拒绝且不落库
    reused = client.post(
        f"/bikes/{bike_id}/confirm",
        data={"adapter_id": str(ad200), "knob_x_mm": "0.000",
              "data_version": "1", "use_latest": "1"},
        follow_redirects=True,
    )
    assert "确认被拒绝" in reused.text
    fresh = api_report(client, bike_id)
    assert fresh["delivery"]["status"] == "paused"

    conn = dbmod.connect(db_path)
    try:
        # 被拒绝的确认不新增装车记录（仍只有种子 #1，且已暂停）
        n = conn.execute("SELECT COUNT(*) c FROM installations").fetchone()["c"]
        assert n == 1
        _assert_all_confirmed_still_valid(conn, bike_id)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. 读取 × 补测交叠：读侧一致快照
# ---------------------------------------------------------------------------

def test_reader_sees_consistent_snapshot_while_measurement_tx_is_open(
    app, client, bike_id, monkeypatch
):
    db_path = app.config["DB_PATH"]
    ad200 = _ad200(client, bike_id)
    entered = threading.Event()
    release = threading.Event()

    def hook(conn, bid):
        entered.set()
        release.wait(timeout=10)

    monkeypatch.setattr(service.HOOKS, "on_measurement_inserted", hook)

    reader_seen: list = []
    read_errors: list = []

    def reader_worker():
        try:
            for _ in range(5):
                r = client.get(f"/api/bikes/{bike_id}/report")
                data = r.get_json()
                reader_seen.append(
                    (data["data_version"], data["delivery"]["status"])
                )
        except Exception as exc:  # pragma: no cover
            read_errors.append(repr(exc))

    t_reader = threading.Thread(target=reader_worker)
    t_reader.start()
    # 发起补测（事务在钩子处保持打开，未提交）
    t_measure = threading.Thread(
        target=_bad_gear4_measurement, args=(client, bike_id, ad200)
    )
    t_measure.start()
    assert entered.wait(timeout=10)
    t_reader.join(timeout=10)
    release.set()
    t_measure.join(timeout=15)

    assert not read_errors, read_errors
    # 写事务未提交期间，读者只能看到旧的完整状态 v1/confirmed
    assert reader_seen, "读者应至少完成一次快照读"
    assert all(version == 1 and status == "confirmed"
               for version, status in reader_seen), reader_seen

    # 提交后再读，看到新的完整状态 v2/paused
    fresh = api_report(client, bike_id)
    assert (fresh["data_version"], fresh["delivery"]["status"]) == (2, "paused")


def test_three_views_return_same_point_in_time_data(client, bike_id):
    """试配页、记录页、报告接口在同一请求内数据与状态时点一致。"""
    ad200 = _ad200(client, bike_id)
    _bad_gear4_measurement(client, bike_id, ad200)

    api = api_report(client, bike_id)
    index = client.get(f"/?bike_id={bike_id}").text
    records = client.get(f"/records?bike_id={bike_id}").text

    assert api["data_version"] == 2
    assert "v2" in index and "v2" in records
    assert api["delivery"]["status"] == "paused"
    assert "已暂停交车" in index
    assert "暂停交车" in records
    # 同一时点的同一份逐挡数据（第 4 挡实测 20.00 在两个页面都可见）
    assert "20.00" in index and "20.00" in records
    # 记录页能展开暂停快照
    assert "暂停时逐挡快照" in records


# ---------------------------------------------------------------------------
# 3. 确认期间同车新值先保存：版本落后处理
# ---------------------------------------------------------------------------

def test_stale_confirmation_is_refused_and_can_reuse_latest_values(
    app, client, bike_id
):
    db_path = app.config["DB_PATH"]
    ad200 = _ad200(client, bike_id)

    # 师傅打开确认页时数据版本为 v1；随后同车先保存了一条（仍合格的）补测
    writer = dbmod.connect(db_path)
    try:
        with dbmod.write_tx(writer):
            writer.execute(
                """INSERT INTO measurements
                   (bike_id, adapter_id, gear_index, measured_pos_mm, note)
                   VALUES (?, ?, 1, 0.10, '确认期间先保存的新值')""",
                (bike_id, ad200),
            )
            service.bump_data_version(writer, bike_id)
            service.reevaluate_bike(writer, bike_id)
    finally:
        writer.close()

    # 用旧版本号 v1 提交确认 -> 拒绝且不落库，引导刷新或用新值复验
    stale = client.post(
        f"/bikes/{bike_id}/confirm",
        data={"adapter_id": str(ad200), "knob_x_mm": "0.000",
              "data_version": "1"},
        follow_redirects=False,
    )
    assert stale.status_code == 302
    assert "stale=1" in stale.headers["Location"]
    conn = dbmod.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) c FROM installations").fetchone()["c"] == 1
    finally:
        conn.close()

    # 跟随重定向后的页面给出两个选项
    page = client.get(stale.headers["Location"]).text
    assert "确认期间试配数据已更新" in page
    assert "用最新读数复验该设定" in page

    # 选项 A：带 use_latest=1 用新值复验原设定（0.10mm 偏移仍合格）
    reused = client.post(
        f"/bikes/{bike_id}/confirm",
        data={"adapter_id": str(ad200), "knob_x_mm": "0.000",
              "data_version": "1", "use_latest": "1"},
        follow_redirects=True,
    )
    assert "已确认合格配置" in reused.text
    fresh = api_report(client, bike_id)
    assert fresh["delivery"]["status"] == "confirmed"
    assert fresh["delivery"]["installation_id"] == 2

    conn = dbmod.connect(db_path)
    try:
        event = conn.execute(
            "SELECT detail FROM delivery_events WHERE event='confirmed' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()["detail"]
        assert "用最新读数复验原设定" in event
    finally:
        conn.close()


def test_stale_confirmation_reuse_latest_still_rejects_out_of_tolerance(
    app, client, bike_id
):
    """版本落后且新值已使原设定超差时，即使用新值复验也必须拒绝。"""
    db_path = app.config["DB_PATH"]
    ad200 = _ad200(client, bike_id)
    writer = dbmod.connect(db_path)
    try:
        with dbmod.write_tx(writer):
            writer.execute(
                """INSERT INTO measurements
                   (bike_id, adapter_id, gear_index, measured_pos_mm, note)
                   VALUES (?, ?, 4, 20.0, '超差新值')""",
                (bike_id, ad200),
            )
            service.bump_data_version(writer, bike_id)
            service.reevaluate_bike(writer, bike_id)
    finally:
        writer.close()

    resp = client.post(
        f"/bikes/{bike_id}/confirm",
        data={"adapter_id": str(ad200), "knob_x_mm": "0.000",
              "data_version": "1", "use_latest": "1"},
        follow_redirects=True,
    )
    assert "确认被拒绝" in resp.text
    conn = dbmod.connect(db_path)
    try:
        # 没有新增 confirmed 记录，最新状态保持暂停
        assert conn.execute("SELECT COUNT(*) c FROM installations").fetchone()["c"] == 1
        _assert_all_confirmed_still_valid(conn, bike_id)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. 复核中断 / 重启：原子性 + 启动恢复
# ---------------------------------------------------------------------------

def test_interrupted_measurement_txn_rolls_back_keeping_last_complete_result(
    app, client, bike_id, monkeypatch
):
    """模拟补测事务在复核中途崩溃：所有改动回滚，沿用上一份完整结果。"""
    db_path = app.config["DB_PATH"]
    ad200 = _ad200(client, bike_id)

    class Boom(RuntimeError):
        pass

    def boom(conn, bid):
        # 补测行已写入同一事务，但提交前抛错 -> 整个事务回滚
        raise Boom("模拟进程在复核前被杀死")

    monkeypatch.setattr(service.HOOKS, "on_measurement_inserted", boom)

    # 视图内异常由 Flask 转成 500；teardown 会回滚未提交事务
    resp = client.post(
        f"/bikes/{bike_id}/measurements",
        data={"adapter_id": str(ad200), "gear_index": "4",
              "measured_pos_mm": "20.000", "note": "崩溃演练"},
    )
    assert resp.status_code == 500

    conn = dbmod.connect(db_path)
    try:
        # 补测行、版本号、暂停状态全部不存在：库内仍是上一份完整结果
        assert conn.execute(
            "SELECT COUNT(*) c FROM measurements WHERE note='并发补测' "
            "OR measured_pos_mm=20.0"
        ).fetchone()["c"] == 0
        version = conn.execute(
            "SELECT data_version FROM bike_data_versions WHERE bike_id=?",
            (bike_id,),
        ).fetchone()["data_version"]
        assert version == 1
        inst = conn.execute("SELECT * FROM installations WHERE id=1").fetchone()
        assert inst["status"] == "confirmed"
        assert inst["pause_snapshot_json"] is None
        _assert_all_confirmed_still_valid(conn, bike_id)
    finally:
        conn.close()

    # 接口侧同样呈现旧的完整状态
    fresh = api_report(client, bike_id)
    assert fresh["data_version"] == 1
    assert fresh["delivery"]["status"] == "confirmed"


def test_restart_recovery_picks_up_unprocessed_out_of_tolerance(app, bike_id):
    """重启恢复：库内存在未被复核处理的超差读数时，启动复核补齐暂停。

    模拟“旧版本/外部写入”留下的状态——直接写一条超差实测但不触发复核，
    然后重新跑应用启动流程，恢复逻辑应把 confirmed 记录暂停并留快照/事件，
    且重启幂等（再跑一次不会重复写事件）。
    """
    db_path = app.config["DB_PATH"]
    conn = dbmod.connect(db_path)
    try:
        ad200 = conn.execute(
            "SELECT id FROM adapters WHERE bike_id=? ORDER BY id LIMIT 1",
            (bike_id,),
        ).fetchone()["id"]
        with dbmod.write_tx(conn):
            conn.execute(
                """INSERT INTO measurements
                   (bike_id, adapter_id, gear_index, measured_pos_mm, note)
                   VALUES (?, ?, 4, 20.0, '外部写入待恢复')""",
                (bike_id, ad200),
            )
            service.bump_data_version(conn, bike_id)
            # 故意不调用 reevaluate_bike，模拟上次运行复核未做完
    finally:
        conn.close()

    # 重启：与 create_app 末尾相同的恢复入口
    paused_map = service.recover_pending_rechecks(db_path)
    assert bike_id in paused_map
    assert paused_map[bike_id][0]["installation_id"] == 1

    conn = dbmod.connect(db_path)
    try:
        inst = conn.execute("SELECT * FROM installations WHERE id=1").fetchone()
        assert inst["status"] == "paused"
        assert inst["pause_snapshot_json"] is not None
        events_before = conn.execute(
            "SELECT COUNT(*) c FROM delivery_events WHERE event='paused'"
        ).fetchone()["c"]
        assert events_before == 1
    finally:
        conn.close()

    # 再次重启（幂等）：不再产生新的暂停事件，状态保持
    again = service.recover_pending_rechecks(db_path)
    assert again == {}
    conn = dbmod.connect(db_path)
    try:
        events_after = conn.execute(
            "SELECT COUNT(*) c FROM delivery_events WHERE event='paused'"
        ).fetchone()["c"]
        assert events_after == events_before == 1
        assert conn.execute(
            "SELECT status FROM installations WHERE id=1"
        ).fetchone()["status"] == "paused"
    finally:
        conn.close()


def test_create_app_runs_startup_recovery_on_existing_db(tmp_path):
    """整个应用工厂在旧库上启动时自动执行恢复（含 schema 迁移）。"""
    from app.main import create_app

    db_path = str(tmp_path / "recover.db")
    first = create_app(db_path=db_path)
    conn = dbmod.connect(db_path)
    try:
        bike_id = conn.execute("SELECT id FROM bikes LIMIT 1").fetchone()["id"]
        ad200 = conn.execute(
            "SELECT id FROM adapters WHERE bike_id=? ORDER BY id LIMIT 1",
            (bike_id,),
        ).fetchone()["id"]
        with dbmod.write_tx(conn):
            conn.execute(
                """INSERT INTO measurements
                   (bike_id, adapter_id, gear_index, measured_pos_mm, note)
                   VALUES (?, ?, 4, 20.0, '待恢复')""",
                (bike_id, ad200),
            )
            service.bump_data_version(conn, bike_id)
    finally:
        conn.close()

    # 重新 create_app 模拟进程重启
    second = create_app(db_path=db_path)
    conn = dbmod.connect(db_path)
    try:
        inst = conn.execute("SELECT status FROM installations WHERE id=1").fetchone()
        assert inst["status"] == "paused"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. 原子性：暂停状态、快照、事件、版本号同生共死
# ---------------------------------------------------------------------------

def test_pause_state_snapshot_event_and_version_commit_together(
    client, bike_id, db_conn
):
    ad200 = _ad200(client, bike_id)
    _bad_gear4_measurement(client, bike_id, ad200)

    inst = db_conn.execute("SELECT * FROM installations WHERE id=1").fetchone()
    assert inst["status"] == "paused"
    assert inst["pause_reason"] and "4.40" in inst["pause_reason"]
    snap = json.loads(inst["pause_snapshot_json"])
    assert snap["reading_basis"].startswith("暂停事务内")
    assert len(snap["gears"]) == 7
    bad = next(g for g in snap["gears"] if g["gear_index"] == 4)
    assert bad["source"] == "measured" and abs(bad["baseline_mm"] - 20.0) < 1e-9

    event = db_conn.execute(
        "SELECT event, detail FROM delivery_events WHERE installation_id=1 "
        "AND event='paused'"
    ).fetchone()
    assert event is not None and "复核失准" in event["detail"]

    version = db_conn.execute(
        "SELECT data_version FROM bike_data_versions WHERE bike_id=?",
        (bike_id,),
    ).fetchone()["data_version"]
    assert version == 2


def test_manual_recheck_logs_event_and_keeps_good_state(client, bike_id, db_conn):
    resp = client.post(f"/bikes/{bike_id}/recheck", follow_redirects=True)
    assert resp.status_code == 200
    row = db_conn.execute(
        "SELECT event, detail FROM delivery_events WHERE event='recheck' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row is not None and "均合格" in row["detail"]
    assert api_report(client, bike_id)["delivery"]["status"] == "confirmed"


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _assert_all_confirmed_still_valid(conn, bike_id: int) -> None:
    """核心不变式：任何 confirmed 装车记录在库内最新读数下必须逐挡合格。

    没有 confirmed 记录（全部已暂停）时不变式真空成立。
    """
    from app import fit

    params = service.load_params(conn, bike_id)
    gears = service.load_gears(conn, bike_id)
    adapters = {a.id: a for a in service.load_adapters(conn, bike_id)}
    meas = service.latest_measurement_map(conn, bike_id)
    rows = conn.execute(
        "SELECT * FROM installations WHERE bike_id=? AND status='confirmed'",
        (bike_id,),
    ).fetchall()
    for inst in rows:
        adapter = adapters[inst["adapter_id"]]
        ok, violations = fit.check_configuration(
            gears, adapter, params, meas.get(adapter.id, {}),
            float(inst["knob_x_mm"]),
        )
        assert ok, (
            f"confirmed 记录 #{inst['id']} 在最新读数下超差：{violations}"
        )
