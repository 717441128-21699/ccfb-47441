"""调度规则引擎。

批复（提交请点单时自动执行）硬规则：
  R1 单据要素完整、区段属于本线、时间落在夜间窗口且不晚于首班前截止时刻；
  R2 同一线路、时间重叠的作业区段不得重合（抢同一段 → 驳回）；
  R3 动火作业必须附消防审批编号；
  R4 进入隧道深处（申报或区段本身为深隧）必须携带规定数量有毒气体检测仪；
  R5 需停电作业给出开工前条件（分区停电 + 作业区两头挂接地线）。
相邻但不重合的作业区只产生提醒（防护/联络），不驳回。

开工前条件校验（start 时执行）：
  S1 需停电的供电分区必须已停电，且停电前已确认分区内无运行工程车（停电动作处拦截）；
  S2 作业区两头（A/B 端）必须各挂至少 1 组接地线并登记；
  S3 动火审批、深隧检测仪数量在开工时仍满足。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import sqlite3

from .config_loader import NetworkIndex
from .timeutils import fmt_dt, hhmm, intervals_overlap, parse_dt

# 占用区段即视为“已占”的单据状态（驳回单不占区段）
OCCUPYING_STATUSES = ("SUBMITTED", "APPROVED", "IN_PROGRESS", "CLOSED")


@dataclass
class Decision:
    approved: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    conditions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "errors": self.errors,
            "warnings": self.warnings,
            "checks": self.checks,
            "conditions": self.conditions,
        }


def _check(checks: list[dict], code: str, ok: bool, message: str,
           level: str = "error") -> None:
    checks.append({"code": code, "ok": bool(ok), "level": level, "message": message})


def _existing_occupancies(conn: sqlite3.Connection, line_id: str,
                           exclude_id: str | None = None) -> list[dict[str, Any]]:
    """取本线所有未驳回单据的当前有效占用（延点后 end_at 已更新）。"""
    sql = """
        SELECT id, contractor, work_type, segment_ids, start_at, end_at, status
        FROM work_orders
        WHERE line_id = ? AND status IN ({})
    """.format(",".join("?" for _ in OCCUPYING_STATUSES))
    params: list[Any] = [line_id, *OCCUPYING_STATUSES]
    if exclude_id:
        sql += " AND id != ?"
        params.append(exclude_id)
    rows = conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        out.append({
            "id": r["id"],
            "contractor": r["contractor"],
            "work_type": r["work_type"],
            "segment_ids": json.loads(r["segment_ids"] or "[]"),
            "start_at": parse_dt(r["start_at"]),
            "end_at": parse_dt(r["end_at"]),
            "status": r["status"],
        })
    return out


def evaluate_application(conn: sqlite3.Connection, net: NetworkIndex,
                         p: dict[str, Any], at: datetime | None = None,
                         exclude_id: str | None = None) -> Decision:
    """对一张请点单执行全部批复规则。p 为已解析/原始字段均可。"""
    d = Decision(approved=True)
    checks = d.checks
    line_id = str(p.get("line_id") or p.get("line") or "")
    order_id = p.get("id")

    # ---------- R0 线路与基础要素 ----------
    line = net.lines.get(line_id)
    if line is None:
        d.errors.append(f"未知线路编号: {line_id!r}，配置中只有 {list(net.lines)}")
        _check(checks, "LINE_EXISTS", False, f"线路 {line_id} 不存在")
        return _finalize(d)
    _check(checks, "LINE_EXISTS", True, f"线路：{line.name}（{line.id}）")

    contractor = str(p.get("contractor", "")).strip()
    if not contractor:
        d.errors.append("请点单缺少作业单位名称")
    work_type = str(p.get("work_type", "")).strip()
    if not work_type:
        d.errors.append("请点单缺少作业类型")
    headcount = int(p.get("headcount", 0) or 0)
    if headcount <= 0:
        d.errors.append("作业人数必须大于 0")
    tools = p.get("tools") or []
    if not isinstance(tools, list) or not tools:
        d.errors.append("工器具清单不能为空（须逐项填报名称与数量）")

    raw_segments = p.get("segment_ids") or p.get("segments") or []
    if not isinstance(raw_segments, list) or not raw_segments:
        d.errors.append("作业区段不能为空（须选择站/区间）")
        raw_segments = []

    # 时间解析
    try:
        start = parse_dt(p["start_at"] if "start_at" in p else p.get("start"))
        end = parse_dt(p["end_at"] if "end_at" in p else p.get("end"))
    except (KeyError, ValueError, TypeError) as exc:
        d.errors.append(f"起止时间格式错误: {exc}")
        start = end = None  # type: ignore

    segment_ids: list[str] = []
    for sid in raw_segments:
        sid = str(sid)
        seg = net.segments.get(sid)
        if seg is None:
            d.errors.append(f"作业区段 {sid} 不在 {line.name} 配置中")
        elif seg.line_id != line_id:
            d.errors.append(f"作业区段 {sid} 属于 {net.lines[seg.line_id].name}，与申报线路 {line.name} 不符")
        elif sid not in segment_ids:
            segment_ids.append(sid)

    if start and end:
        if end <= start:
            d.errors.append(f"结束时间 {hhmm(end)} 必须晚于开始时间 {hhmm(start)}")
        if start < line.window_start:
            d.errors.append(
                f"开始时间 {fmt_dt(start)} 早于夜间请点窗口开始 {fmt_dt(line.window_start)}"
                f"（末班车回库、调度发布请点窗口后才能下道）"
            )
        if end > line.latest_work_end:
            d.errors.append(
                f"计划结束 {fmt_dt(end)} 晚于作业截止时刻 {fmt_dt(line.latest_work_end)}"
                f"（首班车 {hhmm(line.first_train_at)} 前须预留 "
                f"{line.finish_deadline_min} 分钟用于销点确认与压道）"
            )
        _check(checks, "TIME_WINDOW",
               not any("时间" in e or "结束" in e or "开始" in e for e in d.errors),
               f"作业窗口 {hhmm(start)}–{hhmm(end)}，截止 {hhmm(line.latest_work_end)}")

    # ---------- R2 区段冲突 / 相邻提醒 ----------
    if segment_ids and start and end:
        existing = _existing_occupancies(conn, line_id, exclude_id=exclude_id)
        seg_set = set(segment_ids)
        for o in existing:
            if not intervals_overlap(start, end, o["start_at"], o["end_at"]):
                continue
            shared = seg_set & set(o["segment_ids"])
            o_label = f"{o['id']}（{o['contractor']}·{o['work_type']}，" \
                      f"{hhmm(o['start_at'])}–{hhmm(o['end_at'])}）"
            if shared:
                names = "、".join(net.segment_name(s) for s in dict.fromkeys(
                    [s for s in o["segment_ids"] if s in shared] + list(shared)))
                d.errors.append(
                    f"区段冲突：作业区段 {names} 与已批复单据 {o_label} 时间重叠，"
                    f"同一区段不得两家同时占用（请调整区段或时间后重新请点）"
                )
                _check(checks, "SEGMENT_CONFLICT", False,
                       f"与 {o['id']} 抢占 {sorted(shared)}")
            elif net.segments_adjacent(segment_ids, o["segment_ids"]):
                adj = [net.segment_name(s) for s in segment_ids
                       if any(abs(net.segments[s].seq - net.segments[t].seq) == 1
                              for t in o["segment_ids"] if t in net.segments)]
                d.warnings.append(
                    f"相邻作业提醒：本单 {('、'.join(dict.fromkeys(adj))) or '作业区'} "
                    f"与 {o_label} 区段相邻且时间重叠，须设好现场防护、保持对讲联络、"
                    f"明确分界点，防止串入对方作业区"
                )
                _check(checks, "ADJACENCY", True, f"与 {o['id']} 相邻（提醒，不驳回）",
                       level="warn")
        conflict_ok = not any(c["code"] == "SEGMENT_CONFLICT" and not c["ok"] for c in checks)
        _check(checks, "SEGMENT_CONFLICT", conflict_ok,
               "无同区段时间重叠" if conflict_ok else "存在区段冲突")

    # ---------- R3 动火消防审批 ----------
    hot = bool(p.get("hot_work", False))
    fire_no = str(p.get("fire_approval_no") or p.get("fire_no") or "").strip()
    if hot:
        if not fire_no:
            d.errors.append("动火作业必须附上消防审批编号（fire_approval_no），"
                             "无消防审批一律不准请点")
            _check(checks, "FIRE_APPROVAL", False, "动火作业缺少消防审批编号")
        else:
            _check(checks, "FIRE_APPROVAL", True, f"消防审批已登记：{fire_no}")
    else:
        _check(checks, "FIRE_APPROVAL", True, "非动火作业，无需消防审批", level="info")

    # ---------- R4 深隧有毒气体检测仪 ----------
    declared_deep = bool(p.get("deep_tunnel", False))
    touches_deep = any(net.segments[s].deep_tunnel for s in segment_ids if s in net.segments)
    is_deep = declared_deep or touches_deep
    detectors = int(p.get("gas_detectors", 0) or 0)
    need_det = net.min_gas_detectors
    if is_deep and detectors < need_det:
        d.errors.append(
            f"作业进入隧道深处（{'申报深隧' if declared_deep else '所选区段含长隧道'}），"
            f"按规定每单须携带不少于 {need_det} 台有毒气体检测仪，"
            f"本单申报 {detectors} 台，数量不足，不准下道"
        )
        _check(checks, "GAS_DETECTORS", False,
               f"深隧作业检测仪 {detectors}/{need_det} 台")
    elif is_deep:
        _check(checks, "GAS_DETECTORS", True,
               f"深隧作业配备有毒气体检测仪 {detectors} 台（≥{need_det}）")
    else:
        _check(checks, "GAS_DETECTORS", True, "非深隧作业", level="info")

    # ---------- R5 停电作业开工条件 ----------
    power_off = bool(p.get("need_power_off", p.get("power_off", False)))
    if power_off and segment_ids:
        zones = net.zones_of_segments(segment_ids)
        zdesc = "、".join(f"{z.id} {z.name}" for z in zones)
        d.conditions.append(
            f"开工前必须对供电分区 {zdesc} 执行停电；停电前确认该分区内没有仍在运行的工程车"
        )
        d.conditions.append(
            f"在作业区两头（小里程端 A / 大里程端 B）各挂 1 组接地线并登记，"
            f"共需 {net.grounding_ends_required} 组"
        )
        _check(checks, "POWER_CONDITION", True,
               f"停电作业，开工前须完成分区停电与两端挂地线（{zdesc}）", level="info")
    else:
        _check(checks, "POWER_CONDITION", True, "无需接触网停电", level="info")

    return _finalize(d)


def _finalize(d: Decision) -> Decision:
    d.approved = not d.errors
    return d


def _as_seg_list(order: dict[str, Any]) -> list[str]:
    """work_orders 行（segment_ids 为 JSON 字符串）或 order_view（已解析为 list）。"""
    value = order.get("segment_ids", [])
    if isinstance(value, str):
        return json.loads(value or "[]")
    return list(value or [])


def evaluate_extension(conn: sqlite3.Connection, net: NetworkIndex,
                       order: dict[str, Any], new_end: datetime) -> list[str]:
    """延点规则：返回错误列表（空 = 允许）。order 为 work_orders 行转 dict。"""
    errors: list[str] = []
    line = net.line(order["line_id"])
    current_end = parse_dt(order["end_at"])
    start = parse_dt(order["start_at"])
    if new_end <= current_end:
        errors.append(f"延点后的结束时间 {fmt_dt(new_end)} 晚于当前结束 {fmt_dt(current_end)} 才能申请延点")
    if new_end > line.latest_work_end:
        errors.append(
            f"延点结束时间 {hhmm(new_end)} 超过首班前规定截止时刻 {hhmm(line.latest_work_end)}"
            f"（首班车 {hhmm(line.first_train_at)} 前 {line.finish_deadline_min} 分钟必须销完），"
            f"延点申请不予批准"
        )
    # 延点后仍须满足区段独占：与其他未驳回单据按新区间重算冲突
    seg_ids = _as_seg_list(order)
    existing = _existing_occupancies(conn, order["line_id"], exclude_id=order["id"])
    seg_set = set(seg_ids)
    for o in existing:
        if intervals_overlap(start, new_end, o["start_at"], o["end_at"]) and \
                seg_set & set(o["segment_ids"]):
            errors.append(
                f"延点后与 {o['id']}（{o['contractor']}）在区段 "
                f"{'、'.join(net.segment_name(s) for s in seg_set & set(o['segment_ids']))} "
                f"上时间重叠，延点会造成区段冲突"
            )
    return errors


def evaluate_start_conditions(conn: sqlite3.Connection, net: NetworkIndex,
                              order: dict[str, Any]) -> list[str]:
    """开工前硬性条件，返回未满足项描述列表（空 = 可开工）。"""
    failures: list[str] = []
    oid = order["id"]
    seg_ids = _as_seg_list(order)

    if order["status"] == "REJECTED":
        failures.append("请点单已被驳回，不能开工")
    if order["status"] == "CLOSED":
        failures.append("请点单已销点")

    # 停电与接地线
    if order["need_power_off"]:
        zones = net.zones_of_segments(seg_ids)
        for z in zones:
            state = conn.execute(
                "SELECT status FROM power_state WHERE zone_id=?", (z.id,)
            ).fetchone()
            if state is None or state["status"] != "CUT":
                failures.append(f"供电分区 {z.id}（{z.name}）尚未停电，禁止开工")
        wires = conn.execute(
            "SELECT end_tag, status FROM grounding_wires WHERE order_id=?", (oid,)
        ).fetchall()
        installed = [w for w in wires if w["status"] == "INSTALLED"]
        tags = {w["end_tag"] for w in installed}
        need = net.grounding_ends_required
        if len(installed) < need or not {"A", "B"}.issubset(tags):
            missing_ends = [t for t in ("A", "B") if t not in tags]
            failures.append(
                f"作业区两头接地线未挂齐：已挂 {len(installed)} 组"
                f"（端别 {sorted(tags) or '无'}），"
                f"缺少 {('、'.join('小里程端' if t == 'A' else '大里程端' for t in missing_ends) or '组数不足')}"
            )

    # 动火审批（单据数据可能被直接写库，开工再核一次）
    if order["hot_work"] and not (order["fire_approval_no"] or "").strip():
        failures.append("动火作业缺少消防审批编号")

    # 深隧检测仪
    touches_deep = any(net.segments[s].deep_tunnel for s in seg_ids if s in net.segments)
    if (order["deep_tunnel"] or touches_deep) and int(order["gas_detectors"] or 0) < net.min_gas_detectors:
        failures.append(
            f"深隧作业有毒气体检测仪不足：{order['gas_detectors']}/"
            f"{net.min_gas_detectors} 台"
        )
    return failures
