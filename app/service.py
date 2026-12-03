"""调度业务服务层：请点批复、停电、接地线、开工、延点、销点、报警、送电、压道。

FastAPI 路由与 scripts/drill.py 都调用本层，保证演练与接口行为一致。
所有动作时间均由参数 at 显式传入（演练可驱动虚拟时钟），接口层默认 now。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from .config_loader import NetworkIndex
from .database import json_loads
from .rules import (
    evaluate_application,
    evaluate_extension,
    evaluate_start_conditions,
)
from .timeutils import iso, parse_dt


class DispatchError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 409,
                 details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details or {}


# --------------------------------------------------------------------------- #
# 基础辅助
# --------------------------------------------------------------------------- #
def record_event(conn: sqlite3.Connection, order_id: str, at: datetime,
                 event_type: str, detail: Any = None) -> None:
    conn.execute(
        "INSERT INTO order_events(order_id, at, event_type, detail) VALUES(?,?,?,?)",
        (order_id, iso(at), event_type,
         json.dumps(detail, ensure_ascii=False) if detail is not None else None),
    )


def _fetch_order_row(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM work_orders WHERE id=?", (order_id,)).fetchone()
    if row is None:
        raise DispatchError("ORDER_NOT_FOUND", f"请点单 {order_id} 不存在", 404)
    return row


def order_view(conn: sqlite3.Connection, order_id: str) -> dict[str, Any]:
    r = _fetch_order_row(conn, order_id)
    d = dict(r)
    d["segment_ids"] = json_loads(r["segment_ids"], [])
    d["tools"] = json_loads(r["tools"], [])
    d["decision"] = json_loads(r["decision"], None)
    d["reject_reasons"] = json_loads(r["reject_reasons"], [])
    d["warnings"] = json_loads(r["warnings"], [])
    d["conditions"] = json_loads(r["conditions"], [])
    events = []
    for e in conn.execute(
        "SELECT at, event_type, detail FROM order_events WHERE order_id=? ORDER BY id",
        (order_id,),
    ).fetchall():
        events.append({
            "at": e["at"],
            "event_type": e["event_type"],
            "detail": json_loads(e["detail"], e["detail"]),
        })
    d["events"] = events
    d["grounding"] = [dict(w) for w in conn.execute(
        "SELECT * FROM grounding_wires WHERE order_id=? ORDER BY id", (order_id,))]
    return d


def list_orders(conn: sqlite3.Connection, line_id: str | None = None,
                status: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT id FROM work_orders WHERE 1=1"
    params: list[Any] = []
    if line_id:
        sql += " AND line_id=?"
        params.append(line_id)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY line_id, id"
    return [order_view(conn, r["id"]) for r in conn.execute(sql, params).fetchall()]


def generate_order_id(conn: sqlite3.Connection, line_id: str) -> str:
    n = conn.execute(
        "SELECT COUNT(*) AS c FROM work_orders WHERE line_id=?", (line_id,)
    ).fetchone()["c"]
    return f"Q-{line_id}-{n + 1:03d}"


# --------------------------------------------------------------------------- #
# 请点 / 批复
# --------------------------------------------------------------------------- #
def submit_order(conn: sqlite3.Connection, net: NetworkIndex,
                 payload: dict[str, Any], at: datetime) -> dict[str, Any]:
    """提交请点单并由规则引擎自动批复（APPROVED / REJECTED）。"""
    line_id = str(payload.get("line_id") or payload.get("line") or "")
    if line_id not in net.lines:
        raise DispatchError("UNKNOWN_LINE", f"未知线路: {line_id!r}", 400)

    decision = evaluate_application(conn, net, payload, at)
    oid = str(payload.get("id") or "").strip() or generate_order_id(conn, line_id)
    if conn.execute("SELECT 1 FROM work_orders WHERE id=?", (oid,)).fetchone():
        raise DispatchError("ORDER_EXISTS", f"请点单号 {oid} 已存在", 409)

    segment_ids = payload.get("segment_ids") or payload.get("segments") or []
    tools = payload.get("tools") or []
    norm_tools = [
        {"name": str(t.get("name") or t.get("tool") or ""),
         "qty": int(t.get("qty") or t.get("quantity") or 1)}
        for t in tools if isinstance(t, dict)
    ] or [{"name": str(t), "qty": 1} for t in tools]

    start = parse_dt(payload.get("start_at") or payload.get("start"))
    end = parse_dt(payload.get("end_at") or payload.get("end"))
    status = "APPROVED" if decision.approved else "REJECTED"
    ts = iso(at)

    conn.execute(
        """INSERT INTO work_orders(
             id, line_id, contractor, work_type, segment_ids, start_at, end_at,
             original_end_at, headcount, tools, need_power_off, hot_work,
             fire_approval_no, deep_tunnel, gas_detectors, status, decision,
             reject_reasons, warnings, conditions, extension_count, scenario,
             created_at, decided_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (oid, line_id, str(payload.get("contractor", "")).strip(),
         str(payload.get("work_type", "")).strip(),
         json.dumps([str(s) for s in segment_ids], ensure_ascii=False),
         iso(start), iso(end), iso(end),
         int(payload.get("headcount", 1) or 1),
         json.dumps(norm_tools, ensure_ascii=False),
         1 if payload.get("need_power_off", payload.get("power_off", False)) else 0,
         1 if payload.get("hot_work", False) else 0,
         str(payload.get("fire_approval_no") or payload.get("fire_no") or "").strip() or None,
         1 if payload.get("deep_tunnel", False) else 0,
         int(payload.get("gas_detectors", 0) or 0),
         status, json.dumps(decision.to_dict(), ensure_ascii=False),
         json.dumps(decision.errors, ensure_ascii=False),
         json.dumps(decision.warnings, ensure_ascii=False),
         json.dumps(decision.conditions, ensure_ascii=False),
         0, payload.get("scenario"), ts, ts),
    )
    record_event(conn, oid, at, "SUBMITTED", {
        "contractor": payload.get("contractor"),
        "work_type": payload.get("work_type"),
        "segment_ids": [str(s) for s in segment_ids],
        "window": [iso(start), iso(end)],
        "headcount": int(payload.get("headcount", 1) or 1),
        "need_power_off": bool(payload.get("need_power_off", payload.get("power_off", False))),
    })
    record_event(conn, oid, at, "APPROVED" if decision.approved else "REJECTED",
                 decision.to_dict())
    conn.commit()
    return order_view(conn, oid)


