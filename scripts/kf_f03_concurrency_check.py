"""kf_f03 并发双请求补跑脚本（题号 kilnfire-03）。

独立可执行，不依赖 pytest：
  python3 scripts/kf_f03_concurrency_check.py

覆盖三件事：
1. 夹具复现「空桩超时却用上次回执正式封存」——超时后封存必须 409、正式栏零新增；
2. 并发双请求抢「超时回执互斥」——同窑次只成一路，败者只留 lost 争用痕；
3. 超时原文进审计、本窑次真通码重新接通后才补发。
脚本用独立临时库，不碰现网 data/kilnfire.db。
"""
from __future__ import annotations

import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from backend import auth, db  # noqa: E402
from app import create_app, seed_if_empty  # noqa: E402

TIMEOUT_RAW = "THERMO-E42 外置测温仪空桩读秒超时断连 raw=probe/kilnfire-03-script"
MUTEX_PREFIX = "超时回执互斥"


def _build_client() -> TestClient:
    tmp = Path(tempfile.mkdtemp(prefix="kf03-"))
    import os

    os.environ["KILNFIRE_DB"] = str(tmp / "concurrency.db")
    conn = db.connect()
    db.init_schema(conn)
    auth.ensure_users(conn)
    seed_if_empty(conn)
    conn.commit()
    conn.close()
    return TestClient(create_app())


def _headers(client: TestClient, username: str = "chief") -> dict:
    r = client.post("/api/login", json={"username": username, "password": "kiln-demo"})
    r.raise_for_status()
    return {"Authorization": "Bearer " + r.json()["token"]}


def _make_sealable(client: TestClient, h: dict, run_no: str) -> int:
    client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 860})
    client.post("/api/stubs/humidity", headers=h, json={"connected": True, "rh_pct": 42})
    fid = client.post(
        "/api/firings",
        headers=h,
        json={"kiln_id": 1, "cart_id": 3, "glaze_batch_id": 1, "run_no": run_no, "target_peak_c": 1250},
    ).json()["id"]
    for minute, temp in [(0, 30), (60, 500), (180, 1250)]:
        client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": temp},
        )
    pc = client.post(f"/api/stubs/thermo/{fid}/passcode", headers=h, json={})
    assert pc.status_code == 200, pc.text
    client.post("/api/locks/acquire", headers=h, json={"lock_key": "curve-seal", "ttl_seconds": 120})
    return fid


def check_timeout_blocks_seal(client: TestClient, h: dict) -> None:
    fid = _make_sealable(client, h, "F-SCRIPT-TIMEOUT")
    tor = client.post("/api/stubs/thermo/timeout", headers=h, json={"raw": TIMEOUT_RAW})
    assert tor.status_code == 200 and tor.json()["status"] == "timeout"
    r = client.post(f"/api/curves/{fid}/seal", headers=h, json={"lock_key": "curve-seal"})
    assert r.status_code == 409, f"超时封存应 409，实际 {r.status_code}"
    conn = db.connect()
    try:
        assert db.one(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (fid,)) is None
        assert db.one(conn, "SELECT sealed FROM firings WHERE id=?", (fid,))["sealed"] == 0
    finally:
        conn.close()
    print("[1/3] 空桩超时禁封：409 且正式封存栏零新增 OK")


def check_parallel_mutex(client: TestClient, h: dict) -> None:
    for round_no in range(5):
        fid = _make_sealable(client, h, f"F-SCRIPT-RACE-{round_no}")
        barrier = threading.Barrier(2)
        results: dict = {}

        def attempt(idx: int) -> None:
            barrier.wait()
            r = client.post(f"/api/curves/{fid}/seal", headers=h, json={"lock_key": "curve-seal"})
            results[idx] = r.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(attempt, [0, 1]))
        assert sorted(results.values()) == [200, 409], results
        conn = db.connect()
        try:
            n = db.one(conn, "SELECT COUNT(*) AS c FROM curve_seals WHERE firing_id=?", (fid,))["c"]
            assert n == 1, f"第 {round_no} 轮双封存"
            lost = db.rows(
                conn,
                "SELECT * FROM contention_traces WHERE lock_key LIKE ? AND result='lost'",
                (MUTEX_PREFIX + ":%",),
            )
            assert lost, "败者必须留 lost 争用痕"
        finally:
            conn.close()
    print("[2/3] 并发双请求 5 轮：均只成一路、败者留痕、正式位无双写 OK")


def check_audit_and_reissue(client: TestClient, h: dict) -> None:
    items = client.get("/api/audit?limit=200", headers=h).json()["items"]
    ev = next(e for e in items if e["action"] == "stub.thermo.timeout")
    assert TIMEOUT_RAW in ev["detail"], "超时原文必须进审计备注"
    client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 870})
    fid = client.post(
        "/api/firings",
        headers=h,
        json={"kiln_id": 2, "cart_id": 2, "glaze_batch_id": 2, "run_no": "F-SCRIPT-REISSUE", "target_peak_c": 1240},
    ).json()["id"]
    pc = client.post(f"/api/stubs/thermo/{fid}/passcode", headers=h, json={})
    assert pc.status_code == 200
    print("[3/3] 超时原文进审计、重新接通后补发本窑次真通码 OK")


def main() -> int:
    client = _build_client()
    with client:
        h = _headers(client)
        check_timeout_blocks_seal(client, h)
        check_parallel_mutex(client, h)
        check_audit_and_reissue(client, h)
    print("全部并发补跑断言通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
