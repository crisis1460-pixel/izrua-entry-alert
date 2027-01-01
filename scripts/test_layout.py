"""LAY — 모든 알림의 줄맞춤: 32칸 이내 · 같은 시작 열 · 고아 단어 0 (2027-01-01 대표 요청).

여러 길이의 입력으로 알림을 실제로 렌더해 전 줄을 검사한다. 새 메시지를 만들면 CASES 에 추가할 것."""
import itertools
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from monitor import announcements  # noqa: E402
from notify import commands, layout, telegram as tg  # noqa: E402
from notify import morning_brief as mb  # noqa: E402
from scripts import watchdog  # noqa: E402
from storage import db  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("✅ " if ok else "❌ ") + name + ("" if ok else f" — {detail}"))
    if not ok:
        fails.append(name)


def problems(text):
    """줄마다: 32칸 초과 · 내용 줄이 제목 글자 위치(INDENT)가 아닌 곳에서 시작. 머리줄(문단 첫 이모지 줄)은 0열."""
    out, rows = [], text.split("\n")
    seen_head, want = False, ""
    for ln in rows:
        if ln == tg._SEP or ln.startswith("🔗"):
            continue
        if layout.width(ln) > 32:
            out.append(f"폭 {layout.width(ln)}: {ln}")
        ind = len(ln) - len(ln.lstrip())
        if not seen_head:
            want = layout.body_indent(ln)
            if ind:
                out.append(f"제목 들여쓰기: {ln}")
        elif ln[:ind] != want:
            out.append(f"시작 {ind}열: {ln}")
        seen_head = True
    return out


URL = "https://x.com/a"
COINS = ("XRP", "ZAMA", "1000SATS", "VIRTUAL12X")
PRICES = (0.004771, 0.5123, 5.4, 31.28, 2071.4, 123456.0, 68_850_000.0, 168_850_000.0)
# 목표가 도달 알림은 대표 지시로 종전 양식을 유지한다 — 여기서 검사하지 않는다.
cases = []
for c, p in itertools.product(COINS, PRICES):
    cases += [
        tg.render_second_entry_reply(c, p, p * 0.99, URL),
        tg.render_stall_reply(c, 3.5 * 86400, p * 1.2, p, URL),
        tg.render_cancel_reply(c, "채널", URL),
        tg.render_volume_spike_alert(c, 128.4, 12345.6, 96.1, p, 10, 12, [URL], p, 1.2345),
        tg.render_oi_spike_alert(c, 9.999e8, 1.2e10, 1100.3, p, [URL], -0.1234),
    ]
cases += [
    tg.render_collect_silence_alert(24, 12.3), tg.render_collect_stale_alert(104.2, 8),
    tg.render_tv_block_alert("captcha"), tg.render_tv_block_alert(403),
    tg.render_outcome_chain_alert({"level_id": 12345, "reason": "prev_hash mismatch in row <x>"}),
    tg.render_price_check_gap_alert(291, 120), tg.render_price_check_gap_alert(291, 120, 287),
    tg.render_reverse_confirm_alert("a_long_author_name_12345", [{"week_kst": "2026-W53", "e_lb": -0.5, "neff_r": 7}] * 2),
    tg.render_reverse_release_alert("bob", []),
    announcements.render_risk_alert("투자유의 종목 지정 (업비트 시세 정보 기준)", ["ABC"], 2),
    announcements.render_risk_alert("[투자유의] 에이비씨(ABC), 디이에프(DEF) 거래지원 종료 안내 (1/23 15:00)",
                                    ["ABC", "DEF", "GHIJKL", "MNOPQR", "STUVW"], 0, 1234),
    watchdog.render_alert(52, time.time()), watchdog.render_alert(3000, time.time()),
]
from datetime import datetime, timezone  # noqa: E402
from notify import macro_alert  # noqa: E402
for tp in ("CPI", "NFP", "FOMC"):
    t = macro_alert.build_message({"type": tp, "label": macro_alert._LABEL[tp], "date": "2027-01-13"},
                                  datetime(2027, 1, 13, 13, 30, tzinfo=timezone.utc), 1799850000.0, [])
    wide = [x for x in t.split("\n") if x != tg._SEP and layout.width(x) > 32]
    sub = [x for x in t.split("\n") if x[:1].isspace()]
    check(f"LAY-0 경제지표 예고 {tp}", not wide and sub and all(x.startswith("  ") and x[2] != " " for x in sub), t)
bad = [(t.split("\n")[1][:40], x) for t in cases for x in problems(t)]
check(f"LAY-1 알림 {len(cases)}통: 32칸 이내·내용 줄은 제목 글자 위치", not bad, bad[:5])

