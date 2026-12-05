"""
[GRAPH 1] Silver → Neo4j Knowledge Graph 적재

입력 (각 prefix의 최신 날짜 폴더만 사용)
  silver/dur_ingredient/{type}/        DUR 성분정보 (금기·주의 엣지의 기준 데이터)
  silver/dur_ingredient/code_map/      원료코드(M/I) → DUR 성분코드(D) 공식 매핑
  silver/drugs/drug_permit/            제품 마스터 (허가정보)
  silver/drug_ingredients/             제품-주성분 (허가정보, M코드)
  silver/dur_interactions/{임부·연령·노인}/  DUR 품목정보 (제품 단위 지정)

그래프 스키마
  (:Drug {item_seq})-[:CONTAINS]->(:Ingredient {code})
  (:Ingredient)-[:CONTRAINDICATED_WITH]-(:Ingredient)        성분 쌍당 엣지 1개, code 사전순 lo→hi로 저장 (조회 시 방향 무시)
  (:Ingredient)-[:RESTRICTED_FOR]->(:PatientGroup {code})     PREGNANT / PEDIATRIC / ELDERLY
  (:Ingredient)-[:BELONGS_TO]->(:EffectGroup {name})          효능군중복 검사용
  (:Drug)-[:DUR_FLAGGED {ingr_codes}]->(:PatientGroup)        DUR 품목정보가 이 '제품'을 임부·연령·노인 대상으로 지정
                                                               (서방정 등 특정 제형에만 해당하는 성분 금기의 제품별 판정 근거)
  Ingredient 속성: dose_limits(1일 최대투여량), term_limits(최대투여기간)

Ingredient.code 규칙
  DUR 성분코드가 있으면 D코드 (예: D000762)
  DUR에 없는 성분은 'M:' + 원료코드 (금기 대상은 아니지만 동일 성분 중복 검사에 필요)

사용법
  python load_graph.py            # 증분 적재 (MERGE)
  python load_graph.py --reset    # 그래프 전체 삭제 후 재적재
"""
import argparse
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv
from loguru import logger

load_dotenv(Path(__file__).resolve().parent.parent / "config" / ".env", override=True)
from utils_s3 import list_keys, download_json

from neo4j import GraphDatabase

BATCH = 2000
DATE_RE = re.compile(r"/(\d{4}-\d{2}-\d{2})/")

DUR_SOURCE = "식약처 DUR 성분정보"
DUR_SOURCE_URL = "https://www.data.go.kr/data/15056780/openapi.do"

PATIENT_GROUPS = [
    {"code": "PREGNANT",  "name": "임부"},
    {"code": "PEDIATRIC", "name": "소아·청소년"},
    {"code": "ELDERLY",   "name": "노인(65세 이상)"},
]
TYPE_TO_GROUP = {
    "pregnancy_ban": "PREGNANT",
    "age_specific_ban": "PEDIATRIC",
    "elderly_caution": "ELDERLY",
}


# ─────────────────────────────────────
# S3 로드
# ─────────────────────────────────────
LABEL_PREFIX = "silver/label_interactions/"
LABEL_SOURCE = "식약처 의약품 제품 허가정보 사용상의 주의사항"
LABEL_SOURCE_URL = "https://www.data.go.kr/data/15095677/openapi.do"


