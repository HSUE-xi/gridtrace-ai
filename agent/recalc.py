"""A09: Return-draft inspection and fresh recalculation/resubmission for Phase 3/4.

Only the latest RETURNED draft of the same (run_id, incident_id) is eligible.
Reads de-identified decision (no actor), re-investigates fresh simulator/backend
sources via investigate_sources, blocks stale/unchanged/MANUAL results, and
submits a new version with a new submission_id via A08 submit_report.
Never approves or executes.
"""
import re
from datetime import datetime

from .backend import BackendError
from .main import investigate_sources, read_page, run_path
from .submission import REVIEW_KEYS, submit_report

ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
DECISION_KEYS = frozenset({
    "decision_id",
    "draft_id",
    "version",
    "decision",
    "plan_id",
    "reason",
    "decided_at",
    "status",
})


def _valid_id(value, label="識別碼"):
    if not isinstance(value, str) or value in (".", "..") or not ID_RE.fullmatch(value):
        raise BackendError(f"{label}無效")
    return value


def _validate_decision(data, review):
    """Validate de-identified RETURN decision for the given RETURNED draft."""
    if not isinstance(data, dict):
        raise BackendError("後端決定回應格式無效")
    if "actor" in data:
        raise BackendError("Agent 決定回應不得包含審核人識別")
    if data.keys() != DECISION_KEYS:
        raise BackendError("後端決定回應欄位與契約不符")
    _valid_id(data["decision_id"], "決定編號")
    if data["draft_id"] != review["draft_id"] or data["version"] != review["version"]:
        raise BackendError("決定紀錄與退回草稿版本不符")
    if data["decision"] != "RETURN" or data["status"] != "RETURNED" or data["plan_id"] is not None:
        raise BackendError("該草稿決定非有效退回狀態")
    reason = data["reason"]
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
        raise BackendError("退回理由無效或為空")
    try:
        stamp = datetime.fromisoformat(data["decided_at"])
    except (TypeError, ValueError):
        raise BackendError("決定時間格式無效") from None
    if stamp.tzinfo is None:
        raise BackendError("決定時間須含時區")
    return {
        "decision_id": data["decision_id"],
        "draft_id": data["draft_id"],
        "version": data["version"],
        "decision": "RETURN",
        "plan_id": None,
        "reason": reason.strip(),
        "decided_at": data["decided_at"],
        "status": "RETURNED",
    }


def read_returned_draft(client, *, run_id, incident_id, draft_id):
    """Verify draft_id is the latest RETURNED draft for (run_id, incident_id) and read its return reason."""
    base = run_path(run_id, incident_id)
    draft_id = _valid_id(draft_id, "草稿編號")

    review = client.get(f"/api/v1/drafts/{draft_id}")
    if not isinstance(review, dict) or review.keys() != REVIEW_KEYS:
        raise BackendError("後端草稿回應欄位與契約不符")
    if review["draft_id"] != draft_id:
        raise BackendError("後端草稿編號與查詢不符")
    if review["run_id"] != run_id or review["incident_id"] != incident_id:
        raise BackendError("退回草稿不屬於指定批次或事故")
    if review["status"] != "RETURNED":
        raise BackendError("僅 RETURNED 狀態的草稿可執行退回重算")
    if type(review["version"]) is not int or review["version"] < 1:
        raise BackendError("草稿版本號無效")

    history = read_page(client.get, f"{base}/incidents/{incident_id}/drafts")
    items = history["items"]
    if not items:
        raise BackendError("查無該事故草稿歷史")
    latest = max(items, key=lambda row: row["version"])
    if latest["draft_id"] != draft_id or latest["version"] != review["version"]:
        raise BackendError("非最新版本草稿，禁止以舊版覆蓋重算")

    raw_decision = client.get(f"/api/v1/drafts/{draft_id}/decision")
    decision = _validate_decision(raw_decision, review)
    return review, decision


