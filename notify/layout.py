"""알림 줄맞춤 공통 도구 (2027-01-01 대표 요청: 줄내림 시작 위치를 윗줄과 통일, 고아 단어 금지).

규칙
- 한 줄은 32칸 이내. 넘으면 텔레그램이 접고, 접힌 줄은 맨 왼쪽에 붙어 시작 위치가 어긋난다.
- 제목 앞에 아이콘이 없으면 내용도 제목과 같이 맨 왼쪽에서 시작한다(어떤 글꼴에서도 정확히 맞는다).
- 제목이 "이모지 + 제목" 이면 그 아래 내용은 **제목 글자와 같은 위치**에서 시작한다. 이모지는 글자보다
  넓어 일반 공백으로는 맞지 않으므로 글자 크기에 비례하는 넓은 공백(U+2003 + U+2002 = 1.5글자)을 쓴다.
- 나뉜 줄은 윗줄과 같은 열에서 시작한다.
- 단어 하나만 남는 줄을 만들지 않는다(조사·기호는 앞 단어에 붙인다).
"""
import html
import re

MAX_W = 32
INDENT = "\u2003\u2002"
_TAG = re.compile(r"<[^>]+>")
_ATOM = re.compile(r"<[^>]+>|&(?:#\d+|#x[0-9a-fA-F]+|\w+);|.", re.S)


def width(line: str) -> int:
    """화면 표시 폭 — 태그는 빼고 &lt; 같은 표기는 한 글자로 센다."""
    from notify.telegram import _display_width
    return sum(_display_width(c) for c in html.unescape(_TAG.sub("", line or "")))


def body_indent(head: str) -> str:
    """제목 글자가 시작하는 위치에 맞는 들여쓰기 — 아이콘 없는 제목이면 ""."""
    first = html.unescape(_TAG.sub("", head or "")).strip()[:1]
    return "" if not first or first.isalnum() or first == "[" else INDENT


def hang(text: str) -> str:
    """렌더러가 2칸으로 적은 내용 줄을 제목 글자가 시작하는 위치로 옮긴다."""
    ind = body_indent(next((ln for ln in text.split("\n") if ln.strip("━")), ""))
    return "\n".join(ind + ln[2:] if ln.startswith("  ") else ln for ln in text.split("\n"))


def _words(units: list) -> int:
    return sum(len(u.split()) for u in units)


def wrap(text: str, indent: str = INDENT, max_w: int = MAX_W) -> list:
    """text 를 32칸 안에서 나눈다. 줄 수가 가장 적고, 고아 줄이 없고, 길이가 고른 나눔을 고른다."""
    text = (text or "").strip()
    if not text:
        return []
    if width(indent + text) <= max_w or "<a " in text:
        return [indent + text]
    from notify.morning_brief import _wrap_units
    avail = max_w - width(indent)
    units = []
    for u in _wrap_units(text):
        if width(u) <= avail:
            units.append(u)
            continue
        cur = ""                      # 폭보다 긴 한 덩어리(주소 등)만 글자 단위로 나눈다
        for ch in _ATOM.findall(u):   # 태그·&lt; 같은 표기는 중간에서 자르지 않는다(발송 오류 방지)
            if cur and width(cur + ch) > avail:
                units.append(cur)
                cur = ""
            cur += ch
        if cur:
            units.append(cur)
    n = len(units)
    best = [None] * n + [((0, 0, 0), [])]     # 뒤에서부터: (줄 수, 고아 수, 들쭉날쭉) 최소
    for i in range(n - 1, -1, -1):
        for j in range(i + 1, n + 1):
            row = units[i:j]
            w = width(" ".join(row))
            if w > avail:
                break
            (c_lines, c_orphan, c_slack), rest = best[j]
            orphan = 1 if _words(row) <= 1 else 0
            cost = (c_lines + 1, c_orphan + orphan, c_slack + (avail - w) ** 2)
            if best[i] is None or (cost[1], cost[0], cost[2]) < (
                    best[i][0][1], best[i][0][0], best[i][0][2]):
                best[i] = (cost, [" ".join(row)] + rest)
    return [indent + r for r in best[0][1]]


def box(head: str, *blocks) -> str:
    """구분선·머리줄·본문 상자. blocks 의 각 항목은 문단(문장 목록)이고 문단 사이는 구분선으로 나눈다."""
    from notify.telegram import _SEP
    out = [_SEP] + wrap(head, "")
    ind = body_indent(head)
    first = True
    for block in blocks:
        rows = [ln for t in (block or []) if t for ln in wrap(t, ind)]
        if not rows:
            continue
        if not first:
            out.append(_SEP)
        out += rows
        first = False
    return "\n".join(out + [_SEP])
