"""ropeyard-07 · 并发双请求脚本（独立可跑）。

场景：外置扭矩仪空桩未接通，两路请求并发打同一机次自动张力回填口，
企图用缓存/伪造来源把正式张力读数灌进正式读数区。
通过闸：两路全部被拒（HTTP 400），twist_readings 正式张力行数保持不变。
任一路 200 落库即判 FAIL，进程以非零码退出。

用法：
  ROPEYARD_DB 由脚本内部指到独立临时库，绝不触碰母仓 data/ropeyard.db
  .venv/bin/python scripts/race_ry_f07_stub.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

# 隔离库必须在 import app 之前落定
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["ROPEYARD_DB"] = _tmp.name

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app import app  # noqa: E402
from backend import stubs_torque  # noqa: E402
from backend.db import bootstrap, connect  # noqa: E402

RUN_ID = 2  # 种子运转中机次
ACTORS = [("foreman", "rope-demo"), ("twister", "twist123")]


def _login(client: TestClient, username: str, password: str) -> dict:
    r = client.post("/api/login", json={"username": username, "password": password})
    r.raise_for_status()
    return {"X-Token": r.json()["token"]}


def _formal_rows() -> int:
    c = connect()
    try:
        return c.execute(
            "SELECT COUNT(*) AS c FROM twist_readings WHERE run_id=?",
            (RUN_ID,),
        ).fetchone()["c"]
    finally:
        c.close()


def main() -> int:
    bootstrap()
    # 强制外置扭矩仪空桩断开，复现“空桩未通”
    admin = connect()
    admin.execute(
        "UPDATE stub_bridge SET connected=0 WHERE stub_name=?",
        (stubs_torque.STUB_NAME,),
    )
    admin.commit()
    admin.close()

    before = _formal_rows()
    barrier = threading.Barrier(len(ACTORS))
    outcomes: list[dict] = []
    lock = threading.Lock()

    def worker(username: str, password: str) -> None:
        # 每路独立 TestClient（独立 portal），模拟两个并发 HTTP 请求
        with TestClient(app) as client:
            headers = _login(client, username, password)
            barrier.wait()
            r = client.post(
                f"/api/twist/runs/{RUN_ID}/readings",
                headers=headers,
                json={"tpi_value": 10.8, "tension_n": 128.5, "auto": True},
            )
            with lock:
                outcomes.append(
                    {
                        "actor": username,
                        "status": r.status_code,
                        "error": r.json().get("error", ""),
                    }
                )

    threads = [threading.Thread(target=worker, args=a) for a in ACTORS]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    after = _formal_rows()

    print("== ropeyard-07 并发双请求：空桩未通自动张力 ==")
    for o in outcomes:
        print(f"  actor={o['actor']:8s} status={o['status']} error={o['error']}")
    print(f"  formal tension rows: before={before} after={after}")

    leaked = [o for o in outcomes if o["status"] == 200]
    blocked = all(o["status"] == 400 for o in outcomes)
    if blocked and after == before and not leaked:
        print("PASS: 双路均被拒，正式张力行数保持不变（空桩未通禁自动回填）")
        return 0
    print("FAIL: 空桩未通下存在正式张力写入或行数变化，事故复现/防护失效")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
