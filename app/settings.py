"""全局路径与运行参数。

路径可用环境变量覆盖：
  METRO_CONFIG      线路网络配置 YAML
  METRO_ORDERS      演练请点单 YAML
  METRO_DB_PATH     SQLite 数据库文件
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "config"
DATA_DIR = ROOT_DIR / "data"

NETWORK_CONFIG = Path(os.environ.get("METRO_CONFIG", CONFIG_DIR / "network.yaml"))
ORDERS_CONFIG = Path(os.environ.get("METRO_ORDERS", CONFIG_DIR / "night_orders.yaml"))
DB_PATH = Path(os.environ.get("METRO_DB_PATH", DATA_DIR / "metro.db"))

# 演练脚本默认使用独立库，保证可重复运行
DRILL_DB_PATH = Path(os.environ.get("METRO_DRILL_DB", DATA_DIR / "drill.db"))


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