def label_caution_rows() -> list[dict]:
    """silver/label_interactions (etl_label_interaction.py --upload 결과) → INTERACTS_CAUTION 간선 행
    - _manifest.json에 적힌 batch만 읽음 (중간에 끊긴 업로드·이전 실행의 남은 파일 제외)
    - 방향(이부프로펜 문서 기준 / 와파린 문서 기준)과 관계(caution/contra)를 성분 쌍 하나로 합침
    - DUR 병용금기 간선이 이미 있는 쌍은 적재 쿼리에서 제외 (DUR이 우선)"""
    manifests = [k for k in list_keys(LABEL_PREFIX) if k.endswith("/_manifest.json")]
    if not manifests:
        logger.warning(f"  {LABEL_PREFIX}: _manifest.json 없음 → INTERACTS_CAUTION 건너뜀 "
                       f"(etl_label_interaction.py --upload 를 끝까지 실행했는지 확인)")
        return []
    by_date = {m.group(1): k for k in manifests if (m := DATE_RE.search(k[len(LABEL_PREFIX) - 1:]))}
    rd = os.getenv("RUN_DATE")
    date = rd if rd in by_date else sorted(by_date)[-1]
    manifest = download_json(by_date[date]) or {}
    folder = by_date[date].rsplit("/", 1)[0]
    docs = []
    for name in manifest.get("batches", []):
        docs.extend((download_json(f"{folder}/{name}") or {}).get("items", []))
    if len(docs) != manifest.get("count", len(docs)):
        logger.warning(f"  label_interactions 건수 불일치: manifest {manifest.get('count')} / 읽음 {len(docs)}")
    logger.info(f"  {LABEL_PREFIX} ({date}, {manifest.get('rule_version')}): {len(docs):,}건")

    sev_rank = {"moderate": 1, "high": 2}
    pairs: dict[tuple, dict] = {}
    for d in docs:
        m = d.get("metadata", {})
        a, b = m.get("subject_code"), m.get("partner_code")
        if not a or not b or a == b or m.get("candidate") is False:
            continue
        lo, hi = sorted([a, b])
        e = pairs.setdefault((lo, hi), {"lo": lo, "hi": hi, "relations": set(), "severity": "moderate",
                                        "support": 0, "reviewed": False, "effects": [], "evidence": [],
                                        "evidence_from": [], "evidence_seq": [], "item_seqs": [], "rule_version": m.get("rule_version")})
        e["relations"].add(m.get("relation") or "caution")
        if sev_rank.get(m.get("severity"), 0) > sev_rank[e["severity"]]:
            e["severity"] = m["severity"]
        named = int(str(m.get("combo_named") or "0").split("/")[0] or 0)    # 단일제 근거가 없으면 복합제 근거 수
        e["support"] = max(e["support"], int(m.get("support") or 0) or named)
        e["reviewed"] = e["reviewed"] or m.get("reviewed") == "O"
        for x in (m.get("effects") or "").split(", "):
            if x and x not in e["effects"]:
                e["effects"].append(x)
        if m.get("evidence") and len(e["evidence"]) < 2:
            e["evidence"].append(m["evidence"])
            e["evidence_from"].append(m.get("subject") or a)       # 어느 성분의 허가 문서 문장인지
            e["evidence_seq"].append(str(m.get("evidence_seq") or ""))   # 그 문장이 나온 제품 (출처 표시용)
        for seq in m.get("item_seqs") or []:
            if seq not in e["item_seqs"] and len(e["item_seqs"]) < 20:
                e["item_seqs"].append(seq)
    rows = [{**e, "relations": sorted(e["relations"]), "effects": e["effects"][:6]} for e in pairs.values()]
    logger.info(f"  INTERACTS_CAUTION 후보 성분 쌍 {len(rows):,}개 (검수 O {sum(r['reviewed'] for r in rows):,}개)")
    return rows


def latest_items(prefix: str) -> list[dict]:
    """prefix 아래 날짜 폴더 중 가장 최신 것만 읽기 (ETL 재실행으로 날짜 폴더가 여러 개여도 안전)"""
    keys = [k for k in list_keys(prefix) if k.endswith(".json")]
    dates = sorted({m.group(1) for k in keys if (m := DATE_RE.search(k[len(prefix) - 1:]))})
    if not dates:
        logger.warning(f"  {prefix}: 데이터 없음")
        return []
    rd = os.getenv("RUN_DATE")
    latest = rd if rd in dates else dates[-1]      # RUN_DATE 폴더가 있으면 그 날짜 (덤프와 같은 기준으로 맞춤)
    items = []
    for k in keys:
        if f"/{latest}/" in k:
            items.extend((download_json(k) or {}).get("items", []))
    logger.info(f"  {prefix} ({latest}): {len(items)}건")
    return items


def meta(x: dict) -> dict:
    return x.get("metadata", x)


# 공식 코드 매핑(code_map)에 없는 원료를 이름으로 DUR 성분에 연결할 때 쓰는 정규화
# 예) '아세트아미노펜 제피세립' / '아세트아미노펜(미분화)' / '판토텐산 칼슘' → DUR 성분명과 비교
FORM_WORDS = ["코팅과립", "제피세립", "직타용", "미분화", "미립자", "과립", "세립", "분말", "결정"]
_FORM_RE = re.compile("|".join(sorted(FORM_WORDS, key=len, reverse=True)))
_HANGUL_RE = re.compile(r"[가-힣]")


