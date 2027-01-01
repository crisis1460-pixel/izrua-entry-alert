"""시장 주요 뉴스 1건 고르기 — 여러 매체가 함께 다룬 사건 순 (2027-01-01 대표 결정 "빈도가 제일 중요").

알림 본문의 '📰 릴레이 해킹 · 8곳' 한 줄을 만든다. 제목만 쓴다.
 ① 국내외 매체 RSS 를 모은다(가입·키 없음).
 ② 제목마다 '사건'(해킹·소송·상장 …)을 찾고, 같은 사건 안에서 가장 많은 매체가 함께 쓴
    이름(릴레이·폴리마켓 …)을 묶음의 주어로 삼는다. 한글 이름과 영어 이름은 번역기 없이
    별칭표와 소리(자음)로 맞춘다 — 무료 번역기는 429 로 자주 막혀 기댈 수 없다(01-01 실측).
 ③ 서로 다른 매체 수가 많은 순, 같으면 최신 순. min_outlets 미만이면 뉴스 줄을 싣지 않는다.
시세 등락·전망·결산 기사는 사건이 아니라서 뺀다. 표시 문구는 '이름 + 사건' 뿐이라 원문에 없는
내용을 만들지 않는다. 결과는 meta(market_news_top)에 두고 알림은 저장값만 읽는다(추가 요청 0).
"""
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Optional

from config import settings

logger = logging.getLogger("alert.news_rank")

META_KEY = "market_news_top"

# (표시 문구, 한국어 제목 패턴, 영어 제목 패턴) — 위가 우선.
_EVENTS = [
    ("해킹", r"해킹|해커|익스플로잇|탈취", r"\bhack(?:s|ed|ers?|ing)?\b|\bexploit(?:s|ed)?\b|\bstolen\b|\btheft\b|\bbreach"),
    ("상장폐지", r"상장\s*폐지|상폐|거래\s*지원\s*종료", r"\bdelist"),
    ("파산", r"파산|회생\s*신청", r"\bbankrupt|\binsolven"),
    ("서비스 중단", r"(?:서비스|출금|입출금|거래)[^,…]{0,8}(?:중단|정지)", r"\b(?:halts?|pauses?|suspends?)\b"),
    ("압류", r"압류|몰수", r"\bseiz(?:e|es|ed|ure)\b"),
    ("소송", r"소송|제소|기소|항소", r"\bsues?\b|\bsued\b|\blawsuit|\bappeals?\b|\bindict|\bcharged\b"),
    ("제재", r"제재|과징금|벌금", r"\bsanction|\bfine[sd]\b"),
    ("조사", r"조사|수사|압수수색", r"\bprob(?:e|es|ed|ing)\b|\binvestigat"),
    ("금리 인상", r"금리[^,…]{0,6}인상", r"\brate hikes?\b|\braises? (?:interest )?rates?\b"),
    ("금리 인하", r"금리[^,…]{0,6}인하", r"\brate cuts?\b|\bcuts? (?:interest )?rates?\b"),
    ("ETF 순유출", r"ETF[^,…]{0,20}(?:순유출|유출)", r"\bETFs?\b.{0,30}\boutflows?\b"),
    ("ETF 순유입", r"ETF[^,…]{0,20}(?:순유입|유입)", r"\bETFs?\b.{0,30}\binflows?\b"),
    ("ETF 승인", r"ETF[^,…]{0,12}승인", r"\bETFs?\b.{0,20}\bapprov"),
    ("상장", r"(?<!비)상장(?!사|지수|\s*폐지|\s*기업)", r"\blist(?:s|ed|ing)\b"),
    ("인수", r"인수|합병", r"\bacquir|\bacquisition|\bmerger"),
    ("과세", r"과세|세금", r"\btax(?:es|ation)?\b"),
    ("규제", r"규제|법안|가이드라인", r"\bregulat|\bbill\b|\blegislation"),
    ("업그레이드", r"업그레이드|하드포크|메인넷", r"\bupgrades?\b|\bhard ?fork|\bmainnet"),
]
_RX = {"ko": [(lab, re.compile(ko, re.I)) for lab, ko, _ in _EVENTS],
       "en": [(lab, re.compile(en, re.I)) for lab, _, en in _EVENTS]}

# 사건이 아니라 전망·결산·부인·질문인 제목
_SKIP_KO = re.compile(r"전망|예측|예상|가능성|무산|거절|부인|결산|돌아보|역대|총정리|10가지|시나리오|\?"
                      r"|^\[(?:시세|코인 예측|AI 예측|금리)")
