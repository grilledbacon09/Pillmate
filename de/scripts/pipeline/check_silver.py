"""
[PIPELINE] Silver 데이터 품질 검사
=====
RUN_DATE 폴더의 정제 데이터가 제대로 만들어졌는지, 직전 수집본과 비교해 확인합니다.

  - 필수 원천마다 RUN_DATE 폴더가 있는지 (없으면 수집·ETL이 실패한 것)
  - 비어 있지 않은지
  - 직전 날짜 폴더보다 크게 줄지 않았는지 (기본 25% 이상 줄면 실패)
  - 크게 늘었으면 경고만 (질환·제품 추가는 정상일 수 있음)

건수는 작은 원천은 JSON의 count를 더하고, 큰 원천(DUR 품목·허가정보 등)은 파일 크기 합으로 비교합니다.
결과: gold/reports/{RUN_DATE}/silver_check.json  (실패하면 exit 1 → Airflow 태스크 실패)

사용:
  RUN_DATE=2026-10-22 python pipeline/check_silver.py [--max-drop 0.25]
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from loguru import logger
from utils_s3 import get_s3_client, BUCKET, download_json, upload_json, run_date  # noqa: E402

DATE_RE = re.compile(r"/(\d{4}-\d{2}-\d{2})/")
DUR_TYPES = ["combination_ban", "pregnancy_ban", "age_specific_ban", "elderly_caution",
             "dose_caution", "dosing_period_caution", "effect_duplicate"]

# (이름, silver 경로, 비교 방식)  count = JSON 건수 합, bytes = 파일 크기 합
CHECKS = [
    ("e약은요", "silver/drugs/public_drug", "count"),
    ("허가정보 제품", "silver/drugs/drug_permit", "bytes"),
    ("허가정보 주성분", "silver/drug_ingredients", "bytes"),
    *[(f"DUR 성분 {t}", f"silver/dur_ingredient/{t}", "count") for t in DUR_TYPES],
    ("DUR 성분 코드 매핑", "silver/dur_ingredient/code_map", "count"),
    *[(f"DUR 품목 {t}", f"silver/dur_interactions/{t}", "bytes") for t in DUR_TYPES],
    ("국가건강정보포털 질환", "silver/symptoms/health_portal", "count"),
    ("정제 약 문서", "silver/refined/drugs", "bytes"),
    ("정제 증상 문서", "silver/refined/symptoms", "count"),
]


def list_by_date(prefix: str) -> dict:
    """prefix/{날짜}/ 아래 파일을 날짜별로 {날짜: [(key, size), ...]}"""
    out: dict = {}
    for page in get_s3_client().get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix + "/"):
        for o in page.get("Contents", []):
            k = o["Key"]
            m = DATE_RE.search(k[len(prefix):])
            if m and k.endswith(".json") and k[len(prefix):].startswith("/" + m.group(1)):
                out.setdefault(m.group(1), []).append((k, o["Size"]))
    return out


def measure(files: list, kind: str) -> int:
    if kind == "bytes":
        return sum(size for _, size in files)
    total = 0
    for key, _ in files:
        data = download_json(key)
        if isinstance(data, dict) and isinstance(data.get("count"), int):
            total += data["count"]
        elif isinstance(data, dict) and isinstance(data.get("items"), list):
            total += len(data["items"])
        elif isinstance(data, list):
            total += len(data)
        elif data is not None:
            total += 1
    return total


def fmt(v: int, kind: str) -> str:
    return f"{v / 1e6:,.1f}MB" if kind == "bytes" else f"{v:,}건"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-drop", type=float, default=0.25, help="직전 대비 허용 감소율 (기본 0.25 = 25%)")
    ap.add_argument("--max-grow", type=float, default=2.0, help="직전 대비 이 배수 이상 늘면 경고")
    ap.add_argument("--allow-stale", default="",
                    help="이번에 수집을 생략한 원천 (쉼표 구분, 경로 일부). 예: dur_interactions,symptoms/health_portal")
    args = ap.parse_args()

    rd = run_date()
    stale_ok = [x.strip() for x in args.allow_stale.split(",") if x.strip()]
    logger.info(f"Silver 품질 검사 | RUN_DATE={rd} | 허용 감소율 {args.max_drop:.0%}")
    results, failed = [], 0
    for name, prefix, kind in CHECKS:
        by_date = list_by_date(prefix)
        prev_dates = sorted(d for d in by_date if d < rd)
        cur = measure(by_date[rd], kind) if rd in by_date else None
        prev_date = prev_dates[-1] if prev_dates else None
        prev = measure(by_date[prev_date], kind) if prev_date else None

        status, note = "OK", ""
        if cur is None and prev_date and any(x in prefix for x in stale_ok):
            note = f"이번 수집 생략 → 직전 {prev_date} 사용 ({fmt(prev, kind)})"
            logger.info(f"  ⏭️ {name:24} {'-':>12}  {note}")
            results.append({"name": name, "prefix": prefix, "kind": kind, "status": "SKIPPED",
                            "current": None, "previous": prev, "previous_date": prev_date, "note": note})
            continue
        if cur is None:
            status, note = "FAIL", f"{rd} 폴더 없음 (수집·ETL 실패 의심)"
        elif cur == 0:
            status, note = "FAIL", "비어 있음"
        elif prev:
            ratio = cur / prev
            if ratio < 1 - args.max_drop:
                status, note = "FAIL", f"직전({prev_date}) 대비 {1 - ratio:.0%} 감소"
            elif ratio > args.max_grow:
                status, note = "WARN", f"직전({prev_date}) 대비 {ratio:.1f}배 증가 — 내용 확인"
            else:
                note = f"직전({prev_date}) 대비 {ratio - 1:+.1%}"
        else:
            note = "비교할 직전 데이터 없음"

        failed += status == "FAIL"
        icon = {"OK": "✅", "WARN": "⚠️", "FAIL": "❌"}[status]
        logger.info(f"  {icon} {name:24} {fmt(cur, kind) if cur is not None else '-':>12}  {note}")
        results.append({"name": name, "prefix": prefix, "kind": kind, "status": status,
                        "current": cur, "previous": prev, "previous_date": prev_date, "note": note})

    report = {"run_date": rd, "checked_at": datetime.now().isoformat(timespec="seconds"),
              "max_drop": args.max_drop, "failed": failed, "results": results}
    upload_json(report, f"gold/reports/{rd}/silver_check.json")
    if failed:
        logger.error(f"❌ 실패 {failed}개 → 해당 수집·ETL 태스크 로그를 확인하세요")
        sys.exit(1)
    logger.info("🎉 Silver 품질 검사 통과")


if __name__ == "__main__":
    main()
