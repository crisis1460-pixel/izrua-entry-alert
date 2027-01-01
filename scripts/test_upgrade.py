# 2027-01-01 고도화(대표 "전체 개발") 테스트. 네트워크·실제 텔레그램 없음.
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from collector import telegram_source as ts
from config import settings
from monitor import announcements, price_check, upbit
from notify import morning_brief as mb
from notify import telegram as tg
from scripts import run_cycle
from storage import db

ok = True


def check(name, cond):
    global ok
    print(("✅" if cond else "❌"), name)
    ok = ok and bool(cond)


TEST_DB = "cache/_test_upgrade.db"
for suf in ("", "-wal", "-shm"):
    if os.path.exists(TEST_DB + suf):
        os.remove(TEST_DB + suf)
settings.SETTINGS["db_path"] = TEST_DB
settings.SETTINGS["touch_extra_record_enabled"] = False
db.init_db(TEST_DB)
NOW = 1_800_000_000.0
sent = []
tg.send = lambda text, urgency="high", reply_to_message_id=None: (
    sent.append((text, urgency, reply_to_message_id)) or 900 + len(sent))


def level(conn, sym, entry, url, author="chan", **kw):
    lv = dict(coin_symbol=sym, ticker=f"KRW-{sym}", direction="long", entry_usd=entry,
              sl_usd=entry * 0.9, tp_usd=entry * 1.1, rr=1.0, grade="B", score=60, author=author,
              author_followers=None, author_hit_rate=None, author_hit_count=None,
              author_whitelisted=False, mcap_rank=50, mcap_tier_icon="🥇", post_url=url,
              post_age_minutes=kw.pop("age_min", 10), collected_at=kw.pop("collected_at", NOW),
              source="telegram")
    lv.update(kw)
    lv["signal_key"] = db.make_signal_key(sym, entry, author, url, source="telegram")
    db.upsert_level(conn, lv)
    return conn.execute("SELECT id FROM levels WHERE signal_key=?", (lv["signal_key"],)).fetchone()[0]


# ── 만료: 일봉 이상 글은 30일 ───────────────────────────────────────────────
with db.connect(TEST_DB) as conn:
    a = level(conn, "EXA", 10, "u/a", collected_at=NOW - 8 * 86400, timeframe_hours=4)
    b = level(conn, "EXB", 10, "u/b", collected_at=NOW - 8 * 86400, timeframe_hours=24)
    c = level(conn, "EXC", 10, "u/c", collected_at=NOW - 31 * 86400, timeframe_hours=168)
    d = level(conn, "EXD", 10, "u/d", collected_at=NOW - 8 * 86400)          # 봉 단위 모름
    n = db.expire_old(conn, 7 * 86400, NOW, long_age_sec=30 * 86400, long_min_tf_hours=24)
    st = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM levels")}
check("UP-1 4시간봉 글은 7일 뒤 만료", st[a] == "expired")
check("UP-2 일봉 글은 8일째에도 감시 유지", st[b] == "watching")
check("UP-3 주봉 글도 30일이 지나면 만료", st[c] == "expired")
check("UP-4 봉 단위를 모르는 글은 종전대로 7일", st[d] == "expired" and n == 3)
with db.connect(TEST_DB) as conn:
    e = level(conn, "EXE", 10, "u/e", collected_at=NOW - 8 * 86400, timeframe_hours=24)
    db.expire_old(conn, 7 * 86400, NOW)
    check("UP-5 새 인자를 안 주면 종전 동작(전부 7일)",
          conn.execute("SELECT status FROM levels WHERE id=?", (e,)).fetchone()[0] == "expired")

# ── 2차 진입가 · 취소 글 인식 ───────────────────────────────────────────────
check("UP-6 분할 진입의 2차 진입가",
      ts.second_entry("#ZEC BUY FROM 1040 Only 30% and From 998 Remaining 70%") == 998.0
      and ts.second_entry("#KGEN BUY FROM 0.07839 Only 30% and from 0.07210 Remaining 70%") == 0.0721)
check("UP-7 분할이 아닌 글은 None",
      ts.second_entry("#SOL BUY FROM 82.5\nSL 79\nTARGET 90") is None and ts.second_entry("") is None)
check("UP-8 조기 종료 글 인식",
      ts.looks_like_cancel("Due to elevated volatility, we’re closing the $ADA setup early.")
      and ts.looks_like_cancel("We’re closing the $DASH setup to protect our capital.")
      and ts.looks_like_cancel("Signal cancelled, market changed"))
