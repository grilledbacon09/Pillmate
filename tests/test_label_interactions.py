"""상호작용 판단이 Neo4j 데이터(DUR 병용금기 + 허가정보 병용 주의 + DUR 환자군 제한)를 쓰는지 회귀 테스트.

FakeNeo4j는 실제 de/scripts/graph_tools.py가 돌려주는 모양을 흉내 냄:
  와파린 ↔ 이부프로펜     : label_caution (INTERACTS_CAUTION, 허가정보 병용 주의)
  메토트렉세이트 ↔ 이부프로펜: contraindication (DUR 병용금기)
  이부프로펜 + 65세 이상   : restriction (DUR 노인주의)
"""
import os
import unittest
from unittest.mock import patch

os.environ.update(USE_CHROMA="false", USE_DE_VECTOR="false", USE_DE_GRAPH="false", USE_LLM="false",
                  OPENAI_API_KEY="", SERVICE_VECTOR_SEARCH="false")

from agents.config import load_config  # noqa: E402
from agents.integrations.graph_client import MockGraphClient  # noqa: E402
from agents.integrations.types import AssessOutcome, DataBackend  # noqa: E402
from agents.interaction_graph import build_interaction_graph  # noqa: E402
from agents.loader import load_drugs  # noqa: E402
from agents.models import UserInput  # noqa: E402
from agents.service_agents import handle_drug_check  # noqa: E402
from agents.service_router import build_drug_lexicon, route_message  # noqa: E402

WARFARIN_SEQ = "198700001"
MTX_SEQ = "199900002"
NAMES = {WARFARIN_SEQ: ("쿠파린정2밀리그램(와파린나트륨)", "와파린나트륨"),
         MTX_SEQ: ("유한메토트렉세이트정", "메토트렉세이트")}
LABEL_SRC = "식약처 의약품 제품 허가정보 사용상의 주의사항"
APAP_DOC_SEQ = "200000001"


class FakeNeo4j(MockGraphClient):
    def __init__(self, catalog):
        super().__init__(find_drug_fn=self._find)
        self._catalog = {d.drug_id: d for d in catalog}

    def _find(self, query, limit):
        for seq, (name, ing) in NAMES.items():
            if ing[:3] in query:
                return [{"item_seq": seq, "name": name}]
        for d in self._catalog.values():
            if query in d.name_ko:
                return [{"item_seq": d.drug_id, "name": d.name_ko}]
        return []

    def _is_ibu(self, seq):
        d = self._catalog.get(seq)
        return bool(d and "이부프로펜" in d.name_ko)

    def _is_apap(self, seq):
        d = self._catalog.get(seq)
        return bool(d and "아세트아미노펜" in d.name_ko and "이부프로펜" not in d.name_ko)

    def check_interactions(self, current, candidate, *, all_duplicates=False):
        out = []
        for cur in current:
            if WARFARIN_SEQ == cur and self._is_apap(candidate):     # 복합제 문서 근거, 표를 펼친 문장 그대로
                out.append({"type": "label_caution", "level": "caution", "severity": "moderate", "reviewed": False,
                            "effects": ["출혈"], "current_seq": cur, "current_ingredient": "와파린나트륨",
                            "candidate_ingredient": "아세트아미노펜",
                            "message": "와파린 * 임상적 영향: 이 약과 와파린 유사약물을 병용할 경우에는 INR 증가 보고가 있으므로, "
                                       "프로트롬빈 시간을 정기적으로 평가하도록 한다.",
                            "evidence_seq": APAP_DOC_SEQ, "evidence_product": "울트라셋정",
                            "source": LABEL_SRC, "source_url": None})
            pair = {cur, candidate}
            ibu = next((s for s in pair if self._is_ibu(s)), None)
            if not ibu:
                continue
            if WARFARIN_SEQ in pair:
                out.append({"type": "label_caution", "level": "caution", "severity": "high", "reviewed": True,
                            "effects": ["출혈", "작용 증강"], "current_seq": cur, "current_ingredient": "와파린나트륨",
                            "current_code": "D_WAR", "candidate_code": "D_IBU", "candidate_ingredient": "이부프로펜",
                            "message": "쿠마린계 항응혈제(와파린 등)와 병용투여 시 중증의 위장관계 출혈의 위험이 높아질 수 있다.",
                            "source": LABEL_SRC, "source_url": None})
            if MTX_SEQ in pair:
                out.append({"type": "contraindication", "level": "ban", "current_seq": cur,
                            "current_ingredient": "메토트렉세이트", "current_code": "D_MTX", "candidate_code": "D_IBU",
                            "candidate_ingredient": "이부프로펜", "message": "메토트렉세이트의 독성 증가",
                            "source": "식약처 DUR 성분정보", "source_url": None})
        return out

    def assess(self, current, candidate, *, age=None, pregnant=False, with_graph=False):
        findings = self.check_interactions(current, candidate)
        if age and age >= 65 and self._is_ibu(candidate):
            findings.append({"type": "restriction", "group": "ELDERLY", "group_name": "노인", "level": "caution",
                             "applies": True, "message": "노인에게 주의가 필요한 성분입니다 (식약처 노인주의).",
                             "source": "식약처 DUR 성분정보"})
        verdict = "BAN" if any(f["level"] == "ban" for f in findings) else ("CAUTION" if findings else "OK")
        return AssessOutcome(ok=True, backend=DataBackend.MOCK, attempted_neo4j=True,
                             payload={"verdict": verdict, "findings": findings, "notes": []})

    def check_status(self, item_seq):
        if item_seq in NAMES:
            name, ing = NAMES[item_seq]
        else:
            d = self._catalog.get(item_seq)
            name, ing = (d.name_ko, "이부프로펜") if d else (item_seq, "")
        return {"item_seq": item_seq, "status": "CHECKABLE", "drug": {"name": name},
                "ingredients": [{"code": f"I{item_seq}", "name_kor": ing, "in_dur": False}]}


