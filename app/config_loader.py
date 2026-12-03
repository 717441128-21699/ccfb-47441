"""加载 network.yaml 并建立线路/区段/供电分区索引。

配置是线路拓扑的唯一事实来源；数据库中的 lines/segments/power_zones 表
由本配置 seed，便于 SQL 关联与报表。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .timeutils import parse_dt


@dataclass(frozen=True)
class Segment:
    id: str
    line_id: str
    seq: int                 # 沿线路里程方向的链上序号（站、区间统一编号）
    kind: str                # station | section
    name: str
    deep_tunnel: bool
    zone_id: str             # 所属供电分区


@dataclass(frozen=True)
class PowerZone:
    id: str
    line_id: str
    name: str
    seq: int
    segment_ids: tuple[str, ...]


@dataclass
class Line:
    id: str
    name: str
    color: str
    window_start: Any        # datetime
    first_train_at: Any      # datetime
    finish_deadline_min: int
    pressure_train: str
    pressure_start: Any
    pressure_end: Any
    segments: list[Segment] = field(default_factory=list)
    zones: list[PowerZone] = field(default_factory=list)

    @property
    def latest_work_end(self):
        """计划/延点结束时间的上限：首班车前 finish_deadline_min 分钟。"""
        from datetime import timedelta
        return self.first_train_at - timedelta(minutes=self.finish_deadline_min)


class NetworkIndex:
    def __init__(self, raw: dict[str, Any]):
        self.raw = raw
        self.meta = raw.get("meta", {})
        rules = raw.get("rules", {}) or {}
        self.min_gas_detectors = int(rules.get("min_gas_detectors_deep_tunnel", 2))
        self.grounding_ends_required = int(rules.get("grounding_ends_required", 2))
        self.overdue_warn_minutes = int(rules.get("overdue_warn_minutes", 0))
        self.escalate_after_minutes = int(rules.get("escalate_after_minutes", 15))

        self.lines: dict[str, Line] = {}
        self.segments: dict[str, Segment] = {}
        self.zones: dict[str, PowerZone] = {}
        self.line_segments: dict[str, list[Segment]] = {}
        self.line_zones: dict[str, list[PowerZone]] = {}
        self.zone_segments: dict[str, list[Segment]] = {}

        for line_raw in raw.get("lines", []):
            line = self._build_line(line_raw)
            self.lines[line.id] = line
            self.line_segments[line.id] = line.segments
            self.line_zones[line.id] = line.zones
            for seg in line.segments:
                self.segments[seg.id] = seg
            for zone in line.zones:
                self.zones[zone.id] = zone
                self.zone_segments[zone.id] = [self.segments[sid] for sid in zone.segment_ids]

        self._validate()

    def _build_line(self, lr: dict[str, Any]) -> Line:
        pr = lr.get("pressure_run", {}) or {}
        seg_raws = lr.get("segments", []) or []
        zone_raws = lr.get("power_zones", []) or []

        # 先建区段（按配置顺序即里程链顺序）
        segments: list[Segment] = []
        seg_zone: dict[str, str] = {}
        zones: list[PowerZone] = []
        for zi, zr in enumerate(zone_raws):
            zid = zr["id"]
            zseg_ids = tuple(zr.get("segments", []) or [])
            zones.append(PowerZone(
                id=zid, line_id=lr["id"], name=zr.get("name", zid),
                seq=zi, segment_ids=zseg_ids,
            ))
            for sid in zseg_ids:
                if sid in seg_zone and seg_zone[sid] != zid:
                    raise ValueError(f"区段 {sid} 同时属于多个供电分区")
                seg_zone[sid] = zid

        for seq, sr in enumerate(seg_raws):
            sid = sr["id"]
            if sid not in seg_zone:
                raise ValueError(f"线路 {lr['id']} 区段 {sid} 未归属任何供电分区")
            segments.append(Segment(
                id=sid,
                line_id=lr["id"],
                seq=seq,
                kind=sr.get("kind", "section"),
                name=sr["name"],
                deep_tunnel=bool(sr.get("deep_tunnel", False)),
                zone_id=seg_zone[sid],
            ))

        return Line(
            id=lr["id"],
            name=lr["name"],
            color=lr.get("color", "#555555"),
            window_start=parse_dt(lr["work_window_start"]),
            first_train_at=parse_dt(lr["first_train_at"]),
            finish_deadline_min=int(
                lr.get("finish_before_first_train_minutes",
                       (self.raw.get("rules", {}) or {}).get(
                           "finish_before_first_train_minutes", 40))
            ),
            pressure_train=pr.get("train_code", "压道空车"),
            pressure_start=parse_dt(pr["start"]),
            pressure_end=parse_dt(pr["end"]),
            segments=segments,
            zones=zones,
        )

    def _validate(self) -> None:
        for line in self.lines.values():
            seg_ids = [s.id for s in line.segments]
            if len(set(seg_ids)) != len(seg_ids):
                raise ValueError(f"线路 {line.id} 存在重复区段 id")
            covered = [sid for z in line.zones for sid in z.segment_ids]
            if sorted(covered) != sorted(seg_ids):
                missing = set(seg_ids) - set(covered)
                extra = set(covered) - set(seg_ids)
                raise ValueError(
                    f"线路 {line.id} 供电分区覆盖与区段链不一致 "
                    f"missing={sorted(missing)} extra={sorted(extra)}"
                )
            # 分区覆盖必须是链上的连续段（便于“分区停电”语义清晰）
            seq_of = {s.id: s.seq for s in line.segments}
            for z in line.zones:
                seqs = sorted(seq_of[s] for s in z.segment_ids)
                if seqs != list(range(seqs[0], seqs[-1] + 1)):
                    raise ValueError(f"供电分区 {z.id} 覆盖的区段在链上不连续")

    # ---- 便捷查询 ----
    def line(self, line_id: str) -> Line:
        if line_id not in self.lines:
            raise KeyError(f"未知线路: {line_id}")
        return self.lines[line_id]

    def segment_name(self, sid: str) -> str:
        return self.segments[sid].name if sid in self.segments else sid

    def zone_name(self, zid: str) -> str:
        return self.zones[zid].name if zid in self.zones else zid

    def zones_of_segments(self, segment_ids: list[str]) -> list[PowerZone]:
        """返回一批区段涉及的供电分区（按线路链顺序去重）。"""
        zids: list[str] = []
        for sid in segment_ids:
            zid = self.segments[sid].zone_id
            if zid not in zids:
                zids.append(zid)
        order = {z.id: z.seq for z in self.line_zones[self.segments[segment_ids[0]].line_id]}
        return sorted((self.zones[z] for z in zids), key=lambda z: order[z.id])

    def segments_adjacent(self, ids_a: list[str], ids_b: list[str]) -> bool:
        """两个作业区是否在区段链上直接相邻（序号差 1）。"""
        seqs_a = [self.segments[s].seq for s in ids_a if s in self.segments]
        seqs_b = [self.segments[s].seq for s in ids_b if s in self.segments]
        return any(abs(a - b) == 1 for a in seqs_a for b in seqs_b)


def load_network(path: str | Path | None = None) -> NetworkIndex:
    path = Path(path) if path else None
    cfg_path = path or _default_path()
    with open(cfg_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    if not raw or "lines" not in raw:
        raise ValueError(f"网络配置无效: {cfg_path}")
    return NetworkIndex(raw)


def _default_path() -> Path:
    from . import settings
    return settings.NETWORK_CONFIG


def load_orders_yaml(path: str | Path | None = None) -> dict[str, Any]:
    from . import settings
    cfg_path = Path(path) if path else settings.ORDERS_CONFIG
    with open(cfg_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}
