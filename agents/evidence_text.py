"""그래프 근거 문장(허가정보 '사용상의 주의사항')을 화면에 보여줄 때의 정리.

허가정보 문장은 표를 펼치거나 항목 제목을 붙인 채로 저장되어 있어 그대로 보이면 읽기 어렵다.
  '와파린 * 임상적 영향: 이 약과 …'                → '이 약과 …'
  '쿠마린계 항응혈제(와파린 등) (… 높아질 수 있다.)' → '… 높아질 수 있다.'
  '아스피린 : 이 약과 아스피린 사이에 …'           → '이 약과 아스피린 사이에 …'
  '와파린 와파린(INR 2.0~3.0)에서 …'              → '와파린(INR 2.0~3.0)에서 …'
뜻을 바꾸는 정리는 하지 않음 (머리·표시만 걷어냄).
"""
from __future__ import annotations

import re

_TABLE_HEAD_RE = re.compile(r"^[^.:*]{1,30}?\s*\*\s*[^.:*]{1,15}:\s*")      # '와파린 * 임상적 영향: '
_TABLE_MARK_RE = re.compile(r"\s*\*\s*[^.:*]{1,15}:\s*")                    # 문장 중간의 '* 중재: '
_NUMBER_RE = re.compile(r"^(?:[-·•]|\(?\d{1,2}\)|[①-⑳])\s*")               # 앞 번호
_LABEL_HEAD_RE = re.compile(r"^[^.:()]{1,20}?\s*:\s*(?=\S)")                # '아스피린 : ', '항응고제: '
# '항목 제목(예시 등) (설명 문장)' → 설명 문장만. 설명이 문장으로 끝날 때만 (괄호 속 성분 목록은 건드리지 않음)
_HEADING_PAREN_RE = re.compile(r"^[^()]{1,40}(?:\([^()]{0,40}\))?\s*\((?P<body>[^()]*(?:\([^()]*\)[^()]*)*[다요]\.?)\)?\.?$")   # 닫는 괄호는 문장 분리 때 떨어져 나가기도 함
_DUP_WORD_RE = re.compile(r"^(\S{2,})\s+(?=\1)")                             # '와파린 와파린(…' 제목 반복


def tidy_evidence(text: str) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    t = _TABLE_MARK_RE.sub(" ", _TABLE_HEAD_RE.sub("", t))
    t = _NUMBER_RE.sub("", t).strip()
    m = _HEADING_PAREN_RE.match(t)
    if m and len(m.group("body")) >= 20:
        t = m.group("body").strip()
        if not t.endswith("."):
            t += "."
    t = _DUP_WORD_RE.sub("", t)
    lab = _LABEL_HEAD_RE.match(t)
    if lab and len(t) - lab.end() >= 20:
        t = t[lab.end():]
    return t.strip()


def window(text: str, keywords: str, width: int = 120) -> str:
    """긴 문장은 앞에서 자르지 않고 찾은 단어 주변을 보여줌. 잘리는 곳은 띄어쓰기 경계로 맞춤
    (목록 끝의 '와파린'이 잘려 나가거나 '…장장애'처럼 단어 중간에서 시작하지 않게)"""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= width:
        return text
    m = re.search(keywords, text)
    lo = 0 if not m else max(0, min(m.start() - width // 3, len(text) - width))
    hi = lo + width
    if lo:
        sp = text.find(" ", lo, m.start() if m else hi)          # 단어 중간이면 다음 띄어쓰기부터
        if sp != -1:
            lo = sp + 1
    if hi < len(text):
        sp = text.rfind(" ", max(lo, m.end() if m else lo), hi)  # 단어 중간이면 앞 띄어쓰기까지
        if sp != -1:
            hi = sp
    return ("…" if lo else "") + text[lo:hi].strip() + ("…" if hi < len(text) else "")