check("UP-9 손절·익절 후기·새 신호는 취소가 아니다",
      not ts.looks_like_cancel("#TAO SL GONE")
      and not ts.looks_like_cancel("closed the trade, target hit ✅")
      and not ts.looks_like_cancel("Entry: 10\nTarget: 12\nclosing the old setup"))

with db.connect(TEST_DB) as conn:
    old = level(conn, "CNA", 10, "t/1", author="chanA", collected_at=NOW - 3600, age_min=5)
    new = level(conn, "CNA", 11, "t/3", author="chanA", collected_at=NOW + 600, age_min=1)
    oth = level(conn, "CNA", 10, "t/9", author="chanB", collected_at=NOW - 3600, age_min=5)
    tch = level(conn, "CNA", 12, "t/0", author="chanA", collected_at=NOW - 7200, age_min=5)
    conn.execute("UPDATE levels SET status='touched', touched_at=?, touch_message_id=777 WHERE id=?",
                 (NOW - 3000, tch))
    n, mids = db.cancel_levels_by_author(conn, "CNA", "chanA", NOW, since_ts=NOW - 7 * 86400)
    st = {r["id"]: (r["status"], r["expired_reason"])
          for r in conn.execute("SELECT id, status, expired_reason FROM levels WHERE coin_symbol='CNA'")}
check("UP-10 취소 글보다 먼저 올린 대기 진입가만 만료",
      n == 1 and st[old] == ("expired", "author_cancelled"))
check("UP-11 취소 뒤 새 신호·다른 채널은 그대로", st[new][0] == "watching" and st[oth][0] == "watching")
check("UP-12 이미 알림 나간 건은 만료하지 않고 답글 대상으로", st[tch][0] == "touched" and mids == [777])

from scripts import run_collect
with db.connect(TEST_DB) as conn:
    old2 = level(conn, "CNB", 10, "t/21", author="chanA", collected_at=NOW - 3600, age_min=5)
    t2 = level(conn, "CNB", 12, "t/20", author="chanA", collected_at=NOW - 7200, age_min=5)
    conn.execute("UPDATE levels SET status='touched', touched_at=?, touch_message_id=778 WHERE id=?",
                 (NOW - 3000, t2))
    post = {"author": "chanA", "url": "https://t.me/chanA/30", "published_at": NOW}
    sent.clear()
    run_collect._handle_tg_cancel(conn, post, "CNB", "chanA")
    run_collect._handle_tg_cancel(conn, post, "CNB", "chanA")      # 같은 글을 다시 읽어도
check("UP-13 취소 답글은 글당 1회, 무음, 원 알림에 답글",
      len(sent) == 1 and sent[0][1] == "low" and sent[0][2] == 778 and "작성자 조기 종료" in sent[0][0])

# ── 2차 진입가 레벨 · 부모 알림 ─────────────────────────────────────────────
with db.connect(TEST_DB) as conn:
    p1 = level(conn, "SEA", 1040, "t/50")
    p2 = level(conn, "SEA", 998, "t/50")
    conn.execute("UPDATE levels SET entry_seq=2 WHERE id=?", (p2,))
    none_yet = db.get_parent_touch_message_id(conn, [p2])
    conn.execute("UPDATE levels SET touch_message_id=555 WHERE id=?", (p1,))
    got = db.get_parent_touch_message_id(conn, [p2])
    first = db.get_parent_touch_message_id(conn, [p1])
check("UP-14 1차 알림이 없으면 부모 없음(보통 알림으로)", none_yet is None)
check("UP-15 1차 알림이 나갔으면 그 메시지에 답글", got == 555 and first is None)

# ── 답글 장부 ────────────────────────────────────────────────────────────────
with db.connect(TEST_DB) as conn:
    c1 = db.followup_claim(conn, 555, "stall", NOW)
    c2 = db.followup_claim(conn, 555, "stall", NOW)
    c3 = db.followup_claim(conn, 555, "tp1", NOW)
    db.followup_release(conn, 555, "stall")
    c4 = db.followup_claim(conn, 555, "stall", NOW)
check("UP-16 같은 메시지·같은 종류 답글은 1회", c1 and not c2 and c3 and c4)

