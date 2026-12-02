"""약물 조합 큐레이션 규칙.

두 종류가 있습니다.
- 주의 규칙(kind="caution"): DUR 병용금기에는 없지만 임상적으로 중요한 조합 (예: 와파린 + NSAID).
  채팅 답변과 상호작용 그래프에 '큐레이션 규칙'으로 표시합니다.
- 기전 설명(kind="mechanism"): 이미 DUR 병용금기인 조합에 '왜 위험한지'를 덧붙이는 설명.
  DUR 판정을 대신하지 않으며, 그래프에 간선을 추가하지 않습니다 (DUR 간선이 이미 있으므로).

채팅(agents/service_agents.py)과 그래프(agents/interaction_graph.py)가 같은 규칙을 써서 서로 어긋나지 않게 합니다.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

NSAIDS = ("이부프로펜", "덱시부프로펜", "나프록센", "케토프로펜", "록소프로펜", "펠루비프로펜", "디클로페낙",
          "아세클로페낙", "세레콕시브", "아스피린", "케토롤락")
ANTICOAGULANTS = ("와파린", "아픽사반", "리바록사반", "다비가트란", "에독사반", "클로피도그렐")

_LABEL_SRC = "의약품 허가정보 사용상 주의사항 기반 큐레이션 규칙"

CURATED_RULES: List[Dict[str, Any]] = [
    {
        "a": NSAIDS, "b": ANTICOAGULANTS, "level": "high", "kind": "caution",
        "effect": "출혈 위험이 증가할 수 있습니다",
        "message": "출혈 위험 증가 — 소염진통제(NSAID)는 위장 점막 손상과 혈소판 기능 억제를 일으켜, "
                   "항응고·항혈소판제와 함께 복용하면 위장관 출혈 등 출혈 위험이 커질 수 있습니다.",
        "aftercare": "이미 복용했다면 검은 변, 잇몸·코피 출혈, 멍이 잘 드는 증상이 있는지 살피고, 나타나면 바로 진료를 받으세요.",
        "source": _LABEL_SRC + "(항응고제 병용 주의)",
    },
    {
        "a": ("아세트아미노펜", "타이레놀"), "b": ("와파린",), "level": "moderate", "kind": "caution",
        "effect": "와파린의 항응고 효과가 강해질 수 있습니다",
        "message": "고용량·장기 복용 시 와파린의 항응고 효과(INR)가 증가할 수 있어, 단기·권장량 이내 사용과 의료진 확인이 필요합니다.",
        "aftercare": "평소와 다른 출혈이나 멍이 생기면 진료를 받으세요.",
        "source": _LABEL_SRC,
    },
    {
        "a": NSAIDS, "b": NSAIDS, "level": "moderate", "kind": "caution",
        "effect": "부작용 위험만 커집니다",
        "message": "같은 계열 소염진통제를 함께 복용하면 효과는 늘지 않고 위장관 출혈·신장 부작용 위험만 커집니다.",
        "aftercare": "",
        "source": "효능군 중복 큐레이션 규칙",
    },
    # --- DUR 병용금기 조합의 기전 설명 (판정은 DUR 데이터가 함) ---
    {
        "a": NSAIDS, "b": ("메토트렉세이트",), "level": "high", "kind": "mechanism",
        "effect": "메토트렉세이트 독성이 커질 수 있습니다",
        "message": "메토트렉세이트 독성 증가 — 소염진통제가 메토트렉세이트의 신장 배설을 줄여 혈중 농도가 올라가고, "
                   "골수억제(백혈구·혈소판 감소)·신장 손상·구내염 등 독성이 나타날 수 있습니다.",
        "aftercare": "이미 복용했다면 발열·인후통, 입안 헐음, 멍, 소변량 감소가 있는지 살피고, 나타나면 바로 진료를 받으세요.",
        "source": _LABEL_SRC + "(기전 설명)",
    },
    {
        "a": ("돔페리돈",), "b": ("클래리트로마이신", "플루코나졸", "케토코나졸", "에리스로마이신", "에스시탈로프람", "레보플록사신"),
        "level": "high", "kind": "mechanism",
        "effect": "심장 리듬 이상(QT 연장) 위험이 커질 수 있습니다",
        "message": "QT 연장 — 두 약 모두 또는 대사 억제로 돔페리돈 농도가 올라가 심장 리듬 이상(QT 연장, 부정맥) 위험이 커질 수 있습니다.",
        "aftercare": "두근거림, 어지러움, 실신이 있으면 바로 진료를 받으세요.",
        "source": _LABEL_SRC + "(기전 설명)",
    },
    {
        "a": ("케토프로펜",), "b": ("시프로플록사신", "레보플록사신", "오플록사신"), "level": "high", "kind": "mechanism",
        "effect": "경련 위험이 커질 수 있습니다",
        "message": "경련 위험 증가 — 퀴놀론계 항생제와 소염진통제를 함께 쓰면 중추신경 자극으로 경련이 나타날 수 있습니다.",
        "aftercare": "떨림이나 경련 증상이 있으면 즉시 진료를 받으세요.",
        "source": _LABEL_SRC + "(기전 설명)",
    },
    {
        "a": ("덱스트로메토르판", "코푸"), "b": ("라사길린", "셀레길린"), "level": "high", "kind": "mechanism",
        "effect": "세로토닌 증후군 위험이 있습니다",
        "message": "세로토닌 증후군 — MAO-B 억제제와 기침약 성분(덱스트로메토르판)을 함께 복용하면 고열·근육 경직·의식 변화가 나타날 수 있습니다.",
        "aftercare": "고열, 떨림, 혼란이 있으면 즉시 응급실을 방문하세요.",
        "source": _LABEL_SRC + "(기전 설명)",
    },
]


def _finding(rule: Dict[str, Any], pair=None) -> Dict[str, Any]:
    out = {"level": rule["level"], "message": rule["message"], "source": rule["source"],
           "type": "curated_rule" if rule["kind"] == "caution" else "curated_mechanism",
           "effect": rule["effect"], "aftercare": rule["aftercare"]}
    if pair is not None:
        out["pair"] = list(pair)
    return out


def curated_interactions(a: str, b: str) -> List[Dict[str, Any]]:
    """약 이름(성분명) 두 개로 규칙 매칭. 채팅용."""
    if a == b:
        return []
    out = []
    for r in CURATED_RULES:
        if (a in r["a"] and b in r["b"]) or (b in r["a"] and a in r["b"]):
            out.append(_finding(r, (a, b)))
    return out


def _hit(names: Iterable[str], group) -> bool:
    return any(g in (n or "") for n in names for g in group)


def curated_interactions_by_ingredients(names_a: Iterable[str], names_b: Iterable[str]) -> List[Dict[str, Any]]:
    """성분명 목록(예: ['와파린나트륨'], ['이부프로펜']) 기준 매칭. 그래프 API용.

    그래프에는 '주의 규칙'만 간선으로 추가합니다. 같은 계열 중복은 그래프의 effect_duplicate가,
    DUR 병용금기 조합은 DUR 간선이 이미 표시하므로 제외합니다.
    """
    names_a, names_b = list(names_a), list(names_b)
    out = []
    for r in CURATED_RULES:
        if r["kind"] != "caution" or r["a"] is r["b"]:
            continue
        if (_hit(names_a, r["a"]) and _hit(names_b, r["b"])) or (_hit(names_b, r["a"]) and _hit(names_a, r["b"])):
            out.append(_finding(r))
    return out
