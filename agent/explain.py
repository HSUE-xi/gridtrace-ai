"""A10: Local deterministic Traditional Chinese evidence explanation renderer.

Produces grounded Traditional Chinese explanations strictly from verified
investigation reports, optional model results, and de-identified return reasons.
Uses NO external LLM or network calls (explicitly labeled as local deterministic).
Never alters outcomes/recommendations, never fabricates missing data or
probabilities, never claims trial results mean power is restored, and never
exposes credentials or reviewer identity.
"""
import re

VALID_OUTCOMES = frozenset({"REVIEW", "NO_FEASIBLE_PLAN", "MANUAL"})
ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _fmt_measurements(measurements):
    parts = [f"{k}={v}" for k, v in sorted(measurements.items())]
    return "、".join(parts) if parts else "無量測欄位"


def _fmt_steps(steps):
    if not steps:
        return "無"
    return " -> ".join(f"{s['device_id']} 設為 {s['target']}" for s in steps)


def _model_matches_case(model_result, draft, events=None):
    """Verify model_result belongs to this draft's run, incident, source, event, and waveform."""
    if not isinstance(draft, dict) or not draft.get("evidence"):
        return False
    run_id = model_result.get("run_id")
    incident_id = model_result.get("incident_id")
    source_id = model_result.get("source_id")
    event_id = model_result.get("event_id")
    if run_id != draft.get("run_id") or incident_id != draft.get("incident_id"):
        return False
    evidence_keys = {(ev.get("source_id"), ev.get("event_id")) for ev in draft["evidence"]}
    if (source_id, event_id) not in evidence_keys:
        return False
    wf_ref = model_result.get("waveform_ref")
    if model_result.get("probabilities") is not None:
        if not isinstance(wf_ref, str) or wf_ref in (".", "..") or not ID_RE.fullmatch(wf_ref):
            return False
    if events is not None:
        if not isinstance(events, list):
            return False
        matched = [
            e for e in events
            if isinstance(e, dict)
            and e.get("run_id") == run_id
            and e.get("incident_id") == incident_id
            and e.get("source_id") == source_id
            and e.get("event_id") == event_id
        ]
        if len(matched) != 1:
            return False
        if matched[0].get("waveform_ref") != wf_ref:
            return False
    return True


