"""
[ETL 6] 허가정보 '사용상의 주의사항' → 성분 간 상호작용 후보 (규칙 기반)

목적
  DUR 병용금기(CONTRAINDICATED_WITH)에 없는 '병용 주의' 수준 상호작용(예: 이부프로펜 + 와파린)을
  허가 문서에서 추출해, 검수 후 Neo4j (:Ingredient)-[:INTERACTS_CAUTION]-(:Ingredient)로 적재하기 위한 중간 산출물.

입력 (load_graph.py와 같은 silver, 최신 날짜 또는 RUN_DATE)
  silver/drugs/drug_permit/        제품 + sections.caution (NB_DOC 평문)
  silver/drug_ingredients/         제품-주성분
  silver/dur_ingredient/{type}/    DUR 성분 (성분 코드·이름)
  silver/dur_ingredient/code_map/  원료코드 → DUR 성분코드
  → load_graph.GraphData로 성분 코드를 계산하므로 그래프의 Ingredient.code와 정확히 일치

규칙 (check_label_interactions.py 실행 결과로 확인한 문서 구조 기준)
  1) 주의사항을 조항('4. …상의할 것: ')으로 나누고, 조항 안을 번호 항목('5) …')으로 나눔
  2) 조항 제목으로 종류 판정
       복용/투여하지 말 것            → contra   (항목에 '투여 중/병용' 표현 + 상대 성분 필요)
       상호작용 / 약물상호작용        → caution  (상대 성분만 있으면 됨)
       상의할 것 / 기타 주의 / 일반적 주의 / 제목 없음 → caution (항목에 '병용·작용 증강·농도 상승' 등 상호작용 표현 필요)
       경고·이상반응·임부·저장·행위 금지 등 → 사용 안 함
     ※ '(당뇨약, 항응고제 등 다른 약물을 투여 받고 있는 사람)' 같은 상담 권고 목록은
        상호작용 표현이 없으므로 제외됨 (아세트아미노펜 오탐의 원인)
  3) 항목의 단어를 그래프 성분명(염 이름 제거 별칭 포함)에 연결. '쿠마린계 항응혈제(와파린 등)'는 괄호 속 와파린으로 연결
  4) 같은 제품의 성분(자기 자신·복합제 동반 성분)은 상대에서 제외
  5) 주어 성분이 하나인 제품(단일제)만 지지 수로 셈. 복합제는 어느 성분의 문장인지 알 수 없어 참고 수로만 집계
  6) (주어 성분, 상대 성분, 관계)로 모아 지지 제품 수 / 단일제 수 = 비율 계산.
     일반·전문의약품 문서를 따로 계산해 한쪽이라도 기준 이상이면 candidate

출력
  --csv   검수용 CSV (기본 label_interactions_review.csv). review 열에 O/X를 적어 검수
  --upload  silver/label_interactions/<날짜>/batch_*.json 업로드 (적재 단계 입력)

사용법 (de/scripts/etl 에서)
  python etl_label_interaction.py                         # CSV만 생성 (S3 쓰기 없음)
  python etl_label_interaction.py --subject 이부프로펜     # 특정 주어 성분만 (규칙 점검용)
  python etl_label_interaction.py --min-support 3 --min-ratio 0.2 --upload
"""
import argparse
import csv
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from loguru import logger

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from load_graph import GraphData, TYPE_TO_GROUP, canon_ingredient, latest_items  # noqa: E402
from utils_s3 import silver_key, upload_json  # noqa: E402

SOURCE = "식약처 의약품 제품 허가정보 사용상의 주의사항 (규칙 추출)"
SOURCE_URL = "https://www.data.go.kr/data/15095677/openapi.do"
RULE_VERSION = "label-rules-v5"

# ─────────────────────────────────────
# 1. 조항 / 항목 분리
# ─────────────────────────────────────
# 'N. 제목: ' / '가. 제목: ' / '다른 약물과의 상호작용: '   ([가-하]는 한글 전체라 쓰면 안 됨)
ARTICLE_RE = re.compile(
    r"(?:^|\s)("
    r"(?:\d{1,2}|[가나다라마바사아자차카타파하])\.\s*[^:]{1,100}?"
    r"|(?:다른\s*)?(?:약물|의약품)?\s*(?:과의|와의)?\s*상호\s*작용[^:.]{0,10}"
    r")\s*:\s"
)
# 번호 항목 '1) ', '12) '  (날짜·용량 속 괄호와 구분하려고 앞이 공백/시작일 때만)
ITEM_RE = re.compile(r"(?:^|(?<=\s))(\(?\d{1,2}\))\s*")   # '1) ', '(1) '  ('①'은 한 약물 항목 안의 하위 설명이라 자르지 않음)

