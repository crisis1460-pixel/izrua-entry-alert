"""다른 언어 타점 글의 핵심 단어를 영어 라벨로 바꾼다 (2027-01-01 수집처 확대).

TradingView 터키어·러시아어판 글은 숫자는 그대로인데 라벨(giriş·hedef·вход·цель)만
달라 추출기(collector/extractor.py, 영어·한국어 라벨)가 진입가·목표가를 찾지 못한다.
추출기를 건드리지 않고 **라벨 단어만** 영어로 치환해 넘긴다. 문장 번역이 아니다 —
숫자·기호·나머지 단어는 그대로 둔다.
"""
import re

# (패턴, 치환). 긴 표현을 먼저. 단어 경계는 유니코드 글자 기준(\w).
_TERMS = [
    # ── 터키어 ──
    (r"zarar[\s-]*kes(?:me)?|stop[\s-]*loss|stoploss", "stop loss"),
    (r"kar[\s-]*al(?:ma|ım)?|kâr[\s-]*al(?:ma|ım)?", "take profit"),
    (r"giri[sş](?:\s*(?:b[oö]lgesi|seviyesi|noktas[ıi]|fiyat[ıi]))?", "entry"),
    (r"al[ıi]m\s*(?:b[oö]lgesi|seviyesi|yeri)|al[ıi][sş]\s*(?:b[oö]lgesi|seviyesi)", "entry"),
    (r"hedef(?:ler|i|im|imiz)?", "target"),
    (r"destek", "support"), (r"diren[cç]", "resistance"),
    # ── 러시아어 ──
    (r"стоп[\s-]*лосс|стоп[\s-]*лос|стоп(?=\s*[:=—-]|\s+\$?\d)", "stop loss"),
    (r"тейк[\s-]*профит|тейк(?:и|ов)?(?=\s*[:=—-]|\s+\$?\d)", "take profit"),
    (r"точк[аи]\s+входа|зон[аы]\s+входа|зон[аы]\s+покупк[иа]|вход(?:ы|а)?(?=\s*[:=—-]|\s+\$?\d|\s+от)", "entry"),
    (r"цел[ьи](?:\s*\d)?(?=\s*[:=—-]|\s+\$?\d)", "target"),
    (r"поддержк[аиу]", "support"), (r"сопротивлени[еяю]", "resistance"),
    (r"лонг", "long"), (r"шорт", "short"),
]
_COMPILED = [(re.compile(r"(?<!\w)(?:" + p + r")(?!\w)", re.I | re.U), r) for p, r in _TERMS]
# 터키어·러시아어 글의 소수점 쉼표: "0,1895" → "0.1895". 천 단위 쉼표("95,500")는
# 소수부가 정확히 3자리라 건드리지 않는다. 단 "0,125" 처럼 0 으로 시작하면 늘 소수다.
# 뒤따르는 쉼표·마침표는 숫자가 이어질 때만 막는다("0,19, 0,21" · "0,19." 는 변환).
_DEC_COMMA = re.compile(r"(?<![\d.,])(0,\d{1,10}|\d{1,6},(?:\d{1,2}|\d{4,8}))(?!\d|[.,]\d)")


def to_english_labels(text: str) -> str:
    if not text:
        return text or ""
    out = text
    for pat, rep in _COMPILED:
        out = pat.sub(rep, out)
    return _DEC_COMMA.sub(lambda m: m.group(1).replace(",", "."), out)
