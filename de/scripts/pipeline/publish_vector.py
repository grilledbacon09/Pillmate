"""
[PIPELINE] 공용 벡터 서버(EC2) 교체: S3 덤프 → PostgreSQL 15 + pgvector
=====
2026-10-22에 손으로 했던 교체 절차를 그대로 자동화합니다.

  1. S3 덤프 확인 + 1시간짜리 다운로드 링크 생성 (EC2에는 AWS 키를 두지 않음)
  2. SSH 접속 → 디스크 여유 확인 → 덤프 다운로드 → 덤프에 drug_documents_v2가 있는지 확인
  3. 기존 drug_documents_v2 삭제 → pg_restore (이 동안 약 10분 검색 중단)
  4. 소유자 airflow, 조회 권한 drug_reader, ANALYZE
  5. doc_type별 건수 확인 → 덤프 파일 삭제

필요한 환경변수 (config/.env)
  EC2_HOST=43.200.194.39        EC2_USER=ubuntu (기본)
  EC2_SSH_KEY_PATH=…/ec2.pem    EC2_PG_PORT=5433 (기본)
  AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / S3_BUCKET

사용:
  python pipeline/publish_vector.py --dump-key gold/pgvector_dump/2026-10-22/drug_rag_v3.dump --dry-run
  python pipeline/publish_vector.py --dump-key gold/pgvector_dump/2026-10-22/drug_rag_v3.dump
"""
import argparse
import os
import shlex
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import paramiko
from loguru import logger
from utils_s3 import get_s3_client, BUCKET  # noqa: E402

TABLE = "drug_documents_v2"
DOC_TYPES = {"drug_caution", "drug_efficacy", "drug_permit", "drug_side_effect", "drug_usage",
             "dur_ingredient", "symptom_info", "symptom_redflag"}
REMOTE_DUMP = "/tmp/drug_rag_publish.dump"


