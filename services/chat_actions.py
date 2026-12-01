import re


def chat_action(text, state, snapshot):
    if '약국' in text:
        places = re.findall(r'([가-힣A-Za-z0-9]+(?:역|동|읍|면|구|시|대학교|대학병원))(?=에서|에|\s|$)', text)
        if not places and not re.search(r'현재|내 위치|여기', text):
            for turn in reversed(state.get('turns', [])):
                if turn['role'] == 'user':
                    places = re.findall(r'([가-힣]+(?:역|동|읍|면|구|시))(?=에서|에|\s|$)', turn['content'])
                    if places:
                        break
        return {'kind': 'pharmacies', 'query': ' '.join(places)[-200:]}
    if not re.search(r'상호\s*작용|병용|(?:같이|함께|동시에)\s*(?:먹|복용|써|사용)', text):
        return None
    drugs = []
    if re.search(r'복용\s*중|먹는\s*약|내\s*약|지금\s*먹', text):
        drugs = [{'itemSeq': m['drug_id'], 'label': m['name']} for m in snapshot.get('medications', [])]
    if re.search(r'그\s*약|이\s*약|두\s*약|방금|아까|위의', text):
        for turn in reversed(state.get('turns', [])):
            if turn['role'] != 'user':
                continue
            names = re.findall(r'[가-힣A-Za-z0-9]+(?:정|캡슐|시럽|연고)(?:\d+(?:밀리그램|밀리그람|mg))?|(?<!\d)\d{9}(?!\d)', turn['content'])
            if names:
                text = ' '.join(names) + ' ' + text
                break
    return {'kind': 'interactions', 'drugs': drugs, 'text': text[:500]}
