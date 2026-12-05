import sys, csv, os
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent))
import load_graph
def meta(**k): return {"metadata": k}
DUR = {
 "combination_ban": [meta(ingr_code_a="D001", ingredient_a_kor="이부프로펜", ingr_code_b="D002", ingredient_b_kor="메토트렉세이트", reason="독성 증가"),
                     meta(ingr_code_a="D003", ingredient_a_kor="와파린나트륨", ingr_code_b="D009", ingredient_b_kor="미코나졸", reason="출혈")],
}
CODEMAP = [meta(src_code="M1", dur_code="D001", dur_name_kor="이부프로펜", src_name="이부프로펜"),
           meta(src_code="M2", dur_code="D002", dur_name_kor="메토트렉세이트", src_name="메토트렉세이트"),
           meta(src_code="M3", dur_code="D003", dur_name_kor="와파린나트륨", src_name="와파린나트륨"),
           meta(src_code="M4", dur_code="D004", dur_name_kor="아세트아미노펜", src_name="아세트아미노펜"),
           meta(src_code="M7", dur_code="D007", dur_name_kor="돔페리돈", src_name="돔페리돈"),
           meta(src_code="M10", dur_code="D010", dur_name_kor="트라마돌염산염", src_name="트라마돌염산염")]
OTC_IBU = ("1. 경고: 음주 2. 다음과 같은 사람은 이 약을 복용하지 말 것: 11) 임부 12) 항암요법으로 고용량 메토트렉세이트를 투여중인 환자 "
  "3. 이 약을 복용하는 동안 다음의 행위를 하지 말 것: 와파린 복용자는 음주 금지 "
  "4. 다음과 같은 사람은 이 약을 복용하기 전에 의사, 치과의사, 약사와 상의할 것: 1) 고령자 2) 다음의 약물을 복용하고 있는 사람: "
  "1) 다른 이부프로펜 함유 제제와 병용 시 부작용 증가 4) 메토트렉세이트 (이 약과 병용투여 시 메토트렉세이트의 혈중농도가 상승할 수 있다) "
  "5) 쿠마린계 항응혈제(와파린 등) (쿠마린계 항응혈제와 병용투여 시 그 작용을 증강시킬 수 있고, 중증의 위장관계 출혈의 위험이 높아질 수 있다.) "
  "6. 기타 이 약의 복용 시 주의할 사항: 보관 7. 이상반응: 와파린 복용자에서 출혈")
def prod(seq, name, otc, caution, active=True):
    return {"metadata": {"item_seq": seq, "name": name, "etc_otc": "일반의약품" if otc else "전문의약품", "is_otc": otc,
            "is_active": active, "is_finished_drug": True}, "sections": {"caution": caution}}
COMBO_TRA = "5. 약물상호작용: 1) 트라마돌을 장기간 복용시 와파린과 다른 쿠마린제제의 항응고 효과가 증가될 수 있으며, 출혈의 위험도 증가될 수 있다."
PRODUCTS = [
 prod("C1", "복합정1", False, COMBO_TRA), prod("C2", "복합정2", False, COMBO_TRA), prod("C3", "복합정3", False, "1. 경고: 음주"),
 *[prod(f"O{i}", f"일반복합정{i}", True, "1. 경고: 음주") for i in range(9)],   # 일반 복합제는 대부분 안 적음
 prod("P1", "A이부프로펜정", True, OTC_IBU), prod("P2", "B이부프로펜정", True, OTC_IBU),
 prod("P3", "C이부프로펜정", True, "1. 경고: 음주"),
 prod("P4", "감기약콜드", True, "4. 다음과 같은 사람은 이 약을 복용하기 전에 의사, 치과의사, 약사와 상의할 것: 7) 의사 또는 치과의사의 치료를 받고 있는 사람(당뇨약, 통풍약, 관절염약, 항응고제, 와파린 등 다른 약물을 투여 받고 있는 사람) 8) 고령자"),
 prod("P5", "D아세트아미노펜정", False, "5. 약물상호작용: 1) 와파린과 장기간 병용 시 INR이 증가할 수 있다 2) 알코올과 병용 시 간독성"),
 prod("P6", "E취소정", True, OTC_IBU, active=False),
 prod("P7", "F이부프로펜주", False, "4. 상호작용: 이부프로펜은 아래 약물과 상호작용할 수 있다 (1) 와르파린나트륨: 출혈 위험 증가 (2) 디곡신: 혈중농도가 증가할 수 있다"),
 prod("P8", "G복합감기약", True, OTC_IBU),
 prod("P10", "I이부프로펜정", False, "4. 상호작용: (1) 퀴놀론계 항균제와 일부 비스테로이드소염제(아세트아미노펜 제외)의 병용투여 시 경련을 유발할 수 있다. (2) 다음 약물과는 유의한 상호작용이 없었다. : 메토트렉세이트, 디곡신 (3) 배합주의 : 와르파린나트륨과 같은 약포지에 담으면 변색될 수 있다."),
 prod("P9", "H이부프로펜정", False, "4. 상호작용: (1) 디곡신, 메토트렉세이트 등의 약물과 임상 약물동력학 시험 결과 임상적으로 유의한 약물상호작용은 발견되지 않았다. (2) 수산화알루미늄 함유 제산제와 병용 시 흡수가 감소할 수 있다."),
]
INGR = [meta(item_seq=s, ingr_code=c, ingr_name_kor=n) for s, c, n in
  [("P1","M1","이부프로펜"),("P2","M1","이부프로펜"),("P3","M1","이부프로펜"),("P4","M4","아세트아미노펜"),("P4","M5","클로르페니라민말레산염"),
   ("P5","M4","아세트아미노펜"),("P6","M1","이부프로펜"),("P7","M1","이부프로펜"),
   ("P7x","M9","디곡신"),("P8","M1","이부프로펜"),("P8","M5","클로르페니라민말레산염"),
   ("C1","M10","트라마돌염산염"),("C1","M7","돔페리돈"),("C2","M10","트라마돌염산염"),("C2","M7","돔페리돈"),
   ("C3","M10","트라마돌염산염"),("C3","M7","돔페리돈"),
   *[(f"O{i}", c, n) for i in range(9) for c, n in (("M10","트라마돌염산염"),("M7","돔페리돈"))],
   ("P9","M1","이부프로펜"),("P10","M1","이부프로펜"),("PX","M6","수산화마그네슘")]]
