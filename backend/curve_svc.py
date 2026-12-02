"""测温曲线采集与封存。封存后禁改点（正式路径）；影子路径另表。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend import auth, db
from backend import locks_svc, stubs_thermo
from backend import rules

router = APIRouter(prefix="/api/curves", tags=["curves"])


class PointIn(BaseModel):
    minute_offset: int = Field(ge=0, le=72 * 60)
    temp_c: float = Field(gt=0, lt=1600)
    use_stub: bool = False


class SealIn(BaseModel):
    lock_key: str = "curve-seal"


class ShadowEditIn(BaseModel):
    minute_offset: int
    temp_c: float


@router.get("/{firing_id}")
def get_curve(firing_id: int, _user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not firing:
            raise HTTPException(status_code=404, detail="窑次不存在")
        points = db.rows(
            conn,
            "SELECT * FROM curve_points WHERE firing_id=? ORDER BY minute_offset",
            (firing_id,),
        )
        seal = db.one(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (firing_id,))
        passcode = db.one(
            conn,
            "SELECT id, pass_token, active, issued_at FROM thermo_passcodes "
            "WHERE firing_id=? ORDER BY id DESC LIMIT 1",
            (firing_id,),
        )
        thermo = db.one(conn, "SELECT connected, status, timeout_raw FROM stub_thermo WHERE id=1")
        shadows = db.rows(
            conn,
            "SELECT * FROM shadow_curve_edits WHERE firing_id=? ORDER BY id DESC",
            (firing_id,),
        )
        return {
            "firing": firing,
            "points": points,
            "seal": seal,
            "passcode": passcode,
            "thermo": thermo,
            "shadow_edits": shadows,
        }
    finally:
        conn.close()


@router.post("/{firing_id}/points")
def add_point(firing_id: int, body: PointIn, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not firing:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if firing["sealed"]:
            raise HTTPException(status_code=409, detail="曲线已封存，正式点禁止改写")
        temp = body.temp_c
        source = "manual"
        if body.use_stub:
            if not stubs_thermo.is_connected(conn):
                raise HTTPException(status_code=409, detail="测温仪空桩未接通，禁止用缓存顶替")
            thermo = db.one(conn, "SELECT * FROM stub_thermo WHERE id=1")
            if thermo and thermo["last_temp_c"] is not None:
                temp = float(thermo["last_temp_c"])
                source = "thermo_stub"
        conn.execute(
            """
            INSERT INTO curve_points(firing_id, minute_offset, temp_c, source)
            VALUES (?,?,?,?)
            ON CONFLICT(firing_id, minute_offset) DO UPDATE SET temp_c=excluded.temp_c, source=excluded.source
            """,
            (firing_id, body.minute_offset, temp, source),
        )
        db.audit(
            conn,
            user["username"],
            "curve.point",
            f"firing:{firing_id}",
            {"minute": body.minute_offset, "temp": temp, "source": source},
        )
        conn.commit()
        return {"ok": True, "temp_c": temp, "source": source}
    finally:
        conn.close()


@router.post("/{firing_id}/seal")
def seal_curve(firing_id: int, body: SealIn, user=Depends(auth.current_user)):
    """甲路径：本窑次真通校验 + 超时回执互斥 + 正式封存同事务。

    任一前置不过（未持写锁、空桩超时/无本窑次真通码、点位规则、争用落败）
    都在同一事务内失败回滚：curve_seals 正式封存栏无新增，firings.sealed 不置位。
    禁止复用上窑次回执——封存戳只由本窑次点位现场重算。
    """
    conn = db.connect()
    try:
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not firing:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if firing["sealed"]:
            raise HTTPException(status_code=409, detail="已封存")
        locks_svc.require_holder(conn, body.lock_key, user["username"])

        # 甲路径门禁一：本窑次真通码（空桩超时/断连即无在效码，直接 409）
        passcode = stubs_thermo.require_active_passcode(conn, firing_id)

        # 甲路径门禁二：登记「超时回执互斥」在途占位（机会式，最终裁决见下唯一约束）
        mutex_key = locks_svc.contention_key_for_firing(firing_id)
        locks_svc.acquire_in_tx(conn, mutex_key, user["username"])
        try:
            points = db.rows(
                conn,
                "SELECT * FROM curve_points WHERE firing_id=? ORDER BY minute_offset",
                (firing_id,),
            )
            try:
                rules.assert_enough_points(points, 3)
                rules.assert_points_monotonic_time(points)
            except rules.RuleError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            peak = max(p["temp_c"] for p in points)
            # 封存戳由本窑次点位现场重算，绝不引用任何历史窑次回执
            blob = json.dumps([(p["minute_offset"], p["temp_c"]) for p in points], ensure_ascii=False)
            token = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]
            now = datetime.now(timezone.utc).isoformat()
            try:
                conn.execute(
                    """
                    INSERT INTO curve_seals(firing_id, seal_token, point_count, peak_c, sealed_by, sealed_at)
                    VALUES (?,?,?,?,?,?)
                    """,
                    (firing_id, token, len(points), peak, user["username"], now),
                )
            except sqlite3.IntegrityError as exc:
                # 终裁：同窑次封存唯一约束冲突 = 并发争用落败。
                # 整笔回滚（未提交的 won 痕随之消失，正式封存位零写入），另开短事务只记 lost 痕。
                conn.rollback()
                locks_svc.record_lost(mutex_key, user["username"])
                raise HTTPException(
                    status_code=409,
                    detail="超时回执互斥：本窑次封存已被并发事务抢先，争用落败，正式位禁写",
                ) from exc
            conn.execute(
                "UPDATE firings SET sealed=1, sealed_at=?, state='sealed' WHERE id=?",
                (now, firing_id),
            )
            # 真通码随封存核销，防止一枚通码重复盖戳
            conn.execute(
                "UPDATE thermo_passcodes SET active=0, revoked_at=?, revoked_reason='consumed-by-seal' WHERE id=?",
                (now, passcode["id"]),
            )
            db.audit(
                conn,
                user["username"],
                "curve.seal",
                f"firing:{firing_id}",
                {
                    "token": token,
                    "peak": peak,
                    "pass_id": passcode["id"],
                    "mutex": mutex_key,
                },
            )
            # 校验 + 互斥 + 正式封存同事务提交；任一步失败前面已回滚，正式行不增
            conn.commit()
        except Exception:
            conn.rollback()
            locks_svc.release_after_commit(mutex_key, user["username"])
            raise
        seals_row = db.one(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (firing_id,))
        # 主事务已落库，另开短事务清在途占位（正式封存位不留锁）
        locks_svc.release_after_commit(mutex_key, user["username"])
        return seals_row
    finally:
        conn.close()


@router.post("/{firing_id}/shadow-edit")
def shadow_edit(firing_id: int, body: ShadowEditIn, user=Depends(auth.current_user)):
    """乙路径：封存后改点只进影子表，正式曲线不动。"""
    conn = db.connect()
    try:
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not firing:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if not firing["sealed"]:
            raise HTTPException(status_code=400, detail="未封存请走正式加点")
        payload = body.model_dump()
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            "INSERT INTO shadow_curve_edits(firing_id, payload, created_at, status) VALUES (?,?,?,?)",
            (firing_id, json.dumps(payload, ensure_ascii=False), now, "pending"),
        )
        db.audit(conn, user["username"], "curve.shadow", f"firing:{firing_id}", payload)
        conn.commit()
        return {"shadow_id": cur.lastrowid, "status": "pending"}
    finally:
        conn.close()
