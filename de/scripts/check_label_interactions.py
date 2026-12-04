"""
[확인] 허가정보 '사용상의 주의사항'에 성분 간 상호작용이 실제로 적혀 있는지 확인

목적
  DUR 병용금기에 없는 '병용 주의' 수준 상호작용(예: 이부프로펜 + 와파린)을
  허가 문서(NB_DOC → silver sections.caution)에서 추출할 수 있는지 판단하기 위한 사전 점검.

입력
  s3://bucket/silver/drugs/drug_permit/<최신 날짜 또는 RUN_DATE>/   (etl_permit.py 출력)

판정 기준
  - 대상 성분: metadata.main_ingr_raw(주성분)에 성분명이 포함된 제품 (기본: 허가 유효 + 완제의약품)
  - '상호작용' 조항: 문서에서 제목에 '상호작용'이 들어간 조항 (strip_doc이 '<제목>: ' 형태로 보존)
  - 언급: 상대 키워드(예: 와파린|쿠마린|항응고)가 상호작용 조항 안에 있는지 / 조항 밖에만 있는지

사용법 (de/scripts 에서)
  python check_label_interactions.py                       # 기본 점검 세트 실행
  python check_label_interactions.py --pair "이부프로펜:와파린|쿠마린|항응고"
  python check_label_interactions.py --pair "아세트아미노펜:와파린" --samples 5 --csv out.csv
  python check_label_interactions.py --include-inactive    # 취소·원료의약품까지 포함

결과 해석
  - 대조군(이부프로펜:메토트렉세이트, DUR 병용금기)이 높게 나와야 추출 방법이 유효하다는 뜻
  - 확인 대상(이부프로펜:와파린)의 '상호작용 조항 안' 비율이 높으면 → 라벨 기반 INTERACTS_CAUTION 적재 가능
  - '조항 없음' 비율이 높으면 → 조항 제목 패턴을 보완해야 함 (--samples 로 원문 확인)
"""
import argparse
import csv
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from loguru import logger

sys.path.insert(0, str(Path(__file__).resolve().parent))
from utils_s3 import dated_keys, download_json  # noqa: E402  (config/.env 로드 포함)

PREFIX = "silver/drugs/drug_permit/"

DEFAULT_PAIRS = [
    # (대상 성분, 상대 키워드 정규식, 설명)
    ("이부프로펜", "와파린|쿠마린|항응고", "확인 대상: DUR에 없는 병용 주의"),
    ("나프록센", "와파린|쿠마린|항응고", "확인 대상: 같은 NSAID 계열"),
    ("아세트아미노펜", "와파린|쿠마린|항응고", "확인 대상: 고용량 시 INR 상승"),
    ("이부프로펜", "메토트렉세이트", "대조군: DUR 병용금기 (라벨에도 있어야 정상)"),
]

# strip_doc() 출력에서 조항 제목: ' 1. 다음 환자에는 투여하지 말 것: ' / ' 5. 상호작용: '
ARTICLE_RE = re.compile(
    r"(?:^|\s)("
    r"(?:\d{1,2}|[가나다라마바사아자차카타파하])\.\s*[^:]{1,60}?"   # '4. 상호작용', '가. 일반적 주의'  ('1)' 하위 항목 제외. [가-하]는 한글 전체라 쓰면 안 됨)
    r"|(?:다른\s*)?(?:약물|의약품)?\s*(?:과의|와의)?\s*상호\s*작용[^:.]{0,10}"   # '다른 약물과의 상호작용'
    r")\s*:\s"
)


def split_articles(text: str) -> list[tuple[str, str]]:
    """평문 → [(조항 제목, 본문)]. 제목을 못 찾으면 [('', 전체)]"""
    marks = list(ARTICLE_RE.finditer(text or ""))
    if not marks:
        return [("", text or "")]
    out = []
    if marks[0].start() > 0:
        out.append(("", text[: marks[0].start()]))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((m.group(1).strip(), text[m.end():end]))
    return out


def interaction_section(text: str) -> str:
    """제목에 '상호작용'이 들어간 조항들의 본문을 이어 붙임"""
    return " ".join(body for title, body in split_articles(text) if "상호작용" in title)


def _norm_title(t: str) -> str:
    """'4. 다음과 같은 사람은…상의할 것' → 번호 제거, 40자로 자름 (조항별 집계용)"""
    return re.sub(r"^(?:\d{1,2}|[가나다라마바사아자차카타파하])\.\s*", "", t)[:40]


def snippet(text: str, pattern: re.Pattern, width: int = 80) -> str:
    m = pattern.search(text)
    if not m:
        return ""
    s, e = max(m.start() - width, 0), min(m.end() + width, len(text))
    return ("…" if s else "") + text[s:e].strip() + ("…" if e < len(text) else "")


def load_products(workers: int = 16) -> list[dict]:
    keys = [k for k in dated_keys(PREFIX) if k.endswith(".json")]
    if not keys:
        logger.error(f"{PREFIX} 에 파일이 없습니다. etl_permit.py 실행 여부와 S3 설정(.env)을 확인하세요.")
        sys.exit(1)
    logger.info(f"silver 파일 {len(keys)}개 다운로드 (병렬 {workers})")
    with ThreadPoolExecutor(max_workers=workers) as ex:
        batches = list(ex.map(lambda k: (download_json(k) or {}).get("items", []), keys))
    items = [it for b in batches for it in b]
    logger.info(f"제품 문서 {len(items)}건")
    return items