# 문장을 나눈 줄에 단어 하나만 남지 않는다
S = ["cron-job.org 주 경로와 GitHub schedule 백업이 모두 실패했을 수 있습니다 - Actions 실행 이력을 확인하세요.",
     "만료할 대기 레벨은 없습니다(이미 터치·종결된 건만 보유).", "추적 중이던 레벨 3건을 즉시 만료 처리했습니다.",
     "투자유의 종목 지정 (업비트 시세 정보 기준)", "오래 반복되면 TV_COOKIE 갱신(재로그인 쿠키 재등록)을 검토하세요."]
orph = [r for s in S for r in layout.wrap(s)[1:] if len(r.split()) < 2]
check("LAY-2 나뉜 줄에 고아 단어 없음", not orph, orph)
check("LAY-3 나눠도 글자를 잃지 않음",
      all(" ".join(x.strip() for x in layout.wrap(s)) == s for s in S))
check("LAY-4 32칸보다 긴 한 덩어리도 넘치지 않음", all(layout.width(x) <= 32 for x in layout.wrap("가" * 50 + " b")))

_ent = layout.wrap("&lt;" * 40 + "&amp;" * 10)
check("LAY-4b 특수문자 표기를 중간에서 자르지 않음",
      all(not __import__("re").sub(r"&(?:lt|amp);", "", r.strip()) for r in _ent), _ent)
check("LAY-4c 시세 정보 기준 유의 경보에는 원문 링크 없음(공지 번호가 있을 때만)",
      "공지 원문" not in announcements.render_risk_alert("t", ["A"], 1, "warn20270101")
      and "공지 원문" in announcements.render_risk_alert("t", ["A"], 1, 1234))

# 명령 답장 전부 (임시 메모리 DB)
import tempfile  # noqa: E402
path = os.path.join(tempfile.mkdtemp(), "t.db")
db.init_db(path)
with db.connect(path) as conn:
    now = time.time()
    outs = {}
    db.set_meta(conn, "tv_blocked_until", str(now + 3600))
    db.set_meta(conn, "tg_blocked_until", str(now + 3600))
    db.set_meta(conn, "last_collect_at", str(now - 23 * 3600))
    db.set_meta(conn, "last_collect_fail_at", str(now - 40 * 86400))
    for name, arg in [("help", ""), ("nope_long_command_name", ""), ("watch", ""), ("health", ""),
                      ("mute", ""), ("mute", "1000SATS"), ("mute", "1000SATS"), ("mute", "한글"), ("mute", "SOL"),
                      ("mute", "VIRTUAL12X"), ("mute", ""), ("unmute", ""), ("unmute", "VIRTUAL12X"),
                      ("unmute", "VIRTUAL12X"), ("quiet", ""), ("quiet", "23-8"), ("quiet", ""), ("quiet", "x"),
                      ("health", ""), ("quiet", "끔")]:
        outs[f"{name} {arg} {len(outs)}"] = commands._reply_for(conn, now, name, arg, lambda m, t: {})
    bad = [(k, x) for k, t in outs.items() for x in problems(t)]
    check(f"LAY-5 명령 답장 {len(outs)}통 줄맞춤", not bad, bad[:5])
    fake = [{"coin_symbol": c, "ticker": f"KRW-{c}", "entry_usd": p / 1400, "grade": "A"}
            for c, p in zip(COINS * 2, PRICES)]
    real = db.get_active_levels
    db.get_active_levels = lambda conn, direction=None: fake
    try:
        t1 = commands._reply_for(conn, now, "watch", "",
                                 lambda m, t: {**{f"KRW-{c}": p * 1.13 for c, p in zip(COINS * 2, PRICES)},
                                               "KRW-USDT": 1400})
        t2 = commands._reply_for(conn, now, "watch", "", lambda m, t: {})
    finally:
        db.get_active_levels = real
    bad = problems(t1) + problems(t2)
    check("LAY-6 /대기 목록 줄맞춤", not bad, bad[:5])

for head, n in itertools.product(("<b>강세 코인</b> (24시간)", "🆕 업비트 신규 상장"), range(1, 8)):
    ind = layout.body_indent(head)
    rows = mb._pack_line(head, ["META2 +15%", "RITUAL +12%", "FLUID +11%", "ATH +11%",
                                              "ON +9%", "XRP +8%", "VIRTUAL +7%"][:n])
    ok = all(layout.width(r) <= 32 for r in rows) and all(r.startswith(ind) and not r[len(ind)].isspace() for r in rows[1:])
    ok = ok and (len(rows) <= 2 or " · " in rows[-1] or " · " not in rows[-2][rows[-2].find("·") + 1:])
    check(f"LAY-7.{n} 브리핑 '{head[:6]}' {n}개", ok, rows)

print(f"\n{'실패 ' + str(len(fails)) + '건' if fails else '전부 통과'}")
sys.exit(1 if fails else 0)