def canon_ingredient(name: str | None) -> str:
    """공백·괄호 속 원료 표기·원료 표기 단어 제거 (graph_tools.canon_ingredient와 같은 규칙)"""
    n = re.sub(r"\s+", "", name or "")
    n = re.sub(r"[\(\[]([^\)\]]*)[\)\]]", lambda m: "" if _FORM_RE.fullmatch(m.group(1)) else m.group(0), n)
    return _FORM_RE.sub("", n)


# ─────────────────────────────────────
# 그래프 데이터 구성
# ─────────────────────────────────────
class GraphData:
    def __init__(self):
        self.ingredients: dict[str, dict] = {}
        self.drugs: dict[str, dict] = {}
        self.contains: dict[tuple, dict] = {}
        self.pairs: dict[tuple, dict] = {}
        self.restrictions: dict[tuple, dict] = {}
        self.effects: dict[tuple, set] = defaultdict(set)
        self.dose_limits: dict[str, set] = defaultdict(set)
        self.term_limits: dict[str, set] = defaultdict(set)
        self.m2d: dict[str, set] = defaultdict(set)
        self.product_flags: dict[tuple, set] = defaultdict(set)   # (item_seq, group) → {성분코드}
        self.stats = defaultdict(int)
        self._name_index: dict[str, set] | None = None
        self.name_matched: dict[str, set] = {}       # 원료코드 → 이름으로 연결된 D코드 (검토용 로그)

    def name_index(self) -> dict[str, set]:
        """정규화한 한글 성분명 → DUR 성분코드 (DUR 성분명 + code_map의 원료명 별칭)"""
        if self._name_index is None:
            idx: dict[str, set] = defaultdict(set)
            for code, e in self.ingredients.items():
                if not e["in_dur"]:
                    continue
                for n in {e["name_kor"], *e["aliases"]}:
                    if n and _HANGUL_RE.search(n):          # 영문명은 순서 대응 오류가 있어 사용 안 함
                        idx[canon_ingredient(n)].add(code)
            idx.pop("", None)
            self._name_index = idx
        return self._name_index

    def add_ingredient(self, code: str, kor: str = "", eng: str = "", in_dur: bool = False):
        e = self.ingredients.setdefault(code, {"code": code, "name_kor": "", "name_eng": "",
                                               "aliases": set(), "in_dur": False})
        if kor and not e["name_kor"]:
            e["name_kor"] = kor
        if eng and not e["name_eng"]:
            e["name_eng"] = eng
        e["aliases"].update(x for x in (kor, eng) if x)
        e["in_dur"] = e["in_dur"] or in_dur

    # ── DUR 성분정보 ──────────────────────
    def build_dur(self, by_type: dict[str, list[dict]]):
        for row in by_type.get("combination_ban", []):
            m = meta(row)
            a, b = m.get("ingr_code_a"), m.get("ingr_code_b")
            if not (a and b):
                self.stats["병용금기_코드없음_스킵"] += 1
                continue
            self.add_ingredient(a, m.get("ingredient_a_kor", ""), m.get("ingredient_a_eng", ""), True)
            self.add_ingredient(b, m.get("ingredient_b_kor", ""), m.get("ingredient_b_eng", ""), True)
            lo, hi = sorted([a, b])
            e = self.pairs.setdefault((lo, hi), {"reasons": {}, "conditions": set(), "variants": set(),
                                                 "dates": set(), "n_records": 0})
            date = m.get("notification_date", "")
            if m.get("reason"):
                e["reasons"][m["reason"]] = max(e["reasons"].get(m["reason"], ""), date)
            if m.get("remark"):
                e["conditions"].add(m["remark"])          # 예: '48시간 이내 병용금기'
            if m.get("mix_ingr_a") or m.get("mix_ingr_b"):
                # 복합제 형태로도 금기가 적용된다는 근거 (A/B 방향은 원본 기준)
                e["variants"].add(json.dumps({
                    "a": a, "mix_a": m.get("mix_ingr_a", ""),
                    "b": b, "mix_b": m.get("mix_ingr_b", ""),
                }, ensure_ascii=False, sort_keys=True))
            if date:
                e["dates"].add(date)
            e["n_records"] += 1

        for t, group in TYPE_TO_GROUP.items():
            for row in by_type.get(t, []):
                m = meta(row)
                code = m.get("ingr_code_a")
                if not code:
                    continue
                self.add_ingredient(code, m.get("ingredient_a_kor", ""), m.get("ingredient_a_eng", ""), True)
                e = self.restrictions.setdefault((code, group), {
                    "level": "caution", "grades": set(), "ages": set(), "age_unknown": False,
                    "age_bases": set(), "reasons": set(), "remarks": set(), "forms": set(), "dur_type": t,
                })
                if m.get("level") == "ban":
                    e["level"] = "ban"
                if m.get("pregnancy_grade") is not None:
                    e["grades"].add(m["pregnancy_grade"])
                if t == "age_specific_ban":
                    if m.get("max_age_months") is None:
                        e["age_unknown"] = True
                    else:
                        e["ages"].add(m["max_age_months"])
                    if m.get("age_base"):
                        e["age_bases"].add(m["age_base"])
                for src, dst in (("reason", "reasons"), ("remark", "remarks"), ("form_name", "forms")):
                    if m.get(src):
                        e[dst].add(m[src])

        for row in by_type.get("effect_duplicate", []):
            m = meta(row)
            code, eff = m.get("ingr_code_a"), m.get("effect_name")
            if code and eff:
                self.add_ingredient(code, m.get("ingredient_a_kor", ""), m.get("ingredient_a_eng", ""), True)
                if m.get("sers_name"):
                    self.effects[(code, eff)].add(m["sers_name"])
                else:
                    self.effects[(code, eff)]

        for t, store, field in (("dose_caution", self.dose_limits, "max_qty"),
                                ("dosing_period_caution", self.term_limits, "max_term")):
            for row in by_type.get(t, []):
                m = meta(row)
                code = m.get("ingr_code_a")
                if code and m.get(field):
                    self.add_ingredient(code, m.get("ingredient_a_kor", ""), m.get("ingredient_a_eng", ""), True)
                    form = m.get("form_name") or "전체"
                    store[code].add(f"{form}: {m[field]}")

    # ── 코드 매핑 ─────────────────────────
    def build_code_map(self, rows: list[dict]):
        for r in rows:
            r = meta(r)
            if r.get("src_code") and r.get("dur_code"):
                self.m2d[r["src_code"]].add(r["dur_code"])
                self.add_ingredient(r["dur_code"], r.get("dur_name_kor", ""), r.get("dur_name_eng", ""), True)
                if r.get("src_name"):
                    self.ingredients[r["dur_code"]]["aliases"].add(r["src_name"])

    # ── 허가정보 (제품 + CONTAINS) ─────────
    def build_product_flags(self, by_type: dict[str, list[dict]]):
        """DUR 품목정보: 식약처가 성분 규칙을 실제 제품에 적용한 목록 (제형 조건 반영됨)"""
        for t, group in TYPE_TO_GROUP.items():
            for row in by_type.get(t, []):
                m = meta(row)
                seq, code = m.get("item_seq"), m.get("ingr_code_a")
                if seq and code:
                    self.product_flags[(seq, group)].add(code)
        self.stats["DUR_FLAGGED_제품지정"] = len(self.product_flags)

    def build_permit(self, products: list[dict], ingr_rows: list[dict]):
        for p in products:
            m = meta(p)
            seq = m.get("item_seq")
            if not seq:
                continue
            self.drugs[seq] = {
                "item_seq": seq,
                "name": m.get("name", ""),
                "name_eng": m.get("name_eng", ""),
                "manufacturer": m.get("manufacturer", ""),
                "etc_otc": m.get("etc_otc", ""),
                "is_otc": bool(m.get("is_otc")),
                "is_active": bool(m.get("is_active", True)),
                "is_finished_drug": bool(m.get("is_finished_drug", True)),
                "atc_code": m.get("atc_code", ""),
                "bar_codes": list(m.get("bar_codes") or []),
                "official_url": m.get("official_url", ""),
            }

        for r in ingr_rows:
            m = meta(r)
            seq, src = m.get("item_seq"), m.get("ingr_code", "")
            if not seq:
                continue
            if seq not in self.drugs:              # mcpn에만 있는 제품 → 최소 정보로 생성
                self.drugs[seq] = {"item_seq": seq, "name": m.get("item_name", ""), "etc_otc": m.get("etc_otc", ""),
                                   "is_otc": bool(m.get("is_otc")), "is_active": bool(m.get("is_active", True)),
                                   "is_finished_drug": True, "name_eng": "", "manufacturer": "",
                                   "atc_code": "", "bar_codes": [], "official_url": ""}
            d_codes = sorted(self.m2d.get(src, set()))
            mapped_by = "code_map" if d_codes else ""
            if not d_codes:      # 공식 매핑에 없으면 한글 성분명으로 DUR 성분 찾기
                d_codes = sorted(self.name_index().get(canon_ingredient(m.get("ingr_name_kor", "")), set()))
                if d_codes:
                    mapped_by = "name"
                    self.name_matched.setdefault(f"{src}|{m.get('ingr_name_kor', '')}", set()).update(d_codes)
            if d_codes:
                targets, mapped = d_codes, True
                self.stats["CONTAINS_D코드연결" if mapped_by == "code_map" else "CONTAINS_이름매칭연결"] += 1
            else:
                key = f"M:{src}" if src else f"N:{m.get('ingr_name_kor', '')}"
                if key in ("M:", "N:"):
                    continue
                self.add_ingredient(key, m.get("ingr_name_kor", ""), m.get("ingr_name_eng", ""), False)
                targets, mapped = [key], False
                self.stats["CONTAINS_DUR외성분"] += 1
            for code in targets:
                self.contains[(seq, code)] = {
                    "item_seq": seq, "code": code, "src_code": src, "mapped_to_dur": mapped,
                    "mapped_by": mapped_by if mapped else "",
                    "amount": m.get("amount", ""), "unit": m.get("unit", ""),
                }

    # ── Neo4j 적재용 행 변환 ───────────────
    def rows(self) -> dict[str, list[dict]]:
        ingredients = [{**v, "aliases": sorted(v["aliases"])} for v in self.ingredients.values()]
        for r in ingredients:
            r["dose_limits"] = sorted(self.dose_limits.get(r["code"], []))
            r["term_limits"] = sorted(self.term_limits.get(r["code"], []))

        pairs = []
        for (lo, hi), e in self.pairs.items():
            reasons = [r for r, _ in sorted(e["reasons"].items(), key=lambda kv: kv[1], reverse=True)]
            dates = sorted(e["dates"])
            pairs.append({
                "lo": lo, "hi": hi,
                "reasons": reasons,
                "latest_reason": reasons[0] if reasons else "",
                "conditions": sorted(e["conditions"]),
                "variants": sorted(e["variants"]),
                "first_notified": dates[0] if dates else "",
                "last_notified": dates[-1] if dates else "",
                "n_records": e["n_records"],
            })

        restrictions = []
        for (code, group), e in self.restrictions.items():
            restrictions.append({
                "code": code, "group": group, "level": e["level"], "dur_type": e["dur_type"],
                "pregnancy_grade": min(e["grades"]) if e["grades"] else None,     # 1등급이 가장 엄격
                # 연령: 알려진 기준 중 가장 넓은 범위, 기준을 모르는 레코드가 있으면 age_unknown=True
                "max_age_months": max(e["ages"]) if e["ages"] else None,
                "age_unknown": e["age_unknown"],
                "age_bases": sorted(e["age_bases"]),
                "reasons": sorted(e["reasons"]),
                "remarks": sorted(e["remarks"]),
                "forms": sorted(e["forms"]),
            })

        effects = [{"code": c, "effect": eff, "series": sorted(s)} for (c, eff), s in self.effects.items()]
        return {
            "ingredients": ingredients,
            "drugs": list(self.drugs.values()),
            "contains": list(self.contains.values()),
            "pairs": pairs,
            "restrictions": restrictions,
            "effects": effects,
            "product_flags": [{"item_seq": seq, "group": grp, "ingr_codes": sorted(codes)}
                              for (seq, grp), codes in self.product_flags.items()],
        }


