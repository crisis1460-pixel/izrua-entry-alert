# 수집처 확대(2027-01-01) 테스트 — 전체 글 피드·언어판 라벨·텔레그램 라벨/후기·팔로워 하한.
# 네트워크 없음: tradingview._get 과 상세 조회를 가짜로 바꿔 돌린다.
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from collector import telegram_source, tradingview
from collector.extractor import parse_setup
from collector.locale_terms import to_english_labels
from config import settings
from storage import db

ok = True


def check(name, cond):
    global ok
    print(("✅" if cond else "❌"), name)
    ok = ok and bool(cond)


NOW = time.time()


def _item(short, exch="BINANCE", typ="spot", direction=1, desc="x" * 100, user="alice",
          name="Idea", host="www", **extra):
    it = {"name": name, "description": desc, "user": {"username": user},
          "symbol": {"short_name": short, "exchange": exch, "type": typ, "direction": direction,
                     "base_currency_logo_id": "crypto/XTVC" + short[:3]},
          "chart_url": f"https://{host}.tradingview.com/chart/{short}/abc{short}{user}/",
          "date_timestamp": NOW - 600}
    it.update(extra)
    return it


# ── SRC-1: 전체 글 피드 파싱 ──
PAGES = {
    1: {"results": [_item("BTCUSDT"), _item("ZECUSDT.P", exch="OKX", typ="swap"),
                    _item("1000PEPEUSDT.P", typ="swap"), _item("BTC.D", exch="CRYPTOCAP", typ="index"),
                    _item("SOLUSDT", is_script=True), _item("ETHUSD", is_education=True),
                    _item("ADAUSDT", direction=2)], "next": "p2"},
    2: {"results": [_item("LINKUSDT", user="bob")], "next": None},
}
_calls = []


def _fake_get(url, timeout, max_retry=3):
    _calls.append(url)
    page = 2 if "page=2" in url else 1
    return json.dumps(PAGES[page]), False, False


_orig_get, _orig_sleep = tradingview._get, tradingview.time.sleep
tradingview._get = _fake_get
tradingview.time.sleep = lambda s: None
ideas, blocked = tradingview.fetch_market_feed(5, "en", 2, 0)
syms = [i["symbol"] for i in ideas]
check("SRC-1a 피드: 선물(.P)·배수 접두사(1000PEPE)도 코인 기호로 풀린다",
      syms == ["BTC", "ZEC", "PEPE", "ADA", "LINK"] and not blocked)
check("SRC-1b 피드: 지수(BTC.D)·스크립트·교육 글은 제외", "SOL" not in syms and "ETH" not in syms)
check("SRC-1c 피드: 2페이지까지 조회하고 next 가 없으면 멈춘다",
      len(_calls) == 2 and "page=2" in _calls[1] and "market=crypto" in _calls[0])
check("SRC-1d 피드: 방향 태그·작성자·언어가 실린다",
      ideas[3]["direction"] == "short" and ideas[4]["author"] == "bob" and ideas[0]["locale"] == "en")
_calls.clear()
ideas_tr, _ = tradingview.fetch_market_feed(5, "tr", 1, 0)
check("SRC-1e 언어판은 해당 호스트로 1페이지만", len(_calls) == 1 and _calls[0].startswith("https://tr.tradingview.com/"))
check("SRC-1f 모르는 언어는 요청 없이 빈 결과", tradingview.fetch_market_feed(5, "xx", 1, 0) == ([], False))
tradingview._get = lambda url, timeout, max_retry=3: (None, True, False)
check("SRC-1g 차단 신호면 blocked=True 로 돌려준다", tradingview.fetch_market_feed(5, "en", 2, 0) == ([], True))

# ── SRC-2: 잘린 본문 상세 보강(피드 경로) ──
tradingview.reset_detail_budget()
tradingview.set_detail_skip_urls(set())
tradingview.pop_detail_visited()
cap = int(settings.get("tv_list_desc_cap"))
feed = [dict(symbol="BTC", title="t", description="y" * cap, author="a", url=f"https://www.tradingview.com/chart/X/{k}/",
             published_at=NOW - 60, direction="long", age_minutes=1) for k in range(3)]
_detail_calls = []


def _fake_detail(url, timeout):
    _detail_calls.append(url)
    return {"description": "Entry: 100\nTarget: 120\n" + "z" * 700}, False