def fake_latest(prefix):
    if prefix.startswith("silver/dur_ingredient/code_map"): return CODEMAP
    for t, rows in DUR.items():
        if prefix == f"silver/dur_ingredient/{t}/": return rows
    if prefix.startswith("silver/drugs/drug_permit"): return PRODUCTS
    if prefix.startswith("silver/drug_ingredients"): return INGR
    return []
import etl_label_interaction as E  # noqa: E402


def run(tmp_path, *extra):
    E.latest_items = fake_latest
    out = tmp_path / "li.csv"
    sys.argv = ["x", "--csv", str(out), "--min-support", "2", *extra]
    E.main()
    return {(r["subject"], r["partner"], r["relation"]): r for r in csv.DictReader(open(out, encoding="utf-8-sig"))}


def test_otc_consult_format_extracts_warfarin(tmp_path):
    r = run(tmp_path)[("이부프로펜", "와파린나트륨", "caution")]
    assert (r["candidate"], r["severity"], r["support"], r["total"]) == ("True", "high", "3", "6")
    assert "출혈" in r["effects"] and r["in_dur_contra"] == "False"


def test_contra_article_and_dur_flag(tmp_path):
    r = run(tmp_path)[("이부프로펜", "메토트렉세이트", "contra")]
    assert r["in_dur_contra"] == "True" and r["severity"] == "high"


def test_rx_interaction_article(tmp_path):
    assert ("아세트아미노펜", "와파린나트륨", "caution") in run(tmp_path)


def test_false_positives_excluded(tmp_path):
    rows = run(tmp_path)
    assert all("P4" not in r["item_seqs"] for r in rows.values())     # 상담 권고 목록(P4)에서는 관계 없음
    assert ("이부프로펜", "이부프로펜", "caution") not in rows             # 자기 성분
    assert all("알코올" not in k[1] for k in rows)                      # 일반 단어
    assert ("이부프로펜", "이부프로펜", "contra") not in rows


def test_spelling_variant_merges_into_one_code(tmp_path):
    rows = run(tmp_path)
    assert not any("와르파린" in k[1] for k in rows)              # '와르파린나트륨'(P7)이 와파린 코드로 합쳐짐
    assert rows[("이부프로펜", "와파린나트륨", "caution")]["support"] == "3"


def test_parenthesized_numbering_splits_items(tmp_path):
    r = run(tmp_path)[("이부프로펜", "디곡신", "caution")]
    assert r["evidence"].startswith("디곡신") and "와르파린" not in r["evidence"]


def test_subject_filter_drops_combo_partner_subjects(tmp_path):
    rows = run(tmp_path, "--subject", "이부프로펜")
    assert rows and all(k[0] == "이부프로펜" for k in rows)
    assert rows[("이부프로펜", "와파린나트륨", "caution")]["combo_support"] == "1"   # 복합제 P8은 참고 수로만


def test_rx_only_interaction_uses_rx_denominator(tmp_path):
    rows = run(tmp_path, "--min-support", "1")
    dig = rows[("이부프로펜", "디곡신", "caution")]                 # 전문의약품 문서(P7)에만 있음: 전체 1/5(20%)지만 전문 1/2(50%)
    assert (dig["otc"], dig["rx"], dig["candidate"]) == ("0/3", "1/3", "True")
    war = rows[("이부프로펜", "와파린나트륨", "caution")]
    assert (war["otc"], war["rx"]) == ("2/3", "1/3")


