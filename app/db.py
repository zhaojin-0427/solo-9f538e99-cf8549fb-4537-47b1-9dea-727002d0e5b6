"""SQLite 持久化层：表结构、连接管理与初始化。

保存两类核心记录：
* ``measurements`` —— 补录的单挡零位实测后拨位置（追加写，最新一条生效）；
* ``installations`` / ``delivery_events`` —— 装车确认记录与交车状态流转。

另外 ``original_records`` 专门留存“原装车记录”，只追加、页面只读，
任何试配/补测流程都不会修改或删除它。

并发与一致性约定（交车复核正确性的关键）：

* 所有会改变试配数据或交车状态的请求，都通过 :func:`write_tx` 以
  ``BEGIN IMMEDIATE`` 开启**单一写事务**：新读数、复核后的交车状态、
  暂停逐挡快照与流转事件在同一事务内一起生效，要么全部可见要么全部回滚，
  进程在中途崩溃不会留下“新值已存、复核未做完”的半成品。
* 所有展示/报告请求通过 :func:`snapshot_read` 开启一致快照事务，
  一次请求内的全部 SELECT 看到的是同一时点的数据与交车状态。
* 每辆车在 ``bike_data_versions`` 维护一个单调递增的试配数据版本号，
  任何补测/参数保存/在装切换都会使其 +1（与业务写在同一事务内）；
  确认表单携带打开页面时的版本，提交时若发现版本已落后，师傅可选择
  用最新值复验原设定，或刷新页面后再确认，避免拿旧读数确认新状态。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from flask import current_app, g

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS bikes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    note        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS bike_params (
    bike_id          INTEGER PRIMARY KEY REFERENCES bikes(id) ON DELETE CASCADE,
    tolerance_mm     REAL NOT NULL DEFAULT 0.8,
    knob_min_mm      REAL NOT NULL DEFAULT -6.0,
    knob_max_mm      REAL NOT NULL DEFAULT 6.0,
    current_knob_mm  REAL NOT NULL DEFAULT 0.0,
    updated_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS gear_specs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    bike_id         INTEGER NOT NULL REFERENCES bikes(id) ON DELETE CASCADE,
    gear_index      INTEGER NOT NULL,
    cog_pos_mm      REAL NOT NULL,
    cable_pull_mm   REAL NOT NULL,
    UNIQUE (bike_id, gear_index)
);

CREATE TABLE IF NOT EXISTS adapters (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bike_id     INTEGER NOT NULL REFERENCES bikes(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    ratio       REAL NOT NULL,
    is_current  INTEGER NOT NULL DEFAULT 0,
    note        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (bike_id, name)
);

CREATE TABLE IF NOT EXISTS measurements (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    bike_id          INTEGER NOT NULL REFERENCES bikes(id) ON DELETE CASCADE,
    adapter_id       INTEGER NOT NULL REFERENCES adapters(id) ON DELETE CASCADE,
    gear_index       INTEGER NOT NULL,
    measured_pos_mm  REAL NOT NULL,
    measured_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    note             TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_measurements_latest
    ON measurements (bike_id, adapter_id, gear_index, id);

-- 原装车记录：历史存档，只允许追加，不提供编辑/删除入口
CREATE TABLE IF NOT EXISTS original_records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    bike_id       INTEGER NOT NULL REFERENCES bikes(id) ON DELETE CASCADE,
    title         TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    note          TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- 装车记录：每次师傅确认合格配置都新增一行（历史照留），
-- status 反映该次确认在“最新读数”下的交车状态。
-- pause_snapshot_json：被暂停那一刻的逐挡快照（与暂停状态在同一事务写入）。
CREATE TABLE IF NOT EXISTS installations (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    bike_id          INTEGER NOT NULL REFERENCES bikes(id) ON DELETE CASCADE,
    adapter_id       INTEGER NOT NULL REFERENCES adapters(id),
    adapter_name     TEXT NOT NULL,
    ratio            REAL NOT NULL,
    x_before_mm      REAL,
    knob_x_mm        REAL NOT NULL,          -- 确认时的旋钮横移（调节后）
    tolerance_mm     REAL NOT NULL,
    knob_min_mm      REAL NOT NULL,
    knob_max_mm      REAL NOT NULL,
    switch_adapter   INTEGER NOT NULL DEFAULT 0,
    snapshot_json    TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'confirmed'
                     CHECK (status IN ('confirmed', 'paused')),
    pause_reason     TEXT,
    pause_snapshot_json TEXT,
    confirmed_by     TEXT NOT NULL DEFAULT '修车师傅',
    created_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    status_changed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_installations_bike
    ON installations (bike_id, id);

CREATE TABLE IF NOT EXISTS delivery_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    bike_id         INTEGER NOT NULL REFERENCES bikes(id) ON DELETE CASCADE,
    installation_id INTEGER REFERENCES installations(id) ON DELETE SET NULL,
    event           TEXT NOT NULL,  -- confirmed / paused / recheck / resumed
    detail          TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- 每辆车的试配数据版本：任何补测/参数保存/在装切换都在同一写事务内 +1。
-- 确认请求携带打开页面时的版本，用于发现“确认期间同车新值已先保存”。
CREATE TABLE IF NOT EXISTS bike_data_versions (
    bike_id       INTEGER PRIMARY KEY REFERENCES bikes(id) ON DELETE CASCADE,
    data_version  INTEGER NOT NULL DEFAULT 1
);
"""


