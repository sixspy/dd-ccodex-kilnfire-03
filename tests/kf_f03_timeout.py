"""kf_f03 失败测甲（timeout）：空桩超时却用上次回执正式封存。

夹具复现事故：上窑次持真通码封存成功留下回执；本窑次采集时空桩超时断连，
旧逻辑仍允许封存（curve_seals 新增 formal 戳）。甲路径要求：本窑次真通校验
与正式封存同事务，超时则事务失败，curve_seals 无新增、firings.sealed 不置位，
且不得复用/转写上窑次回执。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

TIMEOUT_RAW = "THERMO-E42 外置测温仪空桩读秒超时断连 raw=probe/kilnfire-03"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kilnfire_f03_timeout.db"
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


def _h(client):
    r = client.post("/api/login", json={"username": "chief", "password": "kiln-demo"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _make_firing(client, h, run_no):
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
        r = client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": temp},
        )
        assert r.status_code == 200
    return fid


def _seal(client, h, fid):
    client.post("/api/locks/acquire", headers=h, json={"lock_key": "curve-seal", "ttl_seconds": 120})
    return client.post(f"/api/curves/{fid}/seal", headers=h, json={"lock_key": "curve-seal"})


def test_timeout_blocks_formal_seal_and_keeps_previous_receipt_unused(client):
    from backend import db

    h = _h(client)

    # 上窑次：真通码 + 正式封存成功，留下上窑次回执
    fid_prev = _make_firing(client, h, "F-F03-PREV")
    pc = client.post(f"/api/stubs/thermo/{fid_prev}/passcode", headers=h, json={})
    assert pc.status_code == 200
    ok = _seal(client, h, fid_prev)
    assert ok.status_code == 200, ok.text

    # 本窑次：采点完成后，外置测温仪空桩超时断连
    fid_cur = _make_firing(client, h, "F-F03-CUR")
    tor = client.post("/api/stubs/thermo/timeout", headers=h, json={"raw": TIMEOUT_RAW})
    assert tor.status_code == 200
    assert tor.json()["status"] == "timeout"

    # 事故复现：超时仍试图正式封存 → 必须 409，禁止拿上窑次回执盖戳
    blocked = _seal(client, h, fid_cur)
    assert blocked.status_code == 409, blocked.text

    conn = db.connect()
    try:
        # 正式封存栏对本窑次无新增
        cur_seal = db.one(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (fid_cur,))
        assert cur_seal is None, "空桩超时不得写入 formal 封存戳"
        cur_firing = db.one(conn, "SELECT sealed, state FROM firings WHERE id=?", (fid_cur,))
        assert cur_firing["sealed"] == 0, "超时封存事务失败，firings.sealed 不得置位"
        # 上窑次回执原封不动，且未被本窑次冒用
        prev_seal = db.one(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (fid_prev,))
        assert prev_seal is not None
        assert prev_seal["firing_id"] == fid_prev
        # 正式封存栏只有种子 1 笔 + 上窑次 1 笔，本窑次零新增
        assert db.one(conn, "SELECT COUNT(*) AS c FROM curve_seals")["c"] == 2
    finally:
        conn.close()

    # 超时原文进审计备注
    audit = client.get("/api/audit?limit=200", headers=h).json()["items"]
    to_ev = next(e for e in audit if e["action"] == "stub.thermo.timeout")
    assert TIMEOUT_RAW in to_ev["detail"]

    # 恢复真通后读本窑次真通码，方可封存（证明门禁针对本窑次真通，而非一刀切）
    client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 870})
    pc2 = client.post(f"/api/stubs/thermo/{fid_cur}/passcode", headers=h, json={})
    assert pc2.status_code == 200
    recovered = _seal(client, h, fid_cur)
    assert recovered.status_code == 200, recovered.text
    conn = db.connect()
    try:
        seal = db.one(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (fid_cur,))
        assert seal is not None and seal["firing_id"] == fid_cur
    finally:
        conn.close()
