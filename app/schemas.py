"""API 请求/响应模型（响应主要直接返回 service 的 dict）。"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class ToolItem(BaseModel):
    name: str = Field(..., description="工器具名称")
    qty: int = Field(1, ge=1, description="数量")


class OrderCreate(BaseModel):
    id: Optional[str] = Field(None, description="请点单号；不传则自动生成")
    line_id: str = Field(..., description="线路编号 L1/L2")
    contractor: str = Field(..., description="作业单位")
    work_type: str = Field(..., description="作业类型")
    segment_ids: list[str] = Field(..., min_length=1, description="作业区段 id 列表（站/区间）")
    start_at: datetime = Field(..., description="计划开始时间 ISO")
    end_at: datetime = Field(..., description="计划结束时间 ISO")
    headcount: int = Field(1, ge=1)
    tools: list[ToolItem] = Field(default_factory=list)
    need_power_off: bool = Field(False, description="是否需要接触网停电")
    hot_work: bool = Field(False, description="是否动火作业")
    fire_approval_no: Optional[str] = Field(None, description="消防审批编号（动火必填）")
    deep_tunnel: bool = Field(False, description="是否进入隧道深处")
    gas_detectors: int = Field(0, ge=0, description="携带有毒气体检测仪数量")
    scenario: Optional[str] = None


class StartRequest(BaseModel):
    at: Optional[datetime] = Field(None, description="动作时间（演练/测试可注入），默认当前")
    operator: str = "值班调度"


class ExtensionRequest(BaseModel):
    new_end_at: datetime
    reason: str = ""
    at: Optional[datetime] = None


class CloseRequest(BaseModel):
    at: Optional[datetime] = None
    personnel_out: bool = True
    tools_accounted: bool = True
    note: str = ""


class PowerCutRequest(BaseModel):
    at: Optional[datetime] = None
    operator: str = "值班调度"
    order_id: Optional[str] = None


class PowerRestoreRequest(BaseModel):
    at: Optional[datetime] = None
    operator: str = "值班调度"


class GroundingInstallRequest(BaseModel):
    order_id: str
    end_tag: str = Field(..., pattern="^[AB]$", description="A=小里程端 B=大里程端")
    location: str
    code: Optional[str] = None
    at: Optional[datetime] = None
    installed_by: str = "接地线组"


class GroundingRemoveRequest(BaseModel):
    at: Optional[datetime] = None
    removed_by: str = "接地线组"
    register_no: Optional[str] = None


class VehicleCreate(BaseModel):
    code: str
    name: str = ""
    line_id: str
    zone_id: str
    status: str = Field("LEFT", pattern="^(RUNNING|PARKED|LEFT)$")
    note: str = ""


class VehicleUpdate(BaseModel):
    zone_id: Optional[str] = None
    status: Optional[str] = Field(None, pattern="^(RUNNING|PARKED|LEFT)$")
    note: Optional[str] = None
    at: Optional[datetime] = None


class AlarmScanRequest(BaseModel):
    at: Optional[datetime] = None
    line_id: Optional[str] = None


class PressureRunRequest(BaseModel):
    started_at: datetime
    finished_at: datetime
    train_code: Optional[str] = None
    note: str = ""