# 허가 원료명의 옛 표기·변형 → 현재 표기 (같은 성분이 다른 코드로 갈리는 것 방지)
SPELLING_VARIANTS = {
    "와르파린": "와파린", "아세타미노펜": "아세트아미노펜", "후로세미드": "푸로세미드",
    "아세틸살리실산": "아스피린",
}
_VARIANT_RE = re.compile("|".join(sorted(map(re.escape, SPELLING_VARIANTS), key=len, reverse=True)))


def normalize_spelling(text: str) -> str:
    return _VARIANT_RE.sub(lambda m: SPELLING_VARIANTS[m.group(0)], text or "")


def split_articles(text: str) -> list[tuple[str, str]]:
    marks = list(ARTICLE_RE.finditer(text or ""))
    if not marks:
        return [("", text or "")]
    out = [("", text[: marks[0].start()])] if marks[0].start() > 0 else []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((m.group(1).strip(), text[m.end():end]))
    return out


def split_items(body: str) -> list[str]:
    parts = ITEM_RE.split(body or "")
    # split 결과: [앞부분, 번호, 본문, 번호, 본문, ...]
    items = [parts[0]] + [parts[i + 1] for i in range(1, len(parts) - 1, 2)]
    return [it.strip() for it in items if it and it.strip()]


def classify_article(title: str) -> str:
    t = re.sub(r"\s+", "", title)
    if "상호작용" in t:
        return "interaction"
    if "행위" in t:                                   # '…다음의 행위를 하지 말 것' (음주 등)
        return "skip"
    if re.search(r"(복용|투여|사용)하지말것|투여하지말|복용하지말", t):
        return "contra"
    if "상의" in t or "상담" in t:
        return "consult"
    if "일반적주의" in t or ("기타" in t and "주의" in t):
        return "other"
    if not t:
        return "untitled"
    return "skip"                                     # 경고·이상반응·임부·소아·고령자·저장·과량투여 등


# ─────────────────────────────────────
# 2. 항목 판정 표현
# ─────────────────────────────────────
INTERACTION_CUE = re.compile(
    r"병용|함께\s*(복용|투여|사용)|같이\s*(복용|투여|사용)|동시\s*(복용|투여)|상승\s*작용|상호\s*작용"
    r"|작용[을이가]?\s*(증강|증가|강화|감소|저하|감약|억제|약화)"
    r"|(혈중\s*)?농도[가를이]?\s*(증가|상승|감소|저하)"
)
TAKING_CUE = re.compile(r"(투여|복용|사용|치료)\s*(중|받고|하고)|병용")
# '출혈'만으로는 높음으로 보지 않음: 아세트아미노펜–와파린처럼 'INR 증가 보고, 정기 평가'인 문장까지 높음이 되므로
# 중증·위장관 출혈처럼 정도가 적힌 경우만 높음
HIGH_CUE = re.compile(r"독성|중증|중대한|치명|사망|심각|투여하지\s*않|금기|위험이\s*높|위험성이\s*높"
                      r"|위장관?\S{0,3}\s*출혈|(?:심한|대량)\s*출혈"
                      # 출혈 위험을 직접 경고하는 표현. 아세트아미노펜의 출혈의 위험도 증가될 수는 보통으로 둠
                      r"|출혈[의을이]?\s*(?:위험[을이]|위험성[을이]|조장|발생할\s*위험)|출혈을\s*(?:증가|증강)"
                      r"|항응고제의?\s*용량을\s*(?:줄|감량)")

EFFECT_TAGS = [
    ("출혈", r"출혈|항응고\s*작용|INR|프로트롬빈"),
    ("독성 증가", r"독성"),
    ("작용 증강", r"작용[을이가]?\s*(증강|증가|강화)|상승\s*작용"),
    ("작용 감소", r"작용[을이가]?\s*(감소|저하|감약|억제|약화)"),
    ("혈중농도 상승", r"농도[가를이]?\s*(증가|상승)"),
    ("혈중농도 저하", r"농도[가를이]?\s*(감소|저하)"),
    ("신장", r"신장|신기능|신독성"),
    ("위장관", r"위장|궤양"),
    ("저혈당", r"저혈당"),
    ("QT·부정맥", r"QT|부정맥"),
    ("세로토닌 증후군", r"세로토닌"),
    ("중추신경", r"경련|진정|졸음|중추"),
]
EFFECT_RES = [(name, re.compile(p)) for name, p in EFFECT_TAGS]

