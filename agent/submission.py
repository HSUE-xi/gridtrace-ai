"""A08: Explicit draft-only submission entrypoint for the local Phase 3/4 backend.

Keeps A04 agent_session strictly read-only. This module adds a separate
agent_draft_session scoped exclusively to verified agent reads and
POST /api/v1/runs/{run_id}/incidents/{incident_id}/drafts.
No approval, execution, or blind write retries are ever performed.
"""
import re
from contextlib import contextmanager
from math import isfinite

import httpx

from .backend import BackendError, _request
from .network import resolve_base_url

ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
PATH_RE = re.compile(r"^/api/v1(?:/[A-Za-z0-9_.-]{1,80})+$")
SUBMISSION_KEYS = frozenset({
    "schema_version",
    "source_id",
    "run_id",
    "incident_id",
    "submission_id",
    "state_version",
    "evidence",
    "ranking_version",
    "recommended_id",
    "plans",
})
REVIEW_KEYS = SUBMISSION_KEYS | frozenset({"draft_id", "version", "status"})
REVIEW_STATUSES = frozenset({
    "PENDING_REVIEW",
    "SUPERSEDED",
    "EXPIRED",
    "NO_FEASIBLE_PLAN",
    "STANDBY",
    "RETURNED",
})
RECOMMENDED_REPLAY_STATUSES = frozenset({
    "PENDING_REVIEW",
    "SUPERSEDED",
    "EXPIRED",
    "STANDBY",
    "RETURNED",
})


def _valid_id(value, label="識別碼"):
    if not isinstance(value, str) or value in (".", "..") or not ID_RE.fullmatch(value):
        raise BackendError(f"草稿{label}無效")
    return value


def validate_submission(draft_body):
    """Validate a Phase 3 Submission payload before POSTing to the backend."""
    if not isinstance(draft_body, dict) or draft_body.keys() != SUBMISSION_KEYS:
        raise BackendError("草稿欄位與契約不符")
    if draft_body["schema_version"] != "1.0" or draft_body["ranking_version"] != "v1":
        raise BackendError("草稿版本或排序版本不符")
    run_id = _valid_id(draft_body["run_id"], "批次編號")
    incident_id = _valid_id(draft_body["incident_id"], "事故編號")
    _valid_id(draft_body["submission_id"], "送審防重編號")
    _valid_id(draft_body["source_id"], "來源編號")
    if type(draft_body["state_version"]) is not int or draft_body["state_version"] < 0:
        raise BackendError("草稿快照版本無效")
    evidence = draft_body["evidence"]
    plans = draft_body["plans"]
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 256:
        raise BackendError("草稿證據清單無效")
    if not isinstance(plans, list) or not 1 <= len(plans) <= 64:
        raise BackendError("草稿方案清單無效")
    rec = draft_body["recommended_id"]
    if rec is not None:
        _valid_id(rec, "推薦方案編號")
        if not any(isinstance(p, dict) and p.get("plan_id") == rec and p.get("passed") is True
                   for p in plans):
            raise BackendError("推薦方案不存在或未通過試算")
    return run_id, incident_id


def validate_review(data, draft_body, *, status_code):
    """Validate the backend Review response against the submitted draft."""
    if status_code not in (200, 201):
        raise BackendError("後端草稿回應狀態碼無效", status_code=status_code)
    if not isinstance(data, dict) or data.keys() != REVIEW_KEYS:
        raise BackendError("後端草稿回應欄位與契約不符", status_code=status_code)
    _valid_id(data["draft_id"], "草稿編號")
    if type(data["version"]) is not int or data["version"] < 1:
        raise BackendError("後端草稿版本無效", status_code=status_code)
    status = data["status"]
    if not isinstance(status, str) or status not in REVIEW_STATUSES:
        raise BackendError("後端草稿狀態無效", status_code=status_code)
    for key in SUBMISSION_KEYS:
        if data[key] != draft_body[key]:
            raise BackendError("後端草稿回應內容與提交不符", status_code=status_code)
    has_rec = draft_body["recommended_id"] is not None
    if status_code == 201:
        allowed = {"PENDING_REVIEW"} if has_rec else {"NO_FEASIBLE_PLAN"}
    else:
        allowed = RECOMMENDED_REPLAY_STATUSES if has_rec else {"NO_FEASIBLE_PLAN"}
    if status not in allowed:
        raise BackendError("後端草稿狀態與推薦結果或操作不一致", status_code=status_code)
    return data


