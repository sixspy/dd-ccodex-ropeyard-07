"""外置扭矩仪空桩：未接通不得回填机次张力。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from backend.db import row_dict
from backend.rules import RuleError

STUB_NAME = "torque_meter"

# 外置扭矩仪自动回填正式张力时，正式读数区只认这一个来源标；人工通道不得冒用
AUTO_SOURCE = "扭矩仪自动"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def status(conn: sqlite3.Connection) -> dict:
    row = row_dict(
        conn.execute("SELECT * FROM stub_bridge WHERE stub_name=?", (STUB_NAME,)).fetchone()
    )
    if not row:
        # 未登记等同未接通：空桩 fail-closed，绝不映成可回填假绿
        return {
            "stub_name": STUB_NAME,
            "connected": 0,
            "auto_backfill_allowed": 0,
            "note": "未登记",
        }
    # 可回填判定只认真实接通态，由服务端权威给出，桥页不得本地推断/缓存顶替
    connected = 1 if int(row.get("connected") or 0) else 0
    row["auto_backfill_allowed"] = connected
    return row


def set_connected(conn: sqlite3.Connection, connected: bool, note: str = "") -> dict:
    conn.execute(
        "UPDATE stub_bridge SET connected=?, last_ping=?, note=? WHERE stub_name=?",
        (1 if connected else 0, _now(), note or "", STUB_NAME),
    )
    return status(conn)


def auto_backfill_allowed(conn: sqlite3.Connection) -> bool:
    """服务端权威闸门：外置扭矩仪空桩是否允许自动回填张力。只认真实接通态。"""
    st = status(conn)
    return bool(int(st.get("connected") or 0))


def assert_auto_backfill_allowed(conn: sqlite3.Connection) -> None:
    """未接通硬性判否；与正式张力写入在同一数据库事务内调用，未通即零新增行。"""
    if not auto_backfill_allowed(conn):
        raise RuleError(
            "外置扭矩仪空桩未接通，禁止自动回填张力；不得用缓存顶替实测"
        )


def read_tension(conn: sqlite3.Connection) -> float:
    # 读实测通道本身也 fail-closed，杜绝绕过闸门直接取数
    assert_auto_backfill_allowed(conn)
    # 接通后才允许返回示意读数；真实设备对接前仍视为演示通道
    return 128.5


def handbook() -> dict:
    return {
        "name": "扭矩仪桥",
        "rule": "未接通时任何机次张力不得引用外置读数，只许人工录入并标明来源。",
        "fail_closed": True,
    }
