"""kf_f03 失败测乙（mirage）：空桩桥页把超时映成测温齐套假绿。

旧逻辑 stub_thermo 只有 connected 0/1，超时断连后桥页只认 connected 亮绿点，
把“上次接通的缓存态”映成本窑次测温齐套。修复要求：
- 桥页必须显式区分 online / timeout / offline，超时不得亮齐套绿灯；
- 超时原文进审计备注，且可在审计页点开；
- 超时后本窑次真通码（passcode）被吊销，新码必须重新接通后才签发。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

TIMEOUT_RAW = "THERMO-E42 外置测温仪空桩读秒超时断连 raw=probe/kilnfire-03-mirage"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kilnfire_f03_mirage.db"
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


def test_bridge_surfaces_timeout_not_fake_green_and_revokes_passcode(client):
    from backend import db

    h = _h(client)

    # 先接通并为本窑次签发真通码
    client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 860})
    fid = client.post(
        "/api/firings",
        headers=h,
        json={
            "kiln_id": 2,
            "cart_id": 2,
            "glaze_batch_id": 2,
            "run_no": "F-F03-MIRAGE",
            "target_peak_c": 1240,
        },
    ).json()["id"]
    pc = client.post(f"/api/stubs/thermo/{fid}/passcode", headers=h, json={})
    assert pc.status_code == 200
    online = client.get("/api/stubs/thermo", headers=h).json()
    assert online["status"] == "online"
    assert online["connected"] == 1

    # 超时断连：桥页契约必须给出 timeout 态与超时原文，不得再报 online/齐套
    tor = client.post("/api/stubs/thermo/timeout", headers=h, json={"raw": TIMEOUT_RAW})
    assert tor.status_code == 200
    body = tor.json()
    assert body["status"] == "timeout"
    assert body["connected"] == 0, "超时即断连，connected 必须回零，禁止假绿"
    assert body["timeout_raw"] == TIMEOUT_RAW

    got = client.get("/api/stubs/thermo", headers=h).json()
    assert got["status"] == "timeout"
    assert got["connected"] == 0

    # 本窑次真通码被吊销，且超时期间不得补发新码（绿灯不能当作本窑次通码）
    conn = db.connect()
    try:
        row = db.one(conn, "SELECT * FROM thermo_passcodes WHERE firing_id=?", (fid,))
        assert row is not None and row["active"] == 0
        assert row["revoked_reason"] == "thermo-timeout"
    finally:
        conn.close()
    reissue = client.post(f"/api/stubs/thermo/{fid}/passcode", headers=h, json={})
    assert reissue.status_code == 409, reissue.text

    # 超时原文进审计，审计接口须能取到完整原文（前端据此点开）
    audit = client.get("/api/audit?limit=200", headers=h).json()["items"]
    ev = next(e for e in audit if e["action"] == "stub.thermo.timeout")
    assert TIMEOUT_RAW in ev["detail"]
    assert ev["entity"] == "stub_thermo"

    # 桥页视图不得把超时映成齐套绿点：模板必须显式渲染 timeout 态并配红标
    view = client.get("/assets/js/views/stubs_bridge.js").text
    assert "status==='timeout'" in view
    assert "tag-bad" in view
    # 审计页必须能点开详情（可展开控件，而非只读一行字符串）
    audit_view = client.get("/assets/js/views/audit_log.js").text
    assert "detail" in audit_view and ("@click" in audit_view or "toggle" in audit_view)

    # 重新接通后回到 online，才能重新签发本窑次真通码
    client.post("/api/stubs/thermo", headers=h, json={"connected": True, "last_temp_c": 870})
    again = client.get("/api/stubs/thermo", headers=h).json()
    assert again["status"] == "online"
    pc2 = client.post(f"/api/stubs/thermo/{fid}/passcode", headers=h, json={})
    assert pc2.status_code == 200
    conn = db.connect()
    try:
        actives = db.rows(conn, "SELECT * FROM thermo_passcodes WHERE firing_id=? AND active=1", (fid,))
        assert len(actives) == 1
    finally:
        conn.close()
