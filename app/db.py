"""SQLite 持久化层：表结构、连接管理与初始化。

保存两类核心记录：
* ``measurements`` —— 补录的单挡零位实测后拨位置（追加写，最新一条生效）；
* ``installations`` / ``delivery_events`` —— 装车确认记录与交车状态流转。

另外 ``original_records`` 专门留存“原装车记录”，只追加、页面只读，
任何试配/补测流程都不会修改或删除它。
"""

from __future__ import annotations

import os
import sqlite3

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
    event           TEXT NOT NULL,  -- confirmed / paused / recheck
    detail          TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
"""


def default_db_path() -> str:
    return os.environ.get(
        "FIT_DB",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "fit.db"),
    )


def connect(db_path: str) -> sqlite3.Connection:
    """打开一个带行工厂与外键的 SQLite 连接。"""
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL：多 worker 下读写并发更稳；busy_timeout 避免短写立刻报 locked
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(db_path: str) -> None:
    """创建表结构（幂等）。"""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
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
        conn.close()
