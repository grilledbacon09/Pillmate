"""와파린 + 이부프로펜: 출처 제품 코드와 그래프 큐레이션 간선 회귀 테스트."""
import os
import unittest
from unittest.mock import patch

os.environ.update(USE_CHROMA="false", USE_DE_VECTOR="false", USE_LLM="false",
                  OPENAI_API_KEY="", SERVICE_VECTOR_SEARCH="false")

from agents.config import load_config  # noqa: E402
from agents.integrations.graph_client import MockGraphClient  # noqa: E402
from agents.interaction_graph import build_interaction_graph  # noqa: E402
from agents.loader import load_drugs  # noqa: E402
from agents.models import UserInput  # noqa: E402
from agents.service_agents import handle_drug_check  # noqa: E402
from agents.service_router import build_drug_lexicon, route_message  # noqa: E402

WARFARIN_SEQ = "198700001"
NAMES = {WARFARIN_SEQ: ("쿠파린정2밀리그램(와파린나트륨)", "와파린나트륨")}


class FakeNeo4j(MockGraphClient):
    """와파린은 OTC 카탈로그에 없고 Neo4j에만 있는 상황, DUR 병용금기 결과는 없음."""

    def __init__(self, catalog):
        super().__init__(find_drug_fn=self._find, interaction_fn=lambda cur, cand: [])
        self._catalog = {d.drug_id: d for d in catalog}

    def _find(self, query, limit):
        if "와파린" in query:
            return [{"item_seq": WARFARIN_SEQ, "name": NAMES[WARFARIN_SEQ][0]}]
        for d in self._catalog.values():
            if query in d.name_ko:
                return [{"item_seq": d.drug_id, "name": d.name_ko}]
        return []

    def check_status(self, item_seq):
        if item_seq in NAMES:
            name, ing = NAMES[item_seq]
        else:
            d = self._catalog.get(item_seq)
            name, ing = (d.name_ko, "이부프로펜") if d else (item_seq, "")
        return {"item_seq": item_seq, "status": "CHECKABLE", "drug": {"name": name},
                "ingredients": [{"code": f"I{item_seq}", "name_kor": ing, "in_dur": False}]}


class CuratedInteractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.drugs = load_drugs(load_config().data_dir / "drugs.json")
        cls.lexicon = build_drug_lexicon(cls.drugs)
        cls.ibu = next(d for d in cls.drugs if "이부프로펜" in d.name_ko)

    def test_cited_products_one_per_drug_including_warfarin(self):
        text = "와파린과 이부프로펜 사이에 어떤 약물 상호작용이 있는지 보여주세요."
        route = route_message(text, lexicon=self.lexicon)
        with patch("agents.integrations.factory.create_graph_client", lambda cfg: FakeNeo4j(self.drugs)):
            result = handle_drug_check(text, route, UserInput(symptoms=[]), self.drugs, self.lexicon,
                                       config=load_config(), interaction_only=True)
        cited = result.data_sources["drug_check"]["cited_products"]
        self.assertEqual([c["role"] for c in cited], ["current", "target"])
        self.assertEqual(cited[0]["item_seq"], WARFARIN_SEQ)
        self.assertIn("이부프로펜", cited[1]["name"])
        self.assertIn(WARFARIN_SEQ, result.message)
        self.assertEqual(result.data_sources["drug_check"]["drug_names"], ["와파린", "이부프로펜"])

    def test_graph_shows_curated_edge_when_dur_has_none(self):
        payload = build_interaction_graph(drug_ids=[WARFARIN_SEQ, self.ibu.drug_id], drug_names=[],
                                          catalog=self.drugs, graph=FakeNeo4j(self.drugs))
        curated = [e for e in payload["edges"] if e["type"] == "clinical_caution"]
        self.assertEqual(len(curated), 1)
        self.assertEqual(curated[0]["level"], "caution")
        self.assertEqual(curated[0]["severity"], "high")
        self.assertIn("DUR 병용금기 아님", curated[0]["evidence_source"])
        self.assertIn("출혈", curated[0]["message"])

    def test_no_curated_edge_for_unrelated_pair(self):
        other = next(d for d in self.drugs if "아세트아미노펜" not in d.name_ko and "이부프로펜" not in d.name_ko
                     and not any(x in d.name_ko for x in ("아스피린", "나프록센", "덱시부프로펜", "록소프로펜")))
        payload = build_interaction_graph(drug_ids=[other.drug_id, self.ibu.drug_id], drug_names=[],
                                          catalog=self.drugs, graph=FakeNeo4j(self.drugs))
        self.assertFalse([e for e in payload["edges"] if e["type"] == "clinical_caution"])


if __name__ == "__main__":
    unittest.main()
