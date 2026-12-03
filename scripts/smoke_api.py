#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FastAPI 接口冒烟测试（使用独立临时库 data/smoke.db，通过 TestClient 走真实路由）。
覆盖：网络配置查询 → 请点批复（含冲突驳回）→ 工程车闸门 → 停电 →
接地线两端校验 → 开工 → 延点红线 → 销点 → 漏拆地线拦截 → 送电 →
压道恢复 → 占用/夜班报表。

运行： py -3.12 scripts/smoke_api.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 必须在导入 app 之前指定独立库
os.environ["METRO_DB_PATH"] = str(ROOT / "data" / "smoke.db")
for suffix in ("", "-wal", "-shm"):
    p = Path(str(ROOT / "data" / "smoke.db") + suffix)
    if p.exists():
        p.unlink()

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = ""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def main() -> int:
    with TestClient(app) as client:
        print("== 1. 基础与网络配置 ==")
        r = client.get("/api/health")
        check("health 200", r.status_code == 200, r.text[:120])
        r = client.get("/api/network")
        lines = r.json()["lines"]
        check("两条线路", [l["id"] for l in lines] == ["L1", "L2"],
              f"lines={[l['id'] for l in lines]}")
        l1 = next(l for l in lines if l["id"] == "L1")
        check("L1 13 区段/3 分区", l1["segment_count"] == 13 and l1["zone_count"] == 3)
        r = client.get("/api/lines/L2/network")
        check("L2 网络详情", r.status_code == 200 and len(r.json()["segments"]) == 11)

        print("== 2. 请点：停电单正常批复 ==")
        order = {
            "id": "Q-SMOKE-01", "line_id": "L1",
            "contractor": "冒烟测试·接触网班", "work_type": "接触网检修",
            "segment_ids": ["L1-ST-WH"],
            "start_at": "2026-12-05T01:00:00", "end_at": "2026-12-05T03:00:00",
            "headcount": 6,
            "tools": [{"name": "验电器", "qty": 2}],
            "need_power_off": True,
        }
        r = client.post("/api/orders", json=order)
        body = r.json()
        check("提交返回 201", r.status_code == 201, str(r.status_code))
        check("自动批复通过", body["order"]["status"] == "APPROVED",
              str(body["order"]["reject_reasons"]))
        check("给出开工条件", len(body["order"]["conditions"]) == 2)

        print("== 3. 请点：同段同时冲突单被驳回 ==")
        clash = dict(order, id="Q-SMOKE-02", contractor="冒烟测试·另一队",
                     start_at="2026-12-05T02:00:00", end_at="2026-12-05T04:00:00")
        r = client.post("/api/orders", json=clash)
        o2 = r.json()["order"]
        check("冲突单 REJECTED", o2["status"] == "REJECTED")
        check("驳回原因含区段冲突", any("区段冲突" in x for x in o2["reject_reasons"]),
              str(o2["reject_reasons"]))

        print("== 4. 动火无审批 / 深隧检测仪不足 ==")
        hot_bad = {"id": "Q-SMOKE-03", "line_id": "L2", "contractor": "x",
                   "work_type": "动火", "segment_ids": ["L2-ST-NP"],
                   "start_at": "2026-12-05T02:00:00", "end_at": "2026-12-05T03:00:00",
                   "hot_work": True, "fire_approval_no": None}
        r = client.post("/api/orders", json=hot_bad)
        check("动火缺审批驳回", r.json()["order"]["status"] == "REJECTED"
              and any("消防审批" in x for x in r.json()["order"]["reject_reasons"]))
        deep_bad = {"id": "Q-SMOKE-04", "line_id": "L2", "contractor": "y",
                    "work_type": "深隧", "segment_ids": ["L2-SEC-NP-YH"],
                    "start_at": "2026-12-05T02:00:00", "end_at": "2026-12-05T03:00:00",
                    "deep_tunnel": True, "gas_detectors": 1}
        r = client.post("/api/orders", json=deep_bad)
        check("检测仪不足驳回", r.json()["order"]["status"] == "REJECTED"
              and any("检测仪" in x for x in r.json()["order"]["reject_reasons"]))

        print("== 5. 停电前工程车闸门 ==")
        r = client.post("/api/vehicles", json={
            "code": "GC-SMOKE-1", "name": "冒烟工程车", "line_id": "L1",
            "zone_id": "L1-PZ-B", "status": "RUNNING"})
        check("工程车登记", r.status_code == 201)
        r = client.post("/api/orders/Q-SMOKE-01/power-cut",
                       json={"at": "2026-12-05T00:50:00"})
        check("有运行车时停电 409", r.status_code == 409
              and r.json()["code"] == "VEHICLE_RUNNING_IN_ZONE", r.text[:160])
        r = client.post("/api/vehicles/GC-SMOKE-1/update",
                        json={"status": "LEFT", "at": "2026-12-05T00:52:00",
                              "note": "已回库"})
        check("车辆离场", r.status_code == 200 and r.json()["vehicle"]["status"] == "LEFT")
        r = client.post("/api/orders/Q-SMOKE-01/power-cut",
                        json={"at": "2026-12-05T00:55:00"})
        check("离场后停电成功", r.status_code == 200 and r.json()["cuts"][0]["status"] == "CUT",
              r.text[:160])

        print("== 6. 接地线两端校验与开工 ==")
        r = client.post("/api/grounding", json={"order_id": "Q-SMOKE-01",
                        "end_tag": "A", "location": "市民中心站端",
                        "code": "GD-SMOKE-A", "at": "2026-12-05T00:58:00"})
        check("挂 A 端地线", r.status_code == 201)
        r = client.post("/api/orders/Q-SMOKE-01/start",
                        json={"at": "2026-12-05T01:05:00"})
        check("仅一端地线开工 409", r.status_code == 409
              and r.json()["code"] == "START_PRECONDITION_FAILED", r.text[:160])
        r = client.post("/api/grounding", json={"order_id": "Q-SMOKE-01",
                        "end_tag": "B", "location": "文化宫站端",
                        "code": "GD-SMOKE-B", "at": "2026-12-05T01:02:00"})
        check("挂 B 端地线", r.status_code == 201)
        r = client.post("/api/orders/Q-SMOKE-01/start",
                        json={"at": "2026-12-05T01:05:00"})
        check("两端齐全开工成功", r.status_code == 200
              and r.json()["order"]["status"] == "IN_PROGRESS", r.text[:160])

        print("== 7. 延点红线 ==")
        r = client.post("/api/orders/Q-SMOKE-01/extension",
                        json={"new_end_at": "2026-12-05T05:10:00",
                              "reason": "超限测试", "at": "2026-12-05T02:30:00"})
        check("延点超 04:50 截止被拒 409", r.status_code == 409
              and r.json()["code"] == "EXTENSION_REJECTED", r.text[:160])
        r = client.post("/api/orders/Q-SMOKE-01/extension",
                        json={"new_end_at": "2026-12-05T04:40:00",
                              "reason": "合规延点", "at": "2026-12-05T02:35:00"})
        check("合规延点批准", r.status_code == 200
              and r.json()["order"]["end_at"].endswith("04:40:00"))

        print("== 8. 销点 ==")
        r = client.post("/api/orders/Q-SMOKE-01/close",
                        json={"at": "2026-12-05T04:38:00"})
        check("销点成功", r.status_code == 200
              and r.json()["order"]["status"] == "CLOSED")

        print("== 9. 送电闸门：漏拆拦截 → 拆除 → 送电 ==")
        r = client.post("/api/power-zones/L1-PZ-B/restore",
                       json={"at": "2026-12-05T04:42:00"})
        check("地线未拆完送电 409", r.status_code == 409
              and r.json()["code"] == "GROUNDING_NOT_CLEARED", r.text[:200])
        for code in ("GD-SMOKE-A", "GD-SMOKE-B"):
            r = client.post(f"/api/grounding/{code}/remove",
                            json={"at": "2026-12-05T04:45:00"})
            check(f"拆除登记 {code}", r.status_code == 200
                  and r.json()["wire"]["status"] == "REMOVED")
        r = client.post("/api/power-zones/L1-PZ-B/restore",
                       json={"at": "2026-12-05T04:50:00"})
        check("全部拆除后送电成功", r.status_code == 200
              and r.json()["power"]["status"] == "ENERGIZED")

        print("== 10. 压道恢复与报表 ==")
        r = client.post("/api/lines/L1/pressure-run", json={
            "started_at": "2026-12-05T05:03:00", "finished_at": "2026-12-05T05:20:00",
            "train_code": "冒烟压道车"})
        check("压道 PASS（其余单均为驳回/已销）", r.status_code == 200
              and r.json()["pressure_run"]["result"] == "PASS", r.text[:200])
        r = client.get("/api/occupancy/L1")
        check("占用视图", r.status_code == 200 and len(r.json()["occupancy"]["segments"]) == 13)
        r = client.get("/api/night-report/L1")
        rep = r.json()["report"]
        check("夜班报表计数", rep["order_total"] == 2 and rep["rejected"] == 1
              and rep["by_status"].get("CLOSED") == 1,
              f"total={rep['order_total']} status={rep['by_status']}")
        r = client.get("/api/alarms")
        check("报警列表可查", r.status_code == 200 and isinstance(r.json()["alarms"], list))
        r = client.get("/api/orders?status=REJECTED")
        check("按状态过滤", r.status_code == 200 and len(r.json()["orders"]) == 3)

    print(f"\n冒烟结果：{PASS} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