_SKIP_EN = re.compile(r"\bpredict|\bforecast|\bprice analysis\b|\boutlook\b|\bcould\b|\bmay\b|\bmight\b|\bbiggest\b"
                      r"|\bbest\b|\bworst\b|\btop \d|\bdenies\b|\bwhat happened\b|\?", re.I)

# 시장과 무관한 기사(로봇·자동차 등)를 막는 관문 — 묶음의 제목 중 하나에는 이 말이 있어야 한다.
_MARKET = re.compile(
    r"비트코인|이더리움|리플|솔라나|코인|토큰|암호화폐|가상자산|디지털\s*자산|블록체인|거래소|스테이블|디파이"
    r"|지갑|업비트|빗썸|바이낸스|연준|FOMC|ETF|BTC|ETH|XRP|SOL|USDT|USDC|SEC|CFTC|예측\s*시장"
    r"|crypto|bitcoin|ethereum|token|blockchain|defi|stablecoin|onchain|wallet|\bfed\b", re.I)

_TOKEN = re.compile(r"[가-힣A-Za-z0-9]+")
_JOSA = ("에서는", "으로", "에서", "에게", "에도", "부터", "까지", "은", "는", "이", "가", "을", "를", "의",
         "에", "로", "와", "과", "도", "서", "만")
# 주어가 될 수 없는 일반 단어
_GENERIC = frozenset("""
프로토콜 서비스 암호화폐 가상자산 디지털 디지털자산 자산 이용자 사용자 투자자 시장 거래 거래소 달러 피해 의혹 추정
사건 관련 여파 발생 규모 자금 전면 중단 정지 안전 지갑 공격 공개 발표 추진 시행 의무화 의무 정보 보고 보고서 신규
주요 최대 최고 최근 오늘 내년 올해 작년 지난해 새해 연말 연초 하루 이번 시작 종료 대한 대해 위해 통해 따른 따라
가격 상승 하락 급등 급락 만달러 억달러 조달러 만원 억원 비용 계획 결정 요구 질문 명령 사상 처음 이상 이하 연속
해킹 해커 탈취 상장 상장폐지 폐지 파산 압류 몰수 소송 제소 기소 항소 제재 벌금 과징금 조사 수사 금리 인상 인하
순유입 순유출 유입 유출 승인 인수 합병 과세 세금 규제 법안 가이드라인 업그레이드 하드포크 메인넷 코인 토큰 블록체인
네트워크 플랫폼 회사 기업 정부 당국 금융 은행 은행권 법원 미국 한국 세계 글로벌 현지 기관 개인 단독 속보 종합
스테이블코인 출금 입금 체인 생태계 프로젝트 개발자 연구원 창립자 상원 의원 상원의원 대통령 위원 관계자 직전 이후
the and for with after amid from over into its his her who what how why when will has have been are was says say said
crypto cryptocurrency token tokens coin coins exchange exchanges wallet wallets service services protocol protocols
platform network blockchain chain defi digital asset assets user users trader traders investor investors market markets
funds fund money million billion suspected new first more than about ahead against under report reports year years day
days week month january february march april june july august september october november december company firm firms
group bank banks court judge law rules rule plan plans deal data price stock stocks stablecoin stablecoins security
senator sen president ceo chief founder foundation developer developers researcher researchers state states federal
government agency global international just latest major full all not out off onto that this their they announces
announced launches launched files filed wins gets sees takes effect crosschain linked record despite still another
hack hacks hacked hacker hackers exploit etf etfs rate rates fed's interest tax taxes
us u.s usa american korea korean
""".split())
# 표기가 소리로 안 맞는 주요 이름 (영어 소문자 → 한글)
_ALIAS = {"bitcoin": "비트코인", "btc": "비트코인", "ethereum": "이더리움", "eth": "이더리움", "xrp": "리플",
          "ripple": "리플", "fed": "연준", "fomc": "연준", "sol": "솔라나", "bithumb": "빗썸", "upbit": "업비트",
          "north": "북한", "binance": "바이낸스", "bitget": "비트겟", "bybit": "바이비트",
          "polymarket": "폴리마켓", "tether": "테더", "circle": "서클", "solana": "솔라나", "iran": "이란", "iranian": "이란", "china": "중국", "chinese": "중국", "japan": "일본",
          "hong": "홍콩", "trump": "트럼프", "coinbase": "코인베이스", "microstrategy": "스트래티지",
          "strategy": "스트래티지", "zcash": "지캐시", "zec": "지캐시", "doge": "도지코인", "dogecoin": "도지코인"}
