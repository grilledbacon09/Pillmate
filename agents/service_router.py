"""기능 분기용 결정적(rule-first) 의도 라우터.

LLM 오케스트레이터보다 먼저 실행되어 다음을 보장합니다.
- 응급 위험 감지가 다른 모든 흐름보다 우선
- 복용 스케줄 / 주변 약국 / 약물 상호작용 / 특정 약 복용 가능 여부 요청은
  증상 슬롯 수집 흐름을 거치지 않고 전용 기능으로 분기
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Iterable, List, Optional, Tuple


class ServiceIntent(str, Enum):
    EMERGENCY = "emergency"
    PHARMACY = "pharmacy_search"
    SCHEDULE = "medication_schedule"
    INTERACTION = "drug_interaction"
    GRAPH = "interaction_graph"
    DRUG_CHECK = "drug_check"
    NONE = "symptom_consult"


# ---------------------------------------------------------------------------
# 응급 위험 신호
# ---------------------------------------------------------------------------

# (패턴, 신호명, 위험 이유, 등급) — 등급: critical(119) > urgent(응급실) > caution(의료기관)
_EMERGENCY_PATTERNS: List[Tuple[str, str, str, str]] = [
    (r"가슴.{0,12}(조이|조여|짓누|눌리|쥐어|압박|찢어|아프|아파|통증|뻐근|답답)|흉통|심장.{0,6}(아프|아파|조이)",
     "가슴 통증·압박감", "급성 관상동맥증후군(심근경색 등) 같은 심혈관 응급질환의 대표 증상", "urgent"),
    (r"식은\s*땀|냉땀", "식은땀", "가슴 통증과 함께 나타나면 심장 응급 가능성이 높아지는 동반 증상", "caution"),
    (r"숨.{0,6}(차|막히|막혀|쉬기\s*(힘들|어렵)|못\s*쉬)|호흡\s*곤란", "호흡곤란", "심장·폐 응급질환 가능성", "urgent"),
    (r"(팔|턱|어깨).{0,8}(저리|뻗치|퍼지|방사)", "팔·턱으로 퍼지는 통증", "심근경색에서 흔한 방사통", "caution"),
    (r"한쪽.{0,8}(마비|힘이\s*빠|저리)|말이\s*(어눌|안\s*나)|발음이\s*이상|얼굴.{0,6}(마비|비뚤)",
     "편측 마비·언어장애", "뇌졸중 의심 증상", "critical"),
    (r"의식.{0,6}(잃|없|저하|흐려)|실신|기절", "의식 저하·실신", "신경학적·심혈관 응급 가능성", "critical"),
    (r"(머리|두통).{0,10}(터질|벼락|망치로)|벼락\s*두통|난생\s*처음.{0,6}두통", "벼락 두통", "뇌출혈 등 급성 중증 두통 가능성", "critical"),
    (r"피를\s*토|토혈|각혈|혈변|검은\s*변|짜장\s*같은\s*변", "출혈 징후(토혈·혈변)", "위장관 출혈 가능성", "urgent"),
    (r"자살|죽고\s*싶", "자해·자살 위험 표현", "정신건강 위기 상황", "critical"),
]

_CHEST_COMBO = ("가슴 통증·압박감",)
_CHEST_COMPANIONS = ("식은땀", "호흡곤란", "팔·턱으로 퍼지는 통증", "의식 저하·실신")


@dataclass
class EmergencySignal:
    detected: bool
    signals: List[str] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    level: str = "none"  # none | caution | urgent | critical

    def to_dict(self) -> Dict[str, object]:
        return {"detected": self.detected, "signals": self.signals, "reasons": self.reasons, "level": self.level}


def detect_emergency(text: str) -> EmergencySignal:
    text = text or ""
    signals: List[str] = []
    reasons: List[str] = []
    rank = {"none": 0, "caution": 1, "urgent": 2, "critical": 3}
    level = "none"
    for pattern, name, reason, lv in _EMERGENCY_PATTERNS:
        if re.search(pattern, text):
            if name not in signals:
                signals.append(name)
                reasons.append(f"{name}: {reason}")
            if rank[lv] > rank[level]:
                level = lv
    # 가슴 통증 + 식은땀/호흡곤란/방사통 조합은 즉시 119 등급
    if any(s in signals for s in _CHEST_COMBO) and any(s in signals for s in _CHEST_COMPANIONS):
        level = "critical"
    return EmergencySignal(detected=bool(signals), signals=signals, reasons=reasons, level=level)


# ---------------------------------------------------------------------------
# 약물 이름 사전 (OTC 카탈로그 성분명 + 데모에 필요한 대표 전문의약품 성분)
# ---------------------------------------------------------------------------

COMMON_RX_DRUGS = (
    "와파린", "아픽사반", "리바록사반", "다비가트란", "에독사반", "클로피도그렐", "아스피린",
    "암로디핀", "로사르탄", "발사르탄", "텔미사르탄", "올메사르탄", "메트포르민", "글리메피리드",
    "시타글립틴", "다파글리플로진", "아토르바스타틴", "로수바스타틴", "심바스타틴", "레보티록신",
    "오메프라졸", "에소메프라졸", "란소프라졸", "판토프라졸", "프레드니솔론", "메토트렉세이트",
    "리튬", "디곡신", "알로퓨리놀", "탐스로신",
    "클래리트로마이신", "에리스로마이신", "플루코나졸", "이트라코나졸", "시프로플록사신", "레보플록사신", "오플록사신",
    "라사길린", "셀레길린", "에스시탈로프람", "덱스트로메토르판", "케토롤락", "아토르바스타틴",
    "이부프로펜", "덱시부프로펜", "아세트아미노펜", "타이레놀", "나프록센", "케토프로펜",
    "록소프로펜", "펠루비프로펜", "세레콕시브", "디클로페낙", "아세클로페낙",
    "세티리진", "로라타딘", "펙소페나딘", "클로르페니라민", "판토텐산", "비타민", "오메가3",
    "유산균", "철분제", "마그네슘", "칼슘", "루테인", "멜라토닌",
)

_NOT_DRUG_WORDS = {"약", "약물", "약들", "처방", "복용", "약국", "두통약", "감기약", "소화제", "진통제", "영양제"}

_lexicon_cache: Optional[List[str]] = None


def build_drug_lexicon(drugs: Iterable) -> List[str]:
    """카탈로그 제품명 괄호 안 성분명 + 대표 성분명으로 사전 구성 (긴 이름 우선)."""
    global _lexicon_cache
    if _lexicon_cache is not None:
        return _lexicon_cache
    names = set(n for n in COMMON_RX_DRUGS if re.fullmatch(r"[가-힣A-Za-z0-9]+", n))
    for d in drugs or []:
        for inner in re.findall(r"\(([^()]+)\)", getattr(d, "name_ko", "") or ""):
            inner = inner.strip()
            if 3 <= len(inner) <= 12 and re.fullmatch(r"[가-힣]+", inner):
                names.add(inner)
    names -= _NOT_DRUG_WORDS
    _lexicon_cache = sorted(names, key=len, reverse=True)
    return _lexicon_cache


def find_drug_mentions(text: str, lexicon: List[str]) -> List[Tuple[str, int]]:
    """(약물명, 위치) 목록. 긴 이름이 먼저 매칭되면 그 안쪽의 짧은 이름은 무시."""
    found: List[Tuple[str, int]] = []
    taken: List[Tuple[int, int]] = []
    for name in lexicon:
        for m in re.finditer(re.escape(name), text):
            s, e = m.span()
            if any(s < te and e > ts for ts, te in taken):
                continue
            taken.append((s, e))
            found.append((name, s))
    found.sort(key=lambda x: x[1])
    return found


def extract_age(text: str) -> Optional[int]:
    m = re.search(r"(\d{1,3})\s*대(?!\s*학)", text)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:만\s*)?(\d{1,3})\s*(?:세|살)", text)
    if m:
        return int(m.group(1))
    return None


def says_no_meds(text: str) -> bool:
    return bool(re.search(r"(복용\s*중인\s*약|먹는\s*약|드시는\s*약)[^.?!]{0,20}(없|안\s*먹)", text))


def says_no_conditions(text: str) -> bool:
    return bool(re.search(r"기저\s*질환[^.?!]{0,10}없|(약이나|약과)\s*기저\s*질환[^.?!]{0,6}없", text))


_CURRENT_CUE = r"(복용\s*(하고|중|하는|해\s*오|합니다|해요)|먹고\s*있|먹는\s*중|먹고\s*있는|먹는데|먹고\s*있는데|처방\s*받아\s*먹|처방받은|먹어요|먹습니다|드시고|드시는)"
_TARGET_CUE = r"(먹어도|복용해도|같이\s*먹|함께\s*먹|먹으면|복용하면|될까|괜찮|드셔도|써도)"


def split_current_and_target(text: str, lexicon: List[str]) -> Tuple[List[str], List[str]]:
    """'와파린을 복용하고 있습니다. 이부프로펜을 먹어도 될까요?' → (current=[와파린], target=[이부프로펜])."""
    current: List[str] = []
    target: List[str] = []
    for name, pos in find_drug_mentions(text, lexicon):
        tail = text[pos + len(name): pos + len(name) + 18]
        if re.search(_CURRENT_CUE, tail):
            bucket = current
        elif re.search(_TARGET_CUE, tail):
            bucket = target
        else:
            bucket = target
        if name not in bucket:
            bucket.append(name)
    return current, target


# ---------------------------------------------------------------------------
# 의도 분류
# ---------------------------------------------------------------------------

_GRAPH_RE = re.compile(
    r"(상호\s*작용|병용\s*금기|병용|약물\s*관계|약\s*관계).{0,12}(그래프|네트워크|관계도|시각화|그림)"
    r"|(그래프|네트워크|관계도).{0,12}(상호\s*작용|병용\s*금기|병용)"
    r"|(?:상호\s*작용|병용\s*금기|약물\s*관계)(?:을|를|이|가)?\s*(?:좀\s*)?"
    r"(?:조회|검색|확인해|확인하|찾아|보여|열어)"
)
_CURRENT_LOC_RE = re.compile(r"(현\s*위치|현재\s*위치|내\s*위치|지금\s*위치|여기|이\s*근처|가까운\s*약국|근처\s*약국|주변\s*약국)")


def is_graph_request(text: str) -> bool:
    return bool(_GRAPH_RE.search(text or ""))


def wants_current_location(text: str) -> bool:
    return bool(_CURRENT_LOC_RE.search(text or ""))


_PHARMACY_RE = re.compile(r"약국")
_PHARMACY_ACTION_RE = re.compile(r"(찾|검색|알려|어디|근처|주변|가까운|근방|위치|조회|추천)")
_SCHEDULE_RE = re.compile(r"(스케줄|스케쥴|시간표|복용\s*시간|복약\s*시간|먹는\s*시간|복용\s*일정|알람|언제\s*먹)")
_INTERACTION_RE = re.compile(r"(상호\s*작용|병용\s*금기|같이\s*먹어도|함께\s*먹어도|같이\s*복용|함께\s*복용)")
_DRUG_CHECK_RE = re.compile(_TARGET_CUE)


@dataclass
class RouteDecision:
    intent: ServiceIntent
    reason: str
    emergency: EmergencySignal
    drug_mentions: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "intent": self.intent.value,
            "reason": self.reason,
            "emergency": self.emergency.to_dict(),
            "drug_mentions": self.drug_mentions,
        }


def route_message(
    text: str,
    *,
    lexicon: List[str],
    active_service: Optional[str] = None,
) -> RouteDecision:
    """사용자 발화 → 기능 분기. active_service는 직전 턴에서 정보 수집 중이던 기능."""
    text = (text or "").strip()
    emergency = detect_emergency(text)
    mentions = [n for n, _ in find_drug_mentions(text, lexicon)]

    if emergency.detected and emergency.level in {"urgent", "critical"}:
        return RouteDecision(ServiceIntent.EMERGENCY, f"응급 위험 신호 감지: {', '.join(emergency.signals)}", emergency, mentions)

    if _PHARMACY_RE.search(text) and _PHARMACY_ACTION_RE.search(text):
        return RouteDecision(ServiceIntent.PHARMACY, "약국 + 위치/검색 표현 감지", emergency, mentions)

    if is_graph_request(text):
        return RouteDecision(ServiceIntent.GRAPH, "상호작용/병용금기 + 그래프 표현 감지 → 그래프 페이지 이동", emergency, mentions)

    if _SCHEDULE_RE.search(text):
        return RouteDecision(ServiceIntent.SCHEDULE, "복용 스케줄/시간표 표현 감지", emergency, mentions)

    if _INTERACTION_RE.search(text) and len(mentions) >= 1:
        return RouteDecision(ServiceIntent.INTERACTION, "상호작용/병용 표현 + 약물명 감지", emergency, mentions)

    if mentions and _DRUG_CHECK_RE.search(text):
        current, target = split_current_and_target(text, lexicon)
        if target:
            return RouteDecision(ServiceIntent.DRUG_CHECK, f"특정 약물({', '.join(target)}) 복용 가능 여부 질문", emergency, mentions)

    # 직전 기능의 추가 정보 답변이면 해당 기능 유지
    if active_service == ServiceIntent.SCHEDULE.value and (
        mentions or re.search(r"(\d{1,2}\s*시|\d{1,2}:\d{2}|식전|식후|하루|1일|회|번|아침|점심|저녁|취침)", text)
    ):
        return RouteDecision(ServiceIntent.SCHEDULE, "복용 스케줄 추가 정보 답변", emergency, mentions)
    if active_service == ServiceIntent.PHARMACY.value and not mentions and len(text) <= 60:
        return RouteDecision(ServiceIntent.PHARMACY, "약국 검색 위치 추가 정보 답변", emergency, mentions)

    return RouteDecision(ServiceIntent.NONE, "기능 키워드 없음 → 증상 기반 상담 흐름", emergency, mentions)
