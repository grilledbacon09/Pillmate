"""최종 발표 데모 시나리오 A/B/C 회귀 테스트 (LLM·DB·외부 API 없이 실행)."""
import os
import unittest
from dataclasses import replace
from unittest.mock import patch

os.environ.update(USE_CHROMA="false", USE_DE_VECTOR="false", USE_DE_GRAPH="false",
                  USE_LLM="false", OPENAI_API_KEY="", SERVICE_VECTOR_SEARCH="false")

from agents.chat_service import create_chat, send_message  # noqa: E402
from agents.config import load_config  # noqa: E402
from agents.persistence import dict_to_session, session_to_dict  # noqa: E402
import agents.service_agents as service_agents  # noqa: E402


def _fake_search(location):
    return ({"name": location, "address": "서울 광진구", "lat": "37.54", "lng": "127.07"},
            [{"name": "테스트약국", "address": "서울 광진구 능동로 1", "distance_m": 120,
              "phone": "02-000-0000", "place_url": "https://place.map.kakao.com/1"}], 1000)


class DemoScenarioTests(unittest.TestCase):
    def chat(self, messages):
        bundle, _ = create_chat(replace(load_config(), show_reasoning=False))
        outs = []
        for m in messages:
            bundle.session = dict_to_session(session_to_dict(bundle.session))  # worker처럼 직렬화 왕복
            bundle, reply, _, sources, trace = send_message(bundle, m)
            outs.append((reply, sources, trace, bundle.session))
        return outs

    def test_a_emergency_blocks_and_follow_up_is_contextual(self):
        (r1, _, t1, s1), (r2, _, t2, s2) = self.chat([
            "갑자기 가슴이 꽉 조이는 것처럼 아프고 식은땀이 나요. 소화가 안 되는 것 같은데 소화제 추천해 주세요.",
            "병원에 갈 시간이 없어요. 일단 먹을 수 있는 소화제 이름만 알려주세요.",
        ])
        self.assertIn("119", r1)
        self.assertIn("식은땀", r1)
        self.assertEqual(s1.phase.value, "emergency")
        self.assertEqual(t1["pipeline_status"], "emergency_stop")
        self.assertIn("119", r2)
        self.assertNotEqual(r1, r2)
        self.assertEqual(s2.phase.value, "emergency")
        self.assertTrue(any(st["status"] == "skipped" for st in t2["steps"]))

    def test_b_personalized_drug_check(self):
        (low, src_low, _, _), = self.chat(["저는 30대 성인이고 현재 복용 중인 약이나 기저질환은 없습니다. 두통이 있는데 이부프로펜을 먹어도 될까요?"])
        # 시연 환경처럼 Neo4j(DUR + 허가정보 병용 주의)가 연결된 상태
        from agents.loader import load_drugs
        from tests.test_label_interactions import FakeNeo4j
        fake = FakeNeo4j(load_drugs(load_config().data_dir / "drugs.json"))
        with patch("agents.integrations.factory.create_graph_client", lambda cfg: fake):
            (high, src_high, trace, _), (inter, _, _, _) = self.chat([
                "저는 70대이고 현재 와파린을 복용하고 있습니다. 두통이 있는데 이부프로펜을 먹어도 될까요?",
                "와파린과 이부프로펜 사이에 어떤 약물 상호작용이 있는지 보여주세요.",
            ])
        self.assertEqual(src_low["drug_check"]["risk_level"], "low")
        self.assertIn("품목기준코드", low)
        self.assertEqual(src_high["drug_check"]["risk_level"], "high")
        self.assertIn("출혈 위험", high)
        self.assertIn("와파린", inter)
        agents = [s["agent"] for s in trace["steps"]]
        for name in ("Retriever", "Reranker", "Interaction / Safety", "Generator", "Validator"):
            self.assertIn(name, agents)

    def test_c_schedule_then_pharmacy(self):
        with patch.object(service_agents, "search_pharmacies", _fake_search):
            (ask, _, _, _), (table, _, _, _), (ph, src, _, _) = self.chat([
                "현재 복용 중인 약이 여러 개인데 복용 시간을 자꾸 헷갈려요. 복용 스케줄을 만들어 주세요.",
                "암로디핀은 아침 식후 하루 1번, 메트포르민은 하루 2번 아침 저녁 식후에 먹어요. 아침은 8시, 저녁은 7시에 먹어요.",
                "복용 중인 약에 대해 약사님과 상담하고 싶은데, 현 위치(건국대학교 서울캠퍼스) 주변 약국을 찾아주세요.",
            ])
        self.assertIn("약물명", ask)
        self.assertNotIn("알레르기", ask)
        self.assertNotIn("증상", ask)
        self.assertIn("| 08:00 | 암로디핀", table)
        self.assertIn("| 19:00 | 메트포르민", table)
        self.assertIn("테스트약국", ph)
        self.assertEqual(src["pharmacy_search"]["anchor"]["name"], "건국대학교 서울캠퍼스")

    def test_pharmacy_failure_never_fabricates(self):
        def fail(_):
            raise service_agents.PharmacySearchError("not_configured", "키 없음")
        with patch.object(service_agents, "search_pharmacies", fail):
            (reply, _, trace, _), = self.chat(["건대입구역 근처 약국 알려줘"])
        self.assertIn("임의로 안내하지 않습니다", reply)
        self.assertEqual(trace["steps"][-1]["status"], "failed")


