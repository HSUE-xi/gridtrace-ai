"""模擬器測試共用設定：確保 sys.path 包含 simulator/ 並隔離環境變數。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SIMULATOR_ROOT = str(Path(__file__).resolve().parent.parent)
if _SIMULATOR_ROOT not in sys.path:
    sys.path.insert(0, _SIMULATOR_ROOT)


@pytest.fixture(autouse=True)
def _isolate_simulator_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔離可能影響測試的模擬器全域環境變數。"""
    for env_name in (
        "SIMULATOR_CONTROL_TOKEN",
        "SIMULATOR_ALLOW_HTTP_CONTROL",
        "SIMULATOR_STATE_FILE",
    ):
        monkeypatch.delenv(env_name, raising=False)