def build_explanation(
    report,
    *,
    model_result=None,
    return_reason=None,
    previous_version=None,
    events=None,
):
    """Build a structured + Traditional Chinese explanation without calling any external model."""
    if not isinstance(report, dict):
        raise ValueError("查證報告格式無效")
    outcome = report.get("outcome")
    if not isinstance(outcome, str) or outcome not in VALID_OUTCOMES:
        raise ValueError("查證報告狀態無效")
    summary = report.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("查證報告缺少摘要")

    draft = report.get("draft")
    if outcome == "MANUAL" and draft is not None:
        raise ValueError("MANUAL 報告不得含草稿")
    if outcome in ("REVIEW", "NO_FEASIBLE_PLAN") and not isinstance(draft, dict):
        raise ValueError("送審報告缺少草稿")

    rec_id = draft.get("recommended_id") if isinstance(draft, dict) else None
    if outcome == "REVIEW" and rec_id is None:
        raise ValueError("REVIEW 報告缺少既定推薦方案")
    if outcome == "NO_FEASIBLE_PLAN" and rec_id is not None:
        raise ValueError("NO_FEASIBLE_PLAN 報告不得含推薦方案")

    lines = [
        "【GridTrace AI 查證與證據說明】",
        "說明產生方式：本機確定性規則（未接外部模型）。",
        "限制與聲明：試算不代表已復電；本說明僅供值班人員審核參考，系統不執行核准或設備操作，且不得改選既定推薦結果。",
    ]

    # 1. Conclusion & fixed recommendation
    if outcome == "REVIEW":
        lines.append(f"查證結論：建議送審（REVIEW）；既定推薦方案：{rec_id}。")
    elif outcome == "NO_FEASIBLE_PLAN":
        lines.append("查證結論：無合格復電方案（NO_FEASIBLE_PLAN）；既定推薦方案：無，交值班人員處理。")
    else:
        lines.append("查證結論：轉人工確認（MANUAL），未產生可送審草稿；既定推薦方案：無，交值班人員處理。")
    lines.append(f"摘要：{summary.strip()}")

    # 2. Optional de-identified return explanation
    if return_reason is not None:
        if not isinstance(return_reason, str) or not return_reason.strip():
            raise ValueError("退回理由格式無效")
        ver_text = (
            f"第 {previous_version} 版"
            if type(previous_version) is int and previous_version >= 1
            else "前版"
        )
        lines.append(f"退回重算說明：依據{ver_text}去識別退回理由「{return_reason.strip()}」重新查證。")

    # 3. Environment & history evidence
    env = report.get("environment")
    lines.append("【環境與歷史證據】")
    if isinstance(env, dict):
        lines.append(
            f"- 查證時間：{env.get('observed_at', '未提供')}；"
            f"雨量：{env.get('rain_mm_h', '未提供')} mm/h；"
            f"水位：{env.get('water_m', '未提供')} m；"
            f"供電餘裕：{env.get('spare_capacity_kw', '未提供')} kW；"
            f"轉供需求：{env.get('required_kw', '未提供')} kW。"
        )
        h_count = env.get("history_count", 0)
        h_scope = env.get("history_scope", "同批次 MT-01 事故前事件，僅供參考")
        if h_count == 0:
            lines.append(f"- 歷史紀錄：0 筆（範圍：{h_scope}；無事故前紀錄，不作推測）。")
        else:
            lines.append(f"- 歷史紀錄：{h_count} 筆（範圍：{h_scope}）。")
    else:
        lines.append("- 環境查證資料未完整取得，缺資料不作推測。")

    # 4. Incident event evidence
    lines.append("【事故事件證據】")
    if isinstance(draft, dict) and draft.get("evidence"):
        lines.append(
            f"- 批次／事故／快照版本：{draft['run_id']} / {draft['incident_id']} / v{draft['state_version']}"
        )
        for ev in draft["evidence"]:
            lines.append(
                f"- 來源 {ev['source_id']} 事件 {ev['event_id']}（查證時間 {ev['checked_at']}）："
                f"{_fmt_measurements(ev['measurements'])}"
            )
    else:
        lines.append("- 無可引用之草稿事件證據，缺資料不作推測。")

    # 5. Optional waveform model classification
    if model_result is not None:
        if not isinstance(model_result, dict):
            raise ValueError("模型結果格式無效")
        lines.append("【波形模型診斷】")
        cause = model_result.get("cause", "UNKNOWN")
        if not isinstance(cause, str):
            raise ValueError("模型判因格式無效")
        if not _model_matches_case(model_result, draft, events=events):
            lines.append(
                "- 模型結果與本案批次、事故、來源、事件或波形關聯不符，不引用未核對判因，保留 UNKNOWN（不捏造機率）。"
            )
        else:
            src = model_result.get("source_id") or "未提供"
            ev_id = model_result.get("event_id") or "未提供"
            wf_ref = model_result.get("waveform_ref") or "無波形"
            probs = model_result.get("probabilities")
            conf = model_result.get("confidence")
            m_reason = model_result.get("reason") or ""
            if probs is None or conf is None:
                lines.append(
                    f"- 來源 {src} 事件 {ev_id}（波形 {wf_ref}）：判因 {cause}（未取得有效機率，不捏造機率）。"
                )
            else:
                m_ver = model_result.get("model_version") or "未知版本"
                lines.append(
                    f"- 來源 {src} 事件 {ev_id}（波形 {wf_ref}，模型 {m_ver}）："
                    f"判因 {cause}，最高信心值 {conf:.2f}。"
                )
            if m_reason:
                lines.append(f"- 模型備註：{m_reason}")
        lines.append("- 註：淹水排除由獨立水位規則（>= 0.80 m）判斷，非波形模型判定。")

    # 6. Candidate plans & exclusion reasons
    lines.append("【候選方案與排除理由】")
    if isinstance(draft, dict) and draft.get("plans"):
        for plan in draft["plans"]:
            pid = plan["plan_id"]
            if plan["passed"]:
                mark = "【既定推薦】" if pid == rec_id else "【合格備選】"
                chk = plan.get("check")
                chk_text = (
                    f"{chk['device_id']} 預期電壓 {chk['min_voltage_v']}～{chk['max_voltage_v']} V"
                    if isinstance(chk, dict)
                    else "無檢核點"
                )
                lines.append(
                    f"- {pid} {mark}：通過試算（非已復電）；重要設施 {plan['critical_sites']} 處、"
                    f"預計復電 {plan['restored_users']} 戶、峰值負載 {plan['peak_load_pct']}%；"
                    f"建議步驟：{_fmt_steps(plan['steps'])}；檢核條件：{chk_text}；理由：{plan['reason']}"
                )
            else:
                lines.append(f"- {pid}【已排除】：未通過試算，無操作步驟與檢核條件；排除理由：{plan['reason']}")
    else:
        lines.append("- 無候選方案。")

    text = "\n".join(lines)
    return {
        "mode": "LOCAL_DETERMINISTIC",
        "external_model_used": False,
        "outcome": outcome,
        "recommended_id": rec_id,
        "text": text,
    }


def render_explanation(
    report,
    *,
    model_result=None,
    return_reason=None,
    previous_version=None,
    events=None,
):
    """Return the Traditional Chinese explanation text."""
    return build_explanation(
        report,
        model_result=model_result,
        return_reason=return_reason,
        previous_version=previous_version,
        events=events,
    )["text"]