_ALIAS_KO = {"BTC": "비트코인", "ETH": "이더리움", "XRP": "리플", "SOL": "솔라나", "엑스알피": "리플"}
_NUMERIC = re.compile(r"^\d")


def _event(title: str, lang: str) -> Optional[str]:
    lang = lang if lang in _RX else "en"
    if not title or (_SKIP_KO if lang == "ko" else _SKIP_EN).search(title):
        return None
    for lab, rx in _RX[lang]:
        if rx.search(title):
            return lab
    return None


def _tokens(title: str) -> list:
    return [t for t in _TOKEN.findall(title) if not _NUMERIC.match(t)]


def _strip(tok: str) -> str:
    for j in _JOSA:
        if tok.endswith(j) and len(tok) - len(j) >= 2:
            return tok[:-len(j)]
    return tok


_CHO = "k k n t t l m p p s s - c c c k t p h".split()
_JONG = "- k k k n n n t l k m p l t p l m p p s s - c c k t p -".split()
_EN_SOUND = [("ch", "c"), ("sh", "s"), ("ph", "p"), ("th", "t"), ("ck", "k"), ("qu", "k"), ("x", "ks")]
_EN_CONS = {"b": "p", "c": "k", "d": "t", "f": "p", "g": "k", "j": "c", "k": "k", "l": "l", "m": "m", "n": "n",
            "p": "p", "q": "k", "r": "l", "s": "s", "t": "t", "v": "p", "z": "c"}