def recalculate_returned_draft(
    client,
    simulator_get,
    trial,
    *,
    run_id,
    incident_id,
    draft_id,
    section,
    trial_section,
    required_kw,
    now,
):
    """Inspect a latest RETURNED draft, re-investigate fresh sources, and explicitly resubmit a new version.

    Stops without submitting when:
    - Re-investigation yields MANUAL (invalid/expired evidence, drift, timeout, etc.)
    - Fresh draft has the same submission_id or regressed state_version (no new evidence/context/trial)
    """
    previous_draft, decision = read_returned_draft(
        client, run_id=run_id, incident_id=incident_id, draft_id=draft_id
    )

    report = investigate_sources(
        client.get,
        simulator_get,
        trial,
        run_id=run_id,
        incident_id=incident_id,
        section=section,
        trial_section=trial_section,
        required_kw=required_kw,
        now=now,
    )

    if report["outcome"] == "MANUAL" or report["draft"] is None:
        return {
            "submitted": False,
            "outcome": "MANUAL",
            "status_code": None,
            "created": False,
            "idempotent_replay": False,
            "previous_draft": previous_draft,
            "decision": decision,
            "return_reason": decision["reason"],
            "report": report,
            "review": None,
            "summary": report["summary"],
        }

    new_draft = report["draft"]
    if new_draft["state_version"] < previous_draft["state_version"]:
        return {
            "submitted": False,
            "outcome": "MANUAL",
            "status_code": None,
            "created": False,
            "idempotent_replay": False,
            "previous_draft": previous_draft,
            "decision": decision,
            "return_reason": decision["reason"],
            "report": report,
            "review": None,
            "summary": "重算快照版本低於前版，停止重送，交值班人員確認。",
        }

    if new_draft["submission_id"] == previous_draft["submission_id"]:
        return {
            "submitted": False,
            "outcome": "MANUAL",
            "status_code": None,
            "created": False,
            "idempotent_replay": False,
            "previous_draft": previous_draft,
            "decision": decision,
            "return_reason": decision["reason"],
            "report": report,
            "review": None,
            "summary": "退回後快照、證據或試算未更新，無法產生新 submission_id，停止重送並交值班人員確認。",
        }

    # Re-verify latest same-incident draft, RETURNED status, and decision immediately
    # before POST /drafts. Note: without a backend atomic precondition on POST /drafts,
    # a narrow TOCTOU race between this read and POST cannot be eliminated client-side.
    try:
        latest_draft, latest_decision = read_returned_draft(
            client, run_id=run_id, incident_id=incident_id, draft_id=draft_id
        )
    except (BackendError, ValueError, KeyError, TypeError, OSError):
        return {
            "submitted": False,
            "outcome": "MANUAL",
            "status_code": None,
            "created": False,
            "idempotent_replay": False,
            "previous_draft": previous_draft,
            "decision": decision,
            "return_reason": decision["reason"],
            "report": report,
            "review": None,
            "summary": "送審前複驗失敗或草稿已非最新退回版本，停止重送並交值班人員確認。",
        }
    if latest_draft != previous_draft or latest_decision != decision:
        return {
            "submitted": False,
            "outcome": "MANUAL",
            "status_code": None,
            "created": False,
            "idempotent_replay": False,
            "previous_draft": previous_draft,
            "decision": decision,
            "return_reason": decision["reason"],
            "report": report,
            "review": None,
            "summary": "送審前複驗發現退回草稿或決定已變動，停止重送並交值班人員確認。",
        }

    submission = submit_report(client, report)
    new_review = submission["review"]
    if (new_review["draft_id"] == previous_draft["draft_id"]
            or new_review["version"] <= previous_draft["version"]):
        raise BackendError("重送後端回傳版本未遞增，無法確認新版草稿")

    return {
        **submission,
        "previous_draft": previous_draft,
        "decision": decision,
        "return_reason": decision["reason"],
        "report": report,
        "summary": report["summary"],
    }
