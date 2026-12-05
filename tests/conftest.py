"""pytest 公共夹具：每个测试使用独立的临时 SQLite，并自动播种样车。"""

from __future__ import annotations

import os

# 避免 import app.main 时创建/播种仓库内的 data/fit.db
os.environ.setdefault("FIT_DB", "/tmp/cable-adapter-fit-import-default.db")

import pytest  # noqa: E402

from app import db as dbmod  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    application = create_app(db_path=str(tmp_path / "test_fit.db"))
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def bike_id(app):
    conn = dbmod.connect(app.config["DB_PATH"])
    try:
        row = conn.execute("SELECT id FROM bikes ORDER BY id LIMIT 1").fetchone()
        assert row is not None
        return int(row["id"])
    finally:
        conn.close()


@pytest.fixture()
def db_conn(app):
    conn = dbmod.connect(app.config["DB_PATH"])
    yield conn
    conn.close()


def api_report(client, bike_id: int) -> dict:
    resp = client.get(f"/api/bikes/{bike_id}/report")
    assert resp.status_code == 200, resp.data
    return resp.get_json()


def adapter_id(report: dict, name_part: str) -> int:
    for item in report["reports"]:
        if name_part in item["adapter"]["name"]:
            return int(item["adapter"]["id"])
    raise AssertionError(f"未找到名称包含 {name_part!r} 的转接器：{[r['adapter']['name'] for r in report['reports']]}")


def add_measurement(client, bike_id: int, adapter: int, gear: int, pos: float,
                    note: str = "pytest 补测"):
    return client.post(
        f"/bikes/{bike_id}/measurements",
        data={
            "adapter_id": str(adapter),
            "gear_index": str(gear),
            "measured_pos_mm": f"{pos:.3f}",
            "note": note,
        },
        follow_redirects=True,
    )


def confirm(client, bike_id: int, adapter: int, x: float):
    return client.post(
        f"/bikes/{bike_id}/confirm",
        data={"adapter_id": str(adapter), "knob_x_mm": f"{x:.3f}"},
        follow_redirects=True,
    )