_orig_detail = tradingview._fetch_detail
tradingview._fetch_detail = _fake_detail
out = tradingview.finish_feed_ideas(feed, 5, 168, 2)
full = [i for i in out if not i.get("truncated")]
check("SRC-2a 피드 상세: 예산(2)만큼만 열고 나머지는 잘림 표시",
      len(_detail_calls) == 2 and len(full) == 2 and sum(1 for i in out if i.get("truncated")) == 1)
check("SRC-2b 피드 상세: 연 URL 이 기록된다", len(tradingview.pop_detail_visited()) == 2)
tradingview._fetch_detail = _orig_detail
tradingview._get, tradingview.time.sleep = _orig_get, _orig_sleep

# ── SRC-3: 언어판 라벨 ──
t = to_english_labels("LONG BNT/USDT\nGiriş: 0,1895\nHedef 1: 0,1960\nZarar kes: 0,1800\nfiyat 95,500")
check("SRC-3a 터키어 라벨·소수점 쉼표", "entry: 0.1895" in t and "target 1: 0.1960" in t and "stop loss: 0.1800" in t)
check("SRC-3a2 0 으로 시작하는 세 자리 소수(0,125)·나열(0,19, 0,21)·문장 끝도 소수로",
      to_english_labels("Hedef: 0,125") == "target: 0.125"
      and to_english_labels("0,19, 0,21 ve 0,23.") == "0.19, 0.21 ve 0.23."
      and to_english_labels("1,234,567") == "1,234,567")
check("SRC-3b 천 단위 쉼표는 그대로", "95,500" in t)
s3 = parse_setup(t, current_price=0.19)
check("SRC-3c 터키어 글에서 진입가·목표가 추출", s3 and abs(s3["entry"] - 0.1895) < 1e-9 and s3.get("tp"))
r = to_english_labels("Вход: 2.45\nЦели: 2.8, 3.1\nСтоп: 2.3")
s3r = parse_setup(r, current_price=2.5)
check("SRC-3d 러시아어 글에서 진입가·목표가·손절 추출",
      s3r and abs(s3r["entry"] - 2.45) < 1e-9 and s3r.get("tp") and abs((s3r.get("sl") or 0) - 2.3) < 1e-9)
check("SRC-3e 영어 글은 바뀌지 않는다", to_english_labels("Entry: 1.25 Target: 1.40") == "Entry: 1.25 Target: 1.40")

# ── SRC-4: 텔레그램 라벨 대시·후기 글 ──
card = ("VTHO Long\nLev - 3/5x\n💠 Entry 1 - 0.000369 (50%)\n💠 Entry 2 - 0.000350 (50%)\n"
        "🎯 Targets - 0.000388 - 0.000406 - 0.000425\n⛔️ Stoploss - 0.000330")
n4 = telegram_source.normalize_signal_text(card)
s4 = parse_setup(n4, current_price=0.00037)
check("SRC-4a 'Entry 1 - 0.000369' 를 범위로 읽지 않는다",
      s4 and abs(s4["entry"] - 0.000369) < 1e-7 and s4.get("tp") and s4["tp"] > s4["entry"])
plain = "#ZETA BUY FROM 0.02276 Only 50% and remaining 50% From 0.02175\nSL 0.02075\nTARGET 0.02401"
check("SRC-4b 대시 없는 카드는 그대로", telegram_source.normalize_signal_text(plain) == plain)
check("SRC-4c 값 사이 범위 대시는 보존", telegram_source.normalize_signal_text("Entry: 0.0232-0.0258") == "Entry: 0.0232-0.0258")
for txt in ("#STRK 4H Update ✅\nTP1 ($0.0543-$0.0556) hit for a solid +25% move from our $0.0460-$0.0485 buy zone",
            "VTHO Long Smashed TP1 ✅", "#KMNO TARGET DONE 🤑", "#ETH 4H Update ✅\nOur Dec 19 pullback call worked out clean."):
    check(f"SRC-4d 후기 글 판별: {txt[:24]}", telegram_source.looks_like_result(txt))
for txt in (plain, card, "#PHA Bullish bias\n📥 Entry: $0.0232-$0.0258\n🎯 Targets: $0.0272 → $0.0289",
            "ETH LONG\nEntry: 1500\nTargets: 1600, 1700\nStop Loss: 1450"):
    check(f"SRC-4e 신호 글은 후기가 아니다: {txt[:20]}", not telegram_source.looks_like_result(txt))

