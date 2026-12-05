"""그래프 근거 문장 표시 정리 (agents/evidence_text.py)."""
import unittest

from agents.evidence_text import tidy_evidence, window


class TidyEvidenceTests(unittest.TestCase):
    def test_heading_with_parenthesised_explanation(self):
        self.assertEqual(
            tidy_evidence("쿠마린계 항응혈제(와파린 등) (쿠마린계 항응혈제와 병용투여 시 그 작용을 증강시킬 수 있고, "
                          "중증의 위장관계 출혈의 위험이 높아질 수 있다.)"),
            "쿠마린계 항응혈제와 병용투여 시 그 작용을 증강시킬 수 있고, 중증의 위장관계 출혈의 위험이 높아질 수 있다.")

    def test_heading_when_closing_paren_was_split_off(self):
        self.assertEqual(
            tidy_evidence("쿠마린계 항응혈제(와파린 등) (쿠마린계 항응혈제와 병용투여 시 그 작용을 증강시킬 수 있고, "
                          "중증의 위장관계 출혈의 위험이 높아질 수 있다."),
            "쿠마린계 항응혈제와 병용투여 시 그 작용을 증강시킬 수 있고, 중증의 위장관계 출혈의 위험이 높아질 수 있다.")

    def test_label_head_table_head_and_repeated_word(self):
        self.assertTrue(tidy_evidence("아스피린 : 이 약과 아스피린 사이에 약력학적 상호작용이 있을 수 있다.").startswith("이 약과"))
        self.assertTrue(tidy_evidence("와파린 * 임상적 영향: 이 약과 와파린 유사약물을 병용할 경우 INR 증가").startswith("이 약과"))
        self.assertTrue(tidy_evidence("와파린 와파린(INR 2.0~3.0)에서 이 약으로 바꾼 경우").startswith("와파린(INR"))

    def test_ingredient_list_in_parentheses_is_kept(self):
        s = "항응고제(와르파린 등) 또는 혈소판 응집억제작용이 있는 약물(아스피린, 티클로피딘)과 병용투여 시 출혈을 조장할 수 있다."
        self.assertEqual(tidy_evidence(s), s)


class WindowTests(unittest.TestCase):
    def test_cut_on_word_boundary_and_keeps_keyword(self):
        s = ("이 약을 복용하기 전에 간장애 또는 경험자, 신장(콩팥)장애 또는 경험자, 소화성궤양의 경험자, 혈액이상 또는 경험자, "
             "출혈경향이 있는 환자, 심장기능이상이 있는 환자, 과민증의 경험자, 기관지 천식 환자, 노인, 와파린 복용자는 상의하십시오.")
        out = window(s, "와파린")
        self.assertIn("와파린", out)
        body = out.strip("…")
        self.assertTrue(s.find(body) == 0 or s[s.find(body) - 1] == " ")    # 단어 중간에서 시작하지 않음


if __name__ == "__main__":
    unittest.main()