def default_db_path() -> str:
    return os.environ.get(
        "FIT_DB",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "fit.db"),
    )


def connect(db_path: str) -> sqlite3.Connection:
    """打开一个带行工厂与外键的 SQLite 连接。

    ``isolation_level=None`` 关闭 Python sqlite3 的隐式事务，让代码用
    显式 ``BEGIN``/``COMMIT`` 管理事务，避免隐式事务与写锁升级互相干扰。
    """
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL：多 worker 下读写并发更稳；busy_timeout 避免短写立刻报 locked
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(db_path: str) -> None:
    """创建表结构（幂等），并对旧库做轻量迁移。"""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.executescript(SCHEMA_SQL)
        # 旧库迁移：暂停逐挡快照列（CREATE TABLE IF NOT EXISTS 不会补列）
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(installations)").fetchall()}
        if "pause_snapshot_json" not in cols:
            conn.execute("ALTER TABLE installations ADD COLUMN pause_snapshot_json TEXT")
        # 为旧库里已有的车辆补出版本行（新版本库由建表语句负责）
        conn.execute(
            """INSERT INTO bike_data_versions (bike_id, data_version)
               SELECT b.id, 1 FROM bikes b
               WHERE NOT EXISTS (
                   SELECT 1 FROM bike_data_versions v WHERE v.bike_id = b.id
               )"""
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_db() -> sqlite3.Connection:
    """请求级连接（Flask g）。"""
    if "db" not in g:
        g.db = connect(current_app.config["DB_PATH"])
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        # 异常路径兜底：任何未完成的事务一律回滚，不把半成品状态留在库中
        try:
            if conn.in_transaction:
                conn.rollback()
        finally:
            conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式写事务（``BEGIN IMMEDIATE``）。

    进入即获取保留写锁，同一辆车的补测/参数保存/确认因此被数据库串行化；
    块内所有写入（新读数、复核状态、快照、事件、版本号）要么一起提交，
    要么一起回滚。若调用方已持有事务（例如服务层内部组合操作），
    则复用外层事务，不重复开启。
    """
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@contextmanager
def snapshot_read(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """一致快照读事务：一次请求内全部 SELECT 看到同一时点的数据。

    WAL 下读不会阻塞写、写也不会阻塞读；读事务期间其他连接的提交对本
    事务不可见，从而保证试配页/记录页/报告接口内“试配数据 + 交车状态”
    来自同一时点。已在事务中时复用外层事务。
    """
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
