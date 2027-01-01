# 알림 양식 v4 (2027-01-01) + 시장 주요 뉴스 순위 테스트. 네트워크 없음.
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from collector import news_rank
from config import settings
from notify import telegram as tg
from storage import db

ok = True


def check(name, cond):
    global ok
    print(("✅" if cond else "❌"), name)
    ok = ok and bool(cond)


NOW = time.time()
REP = {"coin_symbol": "AAVE", "entry_usd": 95.0, "tp_usd": 139.0, "grade": "C", "score": 50,
       "author": "AnhbaCong_", "author_followers": 588, "source": "tradingview", "mcap_rank": 53,
       "mcap_tier_icon": "🥉", "post_url": "https://www.tradingview.com/x", "post_age_minutes": 1500,
       "collected_at": NOW, "author_tp1": {"closed": 3, "reached": 1, "seen": 7}}
NEWS = {"label": "릴레이 해킹", "outlets": 8, "url": "https://ex.com/a?x=1&y=2"}


def render(rep=None, items=None, adx=15.0, **kw):
    r = dict(REP, **(rep or {}))
    it = {"touch_at": 1798730460.0, "ma200_above": 0, "top_news": NEWS, "rvol_d20": 1.2,
          "low30_pct": 31.0, "alt_breadth": 37.0, "social": {"bull_ratio": 0.1, "n": 20}}
    it.update(items or {})
    return tg.render_alert("touch", "AAVE", [r], 128400, 1351, rep=r, week52=(400000, 100000, 52),
                           sentiment={"btc_dominance": 54.8, "fear_greed": 19}, volume_rank=105,
                           supply=("주의", "매도 우위"), position=("중립", "하락세·RSI51"),
                           adx14=adx, items=it, **kw)


L = render().split("\n")
print("\n".join(L))
check("V4-1 작성자 두 줄: 팔로워는 이름 옆, 봇 기록은 건수",
      "✍️ @AnhbaCong_ · 팔로워 588" in L and "📒 봇 기록: 3건 중 1건 목표 도달" in L)
check("V4-2 현재가 줄에 터치 시각", any(x.startswith("  현재: ") and x.endswith(" 터치") for x in L))
check("V4-3 52주는 한 줄", "📍 52주 위치 9% · 고가 -68%" in L and "52주" not in L)
check("V4-4 200일선·약한 추세는 값만(판정 없음)", "📈 200일선: 아래" in L and "〰️ 추세: 약함 (ADX 15)" in L)
check("V4-5 소셜·비트 점유율 줄 없음", not any("소셜" in x or "비트 점유율" in x for x in L))
check("V4-6 뉴스 줄(링크 포함, & 이스케이프)",
      '📰 <a href="https://ex.com/a?x=1&amp;y=2">릴레이 해킹</a> · 8곳' in L)
check("V4-7 종전 양식보다 길지 않다(23줄 이하)", len(L) <= 23)
check("V4-8 모든 줄 32칸 이내(구분선 제외)", all(tg._line_width(x) <= 32 for x in L if x != tg._SEP))
check("V4-9 강한 추세 표기는 종전대로", "〰️ 추세: 강함 (ADX 30)" in render(adx=30.0).split("\n"))
settings.SETTINGS["alert_format_v4"] = False
old = render().split("\n")
settings.SETTINGS["alert_format_v4"] = True
check("V4-10 스위치를 끄면 종전 양식", "52주" in old and any("비트 점유율" in x for x in old)
      and not any("봇 기록" in x for x in old) and len(old) > len(L))

low = lambda v: tg.format_low30(v).rsplit(" · ", 1)[1]
check("V4-11 30일 저점: +5% 미만만 주의", [low(v) for v in (-3, 4, 5, 14, 15, 80)] == ["주의", "주의"] + ["관망"] * 4)

none = render(items={"top_news": None, "ma200_above": None, "touch_at": None}, adx=None).split("\n")
check("V4-12 값이 없으면 줄·꼬리 생략", not any(k in x for x in none for k in ("📰", "200일선", "추세", "터치 ")
                                         ) and not any(x.startswith("  현재") and "터치" in x for x in none))
wide = render(rep={"author": "AVeryLongTradingViewUserName99", "author_followers": 1234567,
                   "author_tp1": {"closed": 160, "reached": 94, "seen": 300}},
              items={"top_news": dict(NEWS, label="아주아주긴이름의프로젝트 서비스 중단")}).split("\n")
check("V4-13 긴 이름·세 자리 건수도 32칸 이내, 넘치는 뉴스는 생략",
      all(tg._line_width(x) <= 32 for x in wide if x != tg._SEP) and not any("📰" in x for x in wide)
      and "📒 봇 기록: 160건 중 94건 도달" in wide)
b = lambda **k: tg._author_block_v4(dict({"author": "a"}, **k))[1]
check("V4-14 기록이 없을 때: 처음 수집 / 아직 결과 없음 / 워쳐 적중률",
      b(author_tp1={"closed": 0, "seen": 1}) == "📒 봇 기록: 처음 수집"
      and b(author_tp1={"closed": 0, "seen": 4}) == "📒 봇 기록: 아직 결과 없음"
      and b(author_hit_rate=.69, author_hit_count=16) == "📊 워쳐 적중률: 69% (16건)"
      and b(author_hit_rate=1.0, author_hit_count=2) == "📒 봇 기록: 처음 수집")
check("V4-15 위험한 이름·링크는 이스케이프/무시",
      "<b>" not in tg._author_block_v4({"author": "<b>x"})[0]
      and "href" not in tg._news_line(dict(NEWS, url="javascript:alert(1)")))