# ─────────────────────────────────────
# Neo4j 쿼리
# ─────────────────────────────────────
CONSTRAINTS = [
    "CREATE CONSTRAINT ingredient_code IF NOT EXISTS FOR (i:Ingredient) REQUIRE i.code IS UNIQUE",
    "CREATE CONSTRAINT drug_item_seq IF NOT EXISTS FOR (d:Drug) REQUIRE d.item_seq IS UNIQUE",
    "CREATE CONSTRAINT patient_group_code IF NOT EXISTS FOR (g:PatientGroup) REQUIRE g.code IS UNIQUE",
    "CREATE CONSTRAINT effect_group_name IF NOT EXISTS FOR (e:EffectGroup) REQUIRE e.name IS UNIQUE",
    "CREATE INDEX ingredient_name_kor IF NOT EXISTS FOR (i:Ingredient) ON (i.name_kor)",
    "CREATE INDEX drug_name IF NOT EXISTS FOR (d:Drug) ON (d.name)",
]

Q = {
    "ingredients": """
        UNWIND $rows AS r
        MERGE (i:Ingredient {code: r.code})
        SET i.name_kor = r.name_kor, i.name_eng = r.name_eng, i.aliases = r.aliases,
            i.in_dur = r.in_dur, i.dose_limits = r.dose_limits, i.term_limits = r.term_limits""",
    "drugs": """
        UNWIND $rows AS r
        MERGE (d:Drug {item_seq: r.item_seq})
        SET d.name = r.name, d.name_eng = r.name_eng, d.manufacturer = r.manufacturer,
            d.etc_otc = r.etc_otc, d.is_otc = r.is_otc, d.is_active = r.is_active,
            d.is_finished_drug = r.is_finished_drug, d.atc_code = r.atc_code,
            d.bar_codes = r.bar_codes, d.official_url = r.official_url""",
    "contains": """
        UNWIND $rows AS r
        MATCH (d:Drug {item_seq: r.item_seq})
        MATCH (i:Ingredient {code: r.code})
        MERGE (d)-[c:CONTAINS]->(i)
        SET c.src_code = r.src_code, c.mapped_to_dur = r.mapped_to_dur, c.mapped_by = r.mapped_by,
            c.amount = r.amount, c.unit = r.unit""",
    "pairs": f"""
        UNWIND $rows AS r
        MATCH (a:Ingredient {{code: r.lo}})
        MATCH (b:Ingredient {{code: r.hi}})
        MERGE (a)-[e:CONTRAINDICATED_WITH]->(b)
        SET e.reasons = r.reasons, e.latest_reason = r.latest_reason, e.conditions = r.conditions,
            e.variants = r.variants, e.first_notified = r.first_notified, e.last_notified = r.last_notified,
            e.n_records = r.n_records, e.level = 'ban',
            e.source = '{DUR_SOURCE}', e.source_url = '{DUR_SOURCE_URL}'""",
    "restrictions": f"""
        UNWIND $rows AS r
        MATCH (i:Ingredient {{code: r.code}})
        MATCH (g:PatientGroup {{code: r.group}})
        MERGE (i)-[e:RESTRICTED_FOR]->(g)
        SET e.level = r.level, e.dur_type = r.dur_type, e.pregnancy_grade = r.pregnancy_grade,
            e.max_age_months = r.max_age_months, e.age_unknown = r.age_unknown, e.age_bases = r.age_bases,
            e.reasons = r.reasons, e.remarks = r.remarks, e.forms = r.forms,
            e.source = '{DUR_SOURCE}', e.source_url = '{DUR_SOURCE_URL}'""",
    "effects": f"""
        UNWIND $rows AS r
        MATCH (i:Ingredient {{code: r.code}})
        MERGE (g:EffectGroup {{name: r.effect}})
        MERGE (i)-[e:BELONGS_TO]->(g)
        SET e.series = r.series, e.source = '{DUR_SOURCE}', e.source_url = '{DUR_SOURCE_URL}'""",
}
# 노드를 먼저, 관계를 나중에 (MATCH 대상이 있어야 하므로 순서 중요)
Q["product_flags"] = """
        UNWIND $rows AS r
        MATCH (d:Drug {item_seq: r.item_seq})
        MATCH (g:PatientGroup {code: r.group})
        MERGE (d)-[f:DUR_FLAGGED]->(g)
        SET f.ingr_codes = r.ingr_codes, f.source = '식약처 DUR 품목정보',
            f.source_url = 'https://www.data.go.kr/data/15059486/openapi.do'"""