for txt in ("BTC long entry 100 take profit 120 stop 95", "ETH Long Signal ✅\nEntry: 1500\nTarget: 1600",
            "SOL LONG | Take Profits: 70, 80\nEntry 60"):
    check(f"SRC-4f 목표가 라벨·✅ 가 있는 신호를 후기로 버리지 않는다: {txt[:22]!r}",
          not telegram_source.looks_like_result(txt))
check("SRC-4g 진입가 없는 ✅ 글은 여전히 후기", telegram_source.looks_like_result("VTHO TP1 ✅"))

# ── SRC-5: 사후 게시(신호 뒤 30분 안에 달성 글) 거르기 + 팔로워 하한 ──
import run_collect  # noqa: E402

posts = [
    {"title": "VTHO Long", "description": card, "url": "u1", "published_at": NOW - 3600},
    {"title": "VTHO Long Smashed TP1 ✅", "description": "", "url": "u2", "published_at": NOW - 3600 + 60},
    {"title": "MINA", "description": "#MINA BUY FROM 0.04585\nSL 0.03553\nTARGET 0.05574", "url": "u3",
     "published_at": NOW - 7200},
    {"title": "#MINA TARGET DONE", "description": "", "url": "u4", "published_at": NOW - 7200 + 86400},
]
hyped = run_collect._tg_hyped_urls(posts, ["VTHO", "MINA"])
check("SRC-5a 1분 뒤 달성 글이 붙은 신호만 거른다(하루 뒤 달성은 정상)", hyped == {"u1"})

TEST_DB = "cache/_test_sources.db"
os.makedirs("cache", exist_ok=True)
if os.path.exists(TEST_DB):
    os.remove(TEST_DB)
db.init_db(TEST_DB)
coin = {"symbol": "ETH", "ticker": "KRW-ETH", "price_usd": 1600.0, "rank": 2, "tier_icon": "🥇"}
idea = {"title": "ETH long", "description": "Entry: 1500\nTarget: 1800\nStop: 1400", "author": "tiny",
        "url": "https://www.tradingview.com/chart/ETH/zz1/", "age_minutes": 5, "direction": "long"}
_keep = settings.SETTINGS.get("collect_min_followers")
with db.connect(TEST_DB) as conn:
    sk = {}
    settings.SETTINGS["collect_min_followers"] = 30
    r1 = run_collect._ingest_idea(conn, coin, dict(idea, author_followers=12), {}, 5,
                                  lookup_followers=False, skip_counts=sk)
    check("SRC-5b 팔로워 12명 글은 저장하지 않는다", r1 == (True, False) and sk.get("low_follower") == 1)
    r2 = run_collect._ingest_idea(conn, coin, dict(idea, author_followers=30, url=idea["url"] + "b"), {}, 5,
                                  lookup_followers=False, skip_counts=sk)
    check("SRC-5c 팔로워 30명은 저장", r2 == (True, True))
    r3 = run_collect._ingest_idea(conn, coin, dict(idea, author="unknown", url=idea["url"] + "c"), {}, 5,
                                  lookup_followers=False, skip_counts=sk)
    check("SRC-5d 팔로워를 모르면 통과", r3 == (True, True))
    r4 = run_collect._ingest_idea(conn, coin, dict(idea, author="chan", author_followers=3, url="https://t.me/x/1"),
                                  {}, 5, source="telegram", lookup_followers=False, skip_counts=sk)
    check("SRC-5e 텔레그램 글에는 하한을 적용하지 않는다", r4 == (True, True))
    settings.SETTINGS["collect_min_followers"] = 0
    r5 = run_collect._ingest_idea(conn, coin, dict(idea, author_followers=1, url=idea["url"] + "d"), {}, 5,
                                  lookup_followers=False, skip_counts=sk)
    check("SRC-5f 하한 0 이면 끔", r5 == (True, True))
settings.SETTINGS["collect_min_followers"] = _keep
os.remove(TEST_DB)

check("SRC-6 설정: 피드 켜짐·채널 7곳·하한 30",
      settings.get("tv_feed_enabled") and len(settings.get("telegram_source_channels")) == 7
      and settings.get("collect_min_followers") == 30)

sys.exit(0 if ok else 1)
