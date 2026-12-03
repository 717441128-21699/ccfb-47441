"""SQLite 持久层：建表、网络拓扑 seed、连接工厂。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .config_loader import NetworkIndex
from .timeutils import iso

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS lines (
    id                       TEXT PRIMARY KEY,
    name                     TEXT NOT NULL,
    color                    TEXT,
    window_start             TEXT NOT NULL,
    first_train_at           TEXT NOT NULL,
    latest_work_end          TEXT NOT NULL,
    finish_deadline_min      INTEGER NOT NULL,
    pressure_train           TEXT,
    pressure_start           TEXT,
    pressure_end            TEXT
);

CREATE TABLE IF NOT EXISTS segments (
    id          TEXT PRIMARY KEY,
    line_id    TEXT NOT NULL REFERENCES lines(id),
    seq        INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    name       TEXT NOT NULL,
    deep_tunnel INTEGER NOT NULL DEFAULT 0,
    zone_id    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS power_zones (
    id        TEXT PRIMARY KEY,
    line_id   TEXT NOT NULL REFERENCES lines(id),
    seq       INTEGER NOT NULL,
    name      TEXT NOT NULL
);

-- 工程车/轨道车台账（停电前必须确认分区内无 RUNNING 车辆）
CREATE TABLE IF NOT EXISTS vehicles (
    code      TEXT PRIMARY KEY,
    name      TEXT NOT NULL,
    line_id   TEXT NOT NULL REFERENCES lines(id),
    zone_id   TEXT NOT NULL REFERENCES power_zones(id),
    status    TEXT NOT NULL CHECK (status IN ('RUNNING','PARKED','LEFT')),
    note      TEXT,
    updated_at TEXT NOT NULL
);

-- 请点单（一张单 = 一个作业单位在某夜对若干区段的占用申请）
CREATE TABLE IF NOT EXISTS work_orders (
    id                 TEXT PRIMARY KEY,
    line_id            TEXT NOT NULL REFERENCES lines(id),
    contractor         TEXT NOT NULL,
    work_type          TEXT NOT NULL,
    segment_ids        TEXT NOT NULL,   -- JSON 数组，按链顺序
    start_at           TEXT NOT NULL,
    end_at             TEXT NOT NULL,   -- 当前有效结束时间（延点后更新）
    original_end_at    TEXT NOT NULL,
    headcount          INTEGER NOT NULL DEFAULT 1,
    tools              TEXT NOT NULL DEFAULT '[]',  -- JSON [{name,qty}]
    need_power_off     INTEGER NOT NULL DEFAULT 0,
    hot_work           INTEGER NOT NULL DEFAULT 0,
    fire_approval_no   TEXT,
    deep_tunnel        INTEGER NOT NULL DEFAULT 0,
    gas_detectors      INTEGER NOT NULL DEFAULT 0,
    status             TEXT NOT NULL,   -- SUBMITTED/APPROVED/REJECTED/IN_PROGRESS/CLOSED
    decision           TEXT,             -- JSON：批复检查结果
    reject_reasons     TEXT,             -- JSON 数组
    warnings           TEXT,             -- JSON 数组
    conditions         TEXT,             -- JSON 数组（开工前条件）
    extension_count    INTEGER NOT NULL DEFAULT 0,
    scenario           TEXT,
    created_at         TEXT NOT NULL,
    decided_at         TEXT,
    started_at         TEXT,
    closed_at          TEXT,
    close_note         TEXT
);

CREATE TABLE IF NOT EXISTS order_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    TEXT NOT NULL REFERENCES work_orders(id),
    at          TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_order ON order_events(order_id);

-- 供电分区当前状态（ENERGIZED 送电 / CUT 已停电）
CREATE TABLE IF NOT EXISTS power_state (
    zone_id      TEXT PRIMARY KEY REFERENCES power_zones(id),
    status       TEXT NOT NULL DEFAULT 'ENERGIZED',
    cut_order_id TEXT,
    cut_at       TEXT,
    restored_at  TEXT
);

CREATE TABLE IF NOT EXISTS power_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    zone_id   TEXT NOT NULL,
    action    TEXT NOT NULL,            -- CUT / RESTORE
    at        TEXT NOT NULL,
    operator  TEXT,
    order_id  TEXT,
    detail    TEXT
);

-- 接地线台账（每根线一条；拆除必须登记，送电前全分区清零）
CREATE TABLE IF NOT EXISTS grounding_wires (
    id            TEXT PRIMARY KEY,      -- 如 GD-L1B-A
    code          TEXT NOT NULL,
    order_id      TEXT NOT NULL REFERENCES work_orders(id),
    zone_id       TEXT NOT NULL REFERENCES power_zones(id),
    end_tag       TEXT NOT NULL,        -- A=小里程端 / B=大里程端
    location      TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'INSTALLED',  -- INSTALLED / REMOVED
    installed_at  TEXT NOT NULL,
    installed_by  TEXT,
    removed_at    TEXT,
    removed_by    TEXT,
    register_no   TEXT
);
CREATE INDEX IF NOT EXISTS idx_grounding_zone ON grounding_wires(zone_id, status);
CREATE INDEX IF NOT EXISTS idx_grounding_order ON grounding_wires(order_id);

-- 报警（到点未销点预警 / 超时升级）
CREATE TABLE IF NOT EXISTS alarms (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    TEXT NOT NULL REFERENCES work_orders(id),
    line_id     TEXT NOT NULL REFERENCES lines(id),
    type        TEXT NOT NULL,          -- OVERDUE
    level       TEXT NOT NULL,          -- WARN / ESCALATED
    message     TEXT NOT NULL,
    raised_at   TEXT NOT NULL,
    acknowledged_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_alarms_order ON alarms(order_id);

-- 首班前空车压道记录（压过全线才算线路恢复）
CREATE TABLE IF NOT EXISTS pressure_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    line_id      TEXT NOT NULL REFERENCES lines(id),
    train_code   TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    finished_at  TEXT NOT NULL,
    result       TEXT NOT NULL,         -- PASS / FAIL
    note         TEXT,
    recorded_at  TEXT NOT NULL
);
"""