cfg = dict(settings.SETTINGS)
cfg.update(tp_alert_send_enabled=False, tp_reply_enabled=True)
sent.clear()
r1 = price_check._tp_dispatch("x", "high", cfg.get, reply_to=555)
r2 = price_check._tp_dispatch("x", "high", cfg.get, reply_to=None)
check("UP-17 목표 도달은 터치 알림의 무음 답글", r1 == (True, 1) and sent == [("x", "low", 555)])
check("UP-18 터치 알림이 없던 건은 종전대로 미발송", r2 == (True, 0) and len(sent) == 1)
with db.connect(TEST_DB) as conn:
    sent.clear()
    d = [price_check._tp_dispatch("x", "high", cfg.get, reply_to=777, conn=conn, kind=k)
         for k in ("tp1", "tp1", "tp2")]
    _send0 = price_check.telegram.send
    price_check.telegram.send = lambda *x, **k: None
    f1 = price_check._tp_dispatch("x", "high", cfg.get, reply_to=777, conn=conn, kind="tp3")
    price_check.telegram.send = _send0
    f2 = price_check._tp_dispatch("x", "high", cfg.get, reply_to=777, conn=conn, kind="tp3")
with db.connect(TEST_DB) as conn:
    db.set_meta(conn, "muted_coins", '["ZZZ"]')
    n0 = len(sent)
    m1 = price_check._tp_dispatch("x", "high", cfg.get, reply_to=778, conn=conn, kind="tp1", coin="ZZZ")
    m2 = price_check._tp_dispatch("x", "high", cfg.get, reply_to=778, conn=conn, kind="tp1", coin="YYY")
    db.set_meta(conn, "muted_coins", "[]")
check("UP-17d /제외 코인은 목표 답글도 끔(다른 코인은 그대로)", m1 == (True, 0) and m2 == (True, 1) and len(sent) == n0 + 1)
sent.pop()
check("UP-17b 묶음 알림: 같은 단계 목표 답글은 메시지당 1회", d == [(True, 1), (True, 0), (True, 1)] and len(sent) == 3)
check("UP-17c 발송에 실패한 답글은 다시 시도", f1 == (False, 1) and f2 == (True, 1))
cfg["tp_reply_enabled"] = False
check("UP-19 스위치를 끄면 종전 동작", price_check._tp_dispatch("x", "high", cfg.get, reply_to=555) == (True, 0))

with db.connect(TEST_DB) as conn:
    sent.clear()
    f1 = price_check._followup_reply(conn, {"id": p1, "coin_symbol": "SEA"}, "tp9", "body", cfg.get)
    f2 = price_check._followup_reply(conn, {"id": p1, "coin_symbol": "SEA"}, "tp9", "body", cfg.get)
    f3 = price_check._followup_reply(conn, {"id": p2, "coin_symbol": "SEA"}, "tp9", "body", cfg.get)
check("UP-20 횡보 답글 1회만 · 알림 없던 레벨은 건너뜀", f1 and not f2 and not f3 and len(sent) == 1)

# ── 답글 문구: 32칸 이내 ─────────────────────────────────────────────────────
def _w(text):
    return max(tg._line_width(x) for x in text.split("\n") if x != tg._SEP and not x.startswith("🔗"))


msgs = [tg.render_stall_reply("VIRTUAL", 3.5 * 86400, 1_482_000, 1_530_000, "https://t.me/x/1"),
        tg.render_second_entry_reply("VIRTUAL", 1_450_000, 1_448_000, "https://t.me/x/1"),
        tg.render_cancel_reply("VIRTUAL", "chan", "https://t.me/x/1"),
        tg.render_tp_partial_alert("VIRTUAL", 1, 3, 1_690_000, 1_530_000, None, 1_800_000, breakeven=True),
        tg.render_tp_partial_alert("VIRTUAL", 1, 1, 1_690_000, 1_530_000),
        tg.render_tp_partial_alert("SOL", 3, 3, 90_000, 82_300)]
check("UP-21 답글 6종 모든 줄 32칸 이내", all(_w(m) <= 32 for m in msgs))
check("UP-22 1차 목표 답글에 기준선(진입가) 한 줄, 손절가 없음",
      "기준선:  진입가 1,530,000원" in msgs[3] and "손절" not in "".join(msgs))
check("UP-23 횡보 답글 문구", "터치 후 3일 12시간 경과" in msgs[0] and "1차 목표 아직 미도달" in msgs[0])

# ── 묶음 범위 ────────────────────────────────────────────────────────────────
g = dict(cluster_band_dynamic=True, cluster_band_ref_range=0.05, cluster_band_max_mult=3.0).get
check("UP-24 변동 폭 5% 이하는 1%, 10%는 2%, 상한 3%",
      price_check._coin_band(1.0, 0.03, g) == 1.0 and price_check._coin_band(1.0, 0.10, g) == 2.0
      and price_check._coin_band(1.0, 0.40, g) == 3.0)
