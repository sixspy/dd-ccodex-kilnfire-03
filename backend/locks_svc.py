"""窑次写口争用锁。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend import auth, db

router = APIRouter(prefix="/api/locks", tags=["locks"])


class AcquireIn(BaseModel):
    lock_key: str
    ttl_seconds: int = 120


@router.get("")
def list_locks(_user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        return {
            "holders": db.rows(conn, "SELECT * FROM lock_holders"),
            "traces": db.rows(conn, "SELECT * FROM contention_traces ORDER BY id DESC LIMIT 50"),
        }
    finally:
        conn.close()


@router.post("/acquire")
def acquire(body: AcquireIn, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        now = datetime.now(timezone.utc)
        holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (body.lock_key,))
        if holder and holder["holder"] != user["username"]:
            exp = holder.get("expires_at")
            if exp and datetime.fromisoformat(exp) > now:
                conn.execute(
                    "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
                    (body.lock_key, user["username"], "lost", now.isoformat()),
                )
                conn.commit()
                raise HTTPException(status_code=409, detail="锁被占用")
        gen = (holder["generation"] + 1) if holder else 1
        expires = (now + timedelta(seconds=body.ttl_seconds)).isoformat()
        conn.execute(
            """
            INSERT INTO lock_holders(lock_key, holder, generation, expires_at)
            VALUES (?,?,?,?)
            ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
              generation=excluded.generation, expires_at=excluded.expires_at
            """,
            (body.lock_key, user["username"], gen, expires),
        )
        conn.execute(
            "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
            (body.lock_key, user["username"], "won", now.isoformat()),
        )
        conn.commit()
        return {"lock_key": body.lock_key, "holder": user["username"], "generation": gen, "expires_at": expires}
    finally:
        conn.close()


@router.post("/release")
def release(lock_key: str, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (lock_key,))
        if not holder:
            return {"ok": True}
        if holder["holder"] != user["username"]:
            raise HTTPException(status_code=403, detail="非持锁人")
        conn.execute("DELETE FROM lock_holders WHERE lock_key=?", (lock_key,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def require_holder(conn, lock_key: str, username: str) -> dict:
    holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (lock_key,))
    if not holder or holder["holder"] != username:
        raise HTTPException(status_code=409, detail="未持锁不得写正式")
    return holder


# 空桩超时回执互斥占位键：同一窑次并发封存只成一路
TIMEOUT_RECEIPT_MUTEX = "超时回执互斥"


def contention_key_for_firing(firing_id: int) -> str:
    return f"{TIMEOUT_RECEIPT_MUTEX}:firing:{firing_id}"


def _purge_if_expired(conn, lock_key: str, now: datetime) -> None:
    holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (lock_key,))
    if holder and holder.get("expires_at") and datetime.fromisoformat(holder["expires_at"]) <= now:
        # 崩溃残留：TTL 到期才允许清，正常在途事务不得动
        conn.execute("DELETE FROM lock_holders WHERE lock_key=?", (lock_key,))
        conn.commit()


def acquire_in_tx(conn, lock_key: str, username: str, ttl_seconds: int = 120) -> bool:
    """在调用方事务内机会式登记在途占位并写 won 争用痕。

    这是快速门禁而非最终裁决：占位键有提交后释放窗口，真正保证“同窑次只成一路”
    的是 curve_seals.firing_id 唯一约束（封存行持久、无窗口）。因此这里撞唯一
    不抛错、返回 False 让流程继续，由封存戳 INSERT 的 IntegrityError 统一判败。
    本连接若最终回滚，未提交的 won 痕会一并消失，不留伪胜痕。
    """
    now = datetime.now(timezone.utc)
    _purge_if_expired(conn, lock_key, now)
    expires = (now + timedelta(seconds=ttl_seconds)).isoformat()
    registered = True
    try:
        conn.execute(
            "INSERT INTO lock_holders(lock_key, holder, generation, expires_at) VALUES (?,?,1,?)",
            (lock_key, username, expires),
        )
    except Exception:  # 已有在途占位：不阻断，交给封存唯一约束终裁
        registered = False
    conn.execute(
        "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,'won',?)",
        (lock_key, username, now.isoformat()),
    )
    return registered


def record_lost(lock_key: str, username: str) -> None:
    """落败方短事务：只留超时争用痕，正式封存位禁写。"""
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,'lost',?)",
            (lock_key, username, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def release_after_commit(lock_key: str, username: str) -> None:
    """主事务提交后另开短事务释放占位键（正式封存位不留锁）。"""
    conn = db.connect()
    try:
        conn.execute(
            "DELETE FROM lock_holders WHERE lock_key=? AND holder=?",
            (lock_key, username),
        )
        conn.commit()
    finally:
        conn.close()