# ─────────────────────────────────────
# 3. 성분명 사전 (그래프 성분 → 텍스트 단어)
# ─────────────────────────────────────
SALT_WORDS = sorted([
    "염산염", "황산염", "질산염", "인산염", "초산염", "아세트산염", "말레산염", "메실산염", "베실산염", "토실산염",
    "타르타르산염", "시트르산염", "구연산염", "푸마르산염", "숙신산염", "브롬화수소산염", "브롬화물", "염화물",
    "트로메타민", "나트륨", "칼륨", "칼슘", "마그네슘", "아연", "리신", "아르기닌", "메글루민", "수화물", "무수물",
    "이수화물", "삼수화물", "일수화물", "에스테르", "염",
], key=len, reverse=True)
# 성분이지만 주의사항 문장에서 흔히 일반 단어로 쓰여 오연결되는 것
STOP_TERMS = {"에탄올", "알코올", "정제수", "포도당", "유당", "염화나트륨", "카페인무수물", "비타민", "칼슘", "마그네슘",
              "나트륨", "칼륨", "아연", "철", "산소", "물", "이소프로판올", "글리세린", "전분", "설탕", "젤라틴",
              "프로테아제", "주사침", "암모니아"}          # 'HIV 프로테아제 억제제', 기구·검사 단어
# 염 이름을 떼면 남는 무기 화합물 앞부분 → 성분명으로 쓰면 다른 문장에 오연결 ('수산화마그네슘' → '수산화')
INORGANIC_BASES = {"수산화", "탄산", "탄산수소", "산화", "과산화", "염화", "황산", "질산", "인산", "초산", "구연산",
                   "시트르산", "젖산", "글루콘산", "아세트산", "규산", "브롬화", "요오드화", "불화"}
JOSA = sorted(["과의", "와의", "과는", "와는", "으로", "과", "와", "을", "를", "은", "는", "이", "가", "의", "에", "로",
               "등", "만", "도", "제제", "함유", "투여", "복용", "병용"], key=len, reverse=True)
TOKEN_RE = re.compile(r"[가-힣A-Za-z0-9]+")
MIN_TERM = 3


def strip_salt(name: str) -> str:
    for s in SALT_WORDS:
        if name.endswith(s) and len(name) - len(s) >= MIN_TERM:
            base = name[: -len(s)]
            return name if base in INORGANIC_BASES else base
    return name


def build_term_index(g: GraphData) -> dict[str, set]:
    """한글 성분명(정규화) + 염 제거 이름 → 성분 코드. DUR 코드(D…)가 있으면 그 이름은 D코드만 가리킴"""
    raw: dict[str, set] = defaultdict(set)
    for code, e in g.ingredients.items():
        for n in {e["name_kor"], *e["aliases"]}:
            if not n or not re.search(r"[가-힣]", n):
                continue
            c = normalize_spelling(canon_ingredient(n))
            for term in {c, strip_salt(c)}:
                if len(term) >= MIN_TERM and term not in STOP_TERMS and term not in INORGANIC_BASES:
                    raw[term].add(code)
    index = {}
    for term, codes in raw.items():
        d = {c for c in codes if not c.startswith(("M:", "N:"))}
        index[term] = d or codes
    return index


def token_candidates(tok: str) -> list[str]:
    out, cur = [tok], tok
    for _ in range(3):                                  # 조사·접미어를 최대 3번 떼어 봄: '메토트렉세이트와는' → '메토트렉세이트'
        for j in JOSA:
            if cur.endswith(j) and len(cur) - len(j) >= MIN_TERM:
                cur = cur[: -len(j)]
                out.append(cur)
                break
        else:
            break
    return out


def link_terms(text: str, index: dict[str, set]) -> dict[str, set]:
    """문장 → {문장 속 단어: 성분 코드들}"""
    found: dict[str, set] = {}
    for tok in TOKEN_RE.findall(normalize_spelling(text)):
        for cand in token_candidates(tok):
            if cand in index:
                found[cand] = index[cand]
                break
    return found


