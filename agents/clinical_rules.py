"""DUR 병용금기에는 없지만 임상적으로 중요한 약물 조합 규칙 (큐레이션).

- 채팅 상호작용 답변(agents/service_agents.py)과 상호작용 그래프(agents/interaction_graph.py)가 같은 규칙을 씀
- 출처는 항상 '큐레이션 규칙'으로 표시하고, DUR(식약처 병용금기) 데이터와 섞지 않음
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

NSAIDS = ("이부프로펜", "덱시부프로펜", "나프록센", "케토프로펜", "록소프로펜", "펠루비프로펜", "디클로페낙",
          "아세클로페낙", "세레콕시브", "아스피린")
ANTICOAGULANTS = ("와파린", "아픽사반", "리바록사반", "다비가트란", "에독사반", "클로피도그렐")

# 큐레이션 규칙: DUR 병용금기에는 없지만 임상적으로 중요한 조합 (출처를 Trace/답변에 명시)
CURATED_RULES = [
    (NSAIDS, ANTICOAGULANTS, "high",
     "출혈 위험 증가 — 소염진통제(NSAID)는 위장 점막 손상과 혈소판 기능 억제를 일으켜, 항응고·항혈소판제와 함께 복용하면 위장관 출혈 등 출혈 위험이 커질 수 있습니다.",
     "의약품 허가정보 사용상 주의사항(항응고제 병용 주의) 기반 큐레이션 규칙"),
    (("아세트아미노펜", "타이레놀"), ("와파린",), "moderate",
     "고용량·장기 복용 시 와파린의 항응고 효과(INR)가 증가할 수 있어, 단기·권장량 이내 사용과 의료진 확인이 필요합니다.",
     "의약품 허가정보 사용상 주의사항 기반 큐레이션 규칙"),
    (NSAIDS, NSAIDS, "moderate",
     "같은 계열 소염진통제를 함께 복용하면 효과는 늘지 않고 위장관 출혈·신장 부작용 위험만 커집니다.",
     "효능군 중복 큐레이션 규칙"),
]



def curated_interactions(a: str, b: str) -> List[Dict[str, Any]]:
    out = []
    for g1, g2, level, msg, src in CURATED_RULES:
        if (a in g1 and b in g2) or (b in g1 and a in g2):
            if a == b:
                continue
            out.append({"pair": [a, b], "level": level, "message": msg, "source": src, "type": "curated_rule"})
    return out



def _hit(names: Iterable[str], group) -> bool:
    return any(g in (n or "") for n in names for g in group)


def curated_interactions_by_ingredients(names_a: Iterable[str], names_b: Iterable[str]) -> List[Dict[str, Any]]:
    """성분명 목록(예: ['와파린나트륨'], ['이부프로펜']) 기준 규칙 매칭. 그래프 API용."""
    names_a, names_b = list(names_a), list(names_b)
    out = []
    for g1, g2, level, msg, src in CURATED_RULES:
        if g1 is g2:  # 같은 계열 중복은 그래프의 effect_duplicate가 이미 표시
            continue
        if (_hit(names_a, g1) and _hit(names_b, g2)) or (_hit(names_b, g1) and _hit(names_a, g2)):
            out.append({"level": level, "message": msg, "source": src, "type": "curated_rule"})
    return out
