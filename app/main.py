"""FastAPI 入口：地铁夜间施工调度后端接口。

启动：
    py -3.12 -m uvicorn app.main:app --host 127.0.0.1 --port 8099
文档：
    http://127.0.0.1:8099/docs
"""
from __future__ import annotations

from datetime import datetime

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
import sqlite3

from . import settings
from .config_loader import load_network
from .database import init_db, open_db
from .schemas import (
    AlarmScanRequest, CloseRequest, ExtensionRequest, GroundingInstallRequest,
    GroundingRemoveRequest, OrderCreate, PowerCutRequest, PowerRestoreRequest,
    PressureRunRequest, StartRequest, VehicleCreate, VehicleUpdate,
)
from .service import DispatchError
from . import service

# 模块加载即载入配置并确保库表就绪（幂等），保证 uvicorn / TestClient 均可直接使用
NET = load_network(settings.NETWORK_CONFIG)
init_db(settings.DB_PATH, NET)

app = FastAPI(
    title="江城地铁夜间施工调度后端",
    description="请点 → 批点（规则引擎）→ 停电/挂地线 → 作业中/延点 → 销点 → 送电 → 压道恢复 全链路",
    version="1.0.0",
)


@app.exception_handler(DispatchError)
async def dispatch_error_handler(_request, exc: DispatchError):
    return JSONResponse(
        status_code=exc.http_status,
        content={"ok": False, "code": exc.code, "message": exc.message,
                 "details": exc.details},
    )


def get_conn() -> sqlite3.Connection:
    conn = open_db(settings.DB_PATH)
    try:
        yield conn
    finally:
        conn.close()


def now_or(value: datetime | None) -> datetime:
    return value or datetime.now()


# --------------------------------------------------------------------------- #
# 基础 / 网络配置
# --------------------------------------------------------------------------- #
@app.get("/", tags=["meta"])
def root():
    return {
        "system": "江城地铁夜间施工调度后端",
        "docs": "/docs",
        "endpoints": [
            "GET /api/health", "GET /api/network", "GET /api/lines",
            "GET /api/lines/{line_id}/network",
            "POST /api/orders", "GET /api/orders", "GET /api/orders/{order_id}",
            "POST /api/orders/{order_id}/start",
            "POST /api/orders/{order_id}/extension",
            "POST /api/orders/{order_id}/close",
            "POST /api/orders/{order_id}/power-cut",
            "POST /api/power-zones/{zone_id}/cut",
            "POST /api/power-zones/{zone_id}/restore",
            "GET /api/power-zones",
            "POST /api/grounding", "POST /api/grounding/{wire_code}/remove",
            "GET /api/grounding",
            "POST /api/vehicles", "POST /api/vehicles/{code}/update", "GET /api/vehicles",
            "POST /api/alarms/scan", "GET /api/alarms",
            "POST /api/lines/{line_id}/pressure-run",
            "GET /api/occupancy/{line_id}", "GET /api/night-report/{line_id}",
        ],
    }


@app.get("/api/health", tags=["meta"])
def health():
    return {"ok": True, "service": "metro-night-dispatch", "time": datetime.now().isoformat()}


@app.get("/api/network", tags=["network"])
def network_overview():
    """两条线路的站、区间、供电分区与规则参数（来自 config/network.yaml）。"""
    return service.network_overview(NET)


@app.get("/api/lines", tags=["network"])
def list_lines():
    return service.network_overview(NET)["lines"]


@app.get("/api/lines/{line_id}/network", tags=["network"])
def line_network(line_id: str):
    line = NET.line(line_id)
    return {
        "line": {
            "id": line.id, "name": line.name,
            "work_window_start": line.window_start.isoformat(),
            "first_train_at": line.first_train_at.isoformat(),
            "latest_work_end": line.latest_work_end.isoformat(),
            "finish_before_first_train_minutes": line.finish_deadline_min,
            "pressure_run": {
                "train_code": line.pressure_train,
                "start": line.pressure_start.isoformat(),
                "end": line.pressure_end.isoformat(),
            },
        },
        "segments": [
            {"id": s.id, "seq": s.seq, "kind": s.kind, "name": s.name,
             "deep_tunnel": s.deep_tunnel, "zone_id": s.zone_id,
             "zone_name": NET.zone_name(s.zone_id)}
            for s in line.segments
        ],
        "power_zones": [
            {"id": z.id, "seq": z.seq, "name": z.name,
             "segment_ids": list(z.segment_ids)}
            for z in line.zones
        ],
    }


# --------------------------------------------------------------------------- #
# 请点单
# --------------------------------------------------------------------------- #
@app.post("/api/orders", tags=["orders"], status_code=201)
def create_order(body: OrderCreate, conn: sqlite3.Connection = Depends(get_conn)):
    """提交请点单；规则引擎当场批复，返回完整单据（含批复检查/驳回原因/条件）。"""
    payload = body.model_dump(mode="json")
    # model_dump(mode="json") 会把 datetime 转成字符串，service 可解析
    return {"ok": True, "order": service.submit_order(conn, NET, payload, datetime.now())}


@app.get("/api/orders", tags=["orders"])
def get_orders(line_id: str | None = None, status: str | None = None,
               conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "orders": service.list_orders(conn, line_id, status)}


@app.get("/api/orders/{order_id}", tags=["orders"])
def get_order(order_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "order": service.order_view(conn, order_id)}