@lru_cache(maxsize=4096)
def _sound(word: str) -> str:
    """자음 뼈대. 릴레이 → 'll', Relay → 'll', 폴리마켓 → 'plmkt', Polymarket → 'plmlkt'."""
    w = word.lower()
    out = []
    if re.search(r"[가-힣]", w):
        for ch in w:
            k = ord(ch) - 0xAC00
            if 0 <= k < 11172:
                out += [_CHO[k // 588], "-", _JONG[k % 28]]
    else:
        for a, b in _EN_SOUND:
            w = w.replace(a, b)
        out = [_EN_CONS.get(ch, "-") for ch in w]
    return re.sub(r"(.)\1+", r"\1", "".join(out).replace("-", " ")).replace(" ", "")


@lru_cache(maxsize=65536)
def _same(a: str, b: str) -> bool:
    """두 낱말이 같은 이름인가(한글 조사 허용, 한글↔영어는 별칭·소리)."""
    x, y = a.lower(), b.lower()
    if x == y or (y.startswith(x) and y[len(x):] in _JOSA) or (x.startswith(y) and x[len(y):] in _JOSA):
        return True         # "ETH" 와 "ETH로" 처럼 영문에 조사가 붙은 경우 포함
    ko_a, ko_b = bool(re.search(r"[가-힣]", a)), bool(re.search(r"[가-힣]", b))
    if ko_a == ko_b:
        return False
    ko, en = (a, y) if ko_a else (b, x)
    if en in _ALIAS:
        return _strip(ko) == _ALIAS[en] or ko == _ALIAS[en]
    if len(en) < 4:
        return False
    e = _sound(en)
    for k in {ko, _strip(ko)}:
        s = _sound(k)
        # 짧은 뼈대는 우연히 겹치기 쉬워 글자 수까지 비슷할 때만 인정한다.
        if s == e and (len(e) >= 3 or (len(e) == 2 and abs(len(en) / 2 - len(k)) <= 1)):
            return True
        if min(len(s), len(e)) >= 4 and SequenceMatcher(None, s, e).ratio() >= 0.85:
            return True
    return False


def _covers(name: str, toks: list) -> bool:
    return any(_same(name, t) for t in toks)


def _is_name(tok: str) -> bool:
    low = tok.lower()
    if low in _GENERIC or _strip(low) in _GENERIC:
        return False
    if re.search(r"[가-힣]", tok):
        return len(tok) >= 2
    # 영어는 대문자로 시작하는 3글자 이상만(이름), 사건 단어 자체는 제외
    return len(tok) >= 3 and tok[0].isupper() and not any(rx.search(tok) for _, rx in _RX["en"])


def rank(items: list, now: float, window_hours: float = 24.0, min_outlets: int = 3) -> list:
    """items: [{title, lang, outlet, url, published_at}] → [{label, outlets, url, at}] 매체 수 순."""
    rows = []
    for it in items:
        ts = it.get("published_at")
        if not isinstance(ts, (int, float)) or not ts or not -3600 <= now - ts <= window_hours * 3600:
            continue        # 시각을 모르면 '최근'이라고 말할 수 없다
        title = it.get("title") or ""
        ev = _event(title, it.get("lang") or "ko")
        if ev:
            rows.append({"ev": ev, "toks": _tokens(title), "title": title, "ts": ts,
                         "outlet": it["outlet"], "url": it.get("url") or ""})
    out = []
    for ev in {r["ev"] for r in rows}:
        pool = [r for r in rows if r["ev"] == ev]
        while pool:
            names = {c for r in pool for t in r["toks"] for c in (t, _strip(t)) if _is_name(c)}
            best = None
            for n in names:
                hit = [r for r in pool if _covers(n, r["toks"])]
                if not hit:
                    continue
                # 같은 매체 수면 제목 앞쪽에 나오는 말(주어일 가능성), 그다음 긴 말
                pos = sum(next((i for i, t in enumerate(r["toks"]) if _covers(n, [t])), 9)
                          for r in hit) / len(hit)
                ko = bool(re.search(r"[가-힣]", n))      # 표시는 한글 이름 우선
                key = (len({r["outlet"] for r in hit}), ko, -pos, len(n), n)
                if best is None or key > best[0]:
                    best = (key, n, hit)
            if best is None or best[0][0] < min_outlets:
                break
            _, name, hit = best
            if any(_MARKET.search(r["title"]) for r in hit):
                newest = max(hit, key=lambda r: r["ts"])
                name = _ALIAS_KO.get(name.upper()) or _ALIAS.get(name.lower()) or name
                out.append({"label": f"{name} {ev}", "outlets": best[0][0],
                            "url": newest["url"], "at": newest["ts"]})
            pool = [r for r in pool if r not in hit]
    out.sort(key=lambda x: (-x["outlets"], -x["at"]))
    return out


def collect(timeout: float, now: float, fetch=None) -> list:
    """피드 수집 → 순위. 네트워크 실패한 피드는 건너뛴다."""
    from collector import rss_source
    if fetch is None:
        fetch = rss_source.fetch_items
    feeds = settings.get("news_rank_feeds") or []
    window = float(settings.get("news_rank_window_hours"))

    def _one(feed):
        outlet, lang, url = feed
        try:
            return [(outlet, lang, it) for it in fetch(outlet, url, timeout, max_age_hours=window,
                                                      max_items=60)]
        except Exception as e:  # noqa: BLE001 - 피드 1개 격리
            logger.warning("[뉴스순위] %s 실패(무시): %s", outlet, e)
            return []

    with ThreadPoolExecutor(max_workers=6) as ex:
        got = [x for part in ex.map(_one, feeds) for x in part]
    items = [{"outlet": outlet, "lang": lang, "title": it.get("title") or "", "url": it.get("url"),
              "published_at": it.get("published_at")} for outlet, lang, it in got]
    top = rank(items, now, window, int(settings.get("news_rank_min_outlets")))
    logger.info("[뉴스순위] 피드 %d곳 · 기사 %d건 → 상위 %s", len({o for o, _l, _i in got}), len(got),
                [(t["label"], t["outlets"]) for t in top[:3]])
    return top


def refresh(conn, timeout: float, now: float = None) -> int:
    """수집 회차에서 1회 호출 — 결과를 meta 에 저장. 반환 저장 건수."""
    if not settings.get("news_rank_enabled"):
        return 0
    from storage import db
    now = now if now is not None else time.time()
    top = collect(timeout, now)[:5]
    db.set_meta(conn, META_KEY, json.dumps({"at": now, "items": top}, ensure_ascii=False))
    return len(top)


def top_news(conn, now: float) -> Optional[dict]:
    """알림에 실을 1건. 저장이 오래됐거나(수집 정지) 없으면 None."""
    if not settings.get("news_rank_enabled"):
        return None
    from storage import db
    try:
        d = json.loads(db.get_meta(conn, META_KEY) or "{}")
        if now - float(d.get("at") or 0) > float(settings.get("news_rank_fresh_hours")) * 3600:
            return None
        top = (d.get("items") or [None])[0]
        return top if isinstance(top, dict) else None
    except (ValueError, TypeError, AttributeError):
        return None
