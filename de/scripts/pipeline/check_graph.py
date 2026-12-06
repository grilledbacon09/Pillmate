"""
[PIPELINE] 그래프 품질 검사 + 판정 테스트
=====
load_graph.py로 적재한 그래프가 서비스에 써도 되는 상태인지 확인합니다.

  1. 노드·관계 수가 최소 기준 이상인지
  2. 유효 완제 일반의약품의 성분 연결률 (기본 98% 이상)
  3. graph_tools.assess() 판정 테스트 3개
       리피스탄정 복용 중 + 코니트라캡슐   → BAN  (병용금기)
       7세 + 우먼스타이레놀정              → OK   (서방형 전용 금기 미적용)
       7세 + 타이레놀8시간이알서방정       → BAN  (연령금기)

결과: gold/reports/{RUN_DATE}/graph_check_{target}.json  (실패하면 exit 1)

사용:
  python pipeline/check_graph.py --target local   # 로컬 Neo4j (NEO4J_LOCAL_URI, 기본 bolt://localhost:7687)
  python pipeline/check_graph.py --target aura    # .env의 NEO4J_URI (AuraDB)
"""
import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from loguru import logger
from graph_tools import DrugGraph  # noqa: E402
from utils_s3 import upload_json, run_date  # noqa: E402

MIN_COUNTS = {
    "Drug": 40_000, "Ingredient": 5_000, "PatientGroup": 3, "EffectGroup": 5,
    "CONTAINS": 80_000, "CONTRAINDICATED_WITH": 1_000, "RESTRICTED_FOR": 1_000,
    "DUR_FLAGGED": 10_000, "BELONGS_TO": 300,
}

# (설명, 복용 중인 약 검색어 또는 None, 후보 약 검색어, 나이, 기대 판정)
CASES = [
    ("병용금기: 리피스탄 복용 중 + 코니트라", "리피스탄", "코니트라캡슐", 35, "BAN"),
    ("서방형 전용 금기 미적용: 7세 + 우먼스타이레놀정", None, "우먼스타이레놀정", 7, "OK"),
    ("연령금기: 7세 + 타이레놀8시간이알서방정", None, "타이레놀8시간이알서방정", 7, "BAN"),
]


def pick(g: DrugGraph, query: str) -> dict | None:
    """검색 결과 중 이름이 검색어로 시작하는 제품 우선"""
    found = g.find_drug(query, limit=10)
    exact = [d for d in found if (d.get("name") or "").replace(" ", "").startswith(query)]
    return (exact or found or [None])[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", choices=["local", "aura"], default="local")
    ap.add_argument("--min-link", type=float, default=0.98, help="일반의약품 성분 연결률 최소값")
    args = ap.parse_args()

    if args.target == "local":
        uri, user, pw = (os.getenv("NEO4J_LOCAL_URI", "bolt://localhost:7687"), "neo4j",
                         os.getenv("NEO4J_LOCAL_PASSWORD", "neo4j111"))
    else:
        uri, user, pw = os.getenv("NEO4J_URI"), os.getenv("NEO4J_USER", "neo4j"), os.getenv("NEO4J_PASSWORD")
    logger.info(f"그래프 검사 | 대상 {uri}")

    problems, report = [], {"run_date": run_date(), "target": args.target, "uri": uri,
                            "checked_at": datetime.now().isoformat(timespec="seconds")}
    with DrugGraph(uri=uri, user=user, password=pw) as g:
        counts = {r["k"]: r["n"] for r in g._run("MATCH (n) RETURN labels(n)[0] AS k, count(*) AS n")}
        counts.update({r["k"]: r["n"] for r in g._run("MATCH ()-[e]->() RETURN type(e) AS k, count(*) AS n")})
        report["counts"] = counts
        for k, need in MIN_COUNTS.items():
            ok = counts.get(k, 0) >= need
            logger.info(f"  {'✅' if ok else '❌'} {k:22} {counts.get(k, 0):>8,}  (최소 {need:,})")
            if not ok:
                problems.append(f"{k} {counts.get(k, 0):,}개 < 최소 {need:,}")

        link = g._run("""
            MATCH (d:Drug) WHERE d.is_otc AND d.is_active AND d.is_finished_drug
            OPTIONAL MATCH (d)-[c:CONTAINS]->()
            WITH d, count(c) AS n
            RETURN count(d) AS total, sum(CASE WHEN n > 0 THEN 1 ELSE 0 END) AS linked""")[0]
        ratio = link["linked"] / max(link["total"], 1)
        report["otc_link"] = {**link, "ratio": round(ratio, 4)}
        ok = ratio >= args.min_link
        logger.info(f"  {'✅' if ok else '❌'} 일반의약품 성분 연결 {link['linked']:,}/{link['total']:,} ({ratio:.1%})")
        if not ok:
            problems.append(f"성분 연결률 {ratio:.1%} < {args.min_link:.0%}")

        report["cases"] = []
        for desc, cur_q, cand_q, age, expect in CASES:
            cand = pick(g, cand_q)
            cur = pick(g, cur_q) if cur_q else None
            if not cand or (cur_q and not cur):
                verdict = "NOT_FOUND"
            else:
                verdict = g.assess([cur["item_seq"]] if cur else [], cand["item_seq"],
                                   age=age, pregnant=False)["verdict"]
            ok = verdict == expect
            logger.info(f"  {'✅' if ok else '❌'} {desc}: {verdict} (기대 {expect})"
                        + (f" — {cand['name']}" if cand else ""))
            report["cases"].append({"case": desc, "expected": expect, "verdict": verdict,
                                    "candidate": cand and cand["name"]})
            if not ok:
                problems.append(f"{desc}: {verdict} (기대 {expect})")

    report["problems"] = problems
    upload_json(report, f"gold/reports/{run_date()}/graph_check_{args.target}.json")
    if problems:
        logger.error("❌ 그래프 검사 실패: " + " / ".join(problems))
        sys.exit(1)
    logger.info("🎉 그래프 검사 통과")


if __name__ == "__main__":
    main()
