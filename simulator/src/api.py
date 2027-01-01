"""配電網故障定位、復電試算與人工核准操作的模擬服務。"""

from __future__ import annotations

import math
from pathlib import Path
from threading import Lock
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.config_loader import DEFAULT_FAULT_TYPES_REL, load_fault_catalog
from src.locator import RuleBasedFaultLocator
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
from src.v02_adapter import DEFAULT_V02_MAPPING_REL, V02ContractAdapter, build_v02_router

# 同一程序內的所有服務實例共用一個 OpenDSS 引擎。
_ENGINE_LOCK = Lock()
_active_grid: SixSectionGrid | None = None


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
) -> FastAPI:
    """建立具有獨立模擬狀態、共用引擎鎖的服務。"""
    global _active_grid
    with _ENGINE_LOCK:
        network = SixSectionGrid(fault_types_path=fault_types_path) if grid is None else grid
        catalog = load_fault_catalog(fault_types_path).model_copy(update={"is_simulated": True})
        topology = network.get_topology_spec()
        locator = RuleBasedFaultLocator(topology, catalog)
        planner = RestorationPlanner(network)
        saved_state = network.snapshot_state()
        _active_grid = network

    app = FastAPI(title="配電網模擬診斷服務")
    app.state.grid = network
    app.state.locator = locator
    app.state.planner = planner
    app.state.lock = _ENGINE_LOCK

    def activate_grid() -> None:
        """持鎖切換服務實例時，將此實例的狀態載回共用引擎。"""
        global _active_grid
        if _active_grid is not network:
            network.restore_state(saved_state)
            _active_grid = network

    def check_site(site_id: str) -> None:
        if site_id != network.site_id:
            raise HTTPException(400, f"場域 {site_id} 與模擬電網 {network.site_id} 不符。")

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = {"Not Found": "找不到指定的路徑。", "Method Not Allowed": "此路徑不支援指定的方法。"}.get(
            exc.detail, exc.detail
        )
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
            activate_grid()
            # 重建後的首輪求解有微小的迭代殘差，再求解一次後讀取量測。
            network.solve_and_measure()
            telemetry = network.solve_and_measure()
            saved_state = network.snapshot_state()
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
        global _active_grid
        check_site(request.site_id)
        with _ENGINE_LOCK:
            activate_grid()
            try:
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
                results = planner.evaluate_request(request)
            except KeyError as exc:
                raise HTTPException(404, str(exc.args[0])) from exc
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            except Exception:
                # 試算還原失敗等非預期例外時重設共用引擎標記，避免後續沿用未還原狀態。
                _active_grid = None
                raise
            all_restored = all(plan.state_restored for plan in results)
            if not all_restored:
                _active_grid = None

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

    @app.post("/switches/{switch_id}/operate")
    def operate(switch_id: str, request: SwitchOperateRequest) -> SwitchOperateResponse:
        global _active_grid
        nonlocal saved_state
        with _ENGINE_LOCK:
            if switch_id not in network.get_switch_ids():
                raise HTTPException(404, f"找不到開關 {switch_id}。")
            if not request.approved:
                raise HTTPException(403, "未經人工核准，禁止執行開關操作。")
            activate_grid()
            previous = network.snapshot_state()
            try:
                network.set_switch_state(switch_id, request.closed)
                telemetry = network.solve_and_measure()
                saved_state = network.snapshot_state()
                v02_adapter.bump_state_version()
            except Exception:
                try:
                    network.restore_state(previous)
                except Exception:
                    # 還原失敗時強制重設共用引擎標記，避免後續請求沿用異常狀態。
                    _active_grid = None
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

    def save_current_state() -> None:
        nonlocal saved_state
        saved_state = network.snapshot_state()

    def invalidate_engine() -> None:
        global _active_grid
        _active_grid = None

    v02_adapter = V02ContractAdapter(
        grid=network,
        planner=planner,
        lock=_ENGINE_LOCK,
        activate_grid=activate_grid,
        save_state=save_current_state,
        invalidate_engine=invalidate_engine,
        mapping_path=v02_mapping_path,
    )
    app.state.v02_adapter = v02_adapter
    app.include_router(build_v02_router(v02_adapter))

    return app


app = create_app()
