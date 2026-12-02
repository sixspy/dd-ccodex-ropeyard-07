"""ropeyard-07 · 争用红测（空桩张力互斥）。

夹具：空桩未通却自动写入正式张力，并发双路同时打同一自动回填写口。
失败判据：只要有一路在未接通下成功写入正式张力（正式读数区新增行），维持失败。
修复后：未接通两路必须双双被服务端闸门拒绝，正式张力行数保持不变；
接通态下并发也须经互斥关键区串行化，至多一路落库，不得出现重序/双写。
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading

import pytest

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["ROPEYARD_DB"] = _tmp.name

from backend import stubs_torque, twist_svc  # noqa: E402
from backend.db import bootstrap, connect  # noqa: E402
from backend.rules import RuleError  # noqa: E402

# 种子运转中机次 2，目标捻度 10.8
OPEN_RUN_ID = 2
TPI_OK = 10.8


@pytest.fixture(scope="module")
def ready():
    bootstrap()
    c = connect()
    # 干净基线：外置扭矩仪空桩断开，并清掉本机次可能残留的读数（含自动来源）
    c.execute(
        "UPDATE stub_bridge SET connected=0 WHERE stub_name=?",
        (stubs_torque.STUB_NAME,),
    )
    c.execute("DELETE FROM twist_readings WHERE run_id=?", (OPEN_RUN_ID,))
    c.commit()
    c.close()
    return _tmp.name


def _row_count() -> int:
    c = connect()
    try:
        return c.execute(
            "SELECT COUNT(*) AS c FROM twist_readings WHERE run_id=?",
            (OPEN_RUN_ID,),
        ).fetchone()["c"]
    finally:
        c.close()


def _auto_source_count() -> int:
    c = connect()
    try:
        return c.execute(
            "SELECT COUNT(*) AS c FROM twist_readings WHERE run_id=? AND source=?",
            (OPEN_RUN_ID, stubs_torque.AUTO_SOURCE),
        ).fetchone()["c"]
    finally:
        c.close()


def _concurrent_auto_attempts(actors: list[str]) -> list[dict]:
    """两路（可扩展）各持独立连接并发发起自动回填，返回每路结果。"""
    barrier = threading.Barrier(len(actors))
    results: list[dict] = []
    results_lock = threading.Lock()

    def worker(actor: str) -> None:
        conn = connect()
        conn.execute("PRAGMA busy_timeout=8000")
        barrier.wait()
        try:
            item = twist_svc.add_reading(
                conn, OPEN_RUN_ID, TPI_OK, 0.0, actor, auto=True
            )
            conn.commit()
            outcome = {"actor": actor, "ok": True, "item": item}
        except (RuleError, sqlite3.Error) as e:  # 业务拒绝或争用约束皆为未落库
            conn.rollback()
            outcome = {"actor": actor, "ok": False, "err": type(e).__name__}
        finally:
            conn.close()
        with results_lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker, args=(a,)) for a in actors]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_race_disconnected_double_request_both_rejected(ready):
    """争用红测：未接通并发双路自动回填，必须双败且正式张力零新增。"""
    before = _row_count()
    results = _concurrent_auto_attempts(["foreman", "twister"])

    assert len(results) == 2
    successes = [r for r in results if r["ok"]]
    assert successes == [], f"空桩未通仍有正式张力写入成功: {successes}"
    assert _row_count() == before, "未接通并发攻击下正式读数区出现新增行"
    assert _auto_source_count() == 0, "未接通竟落下扭矩仪自动来源读数"


def test_race_connected_serialized_no_corruption(ready):
    """对照：接通后并发自动回填经数据库写锁串行化，不重序、不双写同一序号。

    注意：单路互斥红线（第二路正式写入也必须失败）只约束“未接通”，由上一测
    严格钉死。接通态允许排队各成一笔，但写锁必须保证序号唯一、落库行数与
    成功路数一致，绝不出现重序或同序号双写。
    """
    admin = connect()
    stubs_torque.set_connected(admin, True, "争用夹具接通")
    admin.commit()
    admin.close()

    before = _row_count()
    results = _concurrent_auto_attempts(["foreman", "twister"])
    successes = [r for r in results if r["ok"]]

    # 串行化：每路要么成功（唯一序号）要么被忙等/约束拒绝，绝无同序号双写
    assert _row_count() == before + len(successes), "落库行数与成功路数不符"
    c = connect()
    try:
        seqs = [
            r["seq"]
            for r in c.execute(
                "SELECT seq FROM twist_readings WHERE run_id=? ORDER BY seq",
                (OPEN_RUN_ID,),
            ).fetchall()
        ]
        assert len(seqs) == len(set(seqs)), "出现重序：UNIQUE(run_id,seq) 被打穿"
        # 全部成功笔都必须标注外置扭矩仪来源，无缓存/人工来源混入
        bad_src = c.execute(
            "SELECT COUNT(*) AS c FROM twist_readings WHERE run_id=? AND source<>?",
            (OPEN_RUN_ID, stubs_torque.AUTO_SOURCE),
        ).fetchone()["c"]
        assert bad_src == 0, "自动回填区混入非扭矩仪来源"
    finally:
        c.close()

    # 复位断开
    admin = connect()
    stubs_torque.set_connected(admin, False, "争用夹具复位")
    admin.commit()
    admin.close()