check("UP-25 변동 폭을 모르면 종전 값", price_check._coin_band(1.0, None, g) == 1.0
      and price_check._coin_band(1.0, 0.2, {"cluster_band_dynamic": False}.get) == 1.0)
upbit._keep_day_ranges([{"market": "KRW-A", "high_price": 110, "low_price": 100, "prev_closing_price": 100},
                        {"market": "KRW-B", "high_price": "x"}])
check("UP-26 당일 변동 폭은 시세 응답에서 계산(깨진 행 무시)", upbit.last_day_ranges() == {"KRW-A": 0.1})

# ── 공지 폴백 · 신규 상장 ────────────────────────────────────────────────────
with db.connect(TEST_DB) as conn:
    d0 = announcements.official_diff(conn, NOW, 5, snapshot=({"AAA"}, {"AAA", "BBB", "CCC"}))
    d1 = announcements.official_diff(conn, NOW + 60, 5, snapshot=({"AAA", "BBB"}, {"AAA", "BBB", "CCC", "NEW"}))
    d2 = announcements.official_diff(conn, NOW + 120, 5, snapshot=(set(), {"AAA"}))      # 이상 응답
    d3 = announcements.official_diff(conn, NOW + 180, 5, snapshot=({"AAA", "BBB"}, {"AAA", "BBB", "CCC", "NEW"}))
    listed = json.loads(db.get_meta(conn, announcements.NEW_LISTING_META) or "[]")
check("UP-27 첫 실행은 기준선만 저장", d0 == {"new_warned": [], "new_listed": []})
check("UP-28 새 유의 지정·신규 상장 감지", d1 == {"new_warned": ["BBB"], "new_listed": ["NEW"]})
check("UP-29 목록이 절반 아래로 줄어든 응답은 기준선으로 삼지 않는다",
      d2["new_listed"] == [] and d3["new_listed"] == [] and [x["symbol"] for x in listed] == ["NEW"])

# ── 모닝 브리핑 추가 줄 ──────────────────────────────────────────────────────
mb._fetch_all_krw = lambda timeout: [
    {"symbol": "AAA", "chg": 0.123, "value": 9e9}, {"symbol": "BBB", "chg": 0.30, "value": 1e9},
    {"symbol": "USDT", "chg": 0.5, "value": 9e10}, {"symbol": "CCC", "chg": -0.1, "value": 9e9},
    {"symbol": "DDDDDDDD", "chg": 0.09, "value": 9e9}, {"symbol": "EEEEEEEE", "chg": 0.08, "value": 9e9},
    {"symbol": "FFFFFFFF", "chg": 0.07, "value": 9e9}]
settings.SETTINGS["brief_movers_enabled"] = True
with db.connect(TEST_DB) as conn:
    rows = mb._movers_lines(conn, NOW + 200, 5)
print("\n".join(rows))
check("UP-30 강세 줄: 거래대금 미달·스테이블·하락 제외, 등락률 순",
      rows[0].startswith("<b>강세 코인") and rows[1].strip().startswith("AAA +12%") and "BBB" not in "".join(rows)
      and "USDT" not in "".join(rows) and "CCC" not in "".join(rows))
check("UP-31 32칸에서 줄을 나누고 내용 줄은 모두 같은 위치에서 시작",
      all(mb._display_width(r) <= 32 for r in rows) and len(rows) >= 3
      and all(not r.strip()[:1].isspace() for r in rows))
check("UP-32 신규 상장 줄", any(r.startswith("🆕 업비트 신규 상장") and "NEW" in rows[i + 1]
                                 for i, r in enumerate(rows[:-1])))
mb._fetch_all_krw = lambda timeout: []
with db.connect(TEST_DB) as conn:
    check("UP-33 시세를 못 받으면 강세 줄 생략(신규 상장 줄만)",
          [r[:1] for r in mb._movers_lines(conn, NOW + 200, 5)][:1] == ["🆕"])

# ── 수집 중 감시 ─────────────────────────────────────────────────────────────
class FakeProc:
    def __init__(self, waits, rc=0):
        self.waits, self.rc, self.killed = waits, rc, False

    def wait(self, timeout=None):
        if self.waits > 0:
            self.waits -= 1
            raise subprocess.TimeoutExpired("x", timeout)
        return self.rc

    def poll(self):
        return None if self.waits > 0 else self.rc

    def kill(self):
        self.killed, self.waits = True, 0


with db.connect(TEST_DB) as conn:
    w1 = level(conn, "WTA", 100, "w/1", armed=1, armed_at=NOW)