# '…등과의 시험에서 임상적으로 유의한 약물상호작용은 발견되지 않았다' 처럼 상호작용이 '없다'고 확인된 약 목록
NEGATION_RE = re.compile(
    r"상호\s*작용[은이을]?\s*(?:[가-힣]{0,6}\s*)?(?:없|발견되지\s*않|관찰되지\s*않|나타나지\s*않|보이지\s*않|밝혀진\s*바가?\s*없|확인되지\s*않)"
    r"|영향을\s*(?:[가-힣]{0,4}\s*)?(?:주지|미치지|끼치지|받지)(?:는|도)?\s*않"
    r"|영향[은을]?\s*받지(?:는|도)?\s*않"
    r"|저해(?:하지|시키지)(?:는|도)?\s*않"   # 대사를 저해하지 않으며
    r"|유의한\s*(?:변화|차이|영향)[가는이은]?\s*(?:없|관찰되지\s*않|나타나지\s*않)"
    r"|임상적으로\s*(?:유의하지|의미\s*있지|중요하지)\s*않"
    r"|(?:증가|감소|연장|변화|저하|상승)(?:시키지|하지)\s*않(?!도록|게|아야)"   # '…증가시키지 않았다' ('않도록' 지시문은 제외)
    r"|(?:확률|가능성)이\s*낮"                                       # '중요한 경쟁을 할 확률이 낮다'
)
# 부정 뒤에 반전되어 경고가 이어지면 (영향을 주지는 않았지만, … 출혈의 위험을 증가) 부정문으로 보지 않음
CONTRAST_RE = re.compile(r"(?:지만|으나|었으나|았으나|그러나|하지만|반면)")
RISK_AFTER_RE = re.compile(r"증가|위험|출혈|주의|모니터링|조절|감소|저하|나타날\s*수|현저|독성")
# 성분 이름이지만 검사·기전 용어로 쓰인 경우 (내인적 트롬빈 잠재성, 트롬빈 시간, 직접 트롬빈 억제제)
CONTEXT_STOP_RE = re.compile(r"(?:내인적\s*)?트롬빈\s*(?:잠재성|생성|시간|활성|억제|수용체|길항)")


def is_negated(sent: str) -> bool:
    last = None
    for last in NEGATION_RE.finditer(sent):
        pass
    if not last:
        return False
    rest = sent[last.end():]
    c = CONTRAST_RE.search(rest)
    return not (c and RISK_AFTER_RE.search(rest[c.end():]))


EXCLUDE_PAREN_RE = re.compile(r"\(([^()]{1,60}?)\s*제외\s*\)")       # '비스테로이드소염제(아세틸살리실산 제외)'
LIST_START_RE = re.compile(r"^[:\-·•①-⑳]")                            # 앞 문장에 이어지는 목록
PHARMACEUTICAL_RE = re.compile(r"배합\s*(?:주의|변화|금기)|약포지|변색")   # 조제(배합) 주의: 복용 상호작용 아님
SENTENCE_SPLIT_RE = re.compile(r"(?<=다\.)\s*|(?<=\.)\s+(?=[가-힣A-Z(])|[;•●]")


def sentences(item: str) -> list[str]:
    return [x.strip() for x in SENTENCE_SPLIT_RE.split(item) if x and x.strip()]


TABLE_CELL_RE = re.compile(r"^[^.:*]{1,30}?\s*\*\s*[^.:*]{1,15}:\s*")      # 표를 펼친 '와파린 * 임상적 영향: ' 머리
TABLE_MARK_RE = re.compile(r"\s*\*\s*[^.:*]{1,15}:\s*")                      # 문장 중간의 '* 중재: '


def tidy_evidence(text: str) -> str:
    """근거 문장 정리: 표 머리·별표 칸 표시·앞 번호를 걷어 읽히는 문장으로"""
    t = re.sub(r"\s+", " ", text or "").strip()
    t = TABLE_CELL_RE.sub("", t)
    t = TABLE_MARK_RE.sub(" ", t)
    t = re.sub(r"^(?:[-·•]|\(?\d{1,2}\)|[①-⑳])\s*", "", t)
    return t.strip()