# 허가정보 '병용 주의' (DUR 병용금기에 없는 상호작용). DUR 간선이 있는 쌍은 만들지 않음 (DUR이 우선)
Q["label_caution"] = f"""
        UNWIND $rows AS r
        MATCH (a:Ingredient {{code: r.lo}})
        MATCH (b:Ingredient {{code: r.hi}})
        WHERE NOT (a)-[:CONTRAINDICATED_WITH]-(b)
        MERGE (a)-[e:INTERACTS_CAUTION]->(b)
        SET e.level = 'caution', e.severity = r.severity, e.relations = r.relations, e.effects = r.effects,
            e.evidence = r.evidence, e.evidence_from = r.evidence_from, e.evidence_seq = r.evidence_seq, e.support = r.support,
            e.reviewed = r.reviewed, e.item_seqs = r.item_seqs, e.rule_version = r.rule_version,
            e.source = '{LABEL_SOURCE}', e.source_url = '{LABEL_SOURCE_URL}'"""

LOAD_ORDER = ["ingredients", "drugs", "contains", "pairs", "restrictions", "effects", "product_flags", "label_caution"]


def clear_label_caution(session):
    """INTERACTS_CAUTION은 파생 데이터 → 매번 지우고 다시 만듦 (규칙·검수가 바뀌면 빠진 쌍이 남지 않게)"""
    total = 0
    while True:
        c = session.run("MATCH ()-[e:INTERACTS_CAUTION]->() WITH e LIMIT 10000 DELETE e RETURN count(*) AS c").single()["c"]
        total += c
        if c == 0:
            break
    logger.info(f"  기존 INTERACTS_CAUTION {total:,}개 삭제")