def test_negated_no_interaction_list_excluded(tmp_path):
    rows = run(tmp_path)
    # P9: '디곡신, 메토트렉세이트 … 유의한 약물상호작용은 발견되지 않았다' → P9는 근거가 되면 안 됨
    for key in [("이부프로펜", "디곡신", "caution"), ("이부프로펜", "메토트렉세이트", "caution")]:
        assert "P9" not in rows[key]["item_seqs"]


def test_inorganic_base_not_used_as_term(tmp_path):
    # '수산화마그네슘'에서 염을 떼어 만든 '수산화'가 '수산화알루미늄' 문장에 연결되면 안 됨
    assert not any(k[1] == "수산화마그네슘" for k in run(tmp_path))


def test_evidence_is_partner_sentence(tmp_path):
    r = run(tmp_path)[("이부프로펜", "디곡신", "caution")]
    assert r["evidence"].startswith("디곡신") and "와르파린" not in r["evidence"]


def test_exclusion_list_inheritance_and_pharmaceutical(tmp_path):
    rows = run(tmp_path)
    assert ("이부프로펜", "아세트아미노펜", "caution") not in rows             # '(아세트아미노펜 제외)'
    for key in [("이부프로펜", "디곡신", "caution"), ("이부프로펜", "메토트렉세이트", "caution"),
                ("이부프로펜", "와파린나트륨", "caution")]:
        assert "P10" not in rows[key]["item_seqs"]                             # 부정 목록 이어받기 / 배합주의


def test_review_file_excludes_x_pairs(tmp_path):
    review = tmp_path / "review.csv"
    with open(review, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["claude", "review", "subject_code", "partner_code"])
        w.writeheader()
        w.writerow({"claude": "O", "review": "X", "subject_code": "D003", "partner_code": "D001"})   # 사람 판정 우선, 방향 무관
        w.writerow({"claude": "O", "review": "", "subject_code": "D001", "partner_code": "D002"})
    rows = run(tmp_path, "--review", str(review))
    war = rows[("이부프로펜", "와파린나트륨", "caution")]
    assert (war["candidate"], war["reviewed"]) == ("False", "X")
    assert rows[("이부프로펜", "메토트렉세이트", "contra")]["reviewed"] == "O"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))


def test_combo_counts_only_when_subject_is_named(tmp_path):
    rows = run(tmp_path)
    tra = rows[("트라마돌염산염", "와파린나트륨", "caution")]       # 단일제는 없지만 복합제 문장이 주어 성분을 직접 부름
    # 전체 2/12(0.17)는 기준 미달이지만 전문 복합제 2/3로 candidate
    assert (tra["support"], tra["combo_named"], tra["candidate"]) == ("0", "2/12", "True")
    assert tra["evidence"].startswith("트라마돌을 장기간") and "C1" in tra["item_seqs"]
    # '출혈의 위험도 증가'만으로는 높음 아님 (중증·위장관 출혈만 높음), 근거 문장이 나온 문서 기록
    assert tra["severity"] == "moderate" and tra["evidence_seq"] in ("C1", "C2")
    dom = rows[("돔페리돈", "와파린나트륨", "caution")]             # 같은 복합제지만 돔페리돈 이야기가 아님
    assert (dom["combo_named"], dom["candidate"]) == ("0/12", "False")


def test_tidy_evidence_strips_table_cells():
    assert E.tidy_evidence("와파린 * 임상적 영향: 이 약과 와파린 병용 시 INR 증가 * 중재: 정기 평가") == \
        "이 약과 와파린 병용 시 INR 증가 정기 평가"
    assert E.tidy_evidence("5) 쿠마린계 항응혈제(와파린 등)") == "쿠마린계 항응혈제(와파린 등)"


def test_negation_with_contrast_and_context_stop():
    # 대사를 저해하지 않음 → 상호작용 아님
    assert E.is_negated("이 약은 테오필린, 와르파린, 디곡신의 대사를 저해하지 않으며, 이 약의 대사는 영향을 받지 않는다.")
    # 부정 뒤 반전되어 경고 → 상호작용
    assert not E.is_negated("INR에 영향을 주지는 않았지만, 이 약과 와르파린의 병용은 출혈의 위험을 증가시킨다.")
    assert not E.is_negated("유의한 출혈시간 지연이 관찰되지 않았으나, 개인에 따라 좀더 현저한 반응이 나타날 수 있다.")
    assert "트롬빈" not in E.CONTEXT_STOP_RE.sub(" ", "aPTT 및 내인적 트롬빈 잠재성에의 영향은 가산적이었다.")


def test_high_cue_bleeding_warnings():
    for s in ["와르파린의 병용은 출혈의 위험을 증가시킨다.", "출혈을 조장할 수 있으므로 주의한다.",
              "출혈이 발생할 위험이 증가할 수 있다.", "항응고제의 용량을 줄여야 하며"]:
        assert E.HIGH_CUE.search(s), s
    for s in ["그에 따른 출혈의 위험도 증가될 수 있다.", "INR 증가 보고가 있으므로 정기적으로 평가한다."]:
        assert not E.HIGH_CUE.search(s), s