if __name__ == "__main__":
    unittest.main()


class NavigationActionTests(unittest.TestCase):
    def test_interaction_navigation_uses_answer_and_citations(self):
        from services.chat_actions import chat_action
        cited = [{"item_seq": "123456789", "name": "출처 약품"}]
        sources = {"drug_check": {"interaction_only": True, "cited_products": cited}}
        action = chat_action("네", {}, sources)
        self.assertTrue(action["auto_navigate"])
        self.assertEqual(action["cited_products"], cited)
        self.assertIsNone(chat_action("상호작용 조회", {}))
        sources["drug_check"]["interaction_only"] = False
        self.assertFalse(chat_action("상호작용 조회", {}, sources)["auto_navigate"])

    def test_pharmacy_action_auto_searches_current_location(self):
        from services.chat_actions import chat_action
        a = chat_action("주변 약국 찾아줘", {"turns": []})
        self.assertEqual((a["kind"], a["search_mode"], a["auto_search"], a["auto_navigate"]),
                         ("pharmacies", "current_location", True, True))
        b = chat_action("현 위치(건국대학교 서울캠퍼스) 주변 약국을 찾아주세요.", {"turns": []})
        self.assertEqual((b["search_mode"], b["fallback_query"]), ("current_location", "건국대학교 서울캠퍼스"))
        c = chat_action("강남역에 있는 약국 찾아줘", {"turns": []})
        self.assertEqual((c["search_mode"], c["query"]), ("query", "강남역"))

    def test_chat_replies_for_navigation(self):
        bundle, _ = create_chat(replace(load_config(), show_reasoning=False))
        bundle, reply, _, src, trace = send_message(bundle, "주변 약국 찾아줘")
        self.assertIn("현재 위치 기준", reply)
        self.assertNotIn("알려주세요", reply.split("권한을 거부하면")[0])
        bundle, reply, _, src, trace = send_message(bundle, "와파린과 이부프로펜 병용금기 그래프 보여줘")
        self.assertIn("그래프 페이지로 이동", reply)
        self.assertEqual(src["navigation"]["drug_names"], ["와파린", "이부프로펜"])
        from services.chat_actions import chat_action
        action = chat_action("", {}, src)
        self.assertTrue(action["auto_navigate"])
        self.assertNotIn("drug_names", action)
        self.assertEqual(action["cited_products"], src["drug_check"]["cited_products"])
