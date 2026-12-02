"""外置测温仪空桩。

状态机（status）：
- online：空桩实时接通，可签发本窑次真通码；
- timeout：读秒超时断连，保留超时原文进审计，绿灯不得冒充本窑次通码；
- offline：人工断开。
真通码（thermo_passcodes）按窑次签发；超时/断开一律吊销，重新接通后才补发。
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend import auth, db

router = APIRouter(prefix="/api/stubs/thermo", tags=["stubs"])

# 空桩三态
STATUS_ONLINE = "online"
STATUS_TIMEOUT = "timeout"
STATUS_OFFLINE = "offline"


class ThermoPatch(BaseModel):
    connected: bool
    last_temp_c: float | None = None


class TimeoutIn(BaseModel):
    raw: str = ""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_row(conn) -> None:
    if not db.one(conn, "SELECT id FROM stub_thermo WHERE id=1"):
        conn.execute(
            "INSERT INTO stub_thermo(id, connected, last_temp_c, updated_at, status, timeout_raw, timeout_at) "
            "VALUES (1,0,NULL,NULL,'offline',NULL,NULL)"
        )


def _revoke_active_passcodes(conn, reason: str) -> int:
    """吊销全部在效真通码（超时/断连时调用，同事务内）。"""
    actives = db.rows(conn, "SELECT * FROM thermo_passcodes WHERE active=1")
    if not actives:
        return 0
    conn.execute(
        "UPDATE thermo_passcodes SET active=0, revoked_at=?, revoked_reason=? WHERE active=1",
        (_now(), reason),
    )
    return len(actives)


@router.get("")
def get_thermo(_user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        ensure_row(conn)
        conn.commit()
        return db.one(conn, "SELECT * FROM stub_thermo WHERE id=1")
    finally:
        conn.close()


@router.post("")
def patch_thermo(body: ThermoPatch, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        ensure_row(conn)
        now = _now()
        if body.connected:
            # 重新接通：回到 online，清掉超时原文，不自动补发任何窑次的通码
            conn.execute(
                "UPDATE stub_thermo SET connected=1, last_temp_c=?, updated_at=?, "
                "status='online', timeout_raw=NULL, timeout_at=NULL WHERE id=1",
                (body.last_temp_c, now),
            )
        else:
            # 人工断开：offline，并吊销在效通码，禁止缓存顶替
            revoked = _revoke_active_passcodes(conn, "thermo-disconnect")
            conn.execute(
                "UPDATE stub_thermo SET connected=0, last_temp_c=?, updated_at=?, "
                "status='offline', timeout_raw=NULL, timeout_at=NULL WHERE id=1",
                (body.last_temp_c, now),
            )
        db.audit(
            conn,
            user["username"],
            "stub.thermo",
            "stub_thermo",
            {**body.model_dump(), "status": "online" if body.connected else "offline"},
        )
        if not body.connected and revoked:
            db.audit(
                conn,
                user["username"],
                "stub.thermo.revoke",
                "stub_thermo",
                {"reason": "thermo-disconnect", "revoked": revoked},
            )
        conn.commit()
        return db.one(conn, "SELECT * FROM stub_thermo WHERE id=1")
    finally:
        conn.close()


@router.post("/timeout")
def mark_timeout(body: TimeoutIn, user=Depends(auth.current_user)):
    """空桩读秒超时断连：置 timeout 态、原文进审计、吊销在效真通码。"""
    conn = db.connect()
    try:
        ensure_row(conn)
        now = _now()
        raw = body.raw.strip() or "外置测温仪空桩读秒超时断连（无原文）"
        revoked = _revoke_active_passcodes(conn, "thermo-timeout")
        conn.execute(
            "UPDATE stub_thermo SET connected=0, last_temp_c=NULL, updated_at=?, "
            "status='timeout', timeout_raw=?, timeout_at=? WHERE id=1",
            (now, raw, now),
        )
        # 超时原文进审计备注，审计页据此可点开完整原文
        db.audit(
            conn,
            user["username"],
            "stub.thermo.timeout",
            "stub_thermo",
            {"raw": raw, "timeout_at": now, "revoked_passcodes": revoked},
        )
        conn.commit()
        return db.one(conn, "SELECT * FROM stub_thermo WHERE id=1")
    finally:
        conn.close()


@router.post("/{firing_id}/passcode")
def issue_passcode(firing_id: int, user=Depends(auth.current_user)):
    """签发本窑次真通码：仅 online 可签；每窑次至多一枚在效码。"""
    conn = db.connect()
    try:
        ensure_row(conn)
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not firing:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if firing["sealed"]:
            raise HTTPException(status_code=409, detail="窑次已封存，无需再发真通码")
        thermo = db.one(conn, "SELECT * FROM stub_thermo WHERE id=1")
        if not thermo or not thermo["connected"] or thermo["status"] != STATUS_ONLINE:
            # 超时/断开态禁止发码——绿灯（历史缓存）不能当作本窑次通码
            raise HTTPException(status_code=409, detail="测温仪空桩未实时接通（超时或断开），禁发本窑次真通码")
        active = db.one(
            conn,
            "SELECT * FROM thermo_passcodes WHERE firing_id=? AND active=1",
            (firing_id,),
        )
        if active:
            return {
                "firing_id": firing_id,
                "pass_token": active["pass_token"],
                "active": 1,
                "issued_at": active["issued_at"],
            }
        now = _now()
        seed = f"{firing_id}:{now}:{thermo['last_temp_c']}:{user['username']}".encode("utf-8")
        token = "PC-" + hashlib.sha256(seed).hexdigest()[:20]
        cur = conn.execute(
            "INSERT INTO thermo_passcodes(firing_id, pass_token, active, issued_at) VALUES (?,?,1,?)",
            (firing_id, token, now),
        )
        db.audit(
            conn,
            user["username"],
            "stub.thermo.passcode",
            f"firing:{firing_id}",
            {"pass_id": cur.lastrowid, "pass_token": token},
        )
        conn.commit()
        return {"firing_id": firing_id, "pass_token": token, "active": 1, "issued_at": now}
    finally:
        conn.close()


def is_connected(conn) -> bool:
    ensure_row(conn)
    row = db.one(conn, "SELECT * FROM stub_thermo WHERE id=1")
    # 仅 online 算接通；timeout/offline 一律视为未接通，禁缓存顶替
    return bool(row and row["connected"] and row["status"] == STATUS_ONLINE)


def current_status(conn) -> str:
    ensure_row(conn)
    row = db.one(conn, "SELECT * FROM stub_thermo WHERE id=1")
    return row["status"] if row else STATUS_OFFLINE


def require_active_passcode(conn, firing_id: int) -> dict:
    """封存前置门禁：本窑次必须持有一枚在效真通码，否则拒绝正式封存。"""
    pc = db.one(
        conn,
        "SELECT * FROM thermo_passcodes WHERE firing_id=? AND active=1 ORDER BY id DESC LIMIT 1",
        (firing_id,),
    )
    if not pc:
        raise HTTPException(
            status_code=409,
            detail="空桩超时或未接通：缺本窑次真通码，禁止冒用上次回执封存",
        )
    thermo = db.one(conn, "SELECT * FROM stub_thermo WHERE id=1")
    if not thermo or thermo["status"] != STATUS_ONLINE:
        raise HTTPException(
            status_code=409,
            detail="空桩当前非实时接通（超时/断开），真通码已失效，禁止正式封存",
        )
    return pc