# --------------------------------------------------------------------------- #
# 工程车台账
# --------------------------------------------------------------------------- #
def register_vehicle(conn: sqlite3.Connection, data: dict[str, Any], at: datetime) -> dict:
    code = str(data["code"])
    conn.execute(
        """INSERT INTO vehicles(code,name,line_id,zone_id,status,note,updated_at)
           VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(code) DO UPDATE SET name=excluded.name, line_id=excluded.line_id,
             zone_id=excluded.zone_id, status=excluded.status, note=excluded.note,
             updated_at=excluded.updated_at""",
        (code, data.get("name", code), data["line_id"], data["zone_id"],
         data.get("status", "LEFT"), data.get("note", ""), iso(at)),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM vehicles WHERE code=?", (code,)).fetchone())


def update_vehicle(conn: sqlite3.Connection, code: str, at: datetime,
                   zone_id: str | None = None, status: str | None = None,
                   note: str | None = None) -> dict:
    row = conn.execute("SELECT * FROM vehicles WHERE code=?", (code,)).fetchone()
    if row is None:
        raise DispatchError("VEHICLE_NOT_FOUND", f"工程车 {code} 未登记", 404)
    new_zone = zone_id or row["zone_id"]
    new_status = status or row["status"]
    if new_status not in ("RUNNING", "PARKED", "LEFT"):
        raise DispatchError("BAD_VEHICLE_STATUS", f"非法车辆状态: {new_status}", 400)
    new_note = note if note is not None else row["note"]
    conn.execute(
        "UPDATE vehicles SET zone_id=?, status=?, note=?, updated_at=? WHERE code=?",
        (new_zone, new_status, new_note, iso(at), code),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM vehicles WHERE code=?", (code,)).fetchone())


def list_vehicles(conn: sqlite3.Connection, line_id: str | None = None) -> list[dict]:
    sql = "SELECT * FROM vehicles"
    params: list[Any] = []
    if line_id:
        sql += " WHERE line_id=?"
        params.append(line_id)
    sql += " ORDER BY code"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


# --------------------------------------------------------------------------- #
# 停电 / 送电
# --------------------------------------------------------------------------- #
def cut_power(conn: sqlite3.Connection, net: NetworkIndex, at: datetime,
              zone_id: str | None = None, order_id: str | None = None,
              operator: str = "值班调度") -> list[dict[str, Any]]:
    """对供电分区执行停电。停电前硬确认：分区内没有 RUNNING 工程车。"""
    if zone_id is None:
        if not order_id:
            raise DispatchError("BAD_REQUEST", "必须指定 zone_id 或 order_id", 400)
        order = order_view(conn, order_id)
        zones = net.zones_of_segments(order["segment_ids"])
    else:
        if zone_id not in net.zones:
            raise DispatchError("ZONE_NOT_FOUND", f"供电分区 {zone_id} 不存在", 404)
        zones = [net.zones[zone_id]]

    results = []
    for z in zones:
        running = conn.execute(
            "SELECT code, name FROM vehicles WHERE zone_id=? AND status='RUNNING' ORDER BY code",
            (z.id,),
        ).fetchall()
        if running:
            codes = "、".join(f"{v['code']}（{v['name']}）" for v in running)
            raise DispatchError(
                "VEHICLE_RUNNING_IN_ZONE",
                f"停电前确认失败：{z.id} {z.name} 内仍有正在运行的工程车 {codes}，"
                f"必须等车辆驶离分区并销记后才能停电",
                409,
                details={"zone_id": z.id, "running_vehicles": [dict(v) for v in running]},
            )
        state = conn.execute(
            "SELECT status FROM power_state WHERE zone_id=?", (z.id,)
        ).fetchone()
        already_cut = state is not None and state["status"] == "CUT"
        conn.execute(
            """INSERT INTO power_state(zone_id,status,cut_order_id,cut_at,restored_at)
               VALUES(?, 'CUT', ?, ?, NULL)
               ON CONFLICT(zone_id) DO UPDATE SET status='CUT', cut_order_id=excluded.cut_order_id,
                 cut_at=excluded.cut_at, restored_at=NULL""",
            (z.id, order_id, iso(at)),
        )
        conn.execute(
            "INSERT INTO power_log(zone_id,action,at,operator,order_id,detail) VALUES(?,?,?,?,?,?)",
            (z.id, "CUT", iso(at), operator, order_id,
             "分区已停电并验电接地" if order_id else "分区停电"),
        )
        if order_id:
            record_event(conn, order_id, at, "POWER_CUT",
                         {"zone_id": z.id, "zone_name": z.name, "already_cut": already_cut})
        results.append({"zone_id": z.id, "zone_name": z.name, "status": "CUT",
                        "cut_at": iso(at), "already_cut": already_cut})
    conn.commit()
    return results


def restore_power(conn: sqlite3.Connection, net: NetworkIndex, at: datetime,
                  zone_id: str, operator: str = "值班调度") -> dict[str, Any]:
    """接触网送电闸门：该分区所有接地线必须拆除并登记，少一处都不能送电。"""
    if zone_id not in net.zones:
        raise DispatchError("ZONE_NOT_FOUND", f"供电分区 {zone_id} 不存在", 404)
    z = net.zones[zone_id]
    left = conn.execute(
        "SELECT id, code, end_tag, location, order_id FROM grounding_wires "
        "WHERE zone_id=? AND status='INSTALLED' ORDER BY code",
        (zone_id,),
    ).fetchall()
    if left:
        desc = "、".join(f"{w['code']}（{w['location']}，属 {w['order_id']}）" for w in left)
        raise DispatchError(
            "GROUNDING_NOT_CLEARED",
            f"送电前检查不通过：{z.id} {z.name} 仍有 {len(left)} 组接地线未拆除登记：{desc}。"
            f"所有挂设接地线全部拆除并登记后，方可恢复接触网送电",
            409,
            details={"zone_id": zone_id, "remaining": [dict(w) for w in left]},
        )
    conn.execute(
        """INSERT INTO power_state(zone_id,status,restored_at) VALUES(?, 'ENERGIZED', ?)
           ON CONFLICT(zone_id) DO UPDATE SET status='ENERGIZED', restored_at=excluded.restored_at""",
        (zone_id, iso(at)),
    )
    conn.execute(
        "INSERT INTO power_log(zone_id,action,at,operator,detail) VALUES(?,?,?,?,?)",
        (zone_id, "RESTORE", iso(at), operator, "接地线全部拆除登记，接触网恢复送电"),
    )
    conn.commit()
    return {"zone_id": zone_id, "zone_name": z.name, "status": "ENERGIZED",
            "restored_at": iso(at)}


def power_states(conn: sqlite3.Connection, net: NetworkIndex,
                 line_id: str | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT z.id AS zone_id, z.line_id, z.name AS zone_name,
               COALESCE(s.status,'ENERGIZED') AS status,
               s.cut_order_id, s.cut_at, s.restored_at
        FROM power_zones z LEFT JOIN power_state s ON s.zone_id = z.id
    """
    params: list[Any] = []
    if line_id:
        sql += " WHERE z.line_id=?"
        params.append(line_id)
    sql += " ORDER BY z.line_id, z.seq"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


# --------------------------------------------------------------------------- #
# 接地线
# --------------------------------------------------------------------------- #
def install_grounding(conn: sqlite3.Connection, net: NetworkIndex, order_id: str,
                      end_tag: str, location: str, at: datetime,
                      code: str | None = None, installed_by: str = "接地线组") -> dict:
    if end_tag not in ("A", "B"):
        raise DispatchError("BAD_END_TAG", "端别必须为 A（小里程端）或 B（大里程端）", 400)
    order = order_view(conn, order_id)
    if order["status"] in ("REJECTED", "CLOSED"):
        raise DispatchError("ORDER_NOT_ACTIVE",
                            f"单据 {order_id} 状态为 {order['status']}，不能挂接地线", 409)
    if not order["need_power_off"]:
        raise DispatchError("NOT_POWER_WORK",
                            f"单据 {order_id} 不需要停电，无需挂接地线", 400)
    zones = net.zones_of_segments(order["segment_ids"])
    zone = zones[0] if len(zones) == 1 else None
    if zone is None:
        raise DispatchError("MULTI_ZONE",
                            "单据跨多个供电分区，请显式指定 zone_id（本演练数据均为单分区）", 400)

    if code is None:
        n = conn.execute("SELECT COUNT(*) c FROM grounding_wires WHERE zone_id=?",
                         (zone.id,)).fetchone()["c"] + 1
        code = f"GD-{zone.id.replace('-', '')}-{end_tag}{n}"
    if conn.execute("SELECT 1 FROM grounding_wires WHERE code=?", (code,)).fetchone():
        raise DispatchError("GROUNDING_EXISTS", f"接地线编号 {code} 已存在", 409)

    gid = f"GW-{code}"
    conn.execute(
        """INSERT INTO grounding_wires(id,code,order_id,zone_id,end_tag,location,status,
                                       installed_at,installed_by)
           VALUES(?,?,?,?,?,?, 'INSTALLED', ?, ?)""",
        (gid, code, order_id, zone.id, end_tag, location, iso(at), installed_by),
    )
    record_event(conn, order_id, at, "GROUNDING_INSTALLED",
                 {"code": code, "end_tag": end_tag, "location": location,
                  "zone_id": zone.id})
    conn.commit()
    return dict(conn.execute("SELECT * FROM grounding_wires WHERE id=?", (gid,)).fetchone())


def remove_grounding(conn: sqlite3.Connection, wire_code_or_id: str, at: datetime,
                     removed_by: str = "接地线组", register_no: str | None = None) -> dict:
    w = conn.execute(
        "SELECT * FROM grounding_wires WHERE code=? OR id=?",
        (wire_code_or_id, wire_code_or_id),
    ).fetchone()
    if w is None:
        raise DispatchError("GROUNDING_NOT_FOUND", f"接地线 {wire_code_or_id} 无台账记录", 404)
    if w["status"] == "REMOVED":
        return dict(w)
    reg = register_no or f"GD-REG-{w['code']}-{at.strftime('%H%M')}"
    conn.execute(
        "UPDATE grounding_wires SET status='REMOVED', removed_at=?, removed_by=?, register_no=? "
        "WHERE id=?",
        (iso(at), removed_by, reg, w["id"]),
    )
    record_event(conn, w["order_id"], at, "GROUNDING_REMOVED",
                 {"code": w["code"], "register_no": reg, "location": w["location"]})
    conn.commit()
    return dict(conn.execute("SELECT * FROM grounding_wires WHERE id=?", (w["id"],)).fetchone())


def list_grounding(conn: sqlite3.Connection, line_id: str | None = None) -> list[dict]:
    sql = """
        SELECT g.*, z.name AS zone_name, l.name AS line_name
        FROM grounding_wires g
        JOIN power_zones z ON z.id = g.zone_id
        JOIN lines l ON l.id = z.line_id
    """
    params: list[Any] = []
    if line_id:
        sql += " WHERE z.line_id=?"
        params.append(line_id)
    sql += " ORDER BY g.installed_at, g.code"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


# --------------------------------------------------------------------------- #
# 开工 / 延点 / 销点
# --------------------------------------------------------------------------- #
def start_order(conn: sqlite3.Connection, net: NetworkIndex, order_id: str,
                at: datetime, operator: str = "值班调度") -> dict[str, Any]:
    order = order_view(conn, order_id)
    if order["status"] == "IN_PROGRESS":
        return order  # 幂等
    if order["status"] != "APPROVED":
        raise DispatchError("BAD_STATUS",
                            f"单据 {order_id} 当前状态 {order['status']}，只有已批点单可开工", 409)
    failures = evaluate_start_conditions(conn, net, order)
    if failures:
        record_event(conn, order_id, at, "START_BLOCKED", {"failures": failures})
        conn.commit()
        raise DispatchError("START_PRECONDITION_FAILED",
                            "开工条件不满足，调度不予开工：\n  - " + "\n  - ".join(failures),
                            409, details={"failures": failures})
    conn.execute("UPDATE work_orders SET status='IN_PROGRESS', started_at=? WHERE id=?",
                 (iso(at), order_id))
    record_event(conn, order_id, at, "STARTED", {"operator": operator})
    conn.commit()
    return order_view(conn, order_id)


def request_extension(conn: sqlite3.Connection, net: NetworkIndex, order_id: str,
                      new_end: datetime | str, reason: str, at: datetime) -> dict[str, Any]:
    order = order_view(conn, order_id)
    if order["status"] != "IN_PROGRESS":
        raise DispatchError("BAD_STATUS",
                            f"只有作业中（IN_PROGRESS）的单据才能申请延点，当前 {order['status']}", 409)
    new_end_dt = parse_dt(new_end)
    errors = evaluate_extension(conn, net, order, new_end_dt)
    if errors:
        record_event(conn, order_id, at, "EXTENSION_REJECTED",
                     {"requested_end": iso(new_end_dt), "reason": reason, "errors": errors})
        conn.commit()
        raise DispatchError("EXTENSION_REJECTED",
                            "延点申请被驳回：\n  - " + "\n  - ".join(errors),
                            409, details={"errors": errors})
    conn.execute(
        "UPDATE work_orders SET end_at=?, extension_count=extension_count+1 WHERE id=?",
        (iso(new_end_dt), order_id),
    )
    record_event(conn, order_id, at, "EXTENSION_APPROVED",
                 {"new_end": iso(new_end_dt), "reason": reason,
                  "extension_count": order["extension_count"] + 1})
    conn.commit()
    return order_view(conn, order_id)


def close_order(conn: sqlite3.Connection, order_id: str, at: datetime,
                personnel_out: bool = True, tools_accounted: bool = True,
                note: str = "") -> dict[str, Any]:
    order = order_view(conn, order_id)
    if order["status"] == "CLOSED":
        return order
    if order["status"] != "IN_PROGRESS":
        raise DispatchError("BAD_STATUS",
                            f"单据 {order_id} 当前状态 {order['status']}，不能销点", 409)
    missing = []
    if not personnel_out:
        missing.append("作业人员未全部出清")
    if not tools_accounted:
        missing.append("工器具未全部清点出清（须与请点清单逐项核对）")
    if missing:
        raise DispatchError("CLEARANCE_INCOMPLETE",
                            "销点条件不满足：" + "、".join(missing), 409)
    conn.execute(
        "UPDATE work_orders SET status='CLOSED', closed_at=?, close_note=? WHERE id=?",
        (iso(at), note or "人员、工器具全部出清，现场已恢复", order_id),
    )
    record_event(conn, order_id, at, "CLOSED",
                 {"personnel_out": True, "tools_accounted": True, "note": note})
    conn.commit()
    return order_view(conn, order_id)


# --------------------------------------------------------------------------- #
# 超时报警
# --------------------------------------------------------------------------- #
def scan_overdue(conn: sqlite3.Connection, net: NetworkIndex, at: datetime | str,
                 line_id: str | None = None) -> list[dict[str, Any]]:
    """扫描到点未销点的作业中单据，生成 WARN / ESCALATED 报警（幂等）。"""
    now = parse_dt(at)
    sql = "SELECT * FROM work_orders WHERE status='IN_PROGRESS'"
    params: list[Any] = []
    if line_id:
        sql += " AND line_id=?"
        params.append(line_id)
    created: list[dict[str, Any]] = []
    for r in conn.execute(sql, params).fetchall():
        end = parse_dt(r["end_at"])
        if end >= now:
            continue
        overdue_min = int((now - end).total_seconds() // 60)
        oid = r["id"]
        line = net.line(r["line_id"])
        has_warn = conn.execute(
            "SELECT 1 FROM alarms WHERE order_id=? AND type='OVERDUE' AND level='WARN'",
            (oid,),
        ).fetchone()
        if not has_warn:
            msg = (f"[{line.name}] {oid}（{r['contractor']}·{r['work_type']}）"
                   f"计划 {end.strftime('%H:%M')} 结束，现已 {now.strftime('%H:%M')} "
                   f"仍未销点，超时 {overdue_min} 分钟 —— 到点未销点预警")
            cur = conn.execute(
                "INSERT INTO alarms(order_id,line_id,type,level,message,raised_at) "
                "VALUES(?,?, 'OVERDUE','WARN',?,?)",
                (oid, r["line_id"], msg, iso(now)),
            )
            created.append({"id": cur.lastrowid, "order_id": oid, "level": "WARN",
                            "message": msg, "raised_at": iso(now)})
        escalate_at = end + timedelta(minutes=net.escalate_after_minutes)
        if now >= escalate_at:
            has_esc = conn.execute(
                "SELECT 1 FROM alarms WHERE order_id=? AND type='OVERDUE' AND level='ESCALATED'",
                (oid,),
            ).fetchone()
            if not has_esc:
                msg = (f"[{line.name}] {oid} 超时 {overdue_min} 分钟，超过升级时限 "
                       f"{net.escalate_after_minutes} 分钟仍未销点 —— 升级报警，"
                       f"立即报调度长/总调并组织现场清查")
                cur = conn.execute(
                    "INSERT INTO alarms(order_id,line_id,type,level,message,raised_at) "
                    "VALUES(?,?, 'OVERDUE','ESCALATED',?,?)",
                    (oid, r["line_id"], msg, iso(now)),
                )
                created.append({"id": cur.lastrowid, "order_id": oid, "level": "ESCALATED",
                                "message": msg, "raised_at": iso(now)})
    conn.commit()
    return created


def list_alarms(conn: sqlite3.Connection, line_id: str | None = None,
                open_only: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM alarms WHERE 1=1"
    params: list[Any] = []
    if line_id:
        sql += " AND line_id=?"
        params.append(line_id)
    if open_only:
        sql += " AND acknowledged_at IS NULL"
    sql += " ORDER BY id"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def acknowledge_alarm(conn: sqlite3.Connection, alarm_id: int, at: datetime) -> dict:
    conn.execute("UPDATE alarms SET acknowledged_at=? WHERE id=?", (iso(at), alarm_id))
    conn.commit()
    return dict(conn.execute("SELECT * FROM alarms WHERE id=?", (alarm_id,)).fetchone())


# --------------------------------------------------------------------------- #
# 首班前清场 + 压道 + 线路恢复
# --------------------------------------------------------------------------- #
def preflight_line(conn: sqlite3.Connection, net: NetworkIndex,
                   line_id: str) -> dict[str, Any]:
    """首班车前线路恢复检查：所有单销完、接地线清零、供电分区全部送电。"""
    line = net.line(line_id)
    open_rows = conn.execute(
        "SELECT id, contractor, work_type, status, end_at FROM work_orders "
        "WHERE line_id=? AND status IN ('SUBMITTED','APPROVED','IN_PROGRESS') ORDER BY id",
        (line_id,),
    ).fetchall()
    open_orders = [dict(r) for r in open_rows]

    gw_rows = conn.execute(
        """SELECT g.code, g.order_id, g.location, z.id AS zone_id
           FROM grounding_wires g JOIN power_zones z ON z.id=g.zone_id
           WHERE z.line_id=? AND g.status='INSTALLED' ORDER BY g.code""",
        (line_id,),
    ).fetchall()
    installed_grounding = [dict(r) for r in gw_rows]

    cut_rows = conn.execute(
        """SELECT s.zone_id, s.cut_order_id, s.cut_at
           FROM power_state s JOIN power_zones z ON z.id=s.zone_id
           WHERE z.line_id=? AND s.status='CUT' ORDER BY s.zone_id""",
        (line_id,),
    ).fetchall()
    cut_zones = [dict(r) for r in cut_rows]

    ready = not open_orders and not installed_grounding and not cut_zones
    blockers: list[str] = []
    if open_orders:
        blockers.append(f"{len(open_orders)} 张请点单未销点：" +
                        "、".join(o["id"] for o in open_orders))
    if installed_grounding:
        blockers.append(f"{len(installed_grounding)} 组接地线未拆除：" +
                        "、".join(g["code"] for g in installed_grounding))
    if cut_zones:
        blockers.append(f"{len(cut_zones)} 个供电分区仍未送电：" +
                        "、".join(z["zone_id"] for z in cut_zones))
    return {
        "line_id": line_id,
        "line_name": line.name,
        "ready": ready,
        "blockers": blockers,
        "open_orders": open_orders,
        "installed_grounding": installed_grounding,
        "cut_zones": cut_zones,
        "first_train_at": iso(line.first_train_at),
        "latest_work_end": iso(line.latest_work_end),
    }


def record_pressure_run(conn: sqlite3.Connection, net: NetworkIndex, line_id: str,
                        started_at: datetime | str, finished_at: datetime | str,
                        train_code: str | None = None, note: str = "") -> dict[str, Any]:
    """记录首班前空车压道；前置条件全部满足才允许登记 PASS。"""
    pre = preflight_line(conn, net, line_id)
    if not pre["ready"]:
        raise DispatchError(
            "LINE_NOT_READY_FOR_PRESSURE",
            "空车压道条件不满足，不能认定线路恢复：\n  - " + "\n  - ".join(pre["blockers"]),
            409, details=pre,
        )
    line = net.line(line_id)
    started = parse_dt(started_at)
    finished = parse_dt(finished_at)
    if finished <= started:
        raise DispatchError("BAD_PRESSURE_WINDOW", "压道结束时间必须晚于开始时间", 400)
    if not (line.pressure_start <= started and finished <= line.pressure_end):
        raise DispatchError(
            "PRESSURE_WINDOW",
            f"压道时间 {started.strftime('%H:%M')}–{finished.strftime('%H:%M')} "
            f"超出配置压道窗口 {line.pressure_start.strftime('%H:%M')}–"
            f"{line.pressure_end.strftime('%H:%M')}",
            400,
        )
    code = train_code or line.pressure_train
    cur = conn.execute(
        "INSERT INTO pressure_runs(line_id,train_code,started_at,finished_at,result,note,recorded_at) "
        "VALUES(?,?,?,?, 'PASS', ?, ?)",
        (line_id, code, iso(started), iso(finished),
         note or "空车按全线运行图压道，轨道/接触网/信号状态正常", iso(finished)),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM pressure_runs WHERE id=?", (cur.lastrowid,)).fetchone())


def list_pressure_runs(conn: sqlite3.Connection, line_id: str | None = None) -> list[dict]:
    sql = "SELECT * FROM pressure_runs"
    params: list[Any] = []
    if line_id:
        sql += " WHERE line_id=?"
        params.append(line_id)
    sql += " ORDER BY id"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


# --------------------------------------------------------------------------- #
# 占用视图与夜班报表
# --------------------------------------------------------------------------- #
def build_occupancy(conn: sqlite3.Connection, net: NetworkIndex,
                    line_id: str) -> dict[str, Any]:
    """按区段链输出当晚占用：每个区段上的有效占用单（驳回单不占位）。"""
    line = net.line(line_id)
    orders = list_orders(conn, line_id=line_id)
    seg_map: dict[str, list[dict[str, Any]]] = {s.id: [] for s in line.segments}
    for o in orders:
        if o["status"] == "REJECTED":
            continue
        for sid in o["segment_ids"]:
            if sid in seg_map:
                seg_map[sid].append({
                    "order_id": o["id"],
                    "contractor": o["contractor"],
                    "work_type": o["work_type"],
                    "start_at": o["start_at"],
                    "end_at": o["end_at"],
                    "status": o["status"],
                    "need_power_off": bool(o["need_power_off"]),
                    "hot_work": bool(o["hot_work"]),
                })
    segments = []
    for seg in line.segments:
        occ = sorted(seg_map[seg.id], key=lambda x: x["start_at"])
        segments.append({
            "id": seg.id,
            "seq": seg.seq,
            "kind": seg.kind,
            "name": seg.name,
            "deep_tunnel": seg.deep_tunnel,
            "zone_id": seg.zone_id,
            "zone_name": net.zone_name(seg.zone_id),
            "occupancies": occ,
        })
    return {
        "line_id": line_id,
        "line_name": line.name,
        "first_train_at": iso(line.first_train_at),
        "latest_work_end": iso(line.latest_work_end),
        "segments": segments,
    }


def night_report(conn: sqlite3.Connection, net: NetworkIndex,
                 line_id: str) -> dict[str, Any]:
    line = net.line(line_id)
    orders = list_orders(conn, line_id=line_id)
    by_status: dict[str, int] = {}
    for o in orders:
        by_status[o["status"]] = by_status.get(o["status"], 0) + 1
    return {
        "line_id": line_id,
        "line_name": line.name,
        "night_date": net.meta.get("night_date"),
        "window_start": iso(line.window_start),
        "first_train_at": iso(line.first_train_at),
        "latest_work_end": iso(line.latest_work_end),
        "order_total": len(orders),
        "by_status": by_status,
        "approved": by_status.get("APPROVED", 0) + by_status.get("IN_PROGRESS", 0)
                    + by_status.get("CLOSED", 0),
        "rejected": by_status.get("REJECTED", 0),
        "alarms": list_alarms(conn, line_id=line_id),
        "vehicles": list_vehicles(conn, line_id=line_id),
        "power_states": power_states(conn, net, line_id),
        "grounding": list_grounding(conn, line_id=line_id),
        "pressure_runs": list_pressure_runs(conn, line_id=line_id),
        "preflight": preflight_line(conn, net, line_id),
        "occupancy": build_occupancy(conn, net, line_id),
    }


def network_overview(net: NetworkIndex) -> dict[str, Any]:
    return {
        "meta": net.meta,
        "rules": {
            "min_gas_detectors_deep_tunnel": net.min_gas_detectors,
            "grounding_ends_required": net.grounding_ends_required,
            "overdue_warn_minutes": net.overdue_warn_minutes,
            "escalate_after_minutes": net.escalate_after_minutes,
        },
        "lines": [
            {
                "id": ln.id,
                "name": ln.name,
                "color": ln.color,
                "work_window_start": iso(ln.window_start),
                "first_train_at": iso(ln.first_train_at),
                "latest_work_end": iso(ln.latest_work_end),
                "finish_before_first_train_minutes": ln.finish_deadline_min,
                "pressure_run": {
                    "train_code": ln.pressure_train,
                    "start": iso(ln.pressure_start),
                    "end": iso(ln.pressure_end),
                },
                "segment_count": len(ln.segments),
                "station_count": sum(1 for s in ln.segments if s.kind == "station"),
                "section_count": sum(1 for s in ln.segments if s.kind == "section"),
                "zone_count": len(ln.zones),
                "segments": [
                    {"id": s.id, "seq": s.seq, "kind": s.kind, "name": s.name,
                     "deep_tunnel": s.deep_tunnel, "zone_id": s.zone_id}
                    for s in ln.segments
                ],
                "power_zones": [
                    {"id": z.id, "seq": z.seq, "name": z.name,
                     "segment_ids": list(z.segment_ids)}
                    for z in ln.zones
                ],
            }
            for ln in net.lines.values()
        ],
    }
