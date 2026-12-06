"""서비스 그래프(AuraDB) 시나리오 확인 — 웹 없이 서비스와 같은 판정 함수(DrugGraph.assess)로 확인

실행 (graduation_project/de/docker 에서):
  docker compose --env-file ../config/.env exec airflow-scheduler \
      python /opt/airflow/scripts/pipeline/verify_service_graph.py --target aura
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from graph_tools import DrugGraph  # noqa: E402

# (설명, 복용 중인 약 검색어 또는 None, 후보약 검색어, 나이, 기대 판정)
CASES = [
    ("병용주의(허가정보): 와파린 복용 중 + 타이레놀", "와파린", "타이레놀정500", 65, "CAUTION"),
    ("병용금기(DUR): 리피스탄 복용 중 + 코니트라", "리피스탄", "코니트라캡슐", 35, "BAN"),
    ("연령금기: 7세 + 타이레놀8시간이알서방정", None, "타이레놀8시간이알서방정", 7, "BAN"),
    ("서방형 전용 금기 미적용: 7세 + 우먼스타이레놀정", None, "우먼스타이레놀정", 7, "OK"),
    ("단독 복용: 35세 + 타이레놀정500", None, "타이레놀정500", 35, "OK"),
]


def pick(g: DrugGraph, query: str) -> dict | None:
    found = g.find_drug(query, limit=10)
    exact = [d for d in found if (d.get("name") or "").replace(" ", "").startswith(query)]
    return (exact or found or [None])[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", choices=["local", "aura"], default="aura")
    args = ap.parse_args()
    if args.target == "local":
        uri, user, pw = (os.getenv("NEO4J_LOCAL_URI", "bolt://localhost:7687"), "neo4j",
                         os.getenv("NEO4J_LOCAL_PASSWORD", "neo4j111"))
    else:
        uri, user, pw = os.getenv("NEO4J_URI"), os.getenv("NEO4J_USER", "neo4j"), os.getenv("NEO4J_PASSWORD")
    print(f"대상: {uri}\n")

    bad = 0
    with DrugGraph(uri=uri, user=user, password=pw) as g:
        rows = g._run("MATCH ()-[e:INTERACTS_CAUTION]->() RETURN e.severity AS s, count(*) AS n ORDER BY s")
        print("INTERACTS_CAUTION:", ", ".join(f"{r['s']} {r['n']:,}" for r in rows) or "없음")
        print()

        for desc, cur_q, cand_q, age, expect in CASES:
            cand = pick(g, cand_q)
            cur = pick(g, cur_q) if cur_q else None
            if not cand or (cur_q and not cur):
                print(f"❓ {desc}: 제품 못 찾음 (복용약={cur and cur['name']}, 후보={cand and cand['name']})\n")
                bad += 1
                continue
            r = g.assess([cur["item_seq"]] if cur else [], cand["item_seq"], age=age)
            ok = r["verdict"] == expect
            bad += not ok
            print(f"{'✅' if ok else '❌'} {desc}: {r['verdict']} (기대 {expect})")
            print(f"   복용약: {cur['name'] if cur else '-'} / 후보: {cand['name']}")
            for f in r["findings"][:3]:
                kind = f.get("type") or f.get("source") or ""
                what = f.get("group_name") or f.get("ingredient_b") or f.get("partner") or ""
                ev = (f.get("evidence") or f.get("reason") or "")[:80]
                print(f"   - [{kind}] {f.get('level') or f.get('severity') or ''} {what} {ev}")
            print()

    print("🎉 모두 기대대로" if not bad else f"⚠️ 기대와 다른 결과 {bad}건 → 위 내용을 확인")


if __name__ == "__main__":
    main()
