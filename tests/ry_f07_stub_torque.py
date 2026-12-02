"""ropeyard-07 · 红测甲（写口假绿）。

能力主链钉：扭矩仪空桩未接通禁自动回填张力。
盯点：外置扭矩仪空桩未接通时，机次不得借缓存/伪造来源把正式张力读数
写进 twist_readings 正式读数区；未接通攻击下正式张力行数保持不变。

甲写法：空桩接通校验与正式张力写入必须同一数据库事务，未接通零新增行。
本模块在修复前应整体挂红（前两测必红），修复后转绿。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile

import pytest
from fastapi.testclient import TestClient

# 每个夹具模块独立隔离库，绝不污染母仓 data/ropeyard.db
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["ROPEYARD_DB"] = _tmp.name

import app as app_mod  # noqa: E402

# 重置进程内连接单例，使本模块请求落到上面的独立库（每模块互不串扰）
app_mod._conn = None

from app import app  # noqa: E402
from backend import stubs_torque, twist_svc  # noqa: E402
from backend.db import bootstrap, connect  # noqa: E402
from backend.rules import RuleError  # noqa: E402

# 与后端来源口径一致：人工录入 vs 外置扭矩仪自动回填
SOURCE_MANUAL = "人工"
SOURCE_AUTO = "扭矩仪自动"

# 种子里机次 2（RUN-2402）运转中、未结批，目标捻度 10.8
OPEN_RUN_ID = 2


@pytest.fixture(scope="module")
def client():
    bootstrap()
    with TestClient(app) as c:
        yield c


def _headers(client: TestClient) -> dict:
    r = client.post("/api/login", json={"username": "foreman", "password": "rope-demo"})
    assert r.status_code == 200, r.text
    return {"X-Token": r.json()["token"]}


def _formal_tension_rows(conn: sqlite3.Connection, run_id: int = OPEN_RUN_ID) -> int:
    """正式读数区 twist_readings 的行数（账实钉在读数落库）。"""
    return conn.execute(
        "SELECT COUNT(*) AS c FROM twist_readings WHERE run_id=?",
        (run_id,),
    ).fetchone()["c"]


def _fresh_conn() -> sqlite3.Connection:
    c = connect()
    c.execute("PRAGMA busy_timeout=5000")
    return c


def test_guard_torque_stub_disconnected_first(client):
    """前置：外置扭矩仪空桩确认未接通（接通态是本卷一切断言的前提）。"""
    h = _headers(client)
    r = client.get("/api/stubs", headers=h)
    assert r.status_code == 200
    torque = r.json()["torque"]
    assert int(torque["connected"]) == 0
    # 直接读空桩通道必须 fail-closed
    rr = client.get("/api/stubs/torque/read", headers=h)
    assert rr.status_code == 400
    assert "未接通" in rr.json()["error"]


def test_auto_backfill_blocked_when_stub_disconnected_http(client):
    """红测甲①：未接通走自动回填接口，正式张力零新增行，整笔 400 拒绝。"""
    h = _headers(client)
    c = _fresh_conn()
    before = _formal_tension_rows(c)

    r = client.post(
        f"/api/twist/runs/{OPEN_RUN_ID}/readings",
        headers=h,
        json={"tpi_value": 10.8, "tension_n": 128.5, "auto": True},
    )
    assert r.status_code == 400, r.text
    assert "扭矩仪" in r.json()["error"] and "未接通" in r.json()["error"]

    c2 = _fresh_conn()
    after = _formal_tension_rows(c2)
    assert after == before, "空桩未通却自动写入正式张力：正式读数区出现新增行"
    # 落库读数不得携带自动回填来源
    leaked = c2.execute(
        "SELECT COUNT(*) AS c FROM twist_readings WHERE run_id=? AND source=?",
        (OPEN_RUN_ID, SOURCE_AUTO),
    ).fetchone()["c"]
    assert leaked == 0, "未接通却落下扭矩仪自动来源的正式读数"
    c.close()
    c2.close()


def test_forged_auto_source_blocked_when_stub_disconnected(client):
    """红测甲②：客户端伪造自动来源/缓存值直推写口，同样不得进正式读数区。"""
    h = _headers(client)
    c = _fresh_conn()
    before = _formal_tension_rows(c)

    # 即便调用方在载荷里自报“扭矩仪自动”并塞入缓存张力，服务端也必须以空桩接通态为准
    r = client.post(
        f"/api/twist/runs/{OPEN_RUN_ID}/readings",
        headers=h,
        json={"tpi_value": 10.8, "tension_n": 999.9, "source": SOURCE_AUTO},
    )
    assert r.status_code == 400, r.text

    c2 = _fresh_conn()
    assert _formal_tension_rows(c2) == before
    c.close()
    c2.close()


def test_service_layer_atomic_check_and_write(client):
    """红测甲③：服务层同事务校验+写入，未接通抛 RuleError 且零新增行。"""
    c = _fresh_conn()
    before = _formal_tension_rows(c)
    with pytest.raises(RuleError):
        # auto=True 触发服务端读取外置扭矩仪；未接通必须 fail-closed
        twist_svc.add_reading(c, OPEN_RUN_ID, 10.8, 0.0, "foreman", auto=True)
    c.rollback()
    assert _formal_tension_rows(c) == before
    c.close()


def test_manual_reading_still_allowed_when_disconnected(client):
    """对照：未接通只禁“自动回填”，人工录入并标明来源仍允许（不得误伤人工通道）。"""
    h = _headers(client)
    c = _fresh_conn()
    before = _formal_tension_rows(c)

    r = client.post(
        f"/api/twist/runs/{OPEN_RUN_ID}/readings",
        headers=h,
        json={"tpi_value": 10.9, "tension_n": 118.0},  # 默认人工
    )
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["source"] == SOURCE_MANUAL

    c2 = _fresh_conn()
    assert _formal_tension_rows(c2) == before + 1
    c.close()
    c2.close()


def test_auto_backfill_succeeds_after_connect(client):
    """接通后同一写路径允许自动回填，来源标明外置扭矩仪，读数取实测而非缓存。"""
    h = _headers(client)
    # 接通空桩
    rc = client.post("/api/stubs/torque", headers=h, json={"connected": True, "note": "夹具接通"})
    assert rc.status_code == 200
    c = _fresh_conn()
    before = _formal_tension_rows(c)

    r = client.post(
        f"/api/twist/runs/{OPEN_RUN_ID}/readings",
        headers=h,
        json={"tpi_value": 10.8, "tension_n": 0.0, "auto": True},
    )
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert item["source"] == SOURCE_AUTO
    assert float(item["tension_n"]) == float(stubs_torque.read_tension(_fresh_conn()))

    c2 = _fresh_conn()
    assert _formal_tension_rows(c2) == before + 1

    # 复位：断开，避免污染同库后续模块语义
    client.post("/api/stubs/torque", headers=h, json={"connected": False, "note": "夹具复位"})
    c.close()
    c2.close()