def reset(session):
    total = 0
    while True:
        c = session.run("MATCH (n) WITH n LIMIT 10000 DETACH DELETE n RETURN count(*) AS c").single()["c"]
        total += c
        if c == 0:
            break
    logger.info(f"  기존 노드 {total}개 삭제")


def write(session, name: str, rows: list[dict]):
    for i in range(0, len(rows), BATCH):
        session.run(Q[name], rows=rows[i:i + BATCH]).consume()
    logger.info(f"  ✅ {name:13} {len(rows):>7,}건")


def verify(session):
    logger.info("─" * 60)
    for r in session.run("MATCH (n) RETURN labels(n)[0] AS label, count(*) AS n ORDER BY n DESC"):
        logger.info(f"  노드 {r['label']:14} {r['n']:>8,}")
    for r in session.run("MATCH ()-[e]->() RETURN type(e) AS t, count(*) AS n ORDER BY n DESC"):
        logger.info(f"  관계 {r['t']:22} {r['n']:>8,}")

    r = session.run("""
        MATCH (d:Drug) WHERE d.is_otc AND d.is_active AND d.is_finished_drug
        OPTIONAL MATCH (d)-[c:CONTAINS]->()
        WITH d, count(c) AS n_all, sum(CASE WHEN c.mapped_to_dur THEN 1 ELSE 0 END) AS n_dur
        RETURN count(d) AS total,
               sum(CASE WHEN n_all > 0 THEN 1 ELSE 0 END) AS with_ingr,
               sum(CASE WHEN n_dur > 0 THEN 1 ELSE 0 END) AS with_dur""").single()
    t = max(r["total"], 1)
    logger.info(f"  유효 완제 일반의약품 {r['total']:,}개 | 성분 연결 {r['with_ingr']:,} ({r['with_ingr'] / t * 100:.1f}%)"
                f" | DUR 성분 포함 {r['with_dur']:,} ({r['with_dur'] / t * 100:.1f}%)")

    sample = session.run("""
        MATCH (a:Ingredient {name_kor:'이트라코나졸'})-[e:CONTRAINDICATED_WITH]-(b:Ingredient {name_kor:'심바스타틴'})
        RETURN e.latest_reason AS reason, e.conditions AS cond""").single()
    logger.info(f"  샘플 이트라코나졸–심바스타틴: {dict(sample) if sample else '없음 ⚠️'}")
    sample = session.run("""
        MATCH (a:Ingredient)-[e:INTERACTS_CAUTION]-(b:Ingredient)
        WHERE a.name_kor = '이부프로펜' AND b.name_kor STARTS WITH '와파린'
        RETURN e.severity AS severity, e.support AS support, e.reviewed AS reviewed, e.evidence[0] AS evidence""").single()
    logger.info(f"  샘플 이부프로펜–와파린(병용 주의): {dict(sample) if sample else '없음 (label_interactions 적재 확인)'}")
    logger.info("─" * 60)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="그래프 전체 삭제 후 재적재")
    parser.add_argument("--local", action="store_true",
                        help="로컬 Docker Neo4j(bolt://localhost:7687)에 적재 (.env의 AuraDB 대신). "
                             "비밀번호는 NEO4J_LOCAL_PASSWORD, 없으면 neo4j111")
    parser.add_argument("--only-label", action="store_true",
                        help="허가정보 병용 주의(INTERACTS_CAUTION)만 지우고 다시 적재 (나머지 그래프는 그대로)")
    parser.add_argument("--skip-label", action="store_true", help="INTERACTS_CAUTION 적재 안 함")
    args = parser.parse_args()

    logger.info("=" * 50)
    logger.info("[GRAPH 1] Silver → Neo4j 적재 시작")
    logger.info("=" * 50)

    if args.only_label:
        logger.info("① Silver 로드 (label_interactions만)")
        rows = {"label_caution": label_caution_rows()}
    else:
        rows = load_all_rows(skip_label=args.skip_label)

    logger.info("③ Neo4j 적재")
    if args.local:
        uri, user, pw = (os.getenv("NEO4J_LOCAL_URI", "bolt://localhost:7687"), "neo4j",
                         os.getenv("NEO4J_LOCAL_PASSWORD", "neo4j111"))
    else:
        uri, user, pw = (os.getenv("NEO4J_URI", "bolt://localhost:7687"), os.getenv("NEO4J_USER", "neo4j"),
                         os.getenv("NEO4J_PASSWORD", "password1234"))
    logger.info(f"   대상: {uri}")
    driver = GraphDatabase.driver(uri, auth=(user, pw))
    try:
        with driver.session() as s:
            if args.reset and not args.only_label:
                reset(s)
            for c in CONSTRAINTS:
                s.run(c).consume()
            if not args.only_label:
                s.run("UNWIND $rows AS r MERGE (g:PatientGroup {code: r.code}) SET g.name = r.name",
                      rows=PATIENT_GROUPS).consume()
            for name in LOAD_ORDER:
                if name not in rows:
                    continue
                if name == "label_caution":
                    clear_label_caution(s)
                write(s, name, rows[name])
            verify(s)
    finally:
        driver.close()
    logger.info(f"🎉 적재 완료 → {uri}" + (" (Browser: http://localhost:7474)" if "localhost" in uri else " (Aura 콘솔 Query 화면)"))


