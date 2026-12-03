"""时间工具：配置/报文里的时间一律使用本地 naive ISO 字符串（夜间作业日固定）。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional


def parse_dt(value) -> datetime:
    """解析 ISO 时间；已经是 datetime 则原样返回（tz-aware 会被去掉 tzinfo）。"""
    if value is None:
        raise ValueError("时间不能为空")
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def hhmm(dt: datetime) -> str:
    return dt.strftime("%H:%M")


def fmt_dt(dt: Optional[datetime]) -> str:
    return iso(dt) if dt else "-"


def intervals_overlap(start_a: datetime, end_a: datetime,
                      start_b: datetime, end_b: datetime) -> bool:
    """半开区间 [start, end) 是否重叠（首尾相接不算冲突）。"""
    return start_a < end_b and start_b < end_a


def add_minutes(dt: datetime, minutes: int) -> datetime:
    return dt + timedelta(minutes=minutes)