def evidence_around(sentence: str, term: str, width: int = 250) -> str:
    """근거: 상대 약이 나오는 문장. 길면 약 이름 주변만"""
    s = tidy_evidence(sentence)
    if len(s) <= width:
        return s
    i = normalize_spelling(s).find(term)
    if i < 0:
        return s[:width] + "…"
    lo = max(0, i - width // 2)
    return ("…" if lo else "") + s[lo: lo + width] + ("…" if lo + width < len(s) else "")


def link_item(item: str, index: dict[str, set]) -> tuple[dict[str, tuple[set, str]], int]:
    """항목 → ({단어: (성분 코드들, 근거 문장)}, 부정문으로 제외한 단어 수)"""
    found: dict[str, tuple[set, str]] = {}
    negated = 0
    prev_negated = False
    for sent in sentences(item):
        is_neg = is_negated(sent) or (prev_negated and bool(LIST_START_RE.match(sent)))
        prev_negated = is_neg
        # '(… 제외)' 안의 약과 검사 용어로 쓰인 성분명('트롬빈 잠재성')은 상대에서 뺌
        terms = link_terms(CONTEXT_STOP_RE.sub(" ", EXCLUDE_PAREN_RE.sub(" ", sent)), index)
        if not terms:
            continue
        if is_neg:
            negated += len(terms)
            continue
        for t, codes in terms.items():
            found.setdefault(t, (codes, evidence_around(sent, t)))
    return found, negated


# ─────────────────────────────────────
# 4. 추출
# ─────────────────────────────────────
def extract(products: list[dict], g: GraphData, index: dict[str, set], include_inactive: bool,
            subject_filter: str | None):
    seq_codes: dict[str, set] = defaultdict(set)
    for (seq, code) in g.contains:
        seq_codes[seq].add(code)

    pairs: dict[tuple, dict] = {}
    single_total: Counter = Counter()          # (주어 성분, 문서 구분)별 '주의사항이 있는 단일제' 수 (비율 분모)
    combo_total: Counter = Counter()           # 주어 성분별 '주의사항이 있는 복합제' 수 (복합제 지지 비율 분모)
    unlinked: Counter = Counter()
    stats: Counter = Counter()
    term_cache: dict[str, dict] = {}

    for p in products:
        m = p.get("metadata", {})
        seq = m.get("item_seq")
        caution = (p.get("sections") or {}).get("caution") or ""
        if not seq or not caution:
            stats["주의사항 없음"] += 1
            continue
        if not include_inactive and not (m.get("is_active") and m.get("is_finished_drug")):
            stats["취소·원료 제외"] += 1
            continue
        subjects = seq_codes.get(seq, set())
        if not subjects:
            stats["성분 매핑 없음"] += 1
            continue
        single = len(subjects) == 1
        label = "rx" if "전문" in (m.get("etc_otc") or "") else "otc"   # 일반/전문의약품 문서는 형식·내용 범위가 달라 따로 셈
        if subject_filter:
            wanted = {c for c in subjects if subject_filter in g.ingredients.get(c, {}).get("name_kor", "")}
            if not wanted:
                continue
        else:
            wanted = subjects
        if single:
            for c in wanted:
                single_total[(c, label)] += 1
        else:
            for c in wanted:
                combo_total[(c, label)] += 1
        stats["처리 제품"] += 1

        for title, body in split_articles(caution):
            kind = classify_article(title)
            if kind == "skip":
                continue
            for item in split_items(body):
                if PHARMACEUTICAL_RE.search(item):
                    stats["조제(배합) 주의 제외"] += 1
                    continue
                has_cue = bool(INTERACTION_CUE.search(item))
                if kind == "contra" and not TAKING_CUE.search(item):
                    continue
                if kind in ("consult", "other", "untitled") and not has_cue:
                    continue
                if item not in term_cache:
                    term_cache[item] = link_item(item, index)
                found, negated = term_cache[item]
                # 복합제에서 항목이 주어 성분을 직접 부르는지 (예: '아세트아미노펜을 장기간 복용시 와파린과…')
                named = {c for cs, _ in found.values() for c in cs & subjects}
                stats["부정문으로 제외한 언급"] += negated
                linked = {t: (cs - subjects, ev) for t, (cs, ev) in found.items()}
                linked = {t: v for t, v in linked.items() if v[0]}
                if not linked:
                    if has_cue:
                        for w in re.findall(r"[가-힣]{2,12}(?:제|약)(?=[\s,.(·)]|$)", item):
                            unlinked[w] += 1
                    continue
                relation = "contra" if kind == "contra" else "caution"
                for term, (partner_codes, evidence) in linked.items():
                    # 심각도·효과는 그 약이 나온 문장 기준 (긴 표에서 다른 약의 '출혈'이 옮겨붙지 않게)
                    severity = "high" if relation == "contra" or HIGH_CUE.search(evidence) else "moderate"
                    effects = [name for name, rx in EFFECT_RES if rx.search(evidence)]
                    for subj in wanted:
                        for partner in partner_codes:
                            key = (subj, partner, relation)
                            e = pairs.setdefault(key, {
                                "single": set(), "single_by": defaultdict(set), "combo": set(), "combo_named": set(),
                                "combo_named_by": defaultdict(set), "named_effects": Counter(),
                                "named_severity": "moderate", "evidence_seq": {},
                                "named_evidence": Counter(), "terms": Counter(), "evidence": Counter(),
                                "effects": Counter(), "severity": "moderate", "articles": Counter(),
                            })
                            (e["single"] if single else e["combo"]).add(seq)
                            if single:
                                e["single_by"][label].add(seq)
                            elif subj in named:
                                # 복합제는 다른 성분 때문에 적힌 문장일 수 있어, 주어 성분 이름이 같은 항목에 있을 때만 근거로 셈
                                e["combo_named"].add(seq)
                                e["combo_named_by"][label].add(seq)
                                e["named_effects"].update(effects)
                                if severity == "high":
                                    e["named_severity"] = "high"
                                e["named_evidence"][evidence] += 1
                            e["terms"][term] += 1
                            e["evidence"][evidence] += 1
                            e["evidence_seq"].setdefault(evidence, seq)     # 이 문장이 나온 문서 (출처 표시용)
                            e["effects"].update(effects)
                            e["articles"][kind] += 1
                            if severity == "high":
                                e["severity"] = "high"
                stats["추출 항목"] += 1
    return pairs, (single_total, combo_total), unlinked, stats


def pick_evidence(*counters: Counter) -> str:
    """가장 많이 나온 근거 문장. 약 이름만 있는 짧은 조각('와파린')보다 문장을 우선"""
    for c in counters:
        for ev, _ in c.most_common():
            if len(ev) >= 20:
                return ev
    for c in counters:
        if c:
            return c.most_common(1)[0][0]
    return ""


def summarize(pairs, totals, g: GraphData, min_support: int, min_ratio: float) -> list[dict]:
    single_total, combo_total = totals if isinstance(totals, tuple) else (totals, Counter())
    rows = []
    for (subj, partner, relation), e in pairs.items():
        total = single_total.get((subj, "otc"), 0) + single_total.get((subj, "rx"), 0)
        support = len(e["single"])
        ratio = support / total if total else 0.0
        # 일반/전문 문서 중 한쪽이라도 기준을 넘으면 candidate
        # (전문의약품 '상호작용' 조항에만 있는 내용은 전체 분모로 나누면 구조적으로 비율이 낮게 나옴)
        by = {}
        for label in ("otc", "rx"):
            t = single_total.get((subj, label), 0)
            sup = len(e["single_by"].get(label, ()))
            by[label] = (sup, t, sup / t if t else 0.0)
        cand = any(sup > 0 and sup >= min(min_support, t) and r >= min_ratio for sup, t, r in by.values())
        # 단일제가 없거나 단일제 문서엔 없는 성분(아세트아미노펜–와파린 등): 주어 성분을 직접 부른 복합제 문장으로 판단
        # 일반/전문 복합제도 따로 계산 (전문 복합제는 대부분 적고 일반 복합제는 대부분 안 적어, 합치면 비율이 묻힘)
        named = len(e["combo_named"])
        ct = combo_total.get((subj, "otc"), 0) + combo_total.get((subj, "rx"), 0)
        combo_cand = named >= min_support and any(
            (t := combo_total.get((subj, label), 0)) > 0
            and len(e["combo_named_by"].get(label, ())) / t >= min_ratio
            for label in ("otc", "rx"))
        cand = cand or combo_cand
        lo, hi = sorted([subj, partner])
        name = lambda c: g.ingredients.get(c, {}).get("name_kor", "") or c  # noqa: E731
        rows.append({
            "subject_code": subj, "subject": name(subj),
            "partner_code": partner, "partner": name(partner),
            # 단일제 근거가 없으면 심각도·효과도 주어 성분을 부른 복합제 문장만으로 (다른 성분 문장의 '중증 출혈'이 옮겨붙지 않게)
            "relation": relation, "severity": e["severity"] if support else e["named_severity"],
            "effects": ", ".join(k for k, _ in (e["effects"] if support else e["named_effects"]).most_common(4)),
            "support": support, "total": total, "ratio": round(ratio, 3),
            "combo_support": len(e["combo"]),
            "combo_named": f"{named}/{ct}",
            "candidate": cand,
            "otc": f"{by['otc'][0]}/{by['otc'][1]}", "rx": f"{by['rx'][0]}/{by['rx'][1]}",
            "in_dur_contra": (lo, hi) in g.pairs,
            "terms": ", ".join(k for k, _ in e["terms"].most_common(3)),
            "articles": ", ".join(f"{k}:{v}" for k, v in e["articles"].most_common()),
            "evidence": (ev := pick_evidence(e["named_evidence"], e["evidence"]) if not support else pick_evidence(e["evidence"])),
            "evidence_seq": e["evidence_seq"].get(ev, ""),
            "item_seqs": sorted(e["single"] or e["combo_named"] or e["combo"])[:20],
            "review": "", "reviewed": "",
        })
    rows.sort(key=lambda r: (not r["candidate"], -r["support"], -r["combo_support"]))
    return rows


# ─────────────────────────────────────
# 5. 저장
# ─────────────────────────────────────
CSV_FIELDS = ["review", "reviewed", "candidate", "subject", "partner", "relation", "severity", "effects", "support", "total",
              "ratio", "otc", "rx", "combo_support", "combo_named", "in_dur_contra", "terms", "articles", "evidence", "evidence_seq", "subject_code",
              "partner_code", "item_seqs"]


def apply_review(rows: list[dict], path: str) -> None:
    """검수 파일(review_top.csv) 반영. 판정은 review 열(사람) 우선, 비어 있으면 claude 열(1차 판정).
    X → candidate 해제, O → reviewed=O. 같은 성분 쌍이면 방향·관계와 무관하게 적용"""
    decisions: dict[tuple, str] = {}
    with open(path, encoding="utf-8-sig") as f:
        for d in csv.DictReader(f):
            v = (d.get("review") or "").strip().upper() or (d.get("claude") or "").strip().upper()
            if v in ("O", "X"):
                decisions[tuple(sorted((d["subject_code"], d["partner_code"])))] = v
    n = Counter()
    for r in rows:
        v = decisions.get(tuple(sorted((r["subject_code"], r["partner_code"]))))
        if not v:
            continue
        r["reviewed"] = v
        n[v] += 1
        if v == "X":
            r["candidate"] = False
    logger.info(f"검수 반영 ({path}): 판정 {len(decisions):,}쌍 → 행 O {n['O']:,} / X {n['X']:,}")


def write_csv(rows: list[dict], path: str):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:      # 엑셀 한글 깨짐 방지
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({**r, "item_seqs": " ".join(r["item_seqs"])})
    logger.info(f"검수 CSV: {path} ({len(rows):,}행, candidate {sum(r['candidate'] for r in rows):,})")


def _put_with_retry(data: dict, key: str, attempts: int = 5) -> None:
    """S3 업로드 + 재시도. 네트워크 오류(DNS 실패·연결 끊김)는 예외로, 권한 오류 등은 False로 옴 → 둘 다 재시도"""
    import time
    for n in range(1, attempts + 1):
        try:
            if upload_json(data, key):
                return
            err = "업로드 실패(권한·버킷 설정 확인)"
        except Exception as exc:                       # botocore EndpointConnectionError 등
            err = f"{type(exc).__name__}: {exc}"
        if n < attempts:
            wait = 2 ** n
            logger.warning(f"  {key} 업로드 실패 ({n}/{attempts}) → {wait}초 후 재시도: {err[:120]}")
            time.sleep(wait)
    raise SystemExit(f"❌ {key} 업로드를 {attempts}번 시도했지만 실패했습니다. 네트워크(와이파이·VPN·DNS)를 확인한 뒤 "
                     f"다시 실행하세요. 같은 파일 이름으로 덮어쓰므로 재실행해도 안전합니다. 마지막 오류: {err[:200]}")


def upload(rows: list[dict], batch_size: int = 500):
    """silver/label_interactions/<날짜>/batch_*.json + _manifest.json
    manifest는 모든 batch가 성공했을 때만 마지막에 씀 → 적재 단계는 manifest에 적힌 batch만 읽음
    (중간에 끊긴 업로드나 이전 실행의 남은 batch 파일을 읽지 않기 위함)"""
    from datetime import datetime
    docs = [{
        "doc_id": f"label_ix_{r['subject_code']}_{r['partner_code']}_{r['relation']}",
        "doc_type": "label_interaction",
        "text": f"{r['subject']} + {r['partner']} ({r['relation']}): {r['evidence']}",
        "metadata": {**{k: v for k, v in r.items() if k != "review"},
                     "source_name": SOURCE, "source_url": SOURCE_URL, "rule_version": RULE_VERSION},
    } for r in rows]
    batches = []
    for i in range(0, len(docs), batch_size):
        name = f"batch_{i // batch_size:04d}.json"
        _put_with_retry({"count": len(docs[i:i + batch_size]), "items": docs[i:i + batch_size]},
                        silver_key("label_interactions", name))
        batches.append(name)
    _put_with_retry({
        "batches": batches, "count": len(docs), "rule_version": RULE_VERSION,
        "reviewed": sum(1 for r in rows if r.get("reviewed") == "O"),
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }, silver_key("label_interactions", "_manifest.json"))
    logger.info(f"silver/label_interactions 업로드: {len(docs):,}건, batch {len(batches)}개 + _manifest.json")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", default="label_interactions_review.csv")
    ap.add_argument("--subject", help="주어 성분명 일부로 제한 (예: 이부프로펜)")
    ap.add_argument("--min-support", type=int, default=3, help="candidate 최소 지지 단일제 수 (단일제가 더 적으면 그 수)")
    ap.add_argument("--min-ratio", type=float, default=0.2, help="candidate 최소 비율 (지지/전체 단일제)")
    ap.add_argument("--include-inactive", action="store_true")
    ap.add_argument("--review", help="검수 파일 경로 (review_top.csv). X 판정 쌍은 candidate에서 제외")
    ap.add_argument("--upload", action="store_true", help="silver/label_interactions 에 업로드")
    args = ap.parse_args()

    logger.info("① Silver 로드 (load_graph.py와 같은 입력)")
    dur_types = ["combination_ban", "pregnancy_ban", "age_specific_ban", "elderly_caution",
                 "dose_caution", "dosing_period_caution", "effect_duplicate"]
    by_type = {t: latest_items(f"silver/dur_ingredient/{t}/") for t in dur_types}
    code_map = latest_items("silver/dur_ingredient/code_map/")
    products = latest_items("silver/drugs/drug_permit/")
    ingr_rows = latest_items("silver/drug_ingredients/")

    logger.info("② 성분 코드 구성 (GraphData)")
    g = GraphData()
    g.build_dur(by_type)
    g.build_code_map(code_map)
    g.build_permit(products, ingr_rows)
    index = build_term_index(g)
    logger.info(f"  성분 {len(g.ingredients):,}종, 연결용 단어 {len(index):,}개")

    logger.info("③ 주의사항 항목 추출")
    pairs, single_total, unlinked, stats = extract(products, g, index, args.include_inactive, args.subject)
    for k, v in stats.items():
        logger.info(f"  {k}: {v:,}")
    rows = summarize(pairs, single_total, g, args.min_support, args.min_ratio)
    cand = [r for r in rows if r["candidate"]]
    logger.info(f"  성분 쌍 {len(rows):,}개 → candidate {len(cand):,}개 "
                f"(이 중 DUR 병용금기와 겹침 {sum(r['in_dur_contra'] for r in cand):,}개)")
    if unlinked:
        logger.info("  성분으로 연결 못 한 약물 계열어 (상위 15, 사전 보완 후보): "
                    + ", ".join(f"{w}({n})" for w, n in unlinked.most_common(15)))

    if args.review:
        apply_review(rows, args.review)
    write_csv(rows, args.csv)
    if args.upload:
        upload([r for r in rows if r["candidate"]])          # 적재 단계 입력: candidate(검수 X 제외)만


if __name__ == "__main__":
    main()