class _Base:
    @classmethod
    def setUpClass(cls):
        cls.drugs = load_drugs(load_config().data_dir / "drugs.json")
        cls.lexicon = build_drug_lexicon(cls.drugs)
        cls.ibu = next(d for d in cls.drugs if "이부프로펜" in d.name_ko)

    def check(self, text, user=None, graph=True):
        route = route_message(text, lexicon=self.lexicon)
        only = route.intent.value in ("drug_interaction", "interaction_graph")
        ui = user or UserInput(symptoms=[])
        if not graph:
            return handle_drug_check(text, route, ui, self.drugs, self.lexicon, config=load_config(), interaction_only=only)
        with patch("agents.integrations.factory.create_graph_client", lambda cfg: FakeNeo4j(self.drugs)):
            return handle_drug_check(text, route, ui, self.drugs, self.lexicon, config=load_config(), interaction_only=only)


class GraphBackedDrugCheckTests(_Base, unittest.TestCase):
    def test_warfarin_label_caution_from_graph(self):
        res = self.check("저는 70대이고 현재 와파린을 복용하고 있습니다. 두통이 있는데 이부프로펜을 먹어도 될까요?")
        dc = res.data_sources["drug_check"]
        self.assertEqual(dc["risk_level"], "high")
        self.assertIn("출혈 위험이 커질 수 있습니다", res.message)
        self.assertIn("허가정보 사용상의 주의사항", res.message)
        self.assertIn("노인", res.message)                                 # DUR 노인주의 (하드코딩 65세 문장 아님)
        self.assertNotIn("고령자(65세 이상)는 소염진통제", res.message)
        self.assertEqual([c["item_seq"] for c in dc["cited_products"]][0], WARFARIN_SEQ)

    def test_warfarin_acetaminophen_moderate_with_document_source(self):
        res = self.check("와파린 먹는데 아세트아미노펜 먹어도 돼?")
        dc = res.data_sources["drug_check"]
        self.assertEqual(dc["risk_level"], "moderate")                    # INR 모니터링 수준 → 높음 아님
        self.assertIn("이 약과 와파린 유사약물", res.message)
        self.assertNotIn("* 임상적 영향", res.message)                   # 표 머리 제거
        self.assertIn(f"울트라셋정 사용상의 주의사항 (품목기준코드 {APAP_DOC_SEQ}", res.message)   # 근거 문서 출처
        self.assertIn("와파린을 복용 중이라면 아세트아미노펜을 함께 먹기 전에 의사·약사에게 알리고", res.message)
        self.assertNotIn("특별한 상호작용이나 금기는 확인되지 않았습니다", res.message)
        self.assertNotIn("복용 금지 대상", res.message)

    def test_dur_ban_methotrexate(self):
        res = self.check("메토트렉세이트를 복용하고 있어요. 이부프로펜 먹어도 될까요?")
        self.assertEqual(res.data_sources["drug_check"]["risk_level"], "high")
        self.assertIn("DUR 병용금기 조합", res.message)
        self.assertIn("독성", res.message)

    def test_graph_unavailable_does_not_claim_safe(self):
        res = self.check("와파린 먹는데 이부프로펜 먹어도 돼?", graph=False)        # USE_DE_GRAPH=false
        self.assertEqual(res.data_sources["drug_check"]["risk_level"], "moderate")
        self.assertIn("확인하지 못했습니다", res.message)
        self.assertNotIn("특별한 상호작용이나 금기는 확인되지 않았습니다", res.message)

    def test_no_meds_young_adult_is_low(self):
        res = self.check("저는 30대 성인이고 현재 복용 중인 약이나 기저질환은 없습니다. 두통이 있는데 이부프로펜을 먹어도 될까요?")
        self.assertEqual(res.data_sources["drug_check"]["risk_level"], "low")

    def test_graph_page_shows_label_caution_edge(self):
        payload = build_interaction_graph(drug_ids=[WARFARIN_SEQ, self.ibu.drug_id], drug_names=[],
                                          catalog=self.drugs, graph=FakeNeo4j(self.drugs))
        edges = [e for e in payload["edges"] if e["type"] == "label_caution"]
        self.assertEqual(len(edges), 1)
        e = edges[0]
        self.assertEqual((e["level"], e["severity"], e["reviewed"]), ("caution", "high", True))
        self.assertEqual(e["evidence_source"], LABEL_SRC)
        self.assertIn("출혈", e["message"])

    def test_graph_page_no_edge_for_unrelated_pair(self):
        other = next(d for d in self.drugs if "이부프로펜" not in d.name_ko)
        payload = build_interaction_graph(drug_ids=[other.drug_id, self.ibu.drug_id], drug_names=[],
                                          catalog=self.drugs, graph=FakeNeo4j(self.drugs))
        self.assertFalse([e for e in payload["edges"] if e["type"] == "label_caution"])


