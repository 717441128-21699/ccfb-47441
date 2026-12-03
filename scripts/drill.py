#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
江城地铁夜间施工调度 · 一夜演练脚本
=====================================

读取 config/network.yaml（两条线、站/区间/供电分区）与
config/night_orders.yaml（48 张请点单 + 工程车台账），使用与 FastAPI
完全相同的 app.service 业务层，在独立 SQLite 库 data/drill.db 上把一晚上
几十张请点单从「申请 → 规则批复 → 停电/挂地线 → 开工 → 延点 → 销点 →
拆地线/送电 → 超时报警 → 首班前压道恢复」完整跑一遍。

终端打印：
  1. 每张请点单的批复结果、驳回原因、相邻提醒与开工条件；
  2. 夜间关键调度动作与 6 次规则拦截（工程车未离场、地线未挂齐、
     延点超时限、送电漏拆地线、压道前有单未销）；
  3. 超时预警/升级报警台账；
  4. 两条线当晚的区段占用明细与半小时粒度甘特图、相邻作业对；
  5. 接地线/供电台账、压道与线路恢复结论、统计断言；
  6. 完整夜班报表写入 data/night_report.json。

运行：
    py -3.12 scripts/drill.py
"""
from __future__ import annotations

import json
import sys
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from app import settings  # noqa: E402
from app.config_loader import load_network, load_orders_yaml  # noqa: E402
from app.database import init_db, seed_vehicles  # noqa: E402
from app.service import DispatchError  # noqa: E402
from app import service  # noqa: E402
from app.timeutils import hhmm, parse_dt  # noqa: E402

WEEK = "=" * 104
THIN = "-" * 104


# --------------------------------------------------------------------------- #
# 终端对齐工具（中文按显示宽度补齐）
# --------------------------------------------------------------------------- #
def disp_width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in str(s))


def fit(s: str, width: int) -> str:
    """截断到显示宽度 width。"""
    out, w = [], 0
    for c in str(s):
        cw = 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1
        if w + cw > width:
            break
        out.append(c)
        w += cw
    return "".join(out)


def pad(s: str, width: int) -> str:
    return str(s) + " " * max(0, width - disp_width(s))


STATUS_CN = {
    "SUBMITTED": "已受理", "APPROVED": "已批点·待开工", "REJECTED": "已驳回",
    "IN_PROGRESS": "作业中", "CLOSED": "已销点",
}


class Drill:
    def __init__(self):
        self.net = load_network(settings.NETWORK_CONFIG)
        self.dataset = load_orders_yaml(settings.ORDERS_CONFIG)
        self.specs: dict[str, dict] = {o["id"]: o for o in self.dataset["orders"]}
        self.conn = None
        self.views: dict[str, dict] = {}
        self.interceptions: list[str] = []
        self.expected_rejected = {"Q-L1-05", "Q-L1-07", "Q-L1-09", "Q-L1-18", "Q-L1-23",
                                  "Q-L2-07", "Q-L2-08", "Q-L2-15", "Q-L2-24"}

    # ---- 打印小工具 ----
    def banner(self, title: str):
        print()
        print(WEEK)
        print(f"  {title}")
        print(WEEK)

    def line(self, text: str = ""):
        print(text)

    def evt(self, oid: str, msg: str):
        print(f"    [{oid}] {msg}")

    def intercept(self, scene: str, exc: DispatchError):
        self.interceptions.append(f"{scene}: {exc.code}")
        print(f"    [拦截] {scene}")
        for part in str(exc.message).splitlines():
            print(f"           {part}")

    def catch(self, scene: str, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except DispatchError as exc:
            self.intercept(scene, exc)
            return None

    # ---- 初始化 ----
    def setup(self):
        db_path = Path(settings.DRILL_DB_PATH)
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(db_path) + suffix)
            if p.exists():
                p.unlink()
        self.conn = init_db(db_path, self.net)
        seed_vehicles(self.conn, self.dataset.get("vehicles", []),
                     parse_dt("2026-12-05T00:00:00"))
        print(WEEK)
        print("  江城地铁 · 夜间施工调度全流程演练（作业夜 2026-12-05）")
        print(WEEK)
        print(f"  数据库：{db_path}（每次演练重建，保证可重复）")
        print(f"  配置  ：{settings.NETWORK_CONFIG}")
        print(f"  请点单：{settings.ORDERS_CONFIG}")
        print()
        print("  线路网络（站/区间按里程链排列，每个区段隶属唯一供电分区）：")
        for ln in self.net.lines.values():
            print(f"   ● {ln.name}（{ln.id}）  窗口 {hhmm(ln.window_start)}–"
                  f"首班 {hhmm(ln.first_train_at)}，作业截止 {hhmm(ln.latest_work_end)}"
                  f"（首班前 {ln.finish_deadline_min} 分钟）")
            kinds = {"station": 0, "section": 0}
            for s in ln.segments:
                kinds[s.kind] += 1
            print(f"     区段链 {len(ln.segments)} 段（站 {kinds['station']} / 区间 "
                  f"{kinds['section']}，其中深隧 "
                  f"{sum(1 for s in ln.segments if s.deep_tunnel)} 段）；"
                  f"供电分区 {len(ln.zones)} 个：")
            for z in ln.zones:
                names = "、".join(self.net.segment_name(sid) for sid in z.segment_ids)
                print(f"       - {z.id} {z.name}")
                print(f"         覆盖：{names}")
        print()
        print("  夜间在册工程车：")
        for v in service.list_vehicles(self.conn):
            print(f"       - {v['code']} {v['name']} 位于 {v['zone_id']}，"
                  f"状态 {v['status']}（{v['note']}）")

    # ---- 阶段 1：受理 + 批复 ----
    def phase_submit(self):
        self.banner(f"阶段一 · 请点受理与规则批复（共 {len(self.specs)} 张，请点单逐张过规则）")
        approved_ids, rejected_ids = [], []
        for spec in self.dataset["orders"]:
            oid = spec["id"]
            at = parse_dt(spec["start"]) - timedelta(minutes=20)  # 受理时刻略早于开工
            view = service.submit_order(self.conn, self.net, dict(spec), at)
            self.views[oid] = view
            self._print_decision(spec, view)
            (approved_ids if view["status"] == "APPROVED" else rejected_ids).append(oid)
        print()
        print(THIN)
        print(f"  受理汇总：共 {len(self.specs)} 张 → 批准 {len(approved_ids)} 张，"
              f"驳回 {len(rejected_ids)} 张：{', '.join(rejected_ids)}")
        return approved_ids, rejected_ids

    def _print_decision(self, spec: dict, view: dict):
        oid = spec["id"]
        ln = self.net.line(spec["line"])
        seg_names = "、".join(self.net.segment_name(s) for s in spec["segments"])
        flags = []
        if spec.get("power_off"):
            flags.append("需停电")
        if spec.get("hot_work"):
            flags.append(f"动火(审批 {spec.get('fire_no') or '无'})")
        if spec.get("deep_tunnel") or any(self.net.segments[s].deep_tunnel for s in spec["segments"]):
            flags.append(f"深隧·检测仪×{spec.get('gas_detectors', 0)}")
        else:
            flags.append("非深隧")
        tool_desc = "、".join(f"{t['name']}×{t['qty']}" for t in spec.get("tools", []))
        print()
        print(f"[{oid}] {ln.name}｜{spec['contractor']}｜{spec['work_type']}")
        print(f"  作业区段：{seg_names}")
        print(f"  时间 {hhmm(parse_dt(spec['start']))}–{hhmm(parse_dt(spec['end']))}"
              f"　人数 {spec['headcount']}　工器具：{tool_desc}")
        print(f"  作业属性：{' / '.join(flags)}")
        if view["status"] == "APPROVED":
            print(f"  批复结果：√ 批准（批点号 {oid}，状态：{STATUS_CN[view['status']]}）")
            for w in view["warnings"]:
                print(f"    [相邻提醒] {w}")
            for c in view["conditions"]:
                print(f"    [开工条件] {c}")
        else:
            print(f"  批复结果：× 驳回（状态：{STATUS_CN[view['status']]}）")
            for i, r in enumerate(view["reject_reasons"], 1):
                print(f"    驳回原因 {i}：{r}")
            for w in view["warnings"]:
                print(f"    [相邻提醒] {w}")

    # ---- 阶段 2：L1 夜间作业推演 ----
    def phase_l1(self):
        self.banner("阶段二 · 滨江线 L1 夜间作业推演（停电 / 挂地线 / 开工 / 延点 / 销点）")
        specs = [s for s in self.dataset["orders"] if s["line"] == "L1"
                 and self.views[s["id"]]["status"] == "APPROVED"]
        specs.sort(key=lambda s: s["start"])
        for spec in specs:
            sc = spec.get("scenario", "normal")
            if sc == "power_b":
                self._run_power_b(spec)
            elif sc == "power_c":
                self._run_power_c(spec)
            else:
                self._run_normal(spec)

    def _run_normal(self, spec: dict):
        oid = spec["id"]
        start, end = parse_dt(spec["start"]), parse_dt(spec["end"])
        st = start + timedelta(minutes=5)
        cl = end - timedelta(minutes=5)
        if cl <= st:
            cl = end - timedelta(minutes=1)
        r = self.catch(f"{oid} 开工校验", service.start_order, self.conn, self.net, oid, st)
        if r is None:
            return
        print(f"    [{oid}] 开工 {hhmm(st)}：现场防护到位，{spec['headcount']} 人、"
              f"{len(spec.get('tools', []))} 类工器具进入作业区")
        c = self.catch(f"{oid} 销点", service.close_order, self.conn, oid, cl,
                       True, True, "人员与工器具全部出清，现场无遗留")
        if c is not None:
            print(f"    [{oid}] 销点 {hhmm(cl)}：人员 {spec['headcount']} 名、"
                  f"工器具逐项核对出清，作业区段恢复空闲")

    def _cut_with_vehicle_gate(self, oid: str, zone_id: str, cut_at: datetime,
                               vehicle_code: str, clear_at: datetime, clear_note: str):
        """停电前工程车确认：首次被拦 → 车辆离场 → 再次停电成功。"""
        r = self.catch(f"{oid} 停电申请（{zone_id}）",
                       service.cut_power, self.conn, self.net, cut_at,
                       zone_id=zone_id, order_id=oid)
        if r is not None:
            self.evt(oid, f"{hhmm(cut_at)} 对 {zone_id} 执行停电：分区内无运行工程车，停电完成")
            return True
        self.evt(oid, f"{hhmm(cut_at)} 停电被调度规则拦截，启动工程车核查……")
        self.catch(f"{vehicle_code} 驶离登记", service.update_vehicle, self.conn,
                   vehicle_code, clear_at, None, "LEFT", clear_note)
        self.evt(oid, f"{hhmm(clear_at)} {vehicle_code} 已驶离 {zone_id} 并销记：{clear_note}")
        r2 = service.cut_power(self.conn, self.net, clear_at + timedelta(minutes=3),
                               zone_id=zone_id, order_id=oid)
        self.evt(oid, f"{hhmm(clear_at + timedelta(minutes=3))} 复查分区内无运行工程车，"
                      f"{zone_id} 停电成功（验电确认无压）")
        return bool(r2)

    def _install_pair(self, oid: str, wires: list[tuple[str, str, str, datetime]]):
        for code, tag, loc, at in wires:
            w = service.install_grounding(self.conn, self.net, oid, tag, loc, at,
                                           code=code, installed_by=f"{oid} 接地线组")
            end_cn = "小里程端 A" if tag == "A" else "大里程端 B"
            self.evt(oid, f"{hhmm(at)} 挂设接地线 {code} 于{end_cn}：{loc}（编号登记 {w['id']}）")

    def _run_power_b(self, spec: dict):
        oid = "Q-L1-02"
        print(f"\n  ── 重点场景 {oid}：{spec['contractor']}《{spec['work_type']}》"
              f"供电分区 L1-PZ-B ──")
        self.catch(f"{oid} 停电", service.cut_power, self.conn, self.net,
                   parse_dt("2026-12-05T00:45:00"), zone_id="L1-PZ-B", order_id=oid)
        self.evt(oid, "00:45 L1-PZ-B 中市供电分区停电完成，接触网已验电无压")
        # 只挂 A 端一组 → 开工应被拦
        self._install_pair(oid, [
            ("GD-L1B-A", "A", "市民中心站小里程端 K12+300 绝缘节",
             parse_dt("2026-12-05T00:50:00")),
        ])
        r = self.catch(f"{oid} 开工（仅挂 A 端地线）", service.start_order,
                       self.conn, self.net, oid, parse_dt("2026-12-05T00:55:00"))
        if r is None:
            self.evt(oid, "00:55 开工令暂缓：两头接地线未挂齐，现场补挂 B 端……")
        self._install_pair(oid, [
            ("GD-L1B-B", "B", "文化宫站大里程端 K14+820 绝缘节",
             parse_dt("2026-12-05T00:58:00")),
        ])
        service.start_order(self.conn, self.net, oid, parse_dt("2026-12-05T01:00:00"))
        self.evt(oid, "01:00 两端接地线齐全（GD-L1B-A/B），准予开工，10 人上道作业")
        # 延点：先报 05:10 → 超首班前 40 分钟截止（04:50）→ 驳回
        self.catch(f"{oid} 延点至 05:10", service.request_extension, self.conn, self.net,
                   oid, "2026-12-05T05:10:00", "绝缘子更换工作量大于预期，申请延点",
                   parse_dt("2026-12-05T03:50:00"))
        # 合规延点至 04:45
        v = service.request_extension(
            self.conn, self.net, oid, "2026-12-05T04:45:00",
            "增加 2 片绝缘子更换，预计 04:45 完成，不突破首班前 40 分钟红线",
            parse_dt("2026-12-05T03:55:00"))
        self.evt(oid, f"03:55 延点申请批准：结束时间 {hhmm(parse_dt(v['end_at']))}"
                      f"（≤ 截止 04:50），延点第 1 次")
        service.close_order(self.conn, oid, parse_dt("2026-12-05T04:42:00"),
                            True, True, "绝缘子更换完成，10 人及全部工器具出清")
        self.evt(oid, "04:42 销点：人员、工器具全部出清（接地线保留至送电前统一拆除）")

    def _run_power_c(self, spec: dict):
        oid = "Q-L1-08"
        print(f"\n  ── 重点场景 {oid}：{spec['contractor']}《{spec['work_type']}》"
              f"供电分区 L1-PZ-C（工程车闸门）──")
        self._cut_with_vehicle_gate(
            oid, "L1-PZ-C", parse_dt("2026-12-05T00:48:00"),
            "GC-L1-03", parse_dt("2026-12-05T00:52:00"),
            "轨道平板车转运轨料完毕，经科技园车辆段入库")
        self._install_pair(oid, [
            ("GD-L1C-A", "A", "火车站站东端 K20+950 供电分界",
             parse_dt("2026-12-05T00:58:00")),
            ("GD-L1C-B", "B", "东湖站西端 K23+760 供电分界",
             parse_dt("2026-12-05T01:01:00")),
        ])
        service.start_order(self.conn, self.net, oid, parse_dt("2026-12-05T01:05:00"))
        self.evt(oid, "01:05 准予开工，8 人在东科分区接触网设备上作业")
        service.close_order(self.conn, oid, parse_dt("2026-12-05T04:25:00"),
                            True, True, "巡检完成，人员工器具出清")
        self.evt(oid, "04:25 销点")

    # ---- 阶段 3：L2 超时报警场景 ----
    def phase_l2_overdue(self):
        self.banner("阶段三 · 云山线 L2 超时报警演练（Q-L2-02 到点未销点 → 预警 → 升级）")
        oid = "Q-L2-02"
        spec = self.specs[oid]
        service.start_order(self.conn, self.net, oid, parse_dt("2026-12-05T01:05:00"))
        self.evt(oid, "01:05 长隧道保洁开工：6 人，携带 2 台有毒气体检测仪、隧道清洗车 1 台")
        for at_str, label in (("2026-12-05T03:25:00", "计划 03:20 结束后首次扫描"),
                             ("2026-12-05T03:40:00", "超过升级时限 15 分钟后再次扫描")):
            created = service.scan_overdue(self.conn, self.net, parse_dt(at_str), "L2")
            for a in created:
                print(f"    [报警 {a['level']}] {a['message']}")
            if not created:
                self.evt(oid, f"{hhmm(parse_dt(at_str))} 扫描：无新增报警（{label}）")
        service.close_order(self.conn, oid, parse_dt("2026-12-05T03:55:00"),
                            True, True, "长隧道保洁完成，超时 35 分钟销点，已现场确认无人滞留")
        self.evt(oid, "03:55 补销点完成（实际超时 35 分钟），报警台账保留 WARN+ESCALATED 记录")

    # ---- 阶段 4：L2 其余作业 ----
    def phase_l2(self):
        self.banner("阶段四 · 云山线 L2 其余请点单推演（含两个停电分区、工程车闸门）")
        skip = {"Q-L2-02", "Q-L2-22"}
        specs = [s for s in self.dataset["orders"] if s["line"] == "L2"
                 and s["id"] not in skip and self.views[s["id"]]["status"] == "APPROVED"]
        specs.sort(key=lambda s: s["start"])
        for spec in specs:
            sc = spec.get("scenario", "normal")
            if sc == "power_d":
                self._run_power_d(spec)
            elif sc == "power_e":
                self._run_power_simple(spec, "L2-PZ-E", "GD-L2E",
                                        "翠微站", "望江侧")
            elif sc == "power_f":
                self._run_power_simple(spec, "L2-PZ-F", "GD-L2F",
                                        "望江—南屏区间", "南屏站")
            else:
                self._run_normal(spec)
        # late_hold：开工但故意不销，留给压道闸门演示
        oid = "Q-L2-22"
        service.start_order(self.conn, self.net, oid, parse_dt("2026-12-05T04:47:00"))
        self.evt(oid, "04:47 云海站末轮保洁开工（4 人）；演练中故意暂缓销点，"
                      "用于检验首班前清场/压道闸门")

    def _run_power_d(self, spec: dict):
        oid = "Q-L2-11"
        print(f"\n  ── 重点场景 {oid}：{spec['contractor']}《{spec['work_type']}》"
              f"供电分区 L2-PZ-D（工程车闸门）──")
        self._cut_with_vehicle_gate(
            oid, "L2-PZ-D", parse_dt("2026-12-05T00:32:00"),
            "GC-L2-01", parse_dt("2026-12-05T00:40:00"),
            "接触网作业车收工迟滞，现已驶离云门分区回库")
        self._install_pair(oid, [
            ("GD-L2D-A", "A", "云门站端 K0+800 供电分界",
             parse_dt("2026-12-05T00:46:00")),
            ("GD-L2D-B", "B", "石鼓站端 K5+200 供电分界",
             parse_dt("2026-12-05T00:50:00")),
        ])
        service.start_order(self.conn, self.net, oid, parse_dt("2026-12-05T00:55:00"))
        self.evt(oid, "00:55 准予开工，10 人检查承力索")
        service.close_order(self.conn, oid, parse_dt("2026-12-05T04:15:00"),
                            True, True, "承力索检查完成，人员工器具出清")
        self.evt(oid, "04:15 销点")

    def _run_power_simple(self, spec: dict, zone: str, gw_prefix: str,
                          loc_a: str, loc_b: str):
        oid = spec["id"]
        print(f"\n  ── 停电场景 {oid}：{spec['contractor']}《{spec['work_type']}》"
              f"供电分区 {zone} ──")
        cut_at = parse_dt(spec["start"]) - timedelta(minutes=10)
        self.catch(f"{oid} 停电", service.cut_power, self.conn, self.net, cut_at,
                   zone_id=zone, order_id=oid)
        self.evt(oid, f"{hhmm(cut_at)} {zone} 停电完成，分区内无运行工程车（台账已核对）")
        base = parse_dt(spec["start"]) + timedelta(minutes=8)
        self._install_pair(oid, [
            (f"{gw_prefix}-A", "A", f"{loc_a}小里程端接地极", base),
            (f"{gw_prefix}-B", "B", f"{loc_b}大里程端接地极", base + timedelta(minutes=4)),
        ])
        st = parse_dt(spec["start"]) + timedelta(minutes=15)
        service.start_order(self.conn, self.net, oid, st)
        self.evt(oid, f"{hhmm(st)} 两端地线齐全，准予开工")
        cl = parse_dt(spec["end"]) - timedelta(minutes=5)
        service.close_order(self.conn, oid, cl, True, True, "作业完成，人具出清")
        self.evt(oid, f"{hhmm(cl)} 销点")

    # ---- 阶段 5：拆地线 + 送电（含少拆一处拦截） ----
    def phase_restore(self):
        self.banner("阶段五 · 接地线拆除登记与接触网送电（少拆一处不能送电）")
        # L1-PZ-B：先拆 A，尝试送电被 B 线拦截
        print("  ◆ 滨江线 L1-PZ-B 中市供电分区（Q-L1-02）：")
        w = service.remove_grounding(self.conn, "GD-L1B-A",
                                     parse_dt("2026-12-05T04:46:00"),
                                     register_no="GD-REG-L1B-A-0446")
        self.evt("Q-L1-02", f"04:46 拆除并登记 {w['code']}（登记号 {w['register_no']}）")
        self.catch("L1-PZ-B 送电（仍有 1 组地线未拆）", service.restore_power,
                   self.conn, self.net, parse_dt("2026-12-05T04:48:00"), "L1-PZ-B")
        w = service.remove_grounding(self.conn, "GD-L1B-B",
                                     parse_dt("2026-12-05T04:50:00"),
                                     register_no="GD-REG-L1B-B-0450")
        self.evt("Q-L1-02", f"04:50 拆除并登记 {w['code']}（登记号 {w['register_no']}）")
        r = service.restore_power(self.conn, self.net, parse_dt("2026-12-05T04:52:00"),
                                 "L1-PZ-B")
        self.evt("调度", f"04:52 {r['zone_id']} 全部接地线清零，接触网恢复送电")

        print("  ◆ 滨江线 L1-PZ-C 东科供电分区（Q-L1-08）：")
        for code, at in (("GD-L1C-A", "2026-12-05T04:30:00"),
                        ("GD-L1C-B", "2026-12-05T04:32:00")):
            w = service.remove_grounding(self.conn, code, parse_dt(at),
                                         register_no=f"GD-REG-{code[-3:]}-{hhmm(parse_dt(at)).replace(':', '')}")
            self.evt("Q-L1-08", f"{hhmm(parse_dt(at))} 拆除登记 {w['code']}（{w['register_no']}）")
        r = service.restore_power(self.conn, self.net, parse_dt("2026-12-05T04:35:00"), "L1-PZ-C")
        self.evt("调度", f"04:35 {r['zone_id']} 恢复送电")

        print("  ◆ 云山线 L2 三个供电分区（Q-L2-11 / Q-L2-01 / Q-L2-10）：")
        # 先把 6 组接地线全部拆除登记，再逐分区送电（干净路径）
        l2_wires = [
            ("GD-L2D-A", "2026-12-05T04:20:00", "Q-L2-11"),
            ("GD-L2D-B", "2026-12-05T04:21:00", "Q-L2-11"),
            ("GD-L2E-A", "2026-12-05T04:42:00", "Q-L2-01"),
            ("GD-L2E-B", "2026-12-05T04:43:00", "Q-L2-01"),
            ("GD-L2F-A", "2026-12-05T04:36:00", "Q-L2-10"),
            ("GD-L2F-B", "2026-12-05T04:37:00", "Q-L2-10"),
        ]
        for code, rat, oid in l2_wires:
            t = parse_dt(rat)
            w = service.remove_grounding(
                self.conn, code, t,
                register_no=f"GD-REG-{code[-3:]}-{hhmm(t).replace(':', '')}")
            self.evt(oid, f"{hhmm(t)} 拆除登记 {code}（{w['register_no']}）")
        for zone, rat in (("L2-PZ-D", "2026-12-05T04:25:00"),
                          ("L2-PZ-F", "2026-12-05T04:40:00"),
                          ("L2-PZ-E", "2026-12-05T04:47:00")):
            t = parse_dt(rat)
            r = service.restore_power(self.conn, self.net, t, zone)
            self.evt("调度", f"{hhmm(t)} {r['zone_id']} 接地线全部清零，恢复送电")

    # ---- 阶段 6：终扫 + 压道 + 线路恢复 ----
    def phase_recovery(self):
        self.banner("阶段六 · 到点终扫、首班前清场闸门与空车压道")
        created = service.scan_overdue(self.conn, self.net,
                                       parse_dt("2026-12-05T05:06:00"))
        for a in created:
            print(f"    [报警 {a['level']}] {a['message']}")
        if not created:
            print("    05:06 全线扫描：无新增超时报警")

        # L1 压道
        pre1 = service.preflight_line(self.conn, self.net, "L1")
        print(f"  滨江线 L1 首班前检查：{'√ 全部满足' if pre1['ready'] else '× ' + '；'.join(pre1['blockers'])}")
        pr1 = service.record_pressure_run(
            self.conn, self.net, "L1",
            "2026-12-05T05:03:00", "2026-12-05T05:20:00",
            train_code="压道空车 L1-0501",
            note="空车按全线运行图往返/单程压道，轨道、接触网、信号未见异常")
        print(f"  [压道] {pr1['train_code']} {hhmm(parse_dt(pr1['started_at']))}–"
              f"{hhmm(parse_dt(pr1['finished_at']))} 跑完全线 13 个区段，结果 {pr1['result']}，"
              f"滨江线 L1 恢复运营条件")

        # L2：压道先被未销点 Q-L2-22 挡住
        pre2 = service.preflight_line(self.conn, self.net, "L2")
        print(f"  云山线 L2 首班前检查：{'√ 全部满足' if pre2['ready'] else '× 发现阻断项'}")
        self.catch("L2 压道登记（Q-L2-22 尚未销点）", service.record_pressure_run,
                   self.conn, self.net, "L2",
                   "2026-12-05T05:12:00", "2026-12-05T05:28:00",
                   train_code="压道空车 L2-0602")
        service.close_order(self.conn, "Q-L2-22", parse_dt("2026-12-05T05:09:00"),
                            True, True, "云海末轮保洁完成，4 人及洗地机等全部出清（迟到 9 分钟）")
        self.evt("Q-L2-22", "05:09 补销点，云海站作业区出清")
        pre2b = service.preflight_line(self.conn, self.net, "L2")
        print(f"  复查 L2 首班前检查：{'√ 全部满足（无未销单/无遗留地线/分区全送电）' if pre2b['ready'] else pre2b['blockers']}")
        pr2 = service.record_pressure_run(
            self.conn, self.net, "L2",
            "2026-12-05T05:12:00", "2026-12-05T05:28:00",
            train_code="压道空车 L2-0602",
            note="空车压过云山线全部 11 个区段含三座长隧道，线路恢复")
        print(f"  [压道] {pr2['train_code']} {hhmm(parse_dt(pr2['started_at']))}–"
              f"{hhmm(parse_dt(pr2['finished_at']))} 跑完全线 11 个区段，结果 {pr2['result']}，"
              f"云山线 L2 恢复运营条件")

    # ---- 阶段 7：占用报告 ----
    def phase_report(self):
        self.banner("阶段七 · 当晚区段占用总览（两条线）")
        report = {}
        for line_id in ("L1", "L2"):
            rep = service.night_report(self.conn, self.net, line_id)
            report[line_id] = rep
            self._print_line_occupancy(rep)
            self._print_adjacency_pairs(line_id)
        self._print_ledgers(report)

        out = ROOT / "data" / "night_report.json"
        out.parent.mkdir(exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2, default=str)
        print(f"\n  完整夜班报表（JSON）已写入：{out}")
        return report

    def _print_line_occupancy(self, rep: dict):
        ln = self.net.line(rep["line_id"])
        print(f"\n  ■ {rep['line_name']}（{rep['line_id']}）当晚区段占用明细")
        print(f"    作业截止 {rep['latest_work_end'][11:16]} / 首班 {rep['first_train_at'][11:16]}")
        for seg in rep["occupancy"]["segments"]:
            kind_cn = "站" if seg["kind"] == "station" else "区间"
            deep = "·深隧" if seg["deep_tunnel"] else ""
            print(f"    [{seg['seq']:02d}] {pad(seg['name'], 22)} "
                  f"{kind_cn}{deep}  供电分区 {seg['zone_id']}")
            if not seg["occupancies"]:
                print("         （当晚无请点占用）")
            for o in seg["occupancies"]:
                tags = []
                if o["need_power_off"]:
                    tags.append("停电")
                if o["hot_work"]:
                    tags.append("动火")
                print(f"         {o['start_at'][11:16]}–{o['end_at'][11:16]}  "
                      f"{o['order_id']}  {o['contractor']}·{o['work_type']}"
                      f"  [{'/'.join(tags) if tags else '常规'}]  {STATUS_CN.get(o['status'], o['status'])}")
        self._print_gantt(rep)

    def _print_gantt(self, rep: dict):
        """半小时粒度甘特图：列 = 00:00 起每 30 分钟；格内为占用单尾号，P=停电单。"""
        line_id = rep["line_id"]
        slots = [parse_dt("2026-12-05T00:00:00") + timedelta(minutes=30 * i)
                 for i in range(12)]  # 00:00 .. 05:30
        colw = 7
        label_w = 24
        print("\n    占用甘特图（每格 30 分钟；格内数字=请点单尾号，P=停电作业；"
              "同一区段同时刻至多一张批准单）")
        header = " " * label_w + "".join(hhmm(t).ljust(colw) for t in slots)
        print("    " + header)
        print("    " + " " * label_w + "-" * (colw * len(slots)))
        for seg in rep["occupancy"]["segments"]:
            label = pad(f"{seg['seq']:02d} {fit(seg['name'], 12)}", label_w)
            cells = []
            for i, ts in enumerate(slots):
                te = ts + timedelta(minutes=30)
                active = [o for o in seg["occupancies"]
                          if parse_dt(o["start_at"]) < te and ts < parse_dt(o["end_at"])]
                if not active:
                    cells.append(" ".ljust(colw))
                else:
                    txt = "/".join(
                        o["order_id"].split("-")[-1] + ("P" if o["need_power_off"] else "")
                        for o in active)
                    cells.append(fit(txt, colw).ljust(colw))
            print("    " + label + "".join(cells))
        print("    图例：01=Q-L1-01 … 尾号对应请点单；P 表示该单需接触网停电"
              "（停电分区另见供电台账）")

    def _print_adjacency_pairs(self, line_id: str):
        """终态下所有时间重叠且区段链相邻的批准作业对（“挨得太近”清单）。"""
        orders = [o for o in self.conn.execute(
            "SELECT * FROM work_orders WHERE line_id=? AND status!='REJECTED'",
            (line_id,)).fetchall()]
        pairs = []
        for i, a in enumerate(orders):
            sa, ea = parse_dt(a["start_at"]), parse_dt(a["end_at"])
            aa = json.loads(a["segment_ids"])
            for b in orders[i + 1:]:
                sb, eb = parse_dt(b["start_at"]), parse_dt(b["end_at"])
                if not (sa < eb and sb < ea):
                    continue
                bb = json.loads(b["segment_ids"])
                if self.net.segments_adjacent(aa, bb):
                    near = []
                    for x in aa:
                        for y in bb:
                            if x in self.net.segments and y in self.net.segments and \
                                    abs(self.net.segments[x].seq - self.net.segments[y].seq) == 1:
                                near.append(f"{self.net.segment_name(x)}↔{self.net.segment_name(y)}")
                    pairs.append((a["id"], b["id"], "；".join(dict.fromkeys(near))))
        print(f"\n  ■ {self.net.line(line_id).name} 相邻作业对（时间重叠、区段直接相邻，"
              f"需现场防护互联）共 {len(pairs)} 对：")
        for a, b, where in pairs:
            print(f"      · {a}  ↔  {b}    相邻分界：{where}")

    def _print_ledgers(self, report: dict):
        self.banner("阶段八 · 报警 / 接地线 / 供电 / 压道台账")
        for line_id, rep in report.items():
            print(f"\n  ● {rep['line_name']} {line_id}")
            print(f"    报警 {len(rep['alarms'])} 条：")
            if not rep["alarms"]:
                print("      （无）")
            for a in rep["alarms"]:
                print(f"      [{a['level']:9s}] {a['raised_at'][11:16]} {a['message']}")
            print(f"    接地线台账 {len(rep['grounding'])} 组：")
            for g in rep["grounding"]:
                state = "已拆除登记" if g["status"] == "REMOVED" else "仍挂设！"
                print(f"      {g['code']:10s} {g['zone_id']} 端{g['end_tag']} "
                      f"{g['location'][:26]:26s} {state} 拆除登记号={g['register_no'] or '-'}")
            print("    供电分区状态：")
            for z in rep["power_states"]:
                print(f"      {z['zone_id']} {z['zone_name'][:30]:30s} "
                      f"状态={z['status']:9s} 停电={z['cut_at'][11:16] if z['cut_at'] else '-'} "
                      f"送电={z['restored_at'][11:16] if z['restored_at'] else '-'}")
            print("    压道记录：")
            for p in rep["pressure_runs"]:
                print(f"      {p['train_code']} {p['started_at'][11:16]}–{p['finished_at'][11:16]} "
                      f"结果={p['result']}")

    def _print_final_summary(self, report: dict):
        self.banner("演练结论与断言")
        total = len(self.specs)
        approved = sum(1 for v in self.views.values() if v["status"] == "APPROVED")
        rejected = total - approved
        print(f"  请点单总数：{total}（L1 24 + L2 24）")
        print(f"  规则批准：{approved}　规则驳回：{rejected}")
        print(f"  驳回单号（剧本预期 9 张）：{sorted(self.expected_rejected)}")
        print(f"  演练中规则拦截并被正确处置的场景：{len(self.interceptions)} 次")
        for s in self.interceptions:
            print(f"      - {s}")
        all_closed = all(
            rep["preflight"]["ready"] and rep["pressure_runs"]
            for rep in report.values())
        print()
        print("  首班前恢复检查：")
        for lid, rep in report.items():
            pf = rep["preflight"]
            print(f"    {lid} {rep['line_name']}：preflight.ready={pf['ready']}，"
                  f"压道记录 {len(rep['pressure_runs'])} 条（PASS）")
        # 断言
        checks = {
            "48 张单全部受理": total == 48,
            "9 张驳回与剧本一致": rejected == len(self.expected_rejected) and
            {o["id"] for o in self.views.values() if o["status"] == "REJECTED"}
            == self.expected_rejected,
            "6 次关键拦截全部触发": len(self.interceptions) >= 6,
            "两条线均完成压道恢复": all_closed,
            "所有批准单最终销点": all(
                o["status"] == "CLOSED"
                for o in self.conn.execute(
                    "SELECT status FROM work_orders WHERE status!='REJECTED'").fetchall()),
            "送电前接地线全部清零": all(
                z["status"] == "ENERGIZED"
                for rep in report.values() for z in rep["power_states"]),
        }
        ok = True
        for name, passed in checks.items():
            print(f"    [{'√ PASS' if passed else '× FAIL'}] {name}")
            ok = ok and passed
        print()
        if ok:
            print("  ★ 演练通过：请点-批点-作业-销点-送电-压道全链路闭环，"
                  "规则（区段冲突/停电与地线/工程车/消防审批/检测仪/延点红线/超时升级/清场压道）"
                  "均按需求生效。")
        else:
            print("  × 演练存在未满足断言，请检查上面的输出。")
        return 0 if ok else 1


def main() -> int:
    drill = Drill()
    drill.setup()
    drill.phase_submit()
    drill.phase_l1()
    drill.phase_l2_overdue()
    drill.phase_l2()
    drill.phase_restore()
    drill.phase_recovery()
    report = drill.phase_report()
    return drill._print_final_summary(report)


if __name__ == "__main__":
    sys.exit(main())
