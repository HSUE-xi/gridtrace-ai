"""配電網故障定位、復電試算與人工核准操作的模擬服務。"""

from __future__ import annotations

import hmac
import math
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.config_loader import DEFAULT_FAULT_TYPES_REL, load_fault_catalog
from src.locator import RuleBasedFaultLocator
from src.opendss_runtime import run_on_opendss_thread
from src.restoration import RestorationPlanner
from src.schemas import (
    FaultCatalog,
    LocateRequest,
    LocateResult,
    PlanEvaluateRequest,
    PlanEvaluationResult,
    SwitchOperateRequest,
    SwitchOperateResponse,
    TelemetrySnapshot,
)
from src.six_section_grid import SixSectionGrid
from src.state_store import SimulatorStateStore
from src.v02_adapter import DEFAULT_V02_MAPPING_REL, V02ContractAdapter, build_v02_router

# 同一程序內的所有服務實例共用一個 OpenDSS 引擎。
_ENGINE_LOCK = Lock()
_active_grid: SixSectionGrid | None = None
_active_grid_snapshot_saver: Callable[[], None] | None = None
_default_app: FastAPI | None = None

ENV_CONTROL_TOKEN = "SIMULATOR_CONTROL_TOKEN"
ENV_ALLOW_HTTP_CONTROL = "SIMULATOR_ALLOW_HTTP_CONTROL"
ENV_STATE_FILE = "SIMULATOR_STATE_FILE"


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    # W1：明確設為空白字串時拒絕靜默退回預設值，避免設定失誤放寬門禁
    normalized = raw.strip().lower()
    if not normalized:
        raise ValueError(f"環境變數 {name} 不可為空白字串（僅接受 true/false/1/0）。")
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"環境變數 {name} 布林值無效：{raw!r}（僅接受 true/false/1/0）。")


class HealthResponse(BaseModel):
    """服務健康狀態。"""

    status: Literal["ok"] = "ok"
    site_id: str
    service: Literal["smart-grid-diagnostics-api"] = "smart-grid-diagnostics-api"
    is_simulated: Literal[True] = True


class GridStateResponse(TelemetrySnapshot):
    """同一次鎖定期間取得的潮流量測與負載倍率。"""

    load_scale: float


class LocateAPIRequest(LocateRequest):
    """可選擇使用自訂拓樸的故障定位請求。"""

    model_config = ConfigDict(allow_inf_nan=False)
    topology_spec: dict[str, Any] | None = None


class PlanEvaluateResponse(BaseModel):
    """推薦方案摘要與所有候選方案的完整試算結果。"""

    site_id: str
    fault_asset_id: str
    is_safe: bool
    converged: bool
    bus_voltages_pu: dict[str, float]
    min_voltage_pu: float | None
    max_voltage_pu: float | None
    max_loading_pct: float
    violations: list[str]
    state_restored: bool
    recommended_plan_id: str | None = None
    plans: list[PlanEvaluationResult]
    is_simulated: Literal[True] = True