class DraftSubmitClient:
    """Verified agent client limited to read-only GETs and draft submission only."""

    def __init__(self, client):
        self._client = client

    def get(self, path, **query):
        if self._client.is_closed:
            raise BackendError("工作階段已關閉")
        if (not isinstance(path, str)
                or not PATH_RE.fullmatch(path)
                or any(part in (".", "..") for part in path.split("/"))):
            raise BackendError("後端查詢路徑無效")
        return _request(self._client, "GET", path, params=query)

    def submit_draft(self, draft_body):
        """Submit a validated draft once via POST .../drafts. Never retries blindly."""
        if self._client.is_closed:
            raise BackendError("工作階段已關閉")
        run_id, incident_id = validate_submission(draft_body)
        path = f"/api/v1/runs/{run_id}/incidents/{incident_id}/drafts"
        try:
            response = self._client.request("POST", path, json=draft_body)
        except httpx.TimeoutException:
            raise BackendError("後端送審請求逾時，未盲目重送") from None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError):
            raise BackendError("無法完成本機後端送審請求，未盲目重送") from None
        if response.status_code not in (200, 201):
            raise BackendError(
                f"後端回應 HTTP {response.status_code}",
                status_code=response.status_code,
            )
        try:
            data = response.json()
        except (ValueError, RecursionError):
            raise BackendError(
                "後端回應不是有效 JSON",
                status_code=response.status_code,
            ) from None
        review = validate_review(data, draft_body, status_code=response.status_code)
        return {
            "created": response.status_code == 201,
            "idempotent_replay": response.status_code == 200,
            "status_code": response.status_code,
            "review": review,
        }


def submit_report(client, report):
    """Submit an investigation report's draft, keeping MANUAL strictly separate."""
    if not isinstance(report, dict) or "outcome" not in report:
        raise BackendError("查證報告格式無效")
    outcome = report["outcome"]
    draft_body = report.get("draft")
    if outcome == "MANUAL":
        if draft_body is not None:
            raise BackendError("MANUAL 結果不得夾帶草稿")
        return {
            "submitted": False,
            "outcome": "MANUAL",
            "status_code": None,
            "created": False,
            "idempotent_replay": False,
            "review": None,
            "summary": report.get("summary", "轉值班人員確認，未提交草稿。"),
        }
    if outcome not in ("REVIEW", "NO_FEASIBLE_PLAN") or draft_body is None:
        raise BackendError("查證結果狀態與草稿不一致")
    if outcome == "REVIEW" and draft_body.get("recommended_id") is None:
        raise BackendError("REVIEW 結果缺少推薦方案")
    if outcome == "NO_FEASIBLE_PLAN" and draft_body.get("recommended_id") is not None:
        raise BackendError("NO_FEASIBLE_PLAN 結果不得含推薦方案")
    result = client.submit_draft(draft_body)
    return {
        "submitted": True,
        "outcome": outcome,
        **result,
    }


@contextmanager
def agent_draft_session(username, password, *, port=8000, timeout=5.0, mode=None):
    """Yield a DraftSubmitClient only for a verified agent service session (local or compose)."""
    base_url = resolve_base_url("backend", mode=mode, port=port, error_cls=BackendError)
    if type(timeout) not in (int, float) or not isfinite(timeout) or timeout <= 0:
        raise BackendError("本機逾時設定無效")
    with httpx.Client(
        base_url=base_url,
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        draft_client = DraftSubmitClient(client)
        login = _request(
            client,
            "POST",
            "/api/v1/auth/login",
            json={"username": username, "password": password},
        )
        token = login.get("access_token")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
            raise BackendError("後端登入憑證格式無效")
        client.headers["Authorization"] = f"Bearer {token}"
        completed = False
        try:
            if login.get("token_type") != "bearer" or login.get("role") != "agent":
                raise BackendError("須使用 Agent 服務帳號")
            identity = draft_client.get("/api/v1/auth/me")
            if identity.get("username") != username or identity.get("role") != "agent":
                raise BackendError("無法確認 Agent 帳號與角色")
            yield draft_client
            completed = True
        finally:
            try:
                _request(client, "POST", "/api/v1/auth/logout", expected=204)
            except BackendError:
                if completed:
                    raise
            finally:
                del client.headers["Authorization"]
