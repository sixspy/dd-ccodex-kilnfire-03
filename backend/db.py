"""SQLite helpers for kilnfire.

Schema init, row helpers, and audit insert live here.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "kilnfire.db"


def db_path() -> Path:
    env = os.environ.get("KILNFIRE_DB")
    return Path(env) if env else DEFAULT_DB


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    # 并发封存争用「超时回执互斥」时，让后来者等锁而不是立刻 database is locked
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_schema(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    c = connect() if own else conn
    assert c is not None
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY,
          username TEXT UNIQUE NOT NULL,
          display_name TEXT NOT NULL,
          role TEXT NOT NULL,
          password TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS kilns (
          id INTEGER PRIMARY KEY,
          code TEXT UNIQUE NOT NULL,
          name TEXT NOT NULL,
          max_temp_c REAL NOT NULL,
          status TEXT NOT NULL DEFAULT 'idle'
        );
        CREATE TABLE IF NOT EXISTS carts (
          id INTEGER PRIMARY KEY,
          code TEXT UNIQUE NOT NULL,
          shelf_tiers INTEGER NOT NULL,
          status TEXT NOT NULL DEFAULT 'idle'
        );
        CREATE TABLE IF NOT EXISTS glaze_batches (
          id INTEGER PRIMARY KEY,
          batch_no TEXT UNIQUE NOT NULL,
          formula TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'open',
          note TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS firings (
          id INTEGER PRIMARY KEY,
          kiln_id INTEGER NOT NULL REFERENCES kilns(id),
          cart_id INTEGER NOT NULL REFERENCES carts(id),
          glaze_batch_id INTEGER REFERENCES glaze_batches(id),
          run_no TEXT UNIQUE NOT NULL,
          state TEXT NOT NULL DEFAULT 'draft',
          sealed INTEGER NOT NULL DEFAULT 0,
          sealed_at TEXT,
          target_peak_c REAL NOT NULL,
          created_at TEXT NOT NULL,
          note TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS curve_points (
          id INTEGER PRIMARY KEY,
          firing_id INTEGER NOT NULL REFERENCES firings(id),
          minute_offset INTEGER NOT NULL,
          temp_c REAL NOT NULL,
          source TEXT NOT NULL DEFAULT 'manual',
          UNIQUE(firing_id, minute_offset)
        );
        CREATE TABLE IF NOT EXISTS curve_seals (
          id INTEGER PRIMARY KEY,
          firing_id INTEGER UNIQUE NOT NULL REFERENCES firings(id),
          seal_token TEXT NOT NULL,
          point_count INTEGER NOT NULL,
          peak_c REAL NOT NULL,
          sealed_by TEXT NOT NULL,
          sealed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS inspect_lots (
          id INTEGER PRIMARY KEY,
          firing_id INTEGER NOT NULL REFERENCES firings(id),
          grade TEXT NOT NULL,
          qty INTEGER NOT NULL,
          aligned_seal INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL,
          operator TEXT NOT NULL,
          note TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS warehouse_slots (
          id INTEGER PRIMARY KEY,
          bay_code TEXT UNIQUE NOT NULL,
          capacity INTEGER NOT NULL,
          used INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS warehouse_puts (
          id INTEGER PRIMARY KEY,
          inspect_lot_id INTEGER NOT NULL REFERENCES inspect_lots(id),
          bay_code TEXT NOT NULL,
          qty INTEGER NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS lock_holders (
          lock_key TEXT PRIMARY KEY,
          holder TEXT NOT NULL,
          generation INTEGER NOT NULL DEFAULT 1,
          expires_at TEXT
        );
        CREATE TABLE IF NOT EXISTS contention_traces (
          id INTEGER PRIMARY KEY,
          lock_key TEXT NOT NULL,
          actor TEXT NOT NULL,
          result TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS audit_events (
          id INTEGER PRIMARY KEY,
          actor TEXT NOT NULL,
          action TEXT NOT NULL,
          entity TEXT NOT NULL,
          detail TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS stub_thermo (
          id INTEGER PRIMARY KEY CHECK (id=1),
          connected INTEGER NOT NULL DEFAULT 0,
          last_temp_c REAL,
          updated_at TEXT,
          status TEXT NOT NULL DEFAULT 'offline',
          timeout_raw TEXT,
          timeout_at TEXT
        );
        CREATE TABLE IF NOT EXISTS thermo_passcodes (
          id INTEGER PRIMARY KEY,
          firing_id INTEGER NOT NULL REFERENCES firings(id),
          pass_token TEXT NOT NULL,
          active INTEGER NOT NULL DEFAULT 1,
          issued_at TEXT NOT NULL,
          revoked_at TEXT,
          revoked_reason TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_thermo_passcodes_firing
          ON thermo_passcodes(firing_id, active);
        CREATE TABLE IF NOT EXISTS stub_humidity (
          id INTEGER PRIMARY KEY CHECK (id=1),
          connected INTEGER NOT NULL DEFAULT 0,
          rh_pct REAL,
          updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS shadow_curve_edits (
          id INTEGER PRIMARY KEY,
          firing_id INTEGER NOT NULL,
          payload TEXT NOT NULL,
          created_at TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending'
        );
        CREATE TABLE IF NOT EXISTS shadow_inspect (
          id INTEGER PRIMARY KEY,
          firing_id INTEGER NOT NULL,
          payload TEXT NOT NULL,
          created_at TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending'
        );
        """
    )
    _migrate_live_schema(c)
    c.commit()
    if own:
        c.close()


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_live_schema(conn: sqlite3.Connection) -> None:
    """现网库已存在时的增量迁移：空桩超时态列 + 本窑次真通码表。

    只增不删，老数据保留；stub_thermo 旧行按 connected 回填 status。
    """
    thermo_cols = _column_names(conn, "stub_thermo")
    if "status" not in thermo_cols:
        conn.execute("ALTER TABLE stub_thermo ADD COLUMN status TEXT NOT NULL DEFAULT 'offline'")
    if "timeout_raw" not in thermo_cols:
        conn.execute("ALTER TABLE stub_thermo ADD COLUMN timeout_raw TEXT")
    if "timeout_at" not in thermo_cols:
        conn.execute("ALTER TABLE stub_thermo ADD COLUMN timeout_at TEXT")
    # 旧库只有 connected 0/1：1 回填 online，0 回填 offline（从未记录过 timeout）
    conn.execute(
        "UPDATE stub_thermo SET status=CASE WHEN connected=1 THEN 'online' ELSE 'offline' END "
        "WHERE status IS NULL OR status=''"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS thermo_passcodes (
          id INTEGER PRIMARY KEY,
          firing_id INTEGER NOT NULL REFERENCES firings(id),
          pass_token TEXT NOT NULL,
          active INTEGER NOT NULL DEFAULT 1,
          issued_at TEXT NOT NULL,
          revoked_at TEXT,
          revoked_reason TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_thermo_passcodes_firing ON thermo_passcodes(firing_id, active)"
    )


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
    cur = conn.execute(sql, args)
    return [row_to_dict(r) for r in cur.fetchall()]  # type: ignore[misc]


def one(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> dict[str, Any] | None:
    cur = conn.execute(sql, args)
    return row_to_dict(cur.fetchone())


def audit(conn: sqlite3.Connection, actor: str, action: str, entity: str, detail: dict) -> None:
    from datetime import datetime, timezone

    conn.execute(
        "INSERT INTO audit_events(actor, action, entity, detail, created_at) VALUES (?,?,?,?,?)",
        (actor, action, entity, json.dumps(detail, ensure_ascii=False), datetime.now(timezone.utc).isoformat()),
    )