runs = []
settings.SETTINGS.update(fast_watch_interval_sec=10, collect_watch_max_runs=2)
proc = FakeProc(3)
out = run_cycle._run_watched(["x"], 600, db_path=TEST_DB, popen=lambda *a, **k: proc,
                             fetch_prices=lambda m, t: {"KRW-WTA": 99_000.0, "KRW-USDT": 1000.0},
                             price_runner=lambda: runs.append(1))
check("UP-34 수집 중 진입가에 닿으면 가격체크 즉시 1회(같은 레벨은 한 번만)",
      out == {"ticks": 3, "runs": 1} and runs == [1])
proc = FakeProc(2, rc=3)
try:
    run_cycle._run_watched(["x"], 600, db_path=TEST_DB, popen=lambda *a, **k: proc,
                           fetch_prices=lambda m, t: {}, price_runner=lambda: None)
    err = None
except subprocess.CalledProcessError as ex:
    err = ex.returncode
check("UP-35 수집 실패는 종전과 같은 예외로", err == 3)
clock = iter([0, 700, 700, 700, 700])
proc = FakeProc(9)
try:
    run_cycle._run_watched(["x"], 600, db_path=TEST_DB, popen=lambda *a, **k: proc,
                           fetch_prices=lambda m, t: {}, price_runner=lambda: None,
                           clock=lambda: next(clock))
    timed = False
except subprocess.TimeoutExpired:
    timed = True
check("UP-36 제한 시간을 넘기면 수집을 끝내고 시간초과로", timed and proc.killed)
proc = FakeProc(2)
out = run_cycle._run_watched(["x"], 600, db_path=TEST_DB, popen=lambda *a, **k: proc,
                             fetch_prices=lambda m, t: 1 / 0, price_runner=lambda: None)
check("UP-37 감시 쪽 오류는 수집을 방해하지 않는다", out["runs"] == 0)

# ── 텔레그램 빠른 수집 주기 ──────────────────────────────────────────────────
calls = []
settings.SETTINGS["tg_fast_collect_interval_min"] = 30
with db.connect(TEST_DB) as conn:
    db.set_meta(conn, run_cycle.META_LAST_COLLECT, str(NOW - 3600))
r1 = run_cycle.maybe_tg_collect(TEST_DB, NOW, "skipped", runner=lambda t: calls.append(t))
r2 = run_cycle.maybe_tg_collect(TEST_DB, NOW + 600, "skipped", runner=lambda t: calls.append(t))
r3 = run_cycle.maybe_tg_collect(TEST_DB, NOW + 1900, "ok", runner=lambda t: calls.append(t))
r4 = run_cycle.maybe_tg_collect(TEST_DB, NOW + 1900, "skipped", runner=lambda t: 1 / 0)
r5 = run_cycle.maybe_tg_collect(TEST_DB, NOW + 2000, "skipped", runner=lambda t: calls.append(t))
check("UP-38 30분마다 1회, 전체 수집 회차에는 쉬고, 실패해도 바로 다시 두드리지 않는다",
      (r1, r2, r3, r4, r5) == ("ok", "skipped", "skipped", "failed", "skipped") and len(calls) == 1)
with db.connect(TEST_DB) as conn:
    db.set_meta(conn, run_cycle.META_LAST_COLLECT, str(NOW + 5000))
check("UP-39 전체 수집 직후 30분은 쉰다",
      run_cycle.maybe_tg_collect(TEST_DB, NOW + 5600, "skipped", runner=lambda t: calls.append(t)) == "skipped")
settings.SETTINGS["tg_fast_collect_interval_min"] = 0
check("UP-40 0 이면 기능 끔", run_cycle.maybe_tg_collect(TEST_DB, NOW + 99999, "skipped",
                                                   runner=lambda t: calls.append(t)) == "skipped")

# ── 기본 설정 ────────────────────────────────────────────────────────────────
from importlib import reload
from config import settings as _s
_d = reload(_s).SETTINGS
check("UP-41 하루 알림 상한 없음(0) · 확인 간격 10초",
      _d["alert_max_per_coin_per_day"] == 0 and _d["alert_max_global_per_day"] == 0
      and _d["fast_watch_interval_sec"] == 10)
check("UP-42 수집처 목록 파일이 설정에 반영",
      _d["telegram_source_channels"] == json.loads(
          Path("config/sources.json").read_text(encoding="utf-8"))["telegram_source_channels"])

for suf in ("", "-wal", "-shm"):
    try:
        os.remove(TEST_DB + suf)
    except OSError:
        pass
sys.exit(0 if ok else 1)