def check_pair(products: list[dict], ingredient: str, partner_re: str, include_inactive: bool) -> dict:
    pat = re.compile(partner_re)
    rows, cnt = [], Counter()
    for p in products:
        m = p.get("metadata", {})
        if ingredient not in (m.get("main_ingr_raw") or ""):
            continue
        if not include_inactive and not (m.get("is_active") and m.get("is_finished_drug")):
            continue
        caution = (p.get("sections") or {}).get("caution") or ""
        section = interaction_section(caution)
        in_section = bool(pat.search(section))
        hit_titles = [t or "(제목 없음)" for t, body in split_articles(caution) if pat.search(body)]
        for t in hit_titles:
            cnt[f"조항:{_norm_title(t)}"] += 1
        anywhere = bool(pat.search(caution))
        if not caution:
            status = "주의사항 원문 없음"
        elif not section:
            status = "상호작용 조항 못 찾음" + (" (본문엔 언급 있음)" if anywhere else "")
        elif in_section:
            status = "상호작용 조항에 언급"
        elif anywhere:
            status = "조항 밖에만 언급"
        else:
            status = "언급 없음"
        cnt[status] += 1
        cnt[f"구분:{m.get('etc_otc') or '미상'}"] += 1
        if in_section:
            cnt[f"언급:{m.get('etc_otc') or '미상'}"] += 1
        rows.append({
            "item_seq": m.get("item_seq", ""),
            "name": m.get("name", ""),
            "etc_otc": m.get("etc_otc", ""),
            "status": status,
            "snippet": snippet(section if in_section else caution, pat),
            "section_titles": " / ".join(t for t, _ in split_articles(caution) if t)[:300],
        })
    return {"rows": rows, "count": cnt}


def report(ingredient: str, partner_re: str, desc: str, result: dict, samples: int):
    rows, cnt = result["rows"], result["count"]
    n = len(rows)
    print("\n" + "=" * 78)
    print(f"[{ingredient}] ↔ /{partner_re}/   {desc}")
    print("=" * 78)
    if not n:
        print("  대상 제품 없음 (주성분명 표기를 확인하세요. 예: '이부프로펜' vs '덱시부프로펜')")
        return
    hit = cnt["상호작용 조항에 언급"]
    print(f"  대상 제품: {n}건  →  상호작용 조항에 언급 {hit}건 ({hit / n:.0%})")
    for k in ("상호작용 조항에 언급", "조항 밖에만 언급", "언급 없음",
              "상호작용 조항 못 찾음", "상호작용 조항 못 찾음 (본문엔 언급 있음)", "주의사항 원문 없음"):
        if cnt[k]:
            print(f"    - {k:<28} {cnt[k]:>5}건")
    for kind in ("일반의약품", "전문의약품"):
        if cnt[f"구분:{kind}"]:
            print(f"    · {kind}: {cnt[f'언급:{kind}']}/{cnt[f'구분:{kind}']}건 언급")
    titles = sorted(((k[3:], v) for k, v in cnt.items() if k.startswith("조항:")), key=lambda x: -x[1])
    if titles:
        print("  언급이 나온 조항 (제품 수):")
        for t, v in titles[:6]:
            print(f"    {v:>5}  {t}")
    shown = 0
    for r in rows:
        if r["snippet"] and shown < samples:
            print(f"\n  예시 {shown + 1}) {r['name']} ({r['item_seq']}, {r['etc_otc']}) - {r['status']}")
            print(f"     {r['snippet']}")
            shown += 1
    missing = [r for r in rows if r["status"].startswith("상호작용 조항 못 찾음")][:2]
    for r in missing:
        print(f"\n  조항 제목 확인용) {r['name']} ({r['item_seq']}): {r['section_titles'] or '(제목 없음)'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pair", action="append", help='"성분:상대키워드정규식" (여러 번 지정 가능)')
    ap.add_argument("--samples", type=int, default=3, help="쌍마다 보여줄 원문 예시 수")
    ap.add_argument("--csv", help="제품별 결과를 저장할 CSV 경로")
    ap.add_argument("--include-inactive", action="store_true", help="허가 취소·원료의약품 포함")
    args = ap.parse_args()

    pairs = DEFAULT_PAIRS
    if args.pair:
        pairs = []
        for p in args.pair:
            if ":" not in p:
                ap.error(f'--pair 형식 오류: "{p}" (예: "이부프로펜:와파린|쿠마린")')
            ing, partner = p.split(":", 1)
            pairs.append((ing.strip(), partner.strip(), "사용자 지정"))

    products = load_products()
    all_rows = []
    for ing, partner, desc in pairs:
        res = check_pair(products, ing, partner, args.include_inactive)
        report(ing, partner, desc, res, args.samples)
        all_rows += [{"ingredient": ing, "partner": partner, **r} for r in res["rows"]]

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as f:   # 엑셀에서 한글 깨짐 방지
            w = csv.DictWriter(f, fieldnames=["ingredient", "partner", "item_seq", "name", "etc_otc",
                                              "status", "snippet", "section_titles"])
            w.writeheader()
            w.writerows(all_rows)
        print(f"\nCSV 저장: {args.csv} ({len(all_rows)}행)")


if __name__ == "__main__":
    main()