def open_db(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def init_db(path: str | Path, network: NetworkIndex | None = None) -> sqlite3.Connection:
    """建库（如需）并 seed 线路拓扑。返回连接。"""
    conn = open_db(path)
    init_schema(conn)
    if network is not None:
        seed_network(conn, network)
    return conn


def seed_network(conn: sqlite3.Connection, net: NetworkIndex) -> None:
    """把 YAML 中的线路/区段/供电分区写入 DB（幂等 upsert）。"""
    for line in net.lines.values():
        conn.execute(
            """INSERT INTO lines(id,name,color,window_start,first_train_at,
                                  latest_work_end,finish_deadline_min,
                                  pressure_train,pressure_start,pressure_end)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 name=excluded.name, color=excluded.color,
                 window_start=excluded.window_start, first_train_at=excluded.first_train_at,
                 latest_work_end=excluded.latest_work_end,
                 finish_deadline_min=excluded.finish_deadline_min,
                 pressure_train=excluded.pressure_train,
                 pressure_start=excluded.pressure_start, pressure_end=excluded.pressure_end""",
            (line.id, line.name, line.color, iso(line.window_start), iso(line.first_train_at),
             iso(line.latest_work_end), line.finish_deadline_min,
             line.pressure_train, iso(line.pressure_start), iso(line.pressure_end)),
        )
        for seg in line.segments:
            conn.execute(
                """INSERT INTO segments(id,line_id,seq,kind,name,deep_tunnel,zone_id)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET line_id=excluded.line_id, seq=excluded.seq,
                     kind=excluded.kind, name=excluded.name,
                     deep_tunnel=excluded.deep_tunnel, zone_id=excluded.zone_id""",
                (seg.id, seg.line_id, seg.seq, seg.kind, seg.name,
                 1 if seg.deep_tunnel else 0, seg.zone_id),
            )
        for zone in line.zones:
            conn.execute(
                """INSERT INTO power_zones(id,line_id,seq,name) VALUES(?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET line_id=excluded.line_id,
                     seq=excluded.seq, name=excluded.name""",
                (zone.id, zone.line_id, zone.seq, zone.name),
            )
            conn.execute(
                """INSERT INTO power_state(zone_id,status) VALUES(?, 'ENERGIZED')
                   ON CONFLICT(zone_id) DO NOTHING""",
                (zone.id,),
            )
    conn.commit()


def seed_vehicles(conn: sqlite3.Connection, vehicles: list[dict[str, Any]], at) -> None:
    """演练/初始化时写入工程车台账（幂等：已存在则更新状态）。"""
    ts = iso(at) if hasattr(at, "strftime") else str(at)
    for v in vehicles:
        conn.execute(
            """INSERT INTO vehicles(code,name,line_id,zone_id,status,note,updated_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(code) DO UPDATE SET name=excluded.name, line_id=excluded.line_id,
                 zone_id=excluded.zone_id, status=excluded.status, note=excluded.note,
                 updated_at=excluded.updated_at""",
            (v["code"], v.get("name", v["code"]), v["line"], v["zone"],
             v.get("status", "LEFT"), v.get("note", ""), ts),
        )
    conn.commit()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def json_loads(value: Any, default):
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default
