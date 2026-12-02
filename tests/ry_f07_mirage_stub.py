"""ropeyard-07 · 红测乙（通码假绿 / 空桩桥假绿）。

盯点：空桩桥页把“未接通”映成“可自动回填”的假绿。
假绿分治：本卷只钉空桩服务（stubs_torque）这一路的权威接通态与可回填判定，
写口那一路在 ry_f07_stub_torque.py 钉，两者分属不同服务。

修复前：/api/stubs 不回服务端权威 auto_backfill_allowed，stubs_torque 也没有
闸门函数，本模块整体挂红。修复后：未通必报不可回填（红灯），接通才转绿，
且判定只认真实接通态、不认任何缓存/粘滞位。
"""
from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["ROPEYARD_DB"] = _tmp.name

import app as app_mod  # noqa: E402

app_mod._conn = None  # 本模块独立库，重置连接单例

from app import app  # noqa: E402
from backend import stubs_torque  # noqa: E402
from backend.db import bootstrap, connect  # noqa: E402
from backend.rules import RuleError  # noqa: E402


@pytest.fixture(scope="module")
def client():
    bootstrap()
    # 模块起点强制外置扭矩仪空桩断开，杜绝跨模块粘滞态
    c = connect()
    c.execute(
        "UPDATE stub_bridge SET connected=0 WHERE stub_name=?",
        (stubs_torque.STUB_NAME,),
    )
    c.commit()
    c.close()
    with TestClient(app) as cl:
        yield cl


def _headers(client: TestClient) -> dict:
    r = client.post("/api/login", json={"username": "foreman", "password": "rope-demo"})
    assert r.status_code == 200, r.text
    return {"X-Token": r.json()["token"]}


def test_bridge_reports_no_auto_backfill_when_disconnected(client):
    """红测乙①：未接通时空桩桥必须显式报“不可自动回填”，不得呈现可回填假绿。"""
    h = _headers(client)
    r = client.get("/api/stubs", headers=h)
    assert r.status_code == 200
    torque = r.json()["torque"]
    assert int(torque["connected"]) == 0
    # 修复前无此字段 → KeyError 挂红；修复后服务端权威红灯
    assert int(torque["auto_backfill_allowed"]) == 0


def test_service_gate_is_authoritative_red(client):
    """红测乙②：服务层闸门在未接通时硬性判否并抛 RuleError，而非返回粘滞绿。"""
    c = connect()
    try:
        assert stubs_torque.auto_backfill_allowed(c) is False
        with pytest.raises(RuleError) as ei:
            stubs_torque.assert_auto_backfill_allowed(c)
        assert "扭矩仪" in str(ei.value) and "未接通" in str(ei.value)
        # 读实测通道同样 fail-closed
        with pytest.raises(RuleError):
            stubs_torque.read_tension(c)
    finally:
        c.close()


def test_disconnected_state_cannot_be_mirrored_green(client):
    """红测乙③（假绿复现）：未接通下任何“可回填”呈现都必须被服务端否决。

    模拟桥页/调用方拿缓存或粘滞位想把未通映成可回填：服务端只认真实接通态，
    闸门、状态载荷、实测读口三处一律红灯，无处可得假绿。
    """
    h = _headers(client)
    c = connect()
    try:
        # 即便存在历史“演示接通”备注等缓存痕迹，connected 仍为 0，闸门不得转绿
        c.execute(
            "UPDATE stub_bridge SET note=?, last_ping=? WHERE stub_name=?",
            ("历史演示接通缓存", "2026-01-01T00:00:00Z", stubs_torque.STUB_NAME),
        )
        c.commit()
        assert stubs_torque.auto_backfill_allowed(c) is False
    finally:
        c.close()

    r = client.get("/api/stubs", headers=h)
    torque = r.json()["torque"]
    assert int(torque["connected"]) == 0
    assert int(torque["auto_backfill_allowed"]) == 0

    rr = client.get("/api/stubs/torque/read", headers=h)
    assert rr.status_code == 400
    assert "未接通" in rr.json()["error"]


def test_gate_turns_green_only_after_real_connect_then_red_again(client):
    """对照：真实接通才转绿且可实测；断开后立即回红，证明无缓存顶替粘滞。"""
    h = _headers(client)
    client.post("/api/stubs/torque", headers=h, json={"connected": True, "note": "夹具接通"})
    c = connect()
    try:
        assert stubs_torque.auto_backfill_allowed(c) is True
        assert isinstance(stubs_torque.read_tension(c), float)
    finally:
        c.close()
    r = client.get("/api/stubs", headers=h)
    assert int(r.json()["torque"]["auto_backfill_allowed"]) == 1

    client.post("/api/stubs/torque", headers=h, json={"connected": False, "note": "夹具复位"})
    c2 = connect()
    try:
        assert stubs_torque.auto_backfill_allowed(c2) is False
    finally:
        c2.close()
    r2 = client.get("/api/stubs", headers=h)
    assert int(r2.json()["torque"]["auto_backfill_allowed"]) == 0


def test_handbook_remains_fail_closed(client):
    """手册口径必须保留 fail_closed，不许只改桥提示而放松闸门。"""
    h = _headers(client)
    r = client.get("/api/stubs", headers=h)
    books = {b["name"]: b for b in r.json()["handbooks"]}
    torque_book = books[stubs_torque.handbook()["name"]]
    assert torque_book["fail_closed"] is True
