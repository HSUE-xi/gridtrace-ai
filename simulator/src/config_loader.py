"""設定檔載入工具模組。

所有路徑皆相對於專案根目錄解析，不寫死本機絕對路徑，
確保跨機器重現與設定檔可擴充性。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.schemas import FaultCatalog

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GRID_CONFIG_REL = Path("configs") / "grid_six_section.json"
DEFAULT_FAULT_TYPES_REL = Path("configs") / "fault_types.json"


def resolve_project_path(path: str | Path) -> Path:
    """將相對路徑解析為相對於專案根目錄之路徑；若已是絕對路徑則原樣回傳。"""
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    return PROJECT_ROOT / candidate


def load_json_config(path: str | Path) -> dict[str, Any]:
    """讀取並解析 UTF-8 JSON 設定檔。"""
    resolved = resolve_project_path(path)
    if not resolved.exists():
        raise FileNotFoundError(f"找不到設定檔：{resolved}")
    with resolved.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"設定檔根節點必須為 JSON 物件：{resolved}")
    return data


def load_grid_config(path: str | Path = DEFAULT_GRID_CONFIG_REL) -> dict[str, Any]:
    """載入六區段（或相容拓樸）電網設定檔並做基本結構檢核。"""
    config = load_json_config(path)
    required_keys = ("site_id", "base_kv", "limits", "source", "feeders", "switches", "sections")
    missing = [key for key in required_keys if key not in config]
    if missing:
        raise ValueError(f"電網設定檔缺少必要欄位 {missing}：{path}")
    return config


def load_fault_catalog(path: str | Path = DEFAULT_FAULT_TYPES_REL) -> FaultCatalog:
    """載入可擴充故障類別設定檔並以 Pydantic 驗證。"""
    raw = load_json_config(path)
    catalog = FaultCatalog.model_validate(raw)
    if not catalog.fault_types:
        raise ValueError(f"故障類別設定檔未定義任何 fault_types：{path}")
    return catalog
