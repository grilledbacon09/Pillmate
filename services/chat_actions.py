"""채팅 답변에 붙는 화면 이동 action."""

import re

from agents.service_router import wants_current_location
from agents.service_agents import extract_location

_PLACE_RE = re.compile(r'([가-힣A-Za-z0-9]+(?:역|동|읍|면|구|시|대학교|대학병원))(?=에서|에|\s|$|\))')


def chat_action(text, state, sources=None):
    sources = sources or {}
    check = sources.get('drug_check') or {}
    navigation = sources.get('navigation') or {}
    graph = navigation.get('target') == 'interaction_graph_page'
    if check or graph:
        return {'kind': 'interactions', 'view': 'graph',
                'auto_navigate': graph or bool(check.get('interaction_only')),
                'drug_names': navigation.get('drug_names', []) if graph else [
                    name for name in [*(check.get('current') or []), check.get('target')] if name
                ],
                'cited_products': check.get('cited_products', [])}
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
    return None
