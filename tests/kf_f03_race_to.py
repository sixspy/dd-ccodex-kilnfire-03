"""kf_f03 争用失败测（race）：两路抢「超时回执互斥」无锁双成。

事故形态：并发两请求对同一窑次发起封存，旧逻辑没有“超时回执互斥”占位键，
两事务都读到未封存态并各写一笔 formal 封存戳（双成）。修复要求：
- 占位锁键固定为「超时回执互斥」；
- 同一窑次并发封存只成一路，另一路 409；
- 落败方只在 contention_traces 留超时争用痕，curve_seals 正式封存位禁写第二笔。
另含并发双请求脚本（脚本版补跑入口）。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

MUTEX_KEY = "超时回执互斥"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kilnfire_f03_race.db"
    monkeypatch.setenv("KILNFIRE_DB", str(dbfile))

    from backend import auth, db
    from app import create_app, seed_if_empty

    conn = db.connect()
    db.init_schema(conn)
    auth.ensure_users(conn)
    seed_if_empty(conn)
    conn.commit()
    conn.close()

    application = create_app()
    with TestClient(application) as c:
        yield c


def _token(client, username):
    r = client.post("/api/login", json={"username": username, "password": "kiln-demo"})
    assert r.status_code == 200
    return r.json()["token"]


def _prepare_sealable_firing(client, token, run_no):
    h = {"Authorization": f"Bearer {token}"}
    client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 860})
    client.post("/api/stubs/humidity", headers=h, json={"connected": True, "rh_pct": 42})
    fid = client.post(
        "/api/firings",
        headers=h,
        json={
            "kiln_id": 1,
            "cart_id": 3,
            "glaze_batch_id": 1,
            "run_no": run_no,
            "target_peak_c": 1250,
        },
    ).json()["id"]
    for minute, temp in [(0, 30), (60, 500), (180, 1250)]:
        client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": temp},
        )
    pc = client.post(f"/api/stubs/thermo/{fid}/passcode", headers=h, json={})
    assert pc.status_code == 200
    client.post("/api/locks/acquire", headers=h, json={"lock_key": "curve-seal", "ttl_seconds": 120})
    return fid


def _seal_attempt(client, token, fid, barrier, results, idx):
    h = {"Authorization": f"Bearer {token}"}
    barrier.wait()  # 两路请求同为持锁人，争点只在「超时回执互斥」占位键
    r = client.post(f"/api/curves/{fid}/seal", headers=h, json={"lock_key": "curve-seal"})
    results[idx] = (r.status_code, r.text)


def test_parallel_seal_only_one_wins_timeout_receipt_mutex(client):
    from backend import db

    # 两路并发请求同以持锁人 chief 身份发起（写锁已持有），真正争占位键
    token = _token(client, "chief")
    fid = _prepare_sealable_firing(client, token, "F-F03-RACE")

    barrier = threading.Barrier(2)
    results: dict = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_seal_attempt, client, token, fid, barrier, results, 0)
        f2 = pool.submit(_seal_attempt, client, token, fid, barrier, results, 1)
        f1.result(timeout=30)
        f2.result(timeout=30)

    codes = sorted(results[i][0] for i in range(2))
    assert codes == [200, 409], f"必须一成一败，实际 {results}"

    conn = db.connect()
    try:
        seals = db.rows(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (fid,))
        assert len(seals) == 1, "正式封存位禁写第二笔"
        firing = db.one(conn, "SELECT sealed FROM firings WHERE id=?", (fid,))
        assert firing["sealed"] == 1
        traces = db.rows(
            conn,
            "SELECT * FROM contention_traces WHERE lock_key LIKE ? ORDER BY id",
            (MUTEX_KEY + ":%",),
        )
        assert traces, "争用必须落在占位键「超时回执互斥」上"
        lost = [t for t in traces if t["result"] == "lost"]
        won = [t for t in traces if t["result"] == "won"]
        assert len(lost) == 1 and len(won) == 1
        # 败者留痕但不得持有占位键
        holder = db.one(
            conn,
            "SELECT * FROM lock_holders WHERE lock_key LIKE ?",
            (MUTEX_KEY + ":%",),
        )
        assert holder is None, "同事务结束后占位键必须释放，不得残留在正式区"
    finally:
        conn.close()


def test_parallel_seal_repeated_runs_never_double_seal(client):
    """并发双请求补跑：多轮不同窑次重复，均不得双成。"""
    from backend import db

    token = _token(client, "chief")
    for round_no in range(3):
        fid = _prepare_sealable_firing(client, token, f"F-F03-RACE-R{round_no}")
        barrier = threading.Barrier(2)
        results: dict = {}
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_seal_attempt, client, token, fid, barrier, results, 0)
            f2 = pool.submit(_seal_attempt, client, token, fid, barrier, results, 1)
            f1.result(timeout=30)
            f2.result(timeout=30)
        conn = db.connect()
        try:
            n = db.one(conn, "SELECT COUNT(*) AS c FROM curve_seals WHERE firing_id=?", (fid,))["c"]
            assert n == 1, f"第 {round_no} 轮出现双封存 {results}"
        finally:
            conn.close()
