"""模擬器輕量本機狀態持久化模組（選填，由 SIMULATOR_STATE_FILE 啟用）。

支援在容器或服務重啟後保留：
- OpenDSS 電網狀態快照（開關狀態、故障、負載倍率、額定電流覆寫）
- v0.2 state_version
- 全域 command_id 防重快取與 trial 防重快取
- 執行完成時間戳（供重啟後 /verification 查驗）

安全保證：
1. 固定於建構時解析絕對路徑（不受程序 cwd 變動影響）。
2. 啟動時以單一寫入者排他鎖（同程序集合 + 作業系統檔案鎖）防止兩實例互相覆寫。
3. 讀取時直接開檔，僅將 FileNotFoundError 視為首次啟動；權限錯誤／損壞／欄位缺失立即阻斷啟動。
4. 寫入採同目錄暫存檔 + fsync + os.replace（POSIX 並同步父目錄）原子替換。
"""

from __future__ import annotations

import atexit
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, BinaryIO, Iterable

from src.schemas import GridStateSnapshot

STATE_SCHEMA_VERSION = 1

_PROCESS_LOCK_GUARD = threading.Lock()
_ACTIVE_STATE_PATHS: set[Path] = set()


def _reset_state_locks_after_fork() -> None:
    """POSIX fork 子程序初始化時重置鎖定守衛並清空父程序殘留狀態檔集合。"""
    global _PROCESS_LOCK_GUARD
    _PROCESS_LOCK_GUARD = threading.Lock()
    _ACTIVE_STATE_PATHS.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_state_locks_after_fork)


def _acquire_os_lock(lock_file: BinaryIO) -> None:
    """對鎖定檔取得非阻塞排他檔案鎖（支援 Windows 與 POSIX）。"""
    if os.name == "nt":
        import msvcrt  # noqa: PLC0415

        lock_file.seek(0)
        try:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("狀態檔已被其他程序鎖定。") from exc
    else:
        import fcntl  # noqa: PLC0415

        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("狀態檔已被其他程序鎖定。") from exc


def _release_os_lock(lock_file: BinaryIO) -> None:
    if os.name == "nt":
        import msvcrt  # noqa: PLC0415

        try:
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl  # noqa: PLC0415

        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass


def _fsync_directory(directory: Path) -> None:
    """於 POSIX 系統同步父目錄以確保 os.replace 具斷電耐久性。"""
    if not hasattr(os, "O_DIRECTORY"):
        return
    dir_fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class SimulatorStateStore:
    """單一寫入者排他鎖＋原子讀寫模擬器 JSON 狀態檔。"""

    def __init__(self, path: str | Path) -> None:
        # W2：建構時即解析為絕對路徑，避免其他模組暫時切換 cwd 影響讀寫目標
        self._path = Path(path).resolve()
        self._lock_path = self._path.with_name(f"{self._path.name}.lock")
        self._lock_handle: BinaryIO | None = None
        self._locked = False

    @property
    def path(self) -> Path:
        return self._path

    def acquire_lock(self) -> None:
        """取得同程序與跨程序單一寫入者排他鎖（B6：防止兩個實例共用狀態檔互相覆寫）。"""
        with _PROCESS_LOCK_GUARD:
            if self._locked:
                return
            if self._path in _ACTIVE_STATE_PATHS:
                raise RuntimeError(f"模擬器狀態檔 {self._path} 已被同程序另一個實例獨占鎖定。")
            self._path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self._lock_path, "a+b")  # noqa: SIM115
            try:
                if handle.tell() == 0:
                    handle.write(b"\x00")
                    handle.flush()
                _acquire_os_lock(handle)
            except Exception:
                handle.close()
                raise
            self._lock_handle = handle
            self._locked = True
            _ACTIVE_STATE_PATHS.add(self._path)
            atexit.register(self.release_lock)

    def release_lock(self) -> None:
        """釋放狀態檔排他鎖並反註冊 atexit 回呼以防實例洩漏。"""
        with _PROCESS_LOCK_GUARD:
            if not self._locked:
                return
            self._locked = False
            _ACTIVE_STATE_PATHS.discard(self._path)
            atexit.unregister(self.release_lock)
            handle = self._lock_handle
            self._lock_handle = None
            if handle is not None:
                try:
                    _release_os_lock(handle)
                finally:
                    handle.close()

    def load(
        self,
        expected_site_id: str,
        expected_switch_ids: Iterable[str],
    ) -> dict[str, Any] | None:
        """直接開檔載入已保存狀態；僅 FileNotFoundError 回傳 None，其餘錯誤一律阻斷啟動。"""
        # B5：不預先呼叫 Path.exists()，避免吞掉權限不足或其他 OS 存取錯誤
        try:
            content = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise RuntimeError(f"無法讀取模擬器狀態檔 {self._path}：{exc}") from exc

        try:
            raw = json.loads(content)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"無法解析模擬器狀態檔 {self._path}：{exc}") from exc

        if not isinstance(raw, dict):
            raise ValueError(f"模擬器狀態檔格式無效：{self._path}")
        if raw.get("schema_version") != STATE_SCHEMA_VERSION:
            raise ValueError(
                f"模擬器狀態檔版本不支援：預期 {STATE_SCHEMA_VERSION}，收到 {raw.get('schema_version')}"
            )
        if raw.get("site_id") != expected_site_id:
            raise ValueError(
                f"模擬器狀態檔 site_id 不符：預期 {expected_site_id}，收到 {raw.get('site_id')}"
            )

        # B4：嚴格檢查必要頂層鍵與完整開關集合，禁止靜默回落預設值
        if "grid_snapshot" not in raw or not isinstance(raw["grid_snapshot"], dict):
            raise ValueError(f"模擬器狀態檔缺少有效的 grid_snapshot：{self._path}")
        if "v02_state" not in raw or not isinstance(raw["v02_state"], dict):
            raise ValueError(f"模擬器狀態檔缺少有效的 v02_state：{self._path}")

        snapshot = GridStateSnapshot.model_validate(raw["grid_snapshot"])
        if snapshot.site_id != expected_site_id:
            raise ValueError(
                f"grid_snapshot.site_id 不符：預期 {expected_site_id}，收到 {snapshot.site_id}"
            )
        expected_set = set(expected_switch_ids)
        actual_set = set(snapshot.switch_states.keys())
        if actual_set != expected_set:
            missing = sorted(expected_set - actual_set)
            extra = sorted(actual_set - expected_set)
            raise ValueError(
                f"狀態檔開關集合不完整（缺少={missing}，多餘={extra}），拒絕套用不完整快照。"
            )

        return {
            "grid_snapshot": snapshot,
            "v02_state": raw["v02_state"],
        }

    def save(
        self,
        snapshot: GridStateSnapshot,
        v02_state: dict[str, Any],
    ) -> None:
        """將完整模擬器狀態原子寫入磁碟。"""
        payload = {
            "schema_version": STATE_SCHEMA_VERSION,
            "site_id": snapshot.site_id,
            "grid_snapshot": snapshot.model_dump(mode="json"),
            "v02_state": v02_state,
        }
        serialized = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"

        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self._path.parent,
                prefix=f".{self._path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(serialized)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self._path)
            _fsync_directory(self._path.parent)
        except Exception:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise
