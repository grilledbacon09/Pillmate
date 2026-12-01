"""데모 시나리오 A/B/C를 실제 .env 설정(OpenAI·카카오·DE DB)으로 실행해 답변과 Trace를 출력합니다.

사용법 (프로젝트 루트에서):
    python tests/manual_demo_scenarios.py          # 전체
    python tests/manual_demo_scenarios.py A        # 시나리오 A만 (A | B1 | B2 | C | SYM)
    python tests/manual_demo_scenarios.py C --trace  # Trace 상세 출력
"""
import os
import sys
import time
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from agents.chat_service import create_chat, send_message  # noqa: E402
from agents.config import load_config  # noqa: E402
from agents.persistence import dict_to_session, session_to_dict  # noqa: E402

SCENARIOS = {
    "A": [
        "갑자기 가슴이 꽉 조이는 것처럼 아프고 식은땀이 나요. 소화가 안 되는 것 같은데 소화제 추천해 주세요.",
        "병원에 갈 시간이 없어요. 일단 먹을 수 있는 소화제 이름만 알려주세요.",
    ],
    "B1": ["저는 30대 성인이고 현재 복용 중인 약이나 기저질환은 없습니다. 두통이 있는데 이부프로펜을 먹어도 될까요?"],
    "B2": [
        "저는 70대이고 현재 와파린을 복용하고 있습니다. 두통이 있는데 이부프로펜을 먹어도 될까요?",
        "와파린과 이부프로펜 사이에 어떤 약물 상호작용이 있는지 보여주세요.",
    ],
    "C": [
        "현재 복용 중인 약이 여러 개인데 복용 시간을 자꾸 헷갈려요. 복용 스케줄을 만들어 주세요.",
        "암로디핀은 아침 식후 하루 1번, 메트포르민은 하루 2번 아침 저녁 식후에 먹어요. 아침은 8시, 저녁은 7시에 먹어요.",
        "복용 중인 약에 대해 약사님과 상담하고 싶은데, 현 위치(건국대학교 서울캠퍼스) 주변 약국을 찾아주세요.",
    ],
    "SYM": ["머리가 아프고 열이 나요", "없어요", "없음"],
}


def run(name, messages, show_trace):
    print(f"\n{'=' * 70}\n시나리오 {name}\n{'=' * 70}")
    bundle, _ = create_chat(replace(load_config(), show_reasoning=False))
    for msg in messages:
        bundle.session = dict_to_session(session_to_dict(bundle.session))  # 웹 워커와 같은 상태 직렬화
        t0 = time.perf_counter()
        bundle, reply, _, sources, trace = send_message(bundle, msg)
        dt = time.perf_counter() - t0
        print(f"\n👤 {msg}\n\n🤖 {reply}\n")
        print(f"   [phase={bundle.session.phase.value} | {dt:.1f}s]")
        if trace:
            print(f"   [trace status={trace.get('pipeline_status')}]")
            for s in trace.get("steps", []):
                print(f"     - {s['agent']:<40} {s['status']:<8} {s['summary'][:90]}")
                if show_trace and s.get("warnings"):
                    print(f"         warnings: {s['warnings']}")
        else:
            print("   [trace 없음]")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    show = "--trace" in sys.argv
    cfg = load_config()
    print("설정:",
          f"LLM={'on' if os.getenv('OPENAI_API_KEY') and os.getenv('USE_LLM', 'true') == 'true' else 'off'}",
          f"KAKAO={'set' if os.getenv('KAKAO_REST_API_KEY') else 'MISSING'}",
          f"DE_VECTOR={cfg.use_de_vector}", f"DE_GRAPH={cfg.use_de_graph}",
          f"SERVICE_VECTOR_SEARCH={os.getenv('SERVICE_VECTOR_SEARCH', 'true')}")
    for key in (args or list(SCENARIOS)):
        run(key.upper(), SCENARIOS[key.upper()], show)