@app.post("/api/orders/{order_id}/start", tags=["lifecycle"])
def start_order(order_id: str, body: StartRequest | None = None,
                conn: sqlite3.Connection = Depends(get_conn)):
    body = body or StartRequest()
    return {"ok": True, "order": service.start_order(
        conn, NET, order_id, now_or(body.at), body.operator)}


@app.post("/api/orders/{order_id}/extension", tags=["lifecycle"])
def extend_order(order_id: str, body: ExtensionRequest,
                 conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "order": service.request_extension(
        conn, NET, order_id, body.new_end_at, body.reason, now_or(body.at))}


@app.post("/api/orders/{order_id}/close", tags=["lifecycle"])
def close_order(order_id: str, body: CloseRequest | None = None,
                conn: sqlite3.Connection = Depends(get_conn)):
    body = body or CloseRequest()
    return {"ok": True, "order": service.close_order(
        conn, order_id, now_or(body.at),
        personnel_out=body.personnel_out, tools_accounted=body.tools_accounted,
        note=body.note)}


@app.post("/api/orders/{order_id}/power-cut", tags=["power"])
def order_power_cut(order_id: str, body: PowerCutRequest | None = None,
                    conn: sqlite3.Connection = Depends(get_conn)):
    body = body or PowerCutRequest()
    return {"ok": True, "cuts": service.cut_power(
        conn, NET, now_or(body.at), order_id=order_id, operator=body.operator)}


# --------------------------------------------------------------------------- #
# 供电分区 / 接地线
# --------------------------------------------------------------------------- #
@app.post("/api/power-zones/{zone_id}/cut", tags=["power"])
def cut_zone(zone_id: str, body: PowerCutRequest | None = None,
             conn: sqlite3.Connection = Depends(get_conn)):
    body = body or PowerCutRequest()
    return {"ok": True, "cuts": service.cut_power(
        conn, NET, now_or(body.at), zone_id=zone_id,
        order_id=body.order_id, operator=body.operator)}


@app.post("/api/power-zones/{zone_id}/restore", tags=["power"])
def restore_zone(zone_id: str, body: PowerRestoreRequest | None = None,
                 conn: sqlite3.Connection = Depends(get_conn)):
    body = body or PowerRestoreRequest()
    return {"ok": True, "power": service.restore_power(
        conn, NET, now_or(body.at), zone_id, body.operator)}


@app.get("/api/power-zones", tags=["power"])
def get_power_zones(line_id: str | None = None,
                    conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "zones": service.power_states(conn, NET, line_id)}


@app.post("/api/grounding", tags=["grounding"], status_code=201)
def install_grounding(body: GroundingInstallRequest,
                      conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "wire": service.install_grounding(
        conn, NET, body.order_id, body.end_tag, body.location,
        now_or(body.at), code=body.code, installed_by=body.installed_by)}


@app.post("/api/grounding/{wire_code}/remove", tags=["grounding"])
def remove_grounding(wire_code: str, body: GroundingRemoveRequest | None = None,
                     conn: sqlite3.Connection = Depends(get_conn)):
    body = body or GroundingRemoveRequest()
    return {"ok": True, "wire": service.remove_grounding(
        conn, wire_code, now_or(body.at), body.removed_by, body.register_no)}


@app.get("/api/grounding", tags=["grounding"])
def get_grounding(line_id: str | None = None,
                  conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "wires": service.list_grounding(conn, line_id)}


# --------------------------------------------------------------------------- #
# 工程车
# --------------------------------------------------------------------------- #
@app.post("/api/vehicles", tags=["vehicles"], status_code=201)
def create_vehicle(body: VehicleCreate, conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "vehicle": service.register_vehicle(
        conn, body.model_dump(), datetime.now())}


@app.post("/api/vehicles/{code}/update", tags=["vehicles"])
def update_vehicle(code: str, body: VehicleUpdate,
                  conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "vehicle": service.update_vehicle(
        conn, code, now_or(body.at), body.zone_id, body.status, body.note)}


@app.get("/api/vehicles", tags=["vehicles"])
def get_vehicles(line_id: str | None = None,
                 conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "vehicles": service.list_vehicles(conn, line_id)}


# --------------------------------------------------------------------------- #
# 报警
# --------------------------------------------------------------------------- #
@app.post("/api/alarms/scan", tags=["alarms"])
def scan_alarms(body: AlarmScanRequest | None = None,
                conn: sqlite3.Connection = Depends(get_conn)):
    body = body or AlarmScanRequest()
    created = service.scan_overdue(conn, NET, now_or(body.at), body.line_id)
    return {"ok": True, "created": created,
            "alarms": service.list_alarms(conn, body.line_id)}


@app.get("/api/alarms", tags=["alarms"])
def get_alarms(line_id: str | None = None, open_only: bool = False,
               conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "alarms": service.list_alarms(conn, line_id, open_only)}


# --------------------------------------------------------------------------- #
# 压道 / 占用 / 夜班报表
# --------------------------------------------------------------------------- #
@app.post("/api/lines/{line_id}/pressure-run", tags=["recovery"])
def pressure_run(line_id: str, body: PressureRunRequest,
                 conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "pressure_run": service.record_pressure_run(
        conn, NET, line_id, body.started_at, body.finished_at,
        train_code=body.train_code, note=body.note)}


@app.get("/api/occupancy/{line_id}", tags=["reports"])
def occupancy(line_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "occupancy": service.build_occupancy(conn, NET, line_id)}


@app.get("/api/night-report/{line_id}", tags=["reports"])
def night_report(line_id: str, conn: sqlite3.Connection = Depends(get_conn)):
    return {"ok": True, "report": service.night_report(conn, NET, line_id)}
