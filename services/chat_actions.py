"""채팅 답변에 붙는 화면 이동 action (metadata.action).

프론트 계약 (기존 필드는 유지, 새 필드는 추가만 함):
- 약국:  {'kind': 'pharmacies', 'query': str,
          'auto_navigate': True,            # 버튼 없이 약국 조회 페이지로 바로 이동
          'auto_search': True,              # 이동 직후 검색 실행 (검색 버튼 눌린 상태)
          'search_mode': 'current_location' | 'query',
          'fallback_query': str}            # 현재 위치 권한 거부 시 사용할 검색어
- 그래프: {'kind': 'interactions', 'auto_navigate': True, 'view': 'graph',
          'drug_names': [...]}              # 그래프에 미리 넣을 약 이름 (없으면 프로필 복용약)
- 상호작용 질문(그래프 요청 아님): {'kind': 'interactions'}  # 기존처럼 버튼만
"""

import re

from agents.service_router import is_graph_request, wants_current_location
from agents.service_agents import extract_location

_PLACE_RE = re.compile(r'([가-힣A-Za-z0-9]+(?:역|동|읍|면|구|시|대학교|대학병원))(?=에서|에|\s|$|\))')
_DRUG_HINT_RE = re.compile(r'([가-힣A-Za-z0-9]{2,20}?)(?:과|와|랑|이랑|하고|,|\s+및)\s*([가-힣A-Za-z0-9]{2,20}?)(?:\s|의|사이|간|$)')


def _profile_drugs(state):
    ui = (state or {}).get('user_input') or {}
    return [n for n in ui.get('current_drug_names') or [] if n and n != '없음']


def _graph_drugs(text, state):
    names = []
    try:
        import agents.service_router as router
        lexicon = router._lexicon_cache
        if lexicon is None:
            from agents.config import load_config
            from agents.loader import load_drugs
            lexicon = router.build_drug_lexicon(load_drugs(load_config().data_dir / "drugs.json"))
        find_drug_mentions = router.find_drug_mentions
        names = [n for n, _ in find_drug_mentions(text, lexicon)]
    except Exception:
        m = _DRUG_HINT_RE.search(text)
        if m:
            names = [m.group(1), m.group(2)]
    for n in _profile_drugs(state):
        if n not in names:
            names.append(n)
    return names[:10]


def chat_action(text, state):
    text = text or ''
    if '약국' in text:
        location = extract_location(text)
        places = _PLACE_RE.findall(text)
        if not location and not places and not wants_current_location(text):
            for turn in reversed((state or {}).get('turns', [])):
                if turn['role'] == 'user':
                    places = _PLACE_RE.findall(turn['content'])
                    if places:
                        break
        query = (location or ' '.join(places))[-200:]
        current = wants_current_location(text) or not query
        return {
            'kind': 'pharmacies',
            'query': query,
            'auto_navigate': True,
            'auto_search': True,
            'search_mode': 'current_location' if current else 'query',
            'fallback_query': query,
        }
    if is_graph_request(text):
        return {'kind': 'interactions', 'auto_navigate': True, 'view': 'graph', 'drug_names': _graph_drugs(text, state)}
    if not re.search(r'상호\s*작용|병용|(?:같이|함께|동시에)\s*(?:먹|복용|써|사용)', text):
        return None
    return {'kind': 'interactions'}
