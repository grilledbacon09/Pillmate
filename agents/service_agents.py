"""기능별 전용 에이전트: 응급 대응 / 복용 스케줄 / 주변 약국 / 특정 약 복용·상호작용 확인.

모든 핸들러는 (message, reasoning_trace_dict, state_patch)를 담은 ServiceResult를 반환합니다.
- reasoning_trace에는 실제로 실행한 단계만 기록합니다 (실행하지 않은 단계는 status=skipped).
- 검색되지 않은 약국·약물 정보는 생성하지 않습니다.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from agents.reasoning_trace import ReasoningTraceCollector
from agents.service_router import (
    EmergencySignal,
    RouteDecision,
    ServiceIntent,
    detect_emergency,
    extract_age,
    find_drug_mentions,
    says_no_conditions,
    says_no_meds,
    split_current_and_target,
)


def _josa(word: str, pair: str) -> str:
    """받침 여부에 따라 조사 선택: pair='과와' | '을를' | '은는' | '이가'."""
    if not word:
        return word
    ch = word[-1]
    has_final = "가" <= ch <= "힣" and (ord(ch) - 0xAC00) % 28 != 0
    return word + (pair[0] if has_final else pair[1])


def _sentence_with(text: str, keywords: str, limit: int = 170) -> Optional[str]:
    for sent in re.split(r"(?<=[.다])\s+", text or ""):
        if re.search(keywords, sent):
            sent = sent.strip()
            return sent if len(sent) <= limit else sent[: limit - 1] + "…"
    return None


def _window(text: str, keywords: str, width: int = 120) -> str:
    """긴 문장은 앞에서 자르지 않고 찾은 단어 주변을 보여줌 (목록 끝에 있는 '와파린'이 잘려 나가지 않게)"""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= width:
        return text
    m = re.search(keywords, text)
    lo = 0 if not m else max(0, min(m.start() - width // 3, len(text) - width))
    return ("…" if lo else "") + text[lo: lo + width].strip() + ("…" if lo + width < len(text) else "")


_TABLE_HEAD_RE = re.compile(r"^[^.:*]{1,30}?\s*\*\s*[^.:*]{1,15}:\s*")
_TABLE_MARK_RE = re.compile(r"\s*\*\s*[^.:*]{1,15}:\s*")


def _tidy(text: str) -> str:
    """그래프 근거 문장 정리: 표를 펼친 '와파린 * 임상적 영향: ' 머리·칸 표시와 앞 번호 제거"""
    t = re.sub(r"\s+", " ", text or "").strip()
    t = _TABLE_MARK_RE.sub(" ", _TABLE_HEAD_RE.sub("", t))
    return re.sub(r"^(?:[-·•]|\(?\d{1,2}\)|[①-⑳])\s*", "", t).strip()


@dataclass
class ServiceResult:
    message: str
    reasoning_trace: Optional[Dict[str, Any]] = None
    state: Dict[str, Any] = field(default_factory=dict)
    phase: str = "follow_up"  # ConversationPhase value
    data_sources: Optional[Dict[str, Any]] = None


def _router_step(trace: ReasoningTraceCollector, route: RouteDecision, text: str) -> None:
    trace.add_step(
        step_id="query_agent",
        agent="Query Agent (Intent Router)",
        status="success",
        summary=f"의도 분류: {route.intent.value} — {route.reason}",
        input_summary={"message": text[:200]},
        decision=route.to_dict(),
        data_sources=["rule_based_router"],
    )


def _profile_step(trace: ReasoningTraceCollector, profile: Dict[str, Any], used_for: str) -> None:
    trace.add_step(
        step_id="profile_context",
        agent="Profile Context",
        status="success",
        summary=f"사용자 프로필/대화 누적 정보 반영 ({used_for})",
        input_summary={k: v for k, v in profile.items() if v not in (None, [], "")},
        decision={"fields_available": [k for k, v in profile.items() if v not in (None, [], "")]},
        data_sources=["app.user_profiles", "session_state"],
    )


# ===========================================================================
# 1. 응급 위험 대응
# ===========================================================================

_LEVEL_ACTION = {
    "critical": ("즉시 119에 연락", "지금 바로 **119에 전화**하세요. 응급의료진의 지시에 따라 주세요."),
    "urgent": ("즉시 응급실 방문", "가능한 빨리 **응급실**을 방문하시고, 증상이 심해지거나 의식이 흐려지면 **119**에 연락하세요."),
    "caution": ("의료기관 방문", "오늘 중 의료기관에서 진료를 받아 보세요."),
}

_CHEST_EXTRA = (
    "소화가 안 되는 것처럼 느껴져도 심장 문제(협심증·심근경색)가 체한 듯한 느낌으로 나타나는 경우가 있습니다."
)


def _emergency_actions(level: str, signals: List[str]) -> List[str]:
    steps: List[str] = []
    if level == "critical":
        steps.append("지금 바로 119에 전화하세요.")
    elif level == "urgent":
        steps.append("가능한 빨리 응급실로 가세요. 증상이 계속되거나 심해지면 119에 연락하세요.")
    else:
        steps.append("오늘 중 의료기관 진료를 받으세요.")
    if any("가슴" in s or "호흡" in s or "실신" in s for s in signals):
        steps.append("움직임을 멈추고 편한 자세로 안정을 취하세요. 직접 운전해서 병원에 가지 마세요.")
    steps.append("주변 사람에게 알리고, 증상이 시작된 시각을 기억해 두세요.")
    return steps


def handle_emergency(text: str, route: RouteDecision, user_input) -> ServiceResult:
    sig = route.emergency
    trace = ReasoningTraceCollector()
    _router_step(trace, route, text)
    level_label, _ = _LEVEL_ACTION.get(sig.level, _LEVEL_ACTION["caution"])
    trace.add_step(
        step_id="safety_agent",
        agent="Safety Guard (Red Flag)",
        status="warning",
        summary=f"응급 위험 감지 → 위험 등급 {sig.level}, 대응: {level_label}",
        input_summary={"message": text[:200]},
        decision={"has_red_flag": True, "level": sig.level, "matched_signals": sig.signals,
                  "action": level_label, "drug_recommendation": "blocked"},
        evidence=[{"type": "red_flag_rule", "signal": s, "reason": r} for s, r in zip(sig.signals, sig.reasons)],
        data_sources=["rule_based_red_flag"],
    )
    trace.add_skipped_pipeline_tail("retrieval_agent")
    trace.add_step(
        step_id="generator", agent="Generator", status="success",
        summary="응급 대응 템플릿(위험 증상·차단 이유·대응 안내) 생성",
        decision={"template": "emergency_v2"},
    )

    requested = _requested_drug_phrase(text)
    lines = ["⚠️ **응급 위험 신호가 감지되었습니다**", ""]
    lines.append(f"**감지된 위험 증상**: {', '.join(sig.signals)}")
    lines.append("")
    lines.append("**판단 이유**")
    for r in sig.reasons:
        lines.append(f"- {r}")
    if any("가슴" in s for s in sig.signals):
        lines.append(f"- {_CHEST_EXTRA}")
    lines.append("")
    lines.append("**약 추천을 제한한 이유**")
    lines.append(
        f"- {requested + ' 등 ' if requested else ''}일반의약품을 먹으면 증상이 일시적으로 가려져 "
        "필요한 진료가 늦어질 수 있습니다. 현재 상황에서는 약 복용보다 즉각적인 응급진료가 우선입니다."
    )
    lines.append("")
    lines.append(f"**지금 하실 일 ({level_label})**")
    for i, step in enumerate(_emergency_actions(sig.level, sig.signals), 1):
        lines.append(f"{i}. {step}")

    state = {"emergency": {"signals": sig.signals, "reasons": sig.reasons, "level": sig.level, "followups": 0},
             "active_service": None}
    return ServiceResult("\n".join(lines), trace.finalize(pipeline_status="emergency_stop").to_dict(), state, phase="emergency")


def _requested_drug_phrase(text: str) -> str:
    m = re.search(r"(소화제|진통제|두통약|감기약|해열제|위장약|수면제|안정제|[가-힣]{2,8}약)", text)
    return m.group(1) if m else ""


def is_drug_request(text: str) -> bool:
    return bool(re.search(r"(약|추천|먹을\s*수|먹어도|이름|복용|소화제|진통제|처방)", text))


def handle_emergency_followup(text: str, emergency_state: Dict[str, Any], route: RouteDecision) -> ServiceResult:
    """응급 판단 이후 후속 질문: 차단 정책은 유지, 답변은 질문 맥락에 맞게."""
    signals = emergency_state.get("signals") or ["앞서 말씀하신 위험 증상"]
    level = emergency_state.get("level", "urgent")
    n = int(emergency_state.get("followups", 0)) + 1
    sym = "·".join(s.replace(" 통증·압박감", " 통증") for s in signals)
    call = "즉시 119에 연락하시기 바랍니다." if level == "critical" else "지금 바로 응급실로 가시고, 악화되면 119에 연락하세요."

    trace = ReasoningTraceCollector()
    _router_step(trace, route, text)
    kind = "drug_request"
    if re.search(r"(시간이?\s*없|바빠|못\s*가|갈\s*수\s*없|나중에)", text):
        kind = "time_constraint"
    if re.search(r"(괜찮아|나아|좋아졌|멈췄|사라졌|가라앉)", text):
        kind = "symptom_improved"
    if re.search(r"(왜|이유|근거)", text):
        kind = "why"
    if not is_drug_request(text) and kind == "drug_request":
        kind = "general"

    trace.add_step(
        step_id="safety_agent", agent="Safety Guard (Sticky Emergency Policy)", status="warning",
        summary=f"이전 턴 응급 판단 유지 — 후속 질의 유형: {kind}",
        input_summary={"message": text[:200], "previous_signals": signals},
        decision={"policy": "keep_blocking_drug_recommendation", "followup_type": kind, "followup_count": n},
        data_sources=["session_state.emergency"],
    )
    trace.add_skipped_pipeline_tail("retrieval_agent")

    parts: List[str] = []
    if kind == "time_constraint":
        parts.append(
            f"앞서 말씀하신 {sym} 증상은 응급상황일 가능성이 있으므로, 소화제 등으로 버티며 진료를 미루는 것은 위험합니다. "
            "심장 응급질환은 치료가 늦어질수록 손상이 커질 수 있어, 시간을 아끼시려면 오히려 지금 바로 도움을 요청하시는 것이 가장 빠른 방법입니다."
        )
        parts.append(f"→ {call} 119 상담원이 이동 방법과 가까운 응급실도 안내해 드립니다.")
    elif kind == "symptom_improved":
        parts.append(
            f"증상이 줄어들었더라도 {sym} 증상은 잠시 가라앉았다가 다시 나타날 수 있어 의료진의 확인이 필요합니다."
        )
        parts.append("→ 오늘 안에 응급실이나 의료기관에서 심전도 등 검사를 받아 보세요. 다시 아프거나 숨이 차면 즉시 119에 연락하세요.")
    elif kind == "why":
        parts.append(f"{sym} 증상이 함께 나타나면 심근경색 같은 응급질환일 가능성이 있어, 시스템이 일반 약 추천 경로를 차단했습니다.")
        parts.append("약으로 증상이 가려지면 진단과 치료가 늦어질 수 있기 때문입니다. → " + call)
    elif kind == "drug_request":
        parts.append(
            f"앞서 말씀하신 {sym} 증상은 응급상황일 가능성이 있어, 현재는 소화제를 포함한 어떤 약 이름도 안내해 드릴 수 없습니다. "
            "약 복용으로 진료를 지연하는 것은 위험합니다."
        )
        parts.append("→ " + call)
    else:
        parts.append(f"앞서 말씀하신 {sym} 증상에 대한 응급 판단은 그대로 유지됩니다. → " + call)
    if n >= 2:
        parts.append("(새로운 증상 상담을 원하시면 응급 상황이 해결된 뒤 '새 대화'로 시작해 주세요.)")

    trace.add_step(step_id="generator", agent="Generator", status="success",
                   summary=f"후속 질의 맞춤 응급 안내 생성 ({kind})", decision={"template": f"emergency_followup_{kind}"})
    state = {"emergency": {**emergency_state, "followups": n}}
    return ServiceResult("\n\n".join(parts), trace.finalize(pipeline_status="emergency_stop").to_dict(), state, phase="emergency")


# ===========================================================================
# 2. 복용 스케줄 생성
# ===========================================================================

_NUM = {"한": 1, "두": 2, "세": 3, "네": 4, "1": 1, "2": 2, "3": 3, "4": 4}
_SLOT_ORDER = ["아침", "점심", "저녁", "취침 전"]
_DEFAULT_SLOTS = {1: ["아침"], 2: ["아침", "저녁"], 3: ["아침", "점심", "저녁"], 4: ["아침", "점심", "저녁", "취침 전"]}


def _parse_meal_times(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for meal in ("아침", "점심", "저녁"):
        m = re.search(
            meal + r"\s*(?:식사|밥)?\s*(?:은|는|을|를|시간은|시간)?\s*(?:보통|주로|대개)?\s*(오전|오후)?\s*(\d{1,2})\s*(?:시\s*(반|(\d{1,2})\s*분)?|:(\d{2}))",
            text,
        )
        if not m:
            continue
        ampm, hh = m.group(1), int(m.group(2))
        mm = 30 if m.group(3) == "반" else int(m.group(4) or m.group(5) or 0)
        if ampm == "오후" and hh < 12:
            hh += 12
        elif ampm is None and meal == "저녁" and hh < 12:
            hh += 12
        elif ampm is None and meal == "점심" and hh < 6:
            hh += 12
        if 0 <= hh < 24 and 0 <= mm < 60:
            out[meal] = f"{hh:02d}:{mm:02d}"
    m = re.search(r"(취침|잠자리|자는\s*시간|잠은|자기는|잠드는)[^0-9]{0,8}(오후|밤)?\s*(\d{1,2})\s*(?:시\s*(반)?|:(\d{2}))", text)
    if m:
        hh = int(m.group(3))
        mm = 30 if m.group(4) else int(m.group(5) or 0)
        if hh >= 6 and hh < 12 or m.group(2):
            hh = hh + 12 if hh < 12 else hh
        out["취침 전"] = f"{hh % 24:02d}:{mm:02d}"
    return out


def _parse_drug_segment(seg: str) -> Dict[str, Any]:
    info: Dict[str, Any] = {}
    m = re.search(r"(?:하루|1일|일)\s*(?:에)?\s*(한|두|세|네|[1-4])\s*(?:번|회)", seg)
    if m:
        info["times_per_day"] = _NUM[m.group(1)]
    slots = []
    # 식사시간 표현(아침 8시)은 복용 시간대로 보지 않음
    seg_wo_times = re.sub(r"(아침|점심|저녁)\s*(?:은|는)?\s*(오전|오후)?\s*\d{1,2}\s*(시|:)", "", seg)
    for slot, pat in (("아침", r"아침"), ("점심", r"점심"), ("저녁", r"저녁"), ("취침 전", r"(취침\s*전|자기\s*전|잠들기\s*전|자기전)")):
        if re.search(pat, seg_wo_times):
            slots.append(slot)
    if slots:
        info["slots"] = slots
    cond = None
    if re.search(r"식\s*전|공복|식사\s*전|밥\s*먹기\s*전", seg):
        cond = "식전"
    elif re.search(r"식\s*후|식사\s*후|밥\s*먹고|식사\s*하고", seg):
        cond = "식후"
    elif re.search(r"식간", seg):
        cond = "식간"
    if cond:
        info["condition"] = cond
    if "times_per_day" not in info and slots:
        info["times_per_day"] = len(slots)
    return info


def parse_schedule_message(text: str, lexicon: List[str]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    drugs: Dict[str, Dict[str, Any]] = {}
    mentions = find_drug_mentions(text, lexicon)
    for i, (name, pos) in enumerate(mentions):
        end = mentions[i + 1][1] if i + 1 < len(mentions) else len(text)
        sent_end = re.search(r"[.\n!?]", text[pos:end])
        seg_end = pos + sent_end.start() if sent_end else end
        seg = text[pos:seg_end]
        drugs.setdefault(name, {}).update(_parse_drug_segment(seg))
    return drugs, _parse_meal_times(text)


def _merge_schedule(prev: Dict[str, Any], drugs: Dict[str, Dict[str, Any]], meals: Dict[str, str]) -> Dict[str, Any]:
    state = {"drugs": dict(prev.get("drugs") or {}), "meals": dict(prev.get("meals") or {}), "asked": prev.get("asked", 0)}
    for name, info in drugs.items():
        state["drugs"].setdefault(name, {}).update(info)
    state["meals"].update(meals)
    return state


def _add_minutes(hhmm: str, delta: int) -> str:
    h, m = map(int, hhmm.split(":"))
    t = (h * 60 + m + delta) % (24 * 60)
    return f"{t // 60:02d}:{t % 60:02d}"


def handle_schedule(text: str, route: RouteDecision, session_state: Dict[str, Any], profile_meds: List[str],
                    lexicon: List[str], interaction_checker=None) -> ServiceResult:
    trace = ReasoningTraceCollector()
    _router_step(trace, route, text)
    drugs, meals = parse_schedule_message(text, lexicon)
    sched = _merge_schedule(session_state.get("schedule") or {}, drugs, meals)
    profile_meds = [m for m in profile_meds if m and m != "없음"]
    if not sched["drugs"] and profile_meds:
        for name in profile_meds:
            sched["drugs"].setdefault(name, {})
    trace.add_step(
        step_id="slot_extractor", agent="Schedule Info Extractor", status="success",
        summary=f"약물 {len(sched['drugs'])}개, 식사시간 {len(sched['meals'])}개 확보",
        input_summary={"message": text[:200], "profile_medications": profile_meds},
        decision={"drugs": sched["drugs"], "meal_times": sched["meals"]},
        data_sources=["rule_based_extractor", "session_state.schedule"] + (["app.user_medications"] if profile_meds else []),
    )

    # --- 필수 정보 점검 (스케줄 전용: 증상/알레르기는 묻지 않음) ---
    missing: List[str] = []
    if not sched["drugs"]:
        missing.append("현재 복용 중인 약물명")
    lacking_freq = [n for n, d in sched["drugs"].items() if not d.get("times_per_day")]
    if not sched["drugs"] or lacking_freq:
        who = f" ({', '.join(lacking_freq)})" if sched["drugs"] and lacking_freq else ""
        missing.append(f"처방받은 복용 횟수 및 복용 방법{who} (예: 하루 2번 아침·저녁 식후)")
    needed_meals = set()
    for d in sched["drugs"].values():
        n = d.get("times_per_day")
        for s in d.get("slots") or (_DEFAULT_SLOTS.get(n, []) if n else []):
            needed_meals.add(s)
    if not sched["drugs"] or lacking_freq:
        meal_missing = not sched["meals"]
    else:
        meal_missing = any(s not in sched["meals"] for s in needed_meals)
    if meal_missing:
        lack = [s for s in _SLOT_ORDER if s in needed_meals and s not in sched["meals"]]
        missing.append("평소 식사 시간" + (f" ({', '.join(lack)})" if lack and sched["meals"] else " (예: 아침 8시, 점심 12시, 저녁 7시)")
                       + (" / 취침 시간" if "취침 전" in lack else ""))

    asked = int(sched.get("asked", 0))
    trace.add_step(
        step_id="clarification_agent", agent="Clarification Agent",
        status="success" if not missing else "warning",
        summary="필수 정보 충족 → 스케줄 생성" if not missing else f"부족 정보만 질문: {len(missing)}개",
        decision={"required": ["약물명", "복용 횟수/방법", "식사 시간"], "missing": missing, "ask_count": asked + (1 if missing else 0)},
    )

    if missing:
        sched["asked"] = asked + 1
        head = "복용 스케줄을 구성하기 위해 추가적인 정보가 필요합니다." if asked == 0 else "거의 다 됐어요. 아래 정보만 더 알려주세요."
        known = ""
        if sched["drugs"]:
            known = "\n\n지금까지 확인한 약: " + ", ".join(sched["drugs"].keys())
            if profile_meds and not drugs:
                known += " (건강설정에 등록된 약)"
        if sched["meals"]:
            known += "\n확인한 식사 시간: " + ", ".join(f"{k} {v}" for k, v in sched["meals"].items())
        msg = head + "\n\n" + "\n".join(f"- {m}" for m in missing) + known
        msg += "\n\n※ 처방받은 복용 방법을 그대로 시간표로 옮겨 드리며, 횟수나 용량을 임의로 바꾸지 않습니다."
        trace.add_step(step_id="schedule_builder", agent="Schedule Builder", status="skipped",
                       summary="필수 정보 부족으로 스케줄 생성 보류 (임의 생성 금지)")
        return ServiceResult(msg, trace.finalize(pipeline_status="partial").to_dict(),
                             {"schedule": sched, "active_service": ServiceIntent.SCHEDULE.value}, phase="clarifying")

    # --- 스케줄 생성 ---
    rows: List[Tuple[str, str, str, str]] = []
    notes: List[str] = []
    for name, d in sched["drugs"].items():
        n = d["times_per_day"]
        slots = d.get("slots") or _DEFAULT_SLOTS.get(n, [])
        if not d.get("slots"):
            notes.append(f"{name}: 복용 시간대가 지정되지 않아 1일 {n}회를 {'·'.join(slots)}로 배치했습니다. 처방전/약봉투의 지시와 다르면 알려주세요.")
        if len(slots) != n:
            notes.append(f"{name}: 말씀하신 횟수(1일 {n}회)와 시간대({'·'.join(slots)})가 일치하지 않아 확인이 필요합니다.")
        cond = d.get("condition") or ""
        for s in slots:
            base = sched["meals"].get(s)
            if not base:
                continue
            if s == "취침 전":
                t, label = base, "취침 전"
            elif cond == "식전":
                t, label = _add_minutes(base, -30), f"{s} 식전 30분"
            elif cond == "식후":
                t, label = base, f"{s} 식사 후"
            elif cond == "식간":
                t, label = _add_minutes(base, 120), f"{s} 식사 2시간 후(식간)"
            else:
                t, label = base, f"{s} (식사 조건 미지정)"
            rows.append((t, name, label, f"1일 {n}회"))
    rows.sort(key=lambda r: r[0])

    conflicts: List[str] = []
    if interaction_checker and len(sched["drugs"]) >= 2:
        names = list(sched["drugs"].keys())
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                for f in interaction_checker(names[i], names[j]):
                    conflicts.append(f"{names[i]} + {names[j]}: {f['message']}")

    trace.add_step(
        step_id="schedule_builder", agent="Schedule Builder", status="success",
        summary=f"시간순 복용표 {len(rows)}행 생성 (처방 횟수 변경 없음)",
        decision={"rows": [list(r) for r in rows], "notes": notes, "interaction_conflicts": conflicts},
        data_sources=["session_state.schedule", "neo4j (DUR + 허가정보 병용 주의)"],
    )
    trace.add_step(
        step_id="validator", agent="Validator", status="success" if not notes else "warning",
        summary="각 약의 행 수 = 처방 1일 복용 횟수 검증",
        decision={drug: {"rows": sum(1 for r in rows if r[1] == drug), "times_per_day": d["times_per_day"]}
                  for drug, d in sched["drugs"].items()},
    )

    lines = ["요청하신 복용 스케줄입니다.", "", "| 복용 시간 | 약물 | 복용 조건 |", "|---|---|---|"]
    for t, name, label, freq in rows:
        lines.append(f"| {t} | {name} | {label}, {freq} |")
    if conflicts:
        lines += ["", "⚠️ **함께 복용 시 주의**"] + [f"- {c}" for c in conflicts]
    if notes:
        lines += ["", "**확인이 필요한 부분**"] + [f"- {n}" for n in notes]
    lines += ["", "※ 말씀해 주신 처방 조건을 시간표로 옮긴 것이며, 새로운 처방이 아닙니다. 복용 횟수·용량 변경은 의사·약사와 상의하세요."]
    sched["asked"] = 0
    return ServiceResult("\n".join(lines), trace.finalize(pipeline_status="completed").to_dict(),
                         {"schedule": sched, "active_service": None}, phase="follow_up")


# ===========================================================================
# 3. 주변 약국 조회 (Kakao Local)
# ===========================================================================

_LOC_PREFIX = re.compile(r"^(현\s*위치|현재\s*위치|제\s*위치|여기|저는|지금|현재|위치는?|근데|그럼)\s*[:은는이가,]?\s*")


def extract_location(text: str) -> Optional[str]:
    for inner in re.findall(r"[(\[]([^()\[\]]{2,40})[)\]]", text):
        if not re.search(r"(약|mg|정)$", inner.strip()):
            return inner.strip()
    m = re.search(r"([가-힣A-Za-z0-9·\-\s]{2,40}?)\s*(?:주변|근처|근방|인근|부근|앞|쪽)", text)
    if m:
        loc = m.group(1).strip()
        loc = re.split(r"[,.!?]|싶은데|싶어요|싶어서|하는데|인데|는데", loc)[-1].strip()
        loc = _LOC_PREFIX.sub("", loc).strip()
        loc = re.sub(r"(에서|에|의)$", "", loc).strip()
        if len(loc) >= 2 and loc not in {"현 위치", "현재 위치", "여기", "집", "우리 집"}:
            return loc
    m = re.search(r"([가-힣A-Za-z0-9\s]{2,30}?)(?:에\s*있는|에서\s*가까운)\s*약국", text)
    if m:
        return _LOC_PREFIX.sub("", m.group(1).strip())
    return None


class PharmacySearchError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _kakao_get(kind: str, params: Dict[str, Any]) -> Dict[str, Any]:
    import httpx

    key = os.getenv("KAKAO_REST_API_KEY", "").strip()
    if not key:
        raise PharmacySearchError("not_configured", "약국 검색 API 키(KAKAO_REST_API_KEY)가 서버에 설정되어 있지 않습니다.")
    try:
        with httpx.Client(timeout=8.0) as client:
            r = client.get(f"https://dapi.kakao.com/v2/local/search/{kind}.json",
                           headers={"Authorization": f"KakaoAK {key}"}, params=params)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data.get("documents"), list):
            raise ValueError("invalid")
        return data
    except PharmacySearchError:
        raise
    except httpx.TimeoutException:
        raise PharmacySearchError("timeout", "약국 검색 응답이 지연되었습니다.") from None
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        raise PharmacySearchError("api_error", f"약국 검색 서비스 오류(HTTP {code})가 발생했습니다.") from None
    except Exception:
        raise PharmacySearchError("api_error", "약국 검색 서비스에 연결할 수 없습니다.") from None


def search_pharmacies(location: str, radius: int = 1000, size: int = 5) -> Tuple[Dict[str, Any], List[Dict[str, Any]], int]:
    geo = _kakao_get("keyword", {"query": location, "size": 1})
    if not geo["documents"]:
        geo = _kakao_get("address", {"query": location, "size": 1})
    if not geo["documents"]:
        raise PharmacySearchError("location_not_found", f"'{location}' 위치를 찾지 못했습니다.")
    place = geo["documents"][0]
    anchor = {"name": place.get("place_name") or place.get("address_name") or location,
              "address": place.get("road_address_name") or place.get("address_name", ""),
              "lat": place["y"], "lng": place["x"]}
    used_radius = radius
    docs = _kakao_get("category", {"category_group_code": "PM9", "x": anchor["lng"], "y": anchor["lat"],
                                   "radius": radius, "sort": "distance", "size": size})["documents"]
    if not docs and radius < 3000:
        used_radius = 3000
        docs = _kakao_get("category", {"category_group_code": "PM9", "x": anchor["lng"], "y": anchor["lat"],
                                       "radius": 3000, "sort": "distance", "size": size})["documents"]
    items = [{
        "name": d.get("place_name", ""),
        "address": d.get("road_address_name") or d.get("address_name", ""),
        "distance_m": int(float(d.get("distance") or 0)),
        "phone": d.get("phone") or "",
        "place_url": d.get("place_url") or f"https://place.map.kakao.com/{d.get('id')}",
    } for d in docs]
    return anchor, items, used_radius


def handle_pharmacy(text: str, route: RouteDecision, session_state: Dict[str, Any], searcher=None) -> ServiceResult:
    searcher = searcher or search_pharmacies
    trace = ReasoningTraceCollector()
    _router_step(trace, route, text)
    location = extract_location(text)
    if not location and session_state.get("active_service") == ServiceIntent.PHARMACY.value and "약국" not in text:
        location = _LOC_PREFIX.sub("", text.strip().rstrip("?.!요")).strip() or None
    trace.add_step(step_id="slot_extractor", agent="Location Extractor",
                   status="success" if location else "warning",
                   summary=f"검색 기준 위치: {location or '미확인'}",
                   input_summary={"message": text[:200]}, decision={"location": location},
                   data_sources=["rule_based_extractor"])
    if not location:
        # 장소명이 없으면 서버에서 추측 검색하지 않고, 약국 조회 페이지가 브라우저 현재 위치로 검색하도록 넘김
        trace.add_step(step_id="pharmacy_search", agent="Pharmacy Search Tool (Kakao Local)", status="skipped",
                       summary="장소명 없음 → 약국 조회 페이지에서 브라우저 현재 위치(GPS)로 검색",
                       decision={"navigate": "pharmacy_page", "search_mode": "current_location", "auto_search": True})
        msg = ("📍 약국 조회 페이지로 이동해 **현재 위치 기준**으로 주변 약국을 바로 검색합니다.\n\n"
               "브라우저에서 위치 권한 요청이 뜨면 '허용'을 눌러 주세요. 권한을 거부하면 페이지에서 동네·역 이름으로 검색할 수 있습니다.")
        return ServiceResult(msg, trace.finalize(pipeline_status="completed").to_dict(), {"active_service": None},
                             data_sources={"navigation": {"target": "pharmacy_page", "search_mode": "current_location"}})

    try:
        anchor, items, radius = searcher(location)
    except PharmacySearchError as exc:
        trace.add_step(step_id="pharmacy_search", agent="Pharmacy Search Tool (Kakao Local)", status="failed",
                       summary=f"검색 실패: {exc.code}", input_summary={"location": location},
                       decision={"error_code": exc.code}, warnings=[exc.message], data_sources=["kakao_local_api"])
        tips = {
            "location_not_found": "조금 더 구체적인 장소명(예: 건대입구역 2호선)이나 도로명 주소로 다시 알려주세요.",
            "not_configured": "관리자에게 약국 검색 설정을 요청해 주세요. 그동안은 지도 앱에서 '약국'을 검색해 주세요.",
            "timeout": "잠시 후 다시 요청해 주세요.",
            "api_error": "잠시 후 다시 요청해 주세요.",
        }
        msg = f"약국 검색을 완료하지 못했습니다. {exc.message}\n\n{tips.get(exc.code, '')}\n\n※ 검색되지 않은 약국 정보는 임의로 안내하지 않습니다."
        return ServiceResult(msg, trace.finalize(pipeline_status="partial").to_dict(),
                             {"active_service": ServiceIntent.PHARMACY.value if exc.code == "location_not_found" else None})

    trace.add_step(step_id="pharmacy_search", agent="Pharmacy Search Tool (Kakao Local)", status="success",
                   summary=f"'{anchor['name']}' 기준 반경 {radius}m 약국 {len(items)}곳 조회",
                   input_summary={"location": location},
                   decision={"anchor": anchor["name"], "radius_m": radius, "result_count": len(items)},
                   evidence=[{"name": i["name"], "distance_m": i["distance_m"]} for i in items],
                   data_sources=["kakao_local_api (category=PM9)"])
    if not items:
        msg = f"'{anchor['name']}' 반경 {radius}m 안에서 검색된 약국이 없습니다. 다른 위치로 다시 검색해 드릴까요?"
        return ServiceResult(msg, trace.finalize(pipeline_status="completed").to_dict(), {"active_service": None})

    lines = [f"📍 **{anchor['name']}** 주변 약국 (반경 {radius // 1000 if radius >= 1000 else radius}{'km' if radius >= 1000 else 'm'}, 가까운 순)", "",
             "| # | 약국명 | 거리 | 주소 | 전화 |", "|---|---|---|---|---|"]
    for i, p in enumerate(items, 1):
        dist = f"{p['distance_m']}m" if p["distance_m"] < 1000 else f"{p['distance_m'] / 1000:.1f}km"
        lines.append(f"| {i} | [{p['name']}]({p['place_url']}) | {dist} | {p['address']} | {p['phone'] or '-'} |")
    lines += ["", "약국 조회 페이지에서 지도와 함께 현재 위치 기준 결과도 확인할 수 있습니다.",
              "영업시간은 약국마다 다르고 실시간으로 바뀔 수 있어, 방문 전 전화나 카카오맵 상세 페이지(약국명 링크)에서 확인해 주세요.",
              "복용 중인 약 목록(또는 약봉투)을 가져가시면 약사님 상담이 더 정확해집니다."]
    trace.add_step(step_id="validator", agent="Validator", status="success",
                   summary="출력 약국 수 = API 결과 수 (임의 생성 없음)",
                   decision={"api_results": len(items), "rendered": len(items)})
    sources = {"pharmacy_search": {"provider": "kakao_local", "anchor": anchor, "radius_m": radius, "items": items}}
    return ServiceResult("\n".join(lines), trace.finalize(pipeline_status="completed").to_dict(),
                         {"active_service": None}, data_sources=sources)


# ===========================================================================
# 4. 특정 약 복용 가능 여부 / 약물 상호작용
# ===========================================================================

# 소개 문장용 (상호작용 판단에는 쓰지 않음 — 판단은 Neo4j DUR·허가정보 데이터)
NSAIDS = ("이부프로펜", "덱시부프로펜", "나프록센", "케토프로펜", "록소프로펜", "펠루비프로펜", "디클로페낙",
          "아세클로페낙", "세레콕시브", "아스피린", "케토롤락")

# 효과 태그(etl_label_interaction.py EFFECT_TAGS) → 답변 문장. 앞쪽일수록 우선
EFFECT_PHRASE = [
    ("출혈", "출혈 위험이 커질 수 있습니다",
     "이미 복용했다면 검은 변, 잇몸·코피 출혈, 멍이 잘 드는 증상이 있는지 살피고, 나타나면 바로 진료를 받으세요."),
    ("독성 증가", "부작용(독성)이 커질 수 있습니다",
     "이미 복용했다면 발열·인후통, 입안 헐음, 멍, 소변량 감소가 있는지 살피고, 나타나면 바로 진료를 받으세요."),
    ("QT·부정맥", "심장 리듬 이상(QT 연장) 위험이 커질 수 있습니다", "두근거림, 어지러움, 실신이 있으면 바로 진료를 받으세요."),
    ("세로토닌 증후군", "세로토닌 증후군 위험이 있습니다", "고열, 떨림, 혼란이 있으면 즉시 응급실을 방문하세요."),
    ("저혈당", "저혈당 위험이 커질 수 있습니다", "식은땀·떨림·어지러움이 있으면 당분을 섭취하고 진료를 받으세요."),
    ("중추신경", "졸음·진정 작용이 강해질 수 있습니다", "운전이나 위험한 기계 조작을 피하세요."),
    ("혈중농도 상승", "한쪽 약의 혈중 농도가 올라갈 수 있습니다", ""),
    ("작용 증강", "약의 작용이 지나치게 강해질 수 있습니다", ""),
    ("작용 감소", "약효가 줄어들 수 있습니다", ""),
    ("혈중농도 저하", "한쪽 약의 효과가 줄어들 수 있습니다", ""),
    ("신장", "신장에 부담이 커질 수 있습니다", ""),
    ("위장관", "위장관 부작용이 커질 수 있습니다", ""),
]
_EFFECT_TEXT_RE = [("출혈", r"출혈|항응고"), ("독성 증가", r"독성"), ("QT·부정맥", r"QT|부정맥"),
                   ("세로토닌 증후군", r"세로토닌"), ("저혈당", r"저혈당"), ("중추신경", r"진정|졸음|중추"),
                   ("혈중농도 상승", r"농도[가를이]?\s*(증가|상승)"), ("작용 증강", r"작용[을이가]?\s*(증강|증가|강화)"),
                   ("작용 감소", r"작용[을이가]?\s*(감소|저하|약화)"), ("신장", r"신장|신독성"), ("위장관", r"위장|궤양")]


def _balanced(text: str) -> str:
    """허가 문서 문장을 '다.'에서 자르며 괄호가 열린 채 끝난 경우 짝을 맞춤 (표시용)"""
    text = (text or "").strip()
    return text + ")" * max(0, text.count("(") - text.count(")"))


def _effect_tags(f: Dict[str, Any]) -> List[str]:
    tags = list(f.get("effects") or [])
    for name, pat in _EFFECT_TEXT_RE:                 # DUR 사유 문장처럼 태그가 없으면 문장에서 추정
        if name not in tags and re.search(pat, f.get("message") or ""):
            tags.append(name)
    return tags


def _effect_and_aftercare(findings: List[Dict[str, Any]]) -> Tuple[str, str]:
    tags = {t for f in findings for t in _effect_tags(f)}
    for name, phrase, after in EFFECT_PHRASE:
        if name in tags:
            return phrase, after
    return "", ""



_LEVEL_KO = {"ban": "병용금기", "high": "높음", "moderate": "주의", "caution": "주의", "low": "낮음"}


def _pick_pair(mentions: List[str], explicit_current: List[str], drugs: List[Any]) -> Tuple[List[str], List[str]]:
    """대화에 약이 2개 이상 나오면 반드시 '조회 대상 1개 + 나머지(복용 중/비교 대상)'로 나눈다.

    - 입력 순서와 무관하게 같은 결과가 나와야 함
    - DUR 병용금기 목록은 OTC 카탈로그 제품에 붙어 있으므로, 카탈로그에 있는 약을 조회 대상으로 우선
    - '복용 중' 표현으로 복용약이 분명하면 그 약은 조회 대상에서 제외
    """
    candidates = [m for m in mentions if m not in explicit_current] or list(mentions)
    in_catalog = [m for m in candidates if _catalog_products(m, drugs, 1)]
    target = (in_catalog or candidates)[-1]
    current = [m for m in mentions if m != target]
    return current, [target]


def _catalog_products(target: str, drugs: List[Any], limit: int = 3) -> List[Any]:
    cand = [d for d in drugs if target in (d.name_ko or "") or any(target in (x or "") for x in (d.ingredient or []))]
    cand.sort(key=lambda d: (("시럽" in d.name_ko) or ("주" in d.name_ko and "주사" in (d.dosage or "")), len(d.name_ko)))
    return cand[:limit]


def _snippet(text: str, keywords: str, width: int = 90) -> Optional[str]:
    m = re.search(rf"[^.]{{0,{width}}}({keywords})[^.]{{0,{width}}}\.?", text or "")
    return m.group(0).strip() if m else None


def _dur_hits(products: List[Any], current: List[str]) -> List[Dict[str, Any]]:
    """카탈로그 DUR 병용금기 목록에서 복용약과 겹치는 항목. 복용약 1개당 1건으로 합침."""
    hits: Dict[str, Dict[str, Any]] = {}
    for p in products:
        for c in current:
            entry = next((e for e in p.combination_contraindication or [] if c in e), None)
            if not entry:
                continue
            h = hits.setdefault(c, {"with": c, "entry": entry[:80], "level": "ban", "source": "식약처 DUR 병용금기",
                                    "products": []})
            h["products"].append({"item_seq": p.drug_id, "name": p.name_ko})
    return list(hits.values())


def _graph_check(config, current: List[str], target: str, age: Optional[int] = None):
    """Neo4j assess: 복용약 vs 대상 약 상호작용(DUR 병용금기 + 허가정보 병용 주의 + 중복) + 대상 약의 DUR 환자군 제한(노인·임부·소아)

    반환: (status, interaction_findings, restriction_findings, note, 복용약 제품 매핑, 대상 약 제품)
    와파린 같은 전문의약품은 OTC 카탈로그(drugs.json)에 없으므로 품목기준코드는 Neo4j에서 찾는다.
    """
    resolved: List[Dict[str, str]] = []
    try:
        from agents.integrations.factory import create_graph_client
        from agents.integrations.types import DataBackend
        graph = create_graph_client(config)
        if graph.backend in (DataBackend.DISABLED,):
            return "skipped", [], [], "Graph DB 비활성화(USE_DE_GRAPH=false)", resolved, None
        seqs = []
        for name in current:
            rows = graph.find_drug(name, limit=1) or []
            if rows and rows[0].get("item_seq"):
                seqs.append(str(rows[0]["item_seq"]))
                resolved.append({"item_seq": str(rows[0]["item_seq"]), "name": rows[0].get("name") or name, "query": name})
        trows = graph.find_drug(target, limit=1) or []
        if not trows:
            return "warning", [], [], "Graph DB에서 대상 약 제품 매핑 실패", resolved, None
        target_product = {"item_seq": str(trows[0]["item_seq"]), "name": trows[0].get("name") or target}
        out = graph.assess(seqs, target_product["item_seq"], age=age)
        try:
            graph.close()
        except Exception:
            pass
        if not out.ok:
            return "failed", [], [], f"Graph DB 조회 실패: {out.error or out.backend.value}", resolved, target_product
        fs = (out.payload or {}).get("findings") or []
        inter = [f for f in fs if f.get("type") != "restriction"]
        restr = [f for f in fs if f.get("type") == "restriction" and f.get("applies") is not False]
        return "success", inter, restr, f"Neo4j 조회: 상호작용 {len(inter)}건, 환자군 제한 {len(restr)}건", resolved, target_product
    except Exception as exc:
        return "failed", [], [], f"Graph DB 조회 오류: {type(exc).__name__}", resolved, None


def make_graph_pair_checker(config):
    """복용 스케줄용: 약 이름 두 개 → Neo4j 상호작용(병용금기·병용 주의) [{message, level}]. 그래프 미연결이면 []"""
    def check(a: str, b: str) -> List[Dict[str, Any]]:
        status, inter, _, _, _, _ = _graph_check(config, [a], b)
        if status != "success":
            return []
        return [{"message": f.get("message") or "", "level": f.get("level") or "caution"}
                for f in inter if f.get("type") in ("contraindication", "label_caution")]
    return check


def _vector_hits(config, query: str) -> Tuple[str, List[str], str]:
    if os.getenv("SERVICE_VECTOR_SEARCH", "true").lower() not in {"1", "true", "yes"}:
        return "skipped", [], "SERVICE_VECTOR_SEARCH=false"
    try:
        from agents.integrations.factory import create_vector_client
        client = create_vector_client(config)
        out = client.search_drugs(query, top_k=3)
        if not out.ok:
            return "warning", [], f"Vector DB 미사용: {out.error or out.backend.value}"
        names = [str(r.get("item_name") or r.get("name") or r.get("drug_name") or r.get("item_seq") or "") for r in out.rows]
        return "success", [n for n in names if n], f"pgvector 검색 {len(out.rows)}건"
    except Exception as exc:
        return "failed", [], f"Vector DB 오류: {type(exc).__name__}"


def handle_drug_check(text: str, route: RouteDecision, user_input, drugs: List[Any], lexicon: List[str],
                      config=None, interaction_only: bool = False) -> ServiceResult:
    trace = ReasoningTraceCollector()
    _router_step(trace, route, text)

    current, target = split_current_and_target(text, lexicon)
    mentions = [n for n, _ in find_drug_mentions(text, lexicon)]
    if len(mentions) >= 2 and (interaction_only or not current):
        current, target = _pick_pair(mentions, current, drugs)
    elif interaction_only and len(mentions) == 1:
        target = mentions
    profile_meds = [m for m in (user_input.current_drug_names or []) if m and m != "없음" and m not in target]
    for m in profile_meds:
        for name, _ in find_drug_mentions(m, lexicon) or [(m, 0)]:
            if name not in current and name not in target:
                current.append(name)
    age = extract_age(text) or user_input.age
    no_meds = says_no_meds(text) and not current
    no_conditions = says_no_conditions(text)
    conditions = list(user_input.conditions or [])
    allergies = list(user_input.allergies or [])

    trace.add_step(
        step_id="query_analysis", agent="Query Agent (Entity Extraction)", status="success",
        summary=f"대상 약물: {', '.join(target) or '-'} / 복용 중: {', '.join(current) or ('없음' if no_meds else '미확인')} / 나이: {age or '미확인'}",
        input_summary={"message": text[:200]},
        decision={"target_drugs": target, "current_drugs": current, "age": age, "no_meds_stated": no_meds,
                  "no_conditions_stated": no_conditions, "conditions": conditions, "allergies": allergies},
        data_sources=["rule_based_extractor", "app.user_profiles"],
    )
    if not target:
        msg = "어떤 약의 복용 가능 여부를 확인할지 약 이름(또는 성분명)을 알려주세요."
        return ServiceResult(msg, trace.finalize(pipeline_status="partial").to_dict(), {}, phase="clarifying")

    main = target[0]
    products = _catalog_products(main, drugs)
    vstatus, vnames, vnote = _vector_hits(config, f"{main} 효능 용법 주의사항")
    trace.add_step(
        step_id="retrieval_agent", agent="Retriever", status="success" if products else "warning",
        summary=f"'{main}' 제품 {len(products)}건 검색 (의약품 허가정보 카탈로그) / {vnote}",
        input_summary={"query": main},
        decision={"catalog_hits": [p.name_ko for p in products], "vector_status": vstatus, "vector_hits": vnames},
        evidence=[{"item_seq": p.drug_id, "name": p.name_ko, "snippet": (p.indications or "")[:120]} for p in products],
        data_sources=["drugs.json (식약처 e약은요/허가정보)"] + (["postgresql/pgvector"] if vstatus == "success" else []),
    )

    # --- 근거 선별 (Reranker 역할: 질문 관련 주의사항 문장만) ---
    evid: List[Dict[str, str]] = []
    if products:
        p = products[0]
        full = (p.warnings or "") + " " + " ".join(c.text for c in (p.child_chunks or []))
        # 복용 중인 약을 직접 언급한 문장이 가장 관련 있음 (예: 아세트아미노펜 문서의 '와파린 …')
        wanted = [(f"{c} 관련", re.escape(c)) for c in current if c and c != main]
        wanted.append(("출혈 관련", r"출혈경향|혈액응고|지혈|위장출혈"))
        if age and age >= 65:
            wanted.append(("고령자", r"고령자|65세|노인"))
        wanted.append(("복용 금지", r"복용하지\s*마십시오"))
        for label, kw in wanted:
            s = _sentence_with(full, kw, limit=10_000)
            if not s or any(s == e["text"] for e in evid):
                continue
            if label == "복용 금지" and re.search(r"최대\s*용량|초과", s):
                label = "용량 제한"
            evid.append({"label": label, "text": s, "kw": kw, "item_seq": p.drug_id, "product": p.name_ko})
    trace.add_step(step_id="reranker", agent="Reranker", status="success" if evid else "warning",
                   summary=f"질의 관련 근거 문장 {len(evid)}개 선별",
                   evidence=[{"label": e["label"], "snippet": e["text"][:150], "item_seq": e["item_seq"]} for e in evid])

    # --- 상호작용 / 안전성 (Neo4j: DUR 병용금기 + 허가정보 병용 주의 + DUR 환자군 제한) ---
    findings: List[Dict[str, Any]] = []
    dur = _dur_hits(products, current)
    age_flag = bool(age and age >= 65)
    if current or age_flag:
        gstatus, gfind, grestr, gnote, current_products, graph_target = _graph_check(config, current, main, age)
    else:
        gstatus, gfind, grestr, gnote, current_products, graph_target = "skipped", [], [], "복용 중인 약 없음", [], None
    seen = set()
    for f in gfind:
        key = (f.get("type"), f.get("current_ingredient"), f.get("message"))
        if key in seen:
            continue
        seen.add(key)
        level = f.get("level", "caution")
        findings.append({"pair": [f.get("current_ingredient") or f.get("current_drug", "?"), main], "level": level,
                         "severity": "high" if level == "ban" else (f.get("severity") or "moderate"),
                         "message": _balanced(_tidy(f.get("message", ""))), "type": f.get("type"),
                         "source": (f"식약처 허가정보 사용상의 주의사항 — {f['evidence_product']}"
                                    if f.get("type") == "label_caution" and f.get("evidence_product")
                                    else f.get("source") or "Neo4j"),
                         "evidence_seq": f.get("evidence_seq"), "evidence_product": f.get("evidence_product"),
                         "effects": f.get("effects") or [], "reviewed": f.get("reviewed")})
    neo4j_ban = any(f.get("type") == "contraindication" for f in gfind)
    for h in dur:
        if neo4j_ban:  # Neo4j와 카탈로그가 같은 DUR 데이터를 가리키면 한 줄만
            continue
        findings.append({"pair": [h["with"], main], "level": "ban", "severity": "high",
                         "message": f"식약처 DUR 병용금기로 등록된 조합입니다 (예: {h['entry']})",
                         "source": h["source"], "type": "dur", "effects": []})
    # 판정 근거 순서: DUR 병용금기 → 허가정보 병용 주의(심각도 높은 순) → 중복
    order = {"contraindication": 0, "dur": 0, "label_caution": 1}
    findings.sort(key=lambda f: (order.get(f.get("type"), 2), 0 if f.get("severity") == "high" else 1))
    restrictions = [{"group": r.get("group_name") or r.get("group"), "level": r.get("level"),
                     "message": r.get("message") or "", "source": r.get("source") or "식약처 DUR"} for r in grestr]
    # 복용약이 있는데 그래프를 못 봤으면 '병용 주의'는 확인 불가 → 안전하다고 말하지 않음
    graph_unchecked = bool(current) and gstatus != "success"
    allergy_flag = [a for a in allergies if a and (a in main or main in a)]
    risk = "high" if any(f["level"] == "ban" or f.get("severity") == "high" for f in findings) or allergy_flag \
        or any(r["level"] == "ban" for r in restrictions) else (
        "moderate" if findings or restrictions or graph_unchecked else "low")
    trace.add_step(
        step_id="safety_agent", agent="Interaction / Safety", status="warning" if risk != "low" else "success",
        summary=f"상호작용 {len(findings)}건, 환자군 제한 {len(restrictions)}건 → 위험도 {risk}"
                + (" (Graph DB 미확인)" if graph_unchecked else ""),
        input_summary={"current": current, "target": main, "age": age},
        decision={"risk_level": risk, "findings": findings, "restrictions": restrictions, "graph_status": gstatus,
                  "graph_note": gnote, "dur_hits": len(dur), "allergy_conflict": allergy_flag},
        data_sources=["drugs.json combination_contraindication"]
                     + (["neo4j (DUR + 허가정보 병용 주의)"] if gstatus == "success" else []),
        warnings=[gnote] if gstatus in ("warning", "failed") or graph_unchecked else [],
    )

    # --- 답변 생성 ---
    lines: List[str] = []
    pname = products[0].name_ko if products else main
    if interaction_only:
        pair = f"{' · '.join(current)} ↔ {main}" if current else main
        lines.append(f"**약물 상호작용 확인: {pair}**")
        lines.append("")
        if findings:
            lines.append("| 대상 약물 | 위험도 | 내용 | 근거 |")
            lines.append("|---|---|---|---|")
            for f in findings:
                tag = _LEVEL_KO.get(f['level'], f['level']) if f['level'] == "ban" else (
                    "높음" if f.get("severity") == "high" else "주의")
                lines.append(f"| {' + '.join(f['pair'])} | {tag} | {f['message']} | {f['source']} |")
        else:
            lines.append("조회한 데이터(식약처 DUR 병용금기, 허가정보 병용 주의)에서 확인된 상호작용은 없습니다. 다만 모든 상호작용이 데이터에 포함된 것은 아니므로 약사와 확인하세요."
                         if not graph_unchecked else
                         "약물 상호작용 데이터(Graph DB)에 연결되지 않아 병용 주의 여부를 확인하지 못했습니다. 함께 복용하기 전에 약사와 확인하세요.")
    elif risk == "high":
        others = ", ".join(current) if current else ""
        is_ban = any(f.get("level") == "ban" for f in findings)
        effect, aftercare = _effect_and_aftercare(findings)
        if is_ban:
            lines.append(f"**{_josa(others, '과와')} {_josa(main, '은는')} 식약처 DUR 병용금기 조합입니다.**"
                         + (f" 함께 복용하면 {effect}." if effect else ""))
        elif findings:
            lines.append(f"**{_josa(others, '과와')} {_josa(main, '을를')} 함께 복용하면 {effect or '부작용 위험이 커질 수 있습니다'}.**")
        else:
            lines.append(f"**{main} 복용에 주의가 필요합니다.**")
        lines.append("")
        lines.append(f"의료진과의 상담 없이 {_josa(main, '을를')} 추가로 복용하는 것은 피하시기 바랍니다.")
        lines.append("")
        lines.append("**판단 근거**")
        for f in findings:
            tag = "병용금기" if f["level"] == "ban" else ("병용 주의·높음" if f.get("severity") == "high" else "주의")
            lines.append(f"- [{tag}] {f['message']} (출처: {f['source']})")
        for r in restrictions:
            lines.append(f"- [{r['group']}] {r['message']} (출처: {r['source']})")
        if allergy_flag:
            lines.append(f"- 등록된 알레르기({', '.join(allergy_flag)})와 관련된 성분입니다.")
        lines.append("")
        lines.append("**대신 이렇게 하세요**")
        lines.append(f"- {others + ' ' if others else ''}처방 의사나 약사에게 함께 써도 되는 약을 먼저 확인하세요.")
        lines.append(f"- {aftercare or '이미 복용했다면 평소와 다른 증상이 있는지 살피고, 나타나면 바로 진료를 받으세요.'}")
    else:
        lines.append(f"**{main}**{'은' if _josa(main, '은는').endswith('은') else '는'} 두통·치통·생리통 등의 통증과 발열 완화에 사용하는 비스테로이드성 소염진통제(NSAID)입니다."
                     if main in NSAIDS else f"**{main}** 관련 정보입니다.")
        lines.append("")
        status = []
        if no_meds or not current:
            status.append("복용 중인 약 없음")
        if no_conditions:
            status.append("기저질환 없음")
        if age:
            status.append(f"{age}{'대' if age % 10 == 0 else '세'}")
        if graph_unchecked:
            lines.append("약물 상호작용 데이터(Graph DB)에 연결되지 않아 복용 중인 약과의 병용 주의 여부는 확인하지 못했습니다. "
                         "함께 복용하기 전에 약사와 확인하세요.")
        elif findings or restrictions:
            lines.append(f"제공된 건강정보({', '.join(status) or '추가 정보 없음'})를 기준으로 다음 사항에 주의가 필요합니다.")
        else:
            lines.append(f"제공된 건강정보({', '.join(status) or '추가 정보 없음'})상 특별한 상호작용이나 금기는 확인되지 않았습니다. "
                         "다만 제품별 복용 지침과 주의사항을 확인하고 복용하세요.")
        if risk == "moderate":
            for f in findings:
                lines.append(f"- 주의: {f['message']} (출처: {f['source']})")
            if current and any(f.get("type") == "label_caution" for f in findings):
                lines.append(f"- {_josa(', '.join(current), '을를')} 복용 중이라면 {_josa(main, '을를')} 함께 먹기 전에 "
                             "의사·약사에게 알리고 상의하세요.")
            for r in restrictions:
                lines.append(f"- {r['group']}: {r['message']} (출처: {r['source']})")
        if products:
            dose = _sentence_with(products[0].dosage, r"경증|동통이나\s*감기|두통", 200) or _sentence_with(products[0].dosage, r"1회", 200)
            if dose:
                lines.append("")
                lines.append(f"**용법(제품 허가사항 예시: {pname})**: {dose}")
    if evid:
        lines.append("")
        lines.append("**관련 주의사항 (의약품 허가정보)**")
        for e in evid[:3]:
            lines.append(f"- {e['label']}: {_window(e['text'], e['kw'])}")
    lines.append("")
    # 출처/그래프 전달용 제품: 약물마다 대표 제품 1개 (복용약은 Neo4j 매핑, 대상 약은 카탈로그 1순위)
    cited_products = [{"item_seq": c["item_seq"], "name": c["name"], "role": "current"} for c in current_products]
    if products:
        cited_products.append({"item_seq": products[0].drug_id, "name": products[0].name_ko, "role": "target"})
    src = [f"{c['name']} (품목기준코드 {c['item_seq']}, 식약처 의약품 허가정보)" for c in cited_products]
    unresolved = [c for c in current if c not in {x["query"] for x in current_products}]
    if unresolved:
        src.append(f"{', '.join(unresolved)}: 품목기준코드 미확인(Neo4j 매핑 실패)")
    if gstatus == "success":
        src.append("Neo4j 약물 상호작용 그래프 (식약처 DUR·허가정보)")
    label_docs = {(f.get("evidence_seq"), f.get("evidence_product")) for f in findings if f.get("type") == "label_caution"}
    for seq, name in sorted(d for d in label_docs if d[0] and d[1]):
        src.append(f"{name} 사용상의 주의사항 (품목기준코드 {seq}, 병용 주의 근거 문장)")
    if any(not (seq and name) for seq, name in label_docs):
        src.append("식약처 의약품 허가정보 사용상의 주의사항 (병용 주의)")
    lines.append("**출처**: " + ("; ".join(src) if src else "검색된 의약품 정보 없음"))
    lines.append("")
    lines.append("※ 일반 정보 제공이며 진단·처방을 대신하지 않습니다.")

    trace.add_step(step_id="generator", agent="Generator", status="success",
                   summary="검색 근거·상호작용 결과 기반 템플릿 응답 생성 (LLM 임의 사실 추가 없음)",
                   decision={"template": "interaction_table" if interaction_only else f"drug_check_{risk}"})
    cited = all(any(p.drug_id in l for l in lines) for p in products[:1])
    trace.add_step(step_id="validator", agent="Validator", status="success" if cited or not products else "warning",
                   summary="응답에 검색 근거 출처(품목기준코드) 포함 여부 검증",
                   decision={"sources_cited": cited, "risk_level": risk})
    sources = {"drug_check": {"interaction_only": interaction_only,
                              "cited_products": cited_products,
                              "drug_names": current + [main],
                              "target": main, "current": current, "risk_level": risk,
                              "products": [{"item_seq": p.drug_id, "name": p.name_ko} for p in products],
                              "findings": findings}}
    state_patch = {"active_service": None, "last_drug_check": {"target": main, "current": current, "risk": risk}}
    return ServiceResult("\n".join(lines), trace.finalize(pipeline_status="completed").to_dict(), state_patch, data_sources=sources)


# ===========================================================================
# 5. 상호작용 그래프 페이지 이동
# ===========================================================================

def handle_graph(text: str, route: RouteDecision, user_input, drugs: List[Any], lexicon: List[str], config=None) -> ServiceResult:
    names = [n for n, _ in find_drug_mentions(text, lexicon)]
    for m in user_input.current_drug_names or []:
        if m and m != "없음" and m not in names:
            names.append(m)
    nav = {"target": "interaction_graph_page", "drug_names": names[:10]}
    head = "📊 **약물 상호작용(병용금기) 그래프 페이지로 이동합니다.**"
    if len(names) >= 2:
        result = handle_drug_check(text, route, user_input, drugs, lexicon, config=config, interaction_only=True)
        msg = f"{head} 대상 약물: {', '.join(names[:10])}\n\n그래프에 표시될 관계를 요약하면 다음과 같습니다.\n\n{result.message}"
        trace = result.reasoning_trace or {}
        trace.setdefault("steps", []).append({
            "step_id": "navigation", "agent": "UI Action (Graph Page)", "status": "success",
            "summary": f"그래프 페이지 이동 요청 — 약물 {len(names)}개 전달",
            "input_summary": {}, "decision": nav, "evidence": [], "data_sources": ["chat_actions"], "warnings": [],
        })
        sources = dict(result.data_sources or {})
        sources["navigation"] = nav
        return ServiceResult(msg, trace, {"active_service": None}, data_sources=sources)

    trace = ReasoningTraceCollector()
    _router_step(trace, route, text)
    trace.add_step(step_id="navigation", agent="UI Action (Graph Page)", status="success",
                   summary=f"그래프 페이지 이동 요청 — 약물 {len(names)}개 전달", decision=nav,
                   data_sources=["chat_actions", "app.user_medications"])
    msg = "상호작용을 확인할 약 이름을 알려주세요. 아래 버튼으로 조회 페이지를 열어 약품을 직접 선택할 수도 있습니다."
    return ServiceResult(msg, trace.finalize(pipeline_status="completed").to_dict(), {"active_service": None},
                         data_sources={"navigation": nav})