def create_app(
    grid: SixSectionGrid | None = None,
    fault_types_path: str | Path = DEFAULT_FAULT_TYPES_REL,
    v02_mapping_path: str | Path = DEFAULT_V02_MAPPING_REL,
    *,
    control_token: str | None = None,
    allow_http_control: bool | None = None,
    state_file: str | Path | None = None,
) -> FastAPI:
    """建立具有獨立模擬狀態、共用單一 OpenDSS 執行緒與開關門禁的服務。"""
    global _active_grid, _active_grid_snapshot_saver

    resolved_allow_http = (
        bool(allow_http_control)
        if allow_http_control is not None
        else _parse_bool_env(ENV_ALLOW_HTTP_CONTROL, True)
    )
    if control_token is not None:
        resolved_control_token = control_token.strip() or None
    else:
        env_token = os.environ.get(ENV_CONTROL_TOKEN)
        resolved_control_token = env_token.strip() if env_token and env_token.strip() else None

    if state_file is not None:
        state_file_str = str(state_file).strip()
        state_store: SimulatorStateStore | None = (
            SimulatorStateStore(state_file_str) if state_file_str else None
        )
    else:
        env_state_path = (os.environ.get(ENV_STATE_FILE) or "").strip()
        state_store = SimulatorStateStore(env_state_path) if env_state_path else None

    if state_store is not None:
        state_store.acquire_lock()

    try:
        with _ENGINE_LOCK:
            def _init_grid() -> tuple[SixSectionGrid, FaultCatalog, dict[str, Any], RuleBasedFaultLocator, RestorationPlanner, Any]:
                if (
                    _active_grid is not None
                    and _active_grid is not grid
                    and _active_grid_snapshot_saver is not None
                ):
                    _active_grid_snapshot_saver()
                net = SixSectionGrid(fault_types_path=fault_types_path) if grid is None else grid
                cat = load_fault_catalog(fault_types_path).model_copy(update={"is_simulated": True})
                topo = net.get_topology_spec()
                loc = RuleBasedFaultLocator(topo, cat)
                pln = RestorationPlanner(net)
                snap = net.snapshot_state()
                return net, cat, topo, loc, pln, snap

            network, catalog, topology, locator, planner, saved_state = run_on_opendss_thread(_init_grid)
            needs_recovery = False

            def capture_current_snapshot() -> None:
                nonlocal saved_state
                saved_state = network.snapshot_state()

            _active_grid = network
            _active_grid_snapshot_saver = capture_current_snapshot

        persisted = (
            state_store.load(network.site_id, network.get_switch_ids())
            if state_store is not None
            else None
        )
    except Exception:
        if state_store is not None:
            state_store.release_lock()
        raise

    @asynccontextmanager
    async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
        if state_store is not None:
            state_store.acquire_lock()
        try:
            yield
        finally:
            if state_store is not None:
                state_store.release_lock()

    app = FastAPI(title="配電網模擬診斷服務", lifespan=_lifespan)
    app.state.grid = network
    app.state.locator = locator
    app.state.planner = planner
    app.state.lock = _ENGINE_LOCK
    app.state.state_store = state_store

    def require_control_auth(request: Request) -> None:
        """保護開關控制端點（預設 fail-closed）：僅允許攜帶後端控制密鑰之請求。"""
        if not resolved_allow_http:
            raise HTTPException(
                403,
                "已停用 HTTP 開關控制端點，請改用後端授權之 MQTT 指令通道。",
            )
        if not resolved_control_token:
            raise HTTPException(
                403,
                f"未設定 {ENV_CONTROL_TOKEN}，已拒絕所有 HTTP 開關控制請求。",
            )
        auth_header = request.headers.get("Authorization")
        if not auth_header:
            raise HTTPException(
                401,
                "缺少後端控制憑證（需要 Authorization: Bearer）。",
                headers={"WWW-Authenticate": "Bearer"},
            )
        parts = auth_header.strip().split()
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
            raise HTTPException(
                401,
                "後端控制憑證格式無效（需要 Authorization: Bearer）。",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not hmac.compare_digest(
            parts[1].encode("utf-8"),
            resolved_control_token.encode("utf-8"),
        ):
            raise HTTPException(403, "後端控制憑證無效，拒絕操作開關。")

    def invalidate_engine() -> None:
        global _active_grid, _active_grid_snapshot_saver
        nonlocal needs_recovery
        needs_recovery = True
        _active_grid = None
        _active_grid_snapshot_saver = None

    def activate_grid() -> None:
        """持鎖切換服務實例時保存舊實例快照，並依復原需求載回或同步本實例狀態。"""
        global _active_grid, _active_grid_snapshot_saver
        nonlocal saved_state, needs_recovery
        if _active_grid is not network or needs_recovery:
            if (
                _active_grid is not None
                and _active_grid is not network
                and _active_grid_snapshot_saver is not None
            ):
                _active_grid_snapshot_saver()
            if needs_recovery:
                network.restore_state(saved_state)
                needs_recovery = False
            else:
                saved_state = network.snapshot_state()
            _active_grid = network
            _active_grid_snapshot_saver = capture_current_snapshot

    def check_site(site_id: str) -> None:
        if site_id != network.site_id:
            raise HTTPException(400, f"場域 {site_id} 與模擬電網 {network.site_id} 不符。")

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        if isinstance(exc.detail, str):
            detail: Any = {
                "Not Found": "找不到指定的路徑。",
                "Method Not Allowed": "此路徑不支援指定的方法。",
            }.get(exc.detail, exc.detail)
        else:
            detail = exc.detail
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": detail, "is_simulated": True},
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [".".join(map(str, error["loc"])) for error in exc.errors()]
        return JSONResponse(
            status_code=400 if request.url.path == "/plans/evaluate" else 422,
            content={"detail": f"請求欄位缺漏或格式不符：{'、'.join(fields)}。", "is_simulated": True},
        )

    @app.get("/health")
    def health() -> HealthResponse:
        return HealthResponse(site_id=network.site_id)

    @app.get("/fault-types")
    def fault_types() -> FaultCatalog:
        return catalog

    @app.get("/grid/state")
    def grid_state() -> GridStateResponse:
        nonlocal saved_state
        with _ENGINE_LOCK:
            def _measure() -> tuple[TelemetrySnapshot, Any]:
                activate_grid()
                # 重建後的首輪求解有微小的迭代殘差，再求解一次後讀取量測。
                network.solve_and_measure()
                tel = network.solve_and_measure()
                return tel, network.snapshot_state()

            telemetry, saved_state = run_on_opendss_thread(_measure)
            return GridStateResponse(**telemetry.model_dump(), load_scale=saved_state.load_scale)

    @app.post("/locate")
    def locate(request: LocateAPIRequest) -> LocateResult:
        if request.topology_spec is None:
            check_site(request.site_id)
            return locator.locate(request).model_copy(update={"is_simulated": True})
        try:
            spec = {**request.topology_spec, "is_simulated": True}
            return RuleBasedFaultLocator(spec, catalog).locate(request)
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise HTTPException(400, "自訂拓樸須包含 switches、sections 與有效的設備欄位及門檻。") from exc

    @app.post("/plans/evaluate")
    def evaluate(request: PlanEvaluateRequest) -> PlanEvaluateResponse:
        check_site(request.site_id)
        with _ENGINE_LOCK:
            def _eval() -> list[PlanEvaluationResult]:
                activate_grid()
                values = (
                    request.load_scale, request.voltage_min_pu, request.voltage_max_pu,
                    request.max_loading_limit_pct, *(request.rated_current_overrides or {}).values(),
                )
                if any(v is not None and not math.isfinite(v) for v in values):
                    raise ValueError("試算數值必須為有限數。")
                limits = topology["limits"]
                if (request.voltage_min_pu or limits["voltage_min_pu"]) > (
                    request.voltage_max_pu or limits["voltage_max_pu"]
                ):
                    raise ValueError("電壓下限不得大於電壓上限。")
                return planner.evaluate_request(request)

            try:
                results = run_on_opendss_thread(_eval)
            except KeyError as exc:
                raise HTTPException(404, str(exc.args[0])) from exc
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            except Exception:
                # 試算還原失敗等非預期例外時重設共用引擎標記，避免後續沿用未還原狀態。
                invalidate_engine()
                raise
            all_restored = all(plan.state_restored for plan in results)
            if not all_restored:
                invalidate_engine()

        first = next((plan for plan in results if plan.is_safe), results[0])
        recommended_plan_id = first.plan_id if first.is_safe else None
        return PlanEvaluateResponse(
            site_id=first.site_id,
            fault_asset_id=first.fault_asset_id,
            is_safe=first.is_safe,
            converged=first.converged,
            bus_voltages_pu=first.bus_voltages_pu,
            min_voltage_pu=first.min_voltage_pu,
            max_voltage_pu=first.max_voltage_pu,
            max_loading_pct=first.max_loading_pct,
            violations=first.violations,
            state_restored=all_restored,
            recommended_plan_id=recommended_plan_id,
            plans=results,
        )

    @app.post("/switches/{switch_id}/operate", dependencies=[Depends(require_control_auth)])
    def operate(switch_id: str, request: SwitchOperateRequest) -> SwitchOperateResponse:
        with _ENGINE_LOCK:
            if switch_id not in network.get_switch_ids():
                raise HTTPException(404, f"找不到開關 {switch_id}。")
            if not request.approved:
                raise HTTPException(403, "未經人工核准，禁止執行開關操作。")

            def _do_operate() -> SwitchOperateResponse:
                activate_grid()
                previous = network.snapshot_state()
                previous_version = v02_adapter.state_version
                try:
                    network.set_switch_state(switch_id, request.closed)
                    telemetry = network.solve_and_measure()
                    # W5：提交前驗證潮流收斂且實測開關狀態與要求一致，否則回滾並回 503
                    if not telemetry.converged:
                        raise HTTPException(503, "OpenDSS 潮流未收斂，無法確認開關操作結果，已還原狀態。")
                    if telemetry.switch_states.get(switch_id) is not request.closed:
                        raise HTTPException(503, f"開關 {switch_id} 實測狀態與指令不符，已還原狀態。")
                    v02_adapter.bump_state_version()
                    save_current_state()
                except Exception:
                    v02_adapter.set_state_version(previous_version)
                    try:
                        network.restore_state(previous)
                    except Exception:
                        # 還原失敗時強制重設共用引擎標記，避免後續請求沿用異常狀態。
                        invalidate_engine()
                        raise
                    raise
                return SwitchOperateResponse(
                    site_id=network.site_id,
                    asset_id=switch_id,
                    previous_closed=previous.switch_states[switch_id],
                    current_closed=telemetry.switch_states[switch_id],
                    approved=True,
                    operator_note=request.operator_note,
                    telemetry=telemetry,
                    is_simulated=True,
                )

            return run_on_opendss_thread(_do_operate)

    def save_current_state() -> None:
        nonlocal saved_state
        new_snapshot = network.snapshot_state()
        if state_store is not None:
            state_store.save(new_snapshot, v02_adapter.export_persistent_state())
        saved_state = new_snapshot

    try:
        v02_adapter = V02ContractAdapter(
            grid=network,
            planner=planner,
            lock=_ENGINE_LOCK,
            activate_grid=activate_grid,
            save_state=save_current_state,
            invalidate_engine=invalidate_engine,
            mapping_path=v02_mapping_path,
        )

        if persisted is not None:
            with _ENGINE_LOCK:
                # B4：先驗證 v0.2 持久化結構完整，再套用至 OpenDSS 引擎
                v02_adapter.load_persistent_state(persisted["v02_state"])

                def _restore_persisted() -> Any:
                    network.restore_state(persisted["grid_snapshot"])
                    return network.snapshot_state()

                saved_state = run_on_opendss_thread(_restore_persisted)
                _active_grid = network
                _active_grid_snapshot_saver = capture_current_snapshot

        app.state.v02_adapter = v02_adapter
        app.include_router(
            build_v02_router(v02_adapter, control_auth_dependency=require_control_auth)
        )

        return app
    except Exception:
        if state_store is not None:
            state_store.release_lock()
        raise


def __getattr__(name: str) -> Any:
    """PEP 562 懶載入預設 app，相容 `uvicorn src.api:app` 且避免匯入期搶鎖或受環境變數影響。"""
    global _default_app
    if name == "app":
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