def load_all_rows(skip_label: bool = False) -> dict:
    logger.info("① Silver 로드")
    dur_types = ["combination_ban", "pregnancy_ban", "age_specific_ban", "elderly_caution",
                 "dose_caution", "dosing_period_caution", "effect_duplicate"]
    by_type = {t: latest_items(f"silver/dur_ingredient/{t}/") for t in dur_types}
    code_map = latest_items("silver/dur_ingredient/code_map/")
    products = latest_items("silver/drugs/drug_permit/")
    ingr_rows = latest_items("silver/drug_ingredients/")
    product_dur = {t: latest_items(f"silver/dur_interactions/{t}/") for t in TYPE_TO_GROUP}

    logger.info("② 그래프 데이터 구성")
    g = GraphData()
    g.build_dur(by_type)
    g.build_code_map(code_map)
    g.build_permit(products, ingr_rows)
    g.build_product_flags(product_dur)
    rows = g.rows()
    for k, v in g.stats.items():
        logger.info(f"  {k}: {v:,}")
    if g.name_matched:
        many = sum(1 for ds in g.name_matched.values() if len(ds) > 1)
        logger.info(f"  이름으로 DUR 성분에 연결한 원료 {len(g.name_matched):,}종 (여러 D코드 {many}종) 예: "
                    + ", ".join(f"{k.split('|', 1)[1]}→{'/'.join(sorted(v))}" for k, v in list(g.name_matched.items())[:8]))
    amb = sum(1 for ds in g.m2d.values() if len(ds) > 1)
    if amb:
        logger.warning(f"  원료코드 {amb}종이 여러 D코드에 매핑됨 → 모두 연결 (안전 측 처리)")

    if not skip_label:
        rows["label_caution"] = label_caution_rows()
    return rows


if __name__ == "__main__":
    main()