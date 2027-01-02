"""Docker Compose 整合前三大修復回歸測試：

1. 開關控制 API 門禁（SIMULATOR_CONTROL_TOKEN + SIMULATOR_ALLOW_HTTP_CONTROL，預設 fail-closed）
2. OpenDSS 單一常駐執行緒隔離（根治 Linux 多執行緒 libdss_capi.so segfault 與跨電網競態）
3. 選填本機原子狀態持久化（SIMULATOR_STATE_FILE，跨重啟保留開關、版本、防重與驗證紀錄）
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api import create_app
from src.ieee13_grid import IEEE13Grid
from src.opendss_runtime import (
    get_opendss_thread_ident,
    is_on_opendss_thread,
    run_on_opendss_thread,
)
from src.six_section_grid import SixSectionGrid

CMD_SW01_OPEN = {
    "run_id": "RAIN-002",
    "execution_id": "X-PERSIST",
    "command_id": "CMD-P-01",
    "step": 1,
    "device_id": "SW-01",
    "target": "OPEN",
}
CMD_SW02_CLOSED = {
    "run_id": "RAIN-002",
    "execution_id": "X-PERSIST",
    "command_id": "CMD-P-02",
    "step": 2,
    "device_id": "SW-02",
    "target": "CLOSED",
}


# ---------------------------------------------------------------------------
# 1. 開關控制 API 門禁測試（預設 fail-closed，擋掉 Agent 直接切開關）
# ---------------------------------------------------------------------------


def test_control_endpoints_fail_closed_when_token_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """未設定 SIMULATOR_CONTROL_TOKEN 時，所有 HTTP 開關控制端點回 403，唯讀與試算端點不受影響。"""
    monkeypatch.delenv("SIMULATOR_CONTROL_TOKEN", raising=False)
    monkeypatch.delenv("SIMULATOR_ALLOW_HTTP_CONTROL", raising=False)

    app = create_app()
    client = TestClient(app)

    # 唯讀與 Agent 需要的端點仍正常運作
    assert client.get("/health").status_code == 200
    assert client.get("/grid/state").status_code == 200
    assert client.get("/api/v1/runs/RAIN-002/context").status_code == 200
    assert client.get("/api/v1/runs/RAIN-002/waveforms/WAVE-02").status_code == 200
    assert client.post("/plans/evaluate", json={"fault_asset_id": "S1"}).status_code == 200

    # 開關操作／指令／查詢端點全面拒絕（403）
    r_op = client.post("/switches/SW_TIE/operate", json={"closed": True, "approved": True})
    r_cmd = client.post("/api/v1/commands", json=CMD_SW01_OPEN)
    r_qry = client.post(
        "/api/v1/queries",
        json={"run_id": "RAIN-002", "execution_id": "X-PERSIST", "command_id": "CMD-P-01"},
    )
    assert r_op.status_code == 403
    assert r_cmd.status_code == 403
    assert r_qry.status_code == 403
    assert client.get("/grid/state").json()["switch_states"]["SW_TIE"] is False


def test_control_endpoints_enforce_bearer_token_and_disable_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """設定 SIMULATOR_CONTROL_TOKEN 後驗證 Bearer 憑證；SIMULATOR_ALLOW_HTTP_CONTROL=false 強制關閉。"""
    monkeypatch.setenv("SIMULATOR_CONTROL_TOKEN", "backend-only-secret-xyz")
    monkeypatch.setenv("SIMULATOR_ALLOW_HTTP_CONTROL", "true")

    app = create_app()
    client = TestClient(app)

    # 缺 Header -> 401 + WWW-Authenticate
    r_missing = client.post("/switches/SW_TIE/operate", json={"closed": True, "approved": True})
    assert r_missing.status_code == 401
    assert r_missing.headers.get("WWW-Authenticate") == "Bearer"

    # 格式錯誤 -> 401
    r_malformed = client.post(
        "/api/v1/commands",
        json=CMD_SW01_OPEN,
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
    )
    assert r_malformed.status_code == 401

    # 錯誤密鑰 -> 403
    r_wrong = client.post(
        "/api/v1/commands",
        json=CMD_SW01_OPEN,
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert r_wrong.status_code == 403
    assert client.get("/grid/state").json()["switch_states"]["SW_F1_CB"] is True

    # 正確密鑰 -> 200
    good_headers = {"Authorization": "Bearer backend-only-secret-xyz"}
    r_ok = client.post("/api/v1/commands", json=CMD_SW01_OPEN, headers=good_headers)
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "SUCCEEDED"

    r_q_ok = client.post(
        "/api/v1/queries",
        json={"run_id": "RAIN-002", "execution_id": "X-PERSIST", "command_id": "CMD-P-01"},
        headers=good_headers,
    )
    assert r_q_ok.status_code == 200

    # 關閉 HTTP 控制開關後，即使攜帶正確密鑰亦一律回 403
    monkeypatch.setenv("SIMULATOR_ALLOW_HTTP_CONTROL", "false")
    app_disabled = create_app()
    client_disabled = TestClient(app_disabled)
    r_disabled_op = client_disabled.post(
        "/switches/SW_TIE/operate",
        json={"closed": True, "approved": True},
        headers=good_headers,
    )
    r_disabled_cmd = client_disabled.post("/api/v1/commands", json=CMD_SW01_OPEN, headers=good_headers)
    assert r_disabled_op.status_code == 403
    assert r_disabled_cmd.status_code == 403


def test_invalid_allow_http_control_env_raises_value_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIMULATOR_ALLOW_HTTP_CONTROL", "maybe")
    with pytest.raises(ValueError, match="SIMULATOR_ALLOW_HTTP_CONTROL"):
        create_app()


# ---------------------------------------------------------------------------
# 2. OpenDSS 單一常駐專用執行緒隔離測試
# ---------------------------------------------------------------------------


def test_opendss_runtime_pins_all_calls_to_single_worker_thread_and_supports_reentrancy() -> None:
    """從多條執行緒呼叫 OpenDSS，全部必須落在同一條永不銷毀的專用執行緒，且巢狀呼叫不死鎖。"""
    caller_main_ident = threading.get_ident()
    observed_idents: set[int] = set()

    def _probe() -> int:
        assert is_on_opendss_thread() is True
        # 驗證同執行緒重入不死鎖
        nested_ident = run_on_opendss_thread(threading.get_ident)
        assert nested_ident == threading.get_ident()
        return nested_ident

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(run_on_opendss_thread, _probe) for _ in range(16)]
        for fut in futures:
            observed_idents.add(fut.result())

    assert len(observed_idents) == 1
    worker_ident = next(iter(observed_idents))
    assert worker_ident != caller_main_ident
    assert worker_ident == get_opendss_thread_ident()


def test_concurrent_six_section_api_and_ieee13_share_single_opendss_thread_safely() -> None:
    """併發交錯執行六區段 API 試算與 IEEE 13-Bus 潮流，零崩潰且不汙染彼此狀態。"""
    app = create_app(control_token="concurrent-token")
    ieee = IEEE13Grid()

    def _run_api_trial(idx: int) -> bool:
        with TestClient(app) as client:
            resp = client.post("/plans/evaluate", json={"fault_asset_id": "S1"})
            assert resp.status_code == 200
            return bool(resp.json()["is_safe"]) and bool(resp.json()["state_restored"])

    def _run_ieee_solve(_: int) -> bool:
        snap = ieee.solve_and_measure()
        return snap.converged

    with ThreadPoolExecutor(max_workers=4) as pool:
        api_futs = [pool.submit(_run_api_trial, i) for i in range(6)]
        ieee_futs = [pool.submit(_run_ieee_solve, i) for i in range(4)]
        assert all(f.result() for f in api_futs)
        assert all(f.result() for f in ieee_futs)

    # 基準開關狀態必須維持乾淨
    with TestClient(app) as client:
        state = client.get("/grid/state").json()
        assert state["switch_states"]["SW_TIE"] is False
        assert state["switch_states"]["SW_F1_CB"] is True


# ---------------------------------------------------------------------------
# 3. 選填本機原子狀態持久化測試（SIMULATOR_STATE_FILE）
# ---------------------------------------------------------------------------


def test_state_persistence_survives_restart_for_switches_commands_trials_and_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """啟用 SIMULATOR_STATE_FILE 後，模擬器重啟必須完整保留開關、版本、指令防重、試算防重與驗證紀錄。"""
    state_file = tmp_path / "persisted" / "simulator_state.json"
    monkeypatch.setenv("SIMULATOR_CONTROL_TOKEN", "persist-secret")
    monkeypatch.setenv("SIMULATOR_STATE_FILE", str(state_file))
    headers = {"Authorization": "Bearer persist-secret"}

    # 第一次啟動：執行試算 + 兩步 v0.2 指令 + 一步舊版開關操作
    app1 = create_app()
    with TestClient(app1, headers=headers) as c1:
        trial_req = {
            "run_id": "RAIN-002",
            "incident_id": "INC-02",
            "request_id": "REQ-PERSIST-1",
            "state_version": 11,
            "excluded_devices": [],
            "evidence": [
                {
                    "source_id": "sim-01",
                    "event_id": "EV-LOW-W",
                    "checked_at": "2027-01-04T02:30:03Z",
                    "measurements": {"water_m": 0.35},
                }
            ],
        }
        t1 = c1.post("/api/v1/trials", json=trial_req)
        assert t1.status_code == 200
        trial_body = t1.json()

        r1 = c1.post("/api/v1/commands", json=CMD_SW01_OPEN)
        assert r1.status_code == 200
        reply1 = r1.json()

        r2 = c1.post("/api/v1/commands", json=CMD_SW02_CLOSED)
        assert r2.status_code == 200

        r3 = c1.post(
            "/switches/SW_S1_S2/operate",
            json={"closed": False, "approved": True, "operator_note": "重啟持久化測試"},
        )
        assert r3.status_code == 200
        version_before_restart = app1.state.v02_adapter.state_version
        assert version_before_restart == 14

    assert state_file.exists()

    # 模擬容器重啟：建立全新的 FastAPI 實例，從同一狀態檔還原
    app2 = create_app()
    with TestClient(app2, headers=headers) as c2:
        # 1. 開關狀態與 state_version 保留
        state = c2.get("/grid/state").json()
        assert state["switch_states"]["SW_F1_CB"] is False
        assert state["switch_states"]["SW_S1_S2"] is False
        assert state["switch_states"]["SW_TIE"] is True
        assert app2.state.v02_adapter.state_version == version_before_restart

        # 2. 重送原 command_id 不重做、不遞增版本，異內容回 409
        r1_replay = c2.post("/api/v1/commands", json=CMD_SW01_OPEN)
        assert r1_replay.status_code == 200
        assert r1_replay.json() == reply1
        assert app2.state.v02_adapter.state_version == version_before_restart

        r1_conflict = c2.post("/api/v1/commands", json={**CMD_SW01_OPEN, "target": "CLOSED"})
        assert r1_conflict.status_code == 409

        # 3. 查詢原指令與重啟後的 /verification 仍可用
        q1 = c2.post(
            "/api/v1/queries",
            json={"run_id": "RAIN-002", "execution_id": "X-PERSIST", "command_id": "CMD-P-01"},
        )
        assert q1.status_code == 200
        assert q1.json() == reply1

        ver = c2.get("/api/v1/runs/RAIN-002/executions/X-PERSIST/verification")
        assert ver.status_code == 200
        assert ver.json()["switches"]["SW-01"] == "OPEN"
        assert ver.json()["switches"]["SW-02"] == "CLOSED"

        # 4. 原試算防重快取保留（優先於版本比對）
        t1_replay = c2.post("/api/v1/trials", json=trial_req)
        assert t1_replay.status_code == 200
        assert t1_replay.json() == trial_body


def test_corrupted_state_file_fails_fast_on_startup(tmp_path: Path) -> None:
    bad_file = tmp_path / "corrupt.json"
    bad_file.write_text("{not-valid-json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="無法解析模擬器狀態檔"):
        create_app(state_file=bad_file)

    wrong_site = tmp_path / "wrong_site.json"
    wrong_site.write_text(
        json.dumps({"schema_version": 1, "site_id": "OTHER_SITE", "grid_snapshot": {}, "v02_state": {}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="site_id 不符"):
        create_app(state_file=wrong_site)

    # B4：缺少 v02_state 或開關集合不完整必須阻斷啟動，不可靜默補預設值
    missing_v02 = tmp_path / "missing_v02.json"
    missing_v02.write_text(
        json.dumps({"schema_version": 1, "site_id": "SITE_SIX_SECTION_11KV", "grid_snapshot": {}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="v02_state"):
        create_app(state_file=missing_v02)

    incomplete_switches = tmp_path / "incomplete_switches.json"
    incomplete_switches.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "site_id": "SITE_SIX_SECTION_11KV",
                "grid_snapshot": {
                    "site_id": "SITE_SIX_SECTION_11KV",
                    "switch_states": {"SW_F1_CB": False},
                    "active_faults": [],
                    "load_scale": 1.0,
                    "rated_current_overrides": {},
                },
                "v02_state": {
                    "state_version": 12,
                    "command_cache": {},
                    "trial_cache": [],
                    "execution_last_completed": [],
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="開關集合不完整"):
        create_app(state_file=incomplete_switches)


def test_round5_blocker_regressions_get_dss_guard_exclusive_lock_blank_bool_and_ieee13_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex Round 5 回歸測試：禁止主執行緒呼叫 get_dss()、單一寫入者鎖、空白布林拒收、雙 IEEE13 隔離與寫檔失敗回滾。"""
    from src.opendss_runtime import get_dss

    # B2：專用執行緒以外呼叫 get_dss() 立即報錯
    with pytest.raises(RuntimeError, match="專用 OpenDSS 執行緒以外"):
        get_dss()

    # W1：空白 SIMULATOR_ALLOW_HTTP_CONTROL 不可靜默退回 True
    monkeypatch.setenv("SIMULATOR_ALLOW_HTTP_CONTROL", "   ")
    with pytest.raises(ValueError, match="不可為空白"):
        create_app()
    monkeypatch.delenv("SIMULATOR_ALLOW_HTTP_CONTROL", raising=False)

    # B6：同一狀態檔不可由兩個活躍實例同時持有
    shared_state = tmp_path / "exclusive.json"
    app1 = create_app(control_token="tok-ex", state_file=shared_state)
    with TestClient(app1, headers={"Authorization": "Bearer tok-ex"}) as c1:
        with pytest.raises(RuntimeError, match="獨占鎖定"):
            create_app(control_token="tok-ex", state_file=shared_state)

        # 模擬磁碟寫入失敗時，/switches/{id}/operate 必須完整回滾開關與 state_version
        before_ver = app1.state.v02_adapter.state_version
        orig_save = app1.state.state_store.save
        monkeypatch.setattr(
            app1.state.state_store,
            "save",
            lambda *_: (_ for _ in ()).throw(OSError("disk full")),
        )
        c_err = TestClient(app1, raise_server_exceptions=False, headers={"Authorization": "Bearer tok-ex"})
        r_err = c_err.post("/switches/SW_F1_CB/operate", json={"closed": False, "approved": True})
        assert r_err.status_code == 500
        monkeypatch.setattr(app1.state.state_store, "save", orig_save)
        assert app1.state.v02_adapter.state_version == before_ver
        assert c1.get("/grid/state").json()["switch_states"]["SW_F1_CB"] is True

    # TestClient 結束觸發 lifespan 釋放鎖後，新實例可正常接手同一狀態檔
    app2 = create_app(control_token="tok-ex", state_file=shared_state)
    with TestClient(app2) as c2:
        assert c2.get("/health").status_code == 200

    # W3：兩個 IEEE13Grid 實例交錯操作不互相覆蓋開關狀態
    ieee_a = IEEE13Grid()
    ieee_b = IEEE13Grid()
    sw_id = ieee_a.get_switch_ids()[0]
    ieee_a.set_switch_state(sw_id, False)
    assert ieee_b.get_switch_states()[sw_id] is True
    assert ieee_a.get_switch_states()[sw_id] is False