class Remote:
    def __init__(self, host, user, key_path):
        self.c = paramiko.SSHClient()
        self.c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.c.connect(host, username=user, key_filename=key_path, timeout=20)
        self.c.get_transport().set_keepalive(30)

    def run(self, cmd: str, timeout: int = 600, check: bool = True, quiet: bool = False) -> str:
        if not quiet:
            logger.info(f"  $ {cmd[:160]}")
        _, out, err = self.c.exec_command(cmd, timeout=timeout)
        text, etext = out.read().decode(errors="replace"), err.read().decode(errors="replace")
        code = out.channel.recv_exit_status()
        if check and code != 0:
            raise RuntimeError(f"원격 명령 실패 (exit {code}): {cmd[:120]}\n{etext[-2000:]}")
        return text

    def psql(self, port: int, sql: str, timeout: int = 600) -> str:
        return self.run(f"sudo -u postgres psql -p {port} -d drug_rag -v ON_ERROR_STOP=1 -At -c {shlex.quote(sql)}",
                        timeout=timeout)

    def close(self):
        self.c.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dump-key", required=True, help="예: gold/pgvector_dump/2026-10-22/drug_rag_v3.dump")
    ap.add_argument("--host", default=os.getenv("EC2_HOST"))
    ap.add_argument("--user", default=os.getenv("EC2_USER", "ubuntu"))
    ap.add_argument("--key", default=os.getenv("EC2_SSH_KEY_PATH"))
    ap.add_argument("--port", type=int, default=int(os.getenv("EC2_PG_PORT", "5433")))
    ap.add_argument("--expected-total", type=int, default=0, help="덤프의 전체 조각 수 (Colab 11번 셀). 0이면 최소 기준만 확인")
    ap.add_argument("--min-total", type=int, default=200_000)
    ap.add_argument("--dry-run", action="store_true", help="접속·디스크·덤프 확인까지만 (교체 안 함)")
    args = ap.parse_args()
    if not (args.host and args.key):
        sys.exit("EC2_HOST / EC2_SSH_KEY_PATH 가 필요합니다 (config/.env)")
    if not Path(args.key).exists():
        sys.exit(f"SSH 키 파일이 없습니다: {args.key} → config/ec2.pem 으로 복사하세요")

    # 1. 덤프 확인 + 다운로드 링크
    s3 = get_s3_client()
    size = s3.head_object(Bucket=BUCKET, Key=args.dump_key)["ContentLength"]
    url = s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": args.dump_key}, ExpiresIn=3600)
    logger.info(f"덤프 s3://{BUCKET}/{args.dump_key} ({size / 1e6:,.0f}MB) → {args.user}@{args.host}:{args.port}")

    r = Remote(args.host, args.user, args.key)
    try:
        # 2. 디스크 여유: 덤프 + 복원된 테이블·인덱스(덤프의 약 3.5배) 정도 필요
        avail = int(r.run("df --output=avail -B1 / | tail -1", quiet=True).strip())
        need = int(size * 4.5)
        logger.info(f"  디스크 여유 {avail / 1e9:.1f}GB / 필요 약 {need / 1e9:.1f}GB")
        if avail < need:
            raise RuntimeError("디스크 여유가 부족합니다 → 볼륨을 늘리거나 v1 테이블(drug_documents)을 정리하세요")
        before = r.psql(args.port, f"SELECT count(*) FROM {TABLE}") if r.psql(
            args.port, f"SELECT to_regclass('public.{TABLE}') IS NOT NULL").strip() == "t" else "0"
        logger.info(f"  현재 {TABLE}: {int(before):,}건")
        if args.dry_run:
            logger.info("🔎 dry-run: 접속·디스크·덤프 확인 완료 (교체하지 않음)")
            return

        r.run(f"wget -q -O {REMOTE_DUMP} {shlex.quote(url)}", timeout=1800)
        toc = r.run(f"pg_restore -l {REMOTE_DUMP}", quiet=True)
        if f"TABLE public {TABLE}" not in toc:
            raise RuntimeError(f"덤프에 {TABLE} 테이블이 없습니다")

        # 3. 교체 (검색 중단 시작)
        t0 = time.time()
        logger.info("  ⏳ 교체 시작 — 끝날 때까지 공용 벡터 검색이 중단됩니다")
        r.psql(args.port, f"DROP TABLE IF EXISTS {TABLE};")
        r.run(f"sudo -u postgres env PGOPTIONS='-c maintenance_work_mem=256MB' "
              f"pg_restore -p {args.port} -d drug_rag --no-owner --no-privileges {REMOTE_DUMP}", timeout=3 * 3600)

        # 4. 권한
        r.psql(args.port, f"ALTER TABLE {TABLE} OWNER TO airflow;")
        r.psql(args.port, f"GRANT SELECT ON {TABLE} TO drug_reader;")
        r.psql(args.port, f"ANALYZE {TABLE};")
        logger.info(f"  ✅ 교체 완료 ({(time.time() - t0) / 60:.1f}분)")

        # 5. 확인
        rows = r.psql(args.port, f"SELECT doc_type, count(*) FROM {TABLE} GROUP BY 1 ORDER BY 1")
        counts = {k: int(v) for k, v in (line.split("|") for line in rows.strip().splitlines())}
        total = sum(counts.values())
        for k, v in counts.items():
            logger.info(f"    {k:18} {v:>8,}")
        logger.info(f"    {'합계':18} {total:>8,}")
        problems = []
        if missing := DOC_TYPES - counts.keys():
            problems.append(f"doc_type 누락: {sorted(missing)}")
        if total < args.min_total:
            problems.append(f"전체 {total:,} < 최소 {args.min_total:,}")
        if args.expected_total and total != args.expected_total:
            problems.append(f"전체 {total:,} ≠ 기대 {args.expected_total:,}")
        reader_ok = r.psql(args.port, f"SELECT has_table_privilege('drug_reader', '{TABLE}', 'SELECT')").strip() == "t"
        if not reader_ok:
            problems.append("drug_reader 조회 권한 없음")
        if problems:
            raise RuntimeError("교체 후 확인 실패: " + " / ".join(problems))
        logger.info("🎉 공용 벡터 서버 교체 완료")
    finally:
        try:
            r.run(f"rm -f {REMOTE_DUMP}", check=False, quiet=True)
        finally:
            r.close()


if __name__ == "__main__":
    main()
