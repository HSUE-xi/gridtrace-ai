"""OpenDSS 單一常駐專用執行緒執行環境。

設計背景：
OpenDSSDirect.py 在 Linux 綁定 FreePascal 編譯的原生共享庫（libdss_capi.so），
若由 FastAPI/AnyIO 或 ThreadPoolExecutor 多條短命執行緒輪流呼叫並結束執行緒，
即使以 Python Lock 互斥，仍可能因 FreePascal TLS／執行緒退出清理觸發 SIGSEGV。

本模組將整個程序對 OpenDSS 的匯入、建模、求解與量測統一路由至同一條永不銷毀的
背景專用執行緒（支援同執行緒重入避免死鎖、鎖內完成冷啟動交握、偵測 fork 重建），
並禁止在專用執行緒以外呼叫 get_dss()，從根本消除跨執行緒呼叫風險。
"""

from __future__ import annotations

import os
import queue
import threading
from typing import Any, Callable, TypeVar

T = TypeVar("T")

_Task = tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any], threading.Event, dict[str, Any]]


class _OpenDSSRuntime:
    """程序級單例：管理單一常駐 OpenDSS 專用執行緒。"""

    def __init__(self) -> None:
        self._start_lock = threading.Lock()
        self._queue: queue.Queue[_Task] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._worker_ident: int | None = None
        self._pid: int | None = None
        self._started = threading.Event()
        self._dss_module: Any | None = None

    def _reset_after_fork(self) -> None:
        """POSIX fork 子程序初始化時清除父程序殘留的執行緒與佇列狀態。"""
        self._start_lock = threading.Lock()
        self._queue = queue.Queue()
        self._thread = None
        self._worker_ident = None
        self._pid = None
        self._started = threading.Event()
        self._dss_module = None

    def _ensure_started(self) -> None:
        current_pid = os.getpid()
        if (
            self._started.is_set()
            and self._pid == current_pid
            and self._thread is not None
            and self._thread.is_alive()
        ):
            return

        # B1/B3：在鎖內完成冷啟動交握與 fork 後重建，確保絕不產生兩條 DSS worker
        with self._start_lock:
            current_pid = os.getpid()
            if (
                self._started.is_set()
                and self._pid == current_pid
                and self._thread is not None
                and self._thread.is_alive()
            ):
                return

            if self._pid is not None and self._pid != current_pid:
                self._queue = queue.Queue()
                self._thread = None
                self._worker_ident = None
                self._started = threading.Event()
                self._dss_module = None

            self._started.clear()
            self._pid = current_pid
            worker = threading.Thread(
                target=self._worker_loop,
                name="opendss-runtime",
                daemon=True,
            )
            self._thread = worker
            worker.start()
            self._started.wait()

    def _worker_loop(self) -> None:
        self._worker_ident = threading.get_ident()
        self._started.set()
        while True:
            fn, args, kwargs, done, box = self._queue.get()
            try:
                box["result"] = fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001
                box["error"] = exc
            finally:
                done.set()
                self._queue.task_done()

    def is_worker_thread(self) -> bool:
        """回傳目前執行緒是否即為專用 OpenDSS 執行緒。"""
        return (
            self._pid == os.getpid()
            and self._worker_ident is not None
            and threading.get_ident() == self._worker_ident
        )

    def worker_thread_ident(self) -> int | None:
        """回傳專用 OpenDSS 執行緒識別碼（尚未啟動時為 None）。"""
        if self._pid != os.getpid():
            return None
        return self._worker_ident

    def run(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """於專用 OpenDSS 執行緒同步執行函式（同執行緒呼叫直接重入執行）。"""
        self._ensure_started()
        if threading.get_ident() == self._worker_ident:
            return fn(*args, **kwargs)

        done = threading.Event()
        box: dict[str, Any] = {}
        self._queue.put((fn, args, kwargs, done, box))
        done.wait()
        if "error" in box:
            raise box["error"]
        return box["result"]

    def get_dss(self) -> Any:
        """僅允許在專用 OpenDSS 執行緒內取得 opendssdirect 模組（B2 硬防線）。"""
        if not self.is_worker_thread():
            raise RuntimeError(
                "禁止於專用 OpenDSS 執行緒以外呼叫 get_dss()，請透過 run_on_opendss_thread() 執行。"
            )
        if self._dss_module is None:
            import opendssdirect as dss  # noqa: PLC0415

            self._dss_module = dss
        return self._dss_module


_RUNTIME = _OpenDSSRuntime()

if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_RUNTIME._reset_after_fork)


def run_on_opendss_thread(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """確保目標函式在單一常駐 OpenDSS 執行緒上執行。"""
    return _RUNTIME.run(fn, *args, **kwargs)


def get_dss() -> Any:
    """取得在專用執行緒內初始化之 opendssdirect 模組（限專用執行緒內呼叫）。"""
    return _RUNTIME.get_dss()


def is_on_opendss_thread() -> bool:
    """回傳目前是否正位於專用 OpenDSS 執行緒。"""
    return _RUNTIME.is_worker_thread()


def get_opendss_thread_ident() -> int | None:
    """回傳專用 OpenDSS 執行緒的 OS thread ident（供測試驗證用）。"""
    return _RUNTIME.worker_thread_ident()
