"""SQLite storage for workstation-suite."""
from __future__ import annotations

import json
import sqlite3
import threading
import time

from .util import STATE, ensure_dirs

DB_PATH = STATE / "ws.db"
_local = threading.local()
_schema_lock = threading.Lock()
_schema_ready = False

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS guardian_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    level TEXT NOT NULL,
    score INTEGER NOT NULL,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS guardian_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    severity TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}',
    acknowledged INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tm_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    cwd TEXT NOT NULL,
    command TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    snapshot TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok'
);

CREATE TABLE IF NOT EXISTS journal_extra (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS net_intervals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proto TEXT NOT NULL,
    local TEXT NOT NULL,
    peer TEXT NOT NULL,
    process TEXT NOT NULL DEFAULT '',
    pid INTEGER NOT NULL DEFAULT 0,
    start_ts REAL NOT NULL,
    last_ts REAL NOT NULL,
    end_ts REAL,
    bytes_sent INTEGER NOT NULL DEFAULT 0,
    bytes_recv INTEGER NOT NULL DEFAULT 0,
    start_sent INTEGER NOT NULL DEFAULT 0,
    start_recv INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_net_intervals_time ON net_intervals(start_ts, end_ts);
CREATE TABLE IF NOT EXISTS net_seen (
    peer TEXT NOT NULL,
    process TEXT NOT NULL DEFAULT '',
    first_ts REAL NOT NULL,
    last_ts REAL NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (peer, process)
);
CREATE TABLE IF NOT EXISTS net_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    peer TEXT NOT NULL DEFAULT '',
    process TEXT NOT NULL DEFAULT '',
    pid INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS net_dns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    query TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS honey_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    decoy TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'warning'
);

CREATE TABLE IF NOT EXISTS ai_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    mode TEXT NOT NULL,
    prompt TEXT NOT NULL,
    response TEXT NOT NULL
);
"""


def conn() -> sqlite3.Connection:
    """Return a per-thread SQLite connection initialized with the suite schema."""
    global _schema_ready
    c = getattr(_local, "conn", None)
    if c is None:
        ensure_dirs()
        c = sqlite3.connect(DB_PATH, timeout=15)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=10000;")
        if not _schema_ready:
            with _schema_lock:
                if not _schema_ready:
                    c.executescript(SCHEMA)
                    c.commit()
                    _schema_ready = True
        _local.conn = c
    return c


def q(sql: str, params=()) -> list[sqlite3.Row]:
    cur = conn().execute(sql, params)
    return cur.fetchall()


def x(sql: str, params=()) -> int:
    c = conn()
    cur = c.execute(sql, params)
    c.commit()
    return int(cur.lastrowid or 0)


def j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def now() -> float:
    return time.time()


RETENTION = (
    ("guardian_snapshots", "ts", 14),
    ("guardian_events", "ts", 90),
    ("tm_events", "ts", 365),
    ("net_intervals", "end_ts", 30),
    ("net_seen", "last_ts", 90),
    ("net_events", "ts", 90),
    ("net_dns", "ts", 30),
    ("honey_events", "ts", 180),
    ("ai_log", "ts", 180),
)


def prune(now_ts: float | None = None) -> int:
    """Delete old high-volume rows. Returns number of rows removed."""
    cutoff_base = now_ts or time.time()
    removed = 0
    c = conn()
    for table, column, days in RETENTION:
        cutoff = cutoff_base - days * 86400
        if column == "end_ts":
            cur = c.execute(
                f"DELETE FROM {table} WHERE end_ts IS NOT NULL AND end_ts < ?",
                (cutoff,),
            )
        else:
            cur = c.execute(f"DELETE FROM {table} WHERE {column} < ?", (cutoff,))
        removed += max(0, cur.rowcount)
    # keep the shadow-git metadata, but old journal notes are safe to trim
    c.execute("DELETE FROM journal_extra WHERE ts < ?", (cutoff_base - 730 * 86400,))
    c.commit()
    if removed:
        c.execute("PRAGMA optimize")
    return removed