class InputOrderTests(_Base, unittest.TestCase):
    """약 2개를 어떤 순서·표현으로 말해도 출처에 두 약이 모두 나와야 함."""

    def test_both_orders_and_phrasings(self):
        msgs = [
            "메토트렉세이트와 이부프로펜 상호작용 보여줘",
            "이부프로펜과 메토트렉세이트 상호작용 보여줘",
            "이부프로펜과 메토트렉세이트 사이에 어떤 약물 상호작용이 있는지 보여주세요.",
            "이부프로펜이랑 메토트렉세이트 먹어도 될까요?",
            "메토트렉세이트랑 이부프로펜 먹어도 될까요?",
            "이부프로펜과 메토트렉세이트 괜찮아?",
        ]
        for m in msgs:
            with self.subTest(m=m):
                res = self.check(m)
                seqs = {c["item_seq"] for c in res.data_sources["drug_check"]["cited_products"]}
                self.assertEqual(len(seqs), 2, m)
                self.assertIn(MTX_SEQ, seqs)
                self.assertEqual(res.data_sources["drug_check"]["risk_level"], "high")

    def test_current_med_cue_meokneunde(self):
        res = self.check("와파린 먹는데 이부프로펜 먹어도 돼?")
        self.assertIn(WARFARIN_SEQ, {c["item_seq"] for c in res.data_sources["drug_check"]["cited_products"]})
        self.assertEqual(res.data_sources["drug_check"]["current"], ["와파린"])


if __name__ == "__main__":
    unittest.main()