# ── 봇 기록 집계: 손절가 없는 글 포함, 손절 전에 1차 목표에 닿은 글도 도달 ──
P = "cache/_test_v4.db"
os.makedirs("cache", exist_ok=True)
if os.path.exists(P):
    os.remove(P)
db.init_db(P)
with db.connect(P) as c:
    for i, (oc, best, touched) in enumerate([("hit", 1, 1), ("miss", 1, 1), ("miss", None, 1),
                                             ("timeboxed_loss", None, 1), (None, None, 1), ("hit", 1, 0)]):
        c.execute("INSERT INTO levels (signal_key,coin_symbol,ticker,direction,entry_usd,author,collected_at,"
                  "status,outcome,best_tp_hit,touched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (f"k{i}", "ETH", "KRW-ETH", "long", 1.0, "zz", NOW - 9e5, "touched", oc, best,
                   NOW - 8e5 if touched else None))
    check("V4-16 봇 기록 = 확정 4건 중 2건 도달 (미확정·미터치 제외)",
          db.get_author_tp1_record(c, "zz") == {"closed": 4, "reached": 2, "seen": 6})
    check("V4-17 작성자 없음", db.get_author_tp1_record(c, None)["closed"] == 0)

    # ── 뉴스 순위 ──
    def n(title, outlet, lang="ko", h=1.0, **k):
        return dict({"title": title, "outlet": outlet, "lang": lang, "url": f"https://e/{outlet}",
                     "published_at": NOW - h * 3600}, **k)
    items = [n("릴레이 프로토콜, 해킹에 서비스 전면 중단", "블루밍비트"),
             n("릴레이 해커, 탈취 자금 6662 ETH로 전환", "코인리더스"),
             n("릴레이 해킹 여파로 거래 일시 중단", "코인리더스", h=.5),
             n("Relay Pauses Crosschain Service Amid Suspected Exploit", "Defiant", "en"),
             n("Binance Wallet and Relay Disagree on What Users Should Do After $10.9M Hack", "BIC", "en"),
             n("US Seizes Nearly $475M in Iran-Linked Crypto", "Defiant", "en"),
             n("美, 이란 연계 가상자산 4억7500만달러 압류", "블루밍비트"),
             n("이란 연계 코인 압류", "토큰포스트", h=3),
             n("비트코인 해킹 가능성 전망", "A"), n("비트코인 해킹 가능성 전망", "B"), n("비트코인 해킹 가능성 전망", "C"),
             n("테슬라 서비스 중단", "A"), n("테슬라 서비스 중단", "B"), n("테슬라 서비스 중단", "C"),
             n("업비트 코인 상장", "A", h=30), n("업비트 코인 상장", "B", h=30), n("업비트 코인 상장", "C", h=30),
             n("솔라나 코인 상장", "A", published_at=None)]
    top = news_rank.rank(items, NOW, 24, 3)
    print(top)
    check("V4-18 한글·영어 기사를 한 사건으로 묶고 매체 수로 센다(같은 매체 2건은 1곳)",
          top and top[0]["label"] == "릴레이 해킹" and top[0]["outlets"] == 4)
    check("V4-19 두 번째는 이란 압류 3곳", len(top) == 2 and (top[1]["label"], top[1]["outlets"]) == ("이란 압류", 3))
    check("V4-20 전망 기사·시장 무관·24시간 초과·시각 미상은 제외",
          not any(w in t["label"] for t in top for w in ("비트코인", "테슬라", "업비트", "솔라나")))
    check("V4-21 매체 수 미달이면 빈 결과", news_rank.rank(items[:2], NOW, 24, 3) == [])

    def fetch(name, url, timeout, max_age_hours=None, max_items=30):
        if name == "Decrypt":
            raise RuntimeError("down")
        return [{"title": "릴레이 코인 해킹", "url": "https://e/1", "published_at": NOW}] if "ko" in name or \
            name in ("TokenPost", "Blockmedia", "Bloomingbit") else []
    _o = news_rank.collect
    got = _o(5, NOW, fetch=fetch)
    check("V4-22 피드 1곳이 죽어도 나머지로 순위", got and got[0]["outlets"] == 3)
    news_rank.collect = lambda t, now: [NEWS]
    check("V4-23 저장 후 읽기", news_rank.refresh(c, 5, NOW) == 1 and news_rank.top_news(c, NOW)["label"] == "릴레이 해킹")
    check("V4-24 오래된 저장값은 싣지 않는다", news_rank.top_news(c, NOW + 10 * 3600) is None)
    news_rank.collect = _o
    db.set_meta(c, news_rank.META_KEY, "깨진 값")
    check("V4-25 저장값이 깨져도 예외 없음", news_rank.top_news(c, NOW) is None)
    db.set_meta(c, news_rank.META_KEY, json.dumps({"at": NOW, "items": ["문자열"]}))
    check("V4-26 항목 형식이 틀려도 None, 렌더도 안전",
          news_rank.top_news(c, NOW) is None and tg._news_line("문자열") is None)
    check("V4-27 언어·시각 값이 이상한 기사는 건너뛴다",
          news_rank.rank([n("릴레이 코인 해킹", "A", lang="fr"), n("릴레이 코인 해킹", "B", published_at="x"),
                          n(None, "C")], NOW, 24, 1) is not None)
try:
    os.remove(P)
except OSError:
    pass
sys.exit(0 if ok else 1)
