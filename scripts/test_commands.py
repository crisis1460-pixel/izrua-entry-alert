# 텔레그램 명령(notify/commands.py) 테스트. 네트워크·실제 텔레그램 없음 —
# 메시지 수신(fetch_updates)·답장(send)·현재가(fetch_prices)를 전부 가짜 함수로 주입한다.
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

CHAT = "-100777"
TOKEN = "123456:TEST-TOKEN-do-not-log"
os.environ["TELEGRAM_CHAT_ID"] = CHAT
os.environ["TELEGRAM_BOT_TOKEN"] = TOKEN

import logging

from config import settings
from notify import commands as cmds, layout
from notify import telegram
from storage import db
from utils.time_kst import KST, day_kst

ok = True


def check(name, cond):
    global ok
    print(("✅" if cond else "❌"), name)
    ok = ok and bool(cond)


# 안전장치: 주입을 빠뜨려도 실제 네트워크로 나가지 않게 막는다.
def _no_network(*a, **kw):
    raise AssertionError("테스트가 네트워크를 쓰려 함")


cmds.requests.get = _no_network
telegram.send = _no_network
cmds.upbit.fetch_prices = _no_network


class _LogCatch(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


_logs = _LogCatch()
logging.getLogger("alert.commands").addHandler(_logs)
logging.getLogger("alert.commands").setLevel(logging.DEBUG)

TEST_DB = "cache/_test_commands.db"
Path("cache").mkdir(exist_ok=True)
for _p in (TEST_DB, TEST_DB + "-wal", TEST_DB + "-shm"):
    if os.path.exists(_p):
        os.remove(_p)
settings.SETTINGS["db_path"] = TEST_DB
settings.SETTINGS["commands_max_per_cycle"] = 10
settings.SETTINGS["commands_max_age_sec"] = 3600
# 유니버스 캐시는 없는 경로로 — '목록에 없는 코인' 판정이 실제 data/ 에 기대지 않게
_UNI = "cache/_test_commands_universe.json"
Path(_UNI).write_text(json.dumps({"universe": [{"symbol": "ETH", "rank": 2}]}), encoding="utf-8")
settings.SETTINGS["universe_cache_path"] = _UNI
db.init_db(TEST_DB)

NOW = time.time()
USDT = 1400.0
_uid = [1000]
sent = []          # (text, reply_to_message_id)
fetch_calls = []   # (offset, limit)


def upd(text, chat=CHAT, age=10, mid=None):
    _uid[0] += 1
    return {"update_id": _uid[0],
            "message": {"message_id": mid or _uid[0] + 5000, "date": NOW - age,
                        "chat": {"id": int(chat)}, "text": text}}


def _send(text, reply_to_message_id=None):
    sent.append((text, reply_to_message_id))
    return 1


def _prices(markets, timeout):
    table = {"KRW-USDT": USDT, "KRW-SOL": 85000.0, "KRW-ETH": 4_000_000.0, "KRW-XRP": 700.0}
    return {m: table[m] for m in markets if m in table}


def run(updates, now=NOW, prices=_prices):
    """가짜 텔레그램: offset 이상인 update 만 돌려준다(실제 getUpdates 와 같은 규칙)."""
    def _fetch(offset, limit=100):
        fetch_calls.append((offset, limit))
        return [u for u in updates if u["update_id"] >= offset][:limit]
    n = len(sent)
    with db.connect(TEST_DB) as conn:
        out = cmds.process_commands(conn, now, fetch_updates=_fetch, send=_send,
                                    fetch_prices=prices)
    return out, sent[n:]


def meta(key):
    with db.connect(TEST_DB) as conn:
        return db.get_meta(conn, key)


def set_meta(key, value):
    with db.connect(TEST_DB) as conn:
        db.set_meta(conn, key, value)


def add_level(sym, entry, grade="B", source="tradingview", collected_ago=600, key=None):
    with db.connect(TEST_DB) as conn:
        lv = dict(coin_symbol=sym, ticker=f"KRW-{sym}", direction="long", entry_usd=entry,
                  sl_usd=entry * 0.94, tp_usd=entry * 1.15, rr=2.5, grade=grade, score=60,
                  author="a", author_followers=100, post_url=f"https://x/{key or sym}{entry}",
                  post_age_minutes=10, collected_at=NOW - collected_ago, armed=1,
                  armed_at=NOW - collected_ago, source=source)
        lv["signal_key"] = db.make_signal_key(sym, entry, "a", lv["post_url"], source)
        db.upsert_level(conn, lv)


# ── 1. 보안: 다른 채팅 무시 + 읽은 위치 전진 ─────────────────────────
u_other = upd("/제외 SOL", chat="-100999")
out, replies = run([u_other])
check("C1 다른 채팅의 명령은 답 없이 무시", out == {"handled": 0, "ignored": 1} and replies == [])
check("C2 무시해도 읽은 위치는 전진", meta(cmds.META_OFFSET) == str(u_other["update_id"]))
with db.connect(TEST_DB) as conn:
    check("C3 다른 채팅의 /제외 는 반영되지 않음", not cmds.is_muted(conn, "SOL"))
check("C4 다음 조회는 마지막 id+1 부터", fetch_calls[-1][0] == u_other["update_id"] + 1)
_n_calls = len(fetch_calls)
out, replies = run([u_other])
check("C5 이미 읽은 메시지는 다시 처리하지 않음", out == {"handled": 0, "ignored": 0}
      and fetch_calls[_n_calls][0] == u_other["update_id"] + 1)
# chat id 가 앞부분만 같은 경우(부분 일치)도 거부
out, replies = run([upd("/도움", chat=CHAT + "1")])
check("C6 chat id 부분 일치는 거부(정확히 같아야 함)", out["handled"] == 0 and replies == [])

# ── 2. 오래된 메시지·일반 대화 ────────────────────────────────────────
u_old = upd("/제외 ETH", age=3601)
out, replies = run([u_old])
with db.connect(TEST_DB) as conn:
    _old_muted = cmds.is_muted(conn, "ETH")
check("C7 오래된 명령은 답하지 않고 넘김", out == {"handled": 0, "ignored": 1} and replies == []
      and not _old_muted and meta(cmds.META_OFFSET) == str(u_old["update_id"]))
out, replies = run([upd("안녕하세요 /대기 는 뭐예요"), upd("/"), upd("")])
check("C8 슬래시로 시작하지 않는 대화는 답하지 않음", out == {"handled": 0, "ignored": 3} and replies == [])
_no_text = upd("x")
del _no_text["message"]["text"]          # 사진·스티커처럼 글이 없는 메시지
_no_msg = {"update_id": _no_text["update_id"] + 1}
_uid[0] += 1
out, replies = run([_no_text, _no_msg])
check("C9 글 없는 메시지·message 없는 항목도 예외 없이 넘김",
      out == {"handled": 0, "ignored": 2} and meta(cmds.META_OFFSET) == str(_no_msg["update_id"]))

# ── 3. 도움·모르는 명령 ──────────────────────────────────────────────
u_help = upd("/도움", mid=4242)
out, replies = run([u_help, upd("/help"), upd("/start")])
check("C10 /도움·/help·/start 모두 명령 목록", out["handled"] == 3
      and all("/대기" in t and "/제외" in t and "/무음" in t and "/상태" in t for t, _ in replies))
check("C11 답은 원 메시지에 답글로", replies[0][1] == 4242)
out, replies = run([upd("/없는명령 <b>x</b>")])
check("C12 모르는 명령은 도움말 안내 한 줄", out["handled"] == 1 and "/도움" in replies[0][0]
      and "없는명령" in replies[0][0])
out, replies = run([upd("/<i>zz</i>")])
check("C13 모르는 명령 이름의 HTML 은 이스케이프", "<i>" not in replies[0][0] and "&lt;i&gt;" in replies[0][0])

# ── 4. /제외 · /해제 ─────────────────────────────────────────────────
add_level("SOL", 60.0, grade="B")
out, replies = run([upd("/제외")])
check("C14 /제외 만 보내면 빈 목록 안내", "제외한 코인이 없습니다" in replies[0][0])
out, replies = run([upd("/제외 sol")])
with db.connect(TEST_DB) as conn:
    check("C15 /제외 후 is_muted (대소문자 무관)", cmds.is_muted(conn, "SOL") and cmds.is_muted(conn, "sol")
          and not cmds.is_muted(conn, "ETH") and not cmds.is_muted(conn, None))
check("C16 저장은 대문자 JSON 배열", json.loads(meta(cmds.META_MUTED)) == ["SOL"]
      and "SOL" in replies[0][0] and "목록에 없는" not in replies[0][0])
out, replies = run([upd("/mute ETH"), upd("/mute ZZZZ"), upd("/제외 SOL")])
check("C17 유니버스에 있는 코인은 경고 없음", "목록에 없는" not in replies[0][0])
check("C18 모르는 심볼도 저장하되 '목록에 없는 코인' 안내", "목록에 없는 코인" in replies[1][0]
      and json.loads(meta(cmds.META_MUTED)) == ["SOL", "ETH", "ZZZZ"])
check("C19 이미 제외된 코인은 중복 저장 안 함", "이미" in replies[2][0])
out, replies = run([upd("/제외")])
check("C20 /제외 목록에 3개", "3개" in replies[0][0] and "SOL · ETH · ZZZZ" in replies[0][0])
_before = meta(cmds.META_MUTED)
out, replies = run([upd("/제외 <b>SOL</b>"), upd("/제외 ABCDEFGHIJK"), upd("/제외 SO-L"),
                    upd("/제외 '; DROP TABLE levels;--")])
check("C21 심볼 검증: 영숫자 1~10자 아니면 저장 안 함", meta(cmds.META_MUTED) == _before
      and all("영문·숫자" in t for t, _ in replies))
check("C22 HTML 입력은 답장에 그대로 실리지 않음", all("<b>SOL" not in t for t, _ in replies))
out, replies = run([upd("/해제 zzzz"), upd("/unmute ETH"), upd("/해제 BTC"), upd("/해제")])
with db.connect(TEST_DB) as conn:
    check("C23 /해제·/unmute 로 되돌림", not cmds.is_muted(conn, "ZZZZ") and not cmds.is_muted(conn, "ETH")
          and cmds.is_muted(conn, "SOL"))
check("C24 목록에 없는 코인 해제·인자 없는 해제는 안내만",
      "제외 목록에 없습니다" in replies[2][0] and "/해제 SOL" in replies[3][0])
out, replies = run([upd("/제외@izrua_alert_bot XRP"), upd("/대기@izrua_alert_bot")])
with db.connect(TEST_DB) as conn:
    check("C25 그룹의 /명령@봇이름 형태 인식", cmds.is_muted(conn, "XRP") and out["handled"] == 2
          and "감시 중 진입가" in replies[1][0])

# ── 5. /대기 ─────────────────────────────────────────────────────────
add_level("SOL", 50.0, grade="A")            # SOL: 60$(84,000원, -1.2%) 이 더 가깝다
add_level("ETH", 2700.0, grade="S")          # 3,780,000원 (-5.5%)
add_level("XRP", 0.49, grade="C")            # 686원 (-2.0%)
add_level("NOPRICE", 1.0, grade="B")         # 현재가 없음
out, replies = run([upd("/대기")])
L = replies[0][0].replace(layout.INDENT, "").split("\n")
print("\n".join(L))
check("C26 머리에 총 개수", L[1] == "<b>감시 중 진입가 5개</b>" and L[2] == "코인 4개")
check("C27 한 줄 형식 '코인 진입가원 (거리%) · 등급'", "SOL 84,000원 (-1.2%) · B" in L)
check("C28 같은 코인은 가장 가까운 진입가 1개만", sum(1 for x in L if x.startswith("SOL ")) == 1)
_order = [x.split()[0] for x in L if "원 (" in x]
check("C29 현재가에서 가까운 순", _order == ["SOL", "XRP", "ETH"])
check("C30 현재가 없는 코인은 개수만 알림", any("현재가 없는 코인 1개" in x for x in L))


def _prices_boom(markets, timeout):
    raise RuntimeError(f"https://api.telegram.org/bot{TOKEN}/x 시간 초과")


out, replies = run([upd("/watch")], prices=_prices_boom)
L = replies[0][0].replace(layout.INDENT, "").split("\n")
_order = [x.split()[0] for x in L if "$" in x]
check("C31 가격 조회 실패 - 거리 없이 등급순", out["handled"] == 1 and "%" not in replies[0][0]
      and _order == ["ETH", "SOL", "NOPRICE", "XRP"] and "등급순" in L[2])
out, replies = run([upd("/대기")], prices=lambda m, t: {"KRW-SOL": 85000.0})
check("C32 환율(KRW-USDT) 없으면 등급순으로", "등급순" in replies[0][0])
for i in range(20):
    add_level(f"C{i:02d}", 1.0 + i, grade="B")
many = dict(_prices([f"KRW-{s}" for s in ("USDT", "SOL", "ETH", "XRP")], 1),
            **{f"KRW-C{i:02d}": (1.0 + i) * USDT * 1.5 for i in range(20)})
out, replies = run([upd("/대기")], prices=lambda m, t: many)
L = replies[0][0].replace(layout.INDENT, "").split("\n")
check("C33 최대 15줄 + 나머지 개수", sum(1 for x in L if "원 (" in x) == 15
      and any("외 코인 8개" in x for x in L))
check("C34 답장은 텔레그램 한도(4096자) 이내", len(replies[0][0]) < 4096)

# ── 6. /무음 + is_quiet_now ──────────────────────────────────────────
def kst(hour, minute=0):
    return datetime(2027, 1, 2, hour, minute, tzinfo=KST).timestamp()


out, replies = run([upd("/무음")])
check("C35 /무음 만 보내면 '없음' 안내", "무음 시간이 없습니다" in replies[0][0])
out, replies = run([upd("/무음 23-8")])
check("C36 /무음 23-8 저장", meta(cmds.META_QUIET) == "23-8" and "23시~8시" in replies[0][0])
with db.connect(TEST_DB) as conn:
    q = lambda h, m=0: cmds.is_quiet_now(conn, kst(h, m))
    check("C37 자정 넘는 구간: 23시·0시·7시59분은 무음", q(23) and q(0) and q(3) and q(7, 59))
    check("C38 자정 넘는 구간: 8시·12시·22시59분은 유음", not q(8) and not q(12) and not q(22, 59))
out, replies = run([upd("/quiet 9~18"), upd("/무음")])
with db.connect(TEST_DB) as conn:
    check("C39 같은 날 구간(9-18)·물결표 입력", meta(cmds.META_QUIET) == "9-18"
          and cmds.is_quiet_now(conn, kst(9)) and cmds.is_quiet_now(conn, kst(17, 59))
          and not cmds.is_quiet_now(conn, kst(18)) and not cmds.is_quiet_now(conn, kst(8, 59))
          and "9시~18시" in replies[1][0])
out, replies = run([upd("/무음 25-3"), upd("/무음 7-7"), upd("/무음 <b>밤</b>"), upd("/무음 -1-5")])
check("C40 잘못된 무음 입력은 저장 안 하고 형식 안내", meta(cmds.META_QUIET) == "9-18"
      and all("/무음 23-8" in t and "<b>밤" not in t for t, _ in replies))
out, replies = run([upd("/무음 끔")])
with db.connect(TEST_DB) as conn:
    check("C41 /무음 끔 으로 해제", not cmds.is_quiet_now(conn, kst(12)) and "해제" in replies[0][0]
          and not meta(cmds.META_QUIET))

# ── 7. /상태 ─────────────────────────────────────────────────────────
add_level("OLD", 3.0, source="telegram", collected_ago=8 * 86400)     # 7일 밖 — 집계 제외
add_level("TGA", 3.0, source="telegram", collected_ago=3600)
set_meta("last_collect_at", str(NOW - 720))
set_meta("tv_blocked_until", str(NOW + 900))
set_meta("tg_blocked_until", "0.0")
with db.connect(TEST_DB) as conn:
    db.record_alert(conn, "SOL", "touch", [1], day_kst(NOW), NOW)
    db.record_alert(conn, "ETH", "touch", [2], day_kst(NOW), NOW)
    db.record_alert(conn, "ETH", "news", [2], day_kst(NOW), NOW)
    db.record_alert(conn, "XRP", "touch", [3], day_kst(NOW - 86400 * 2), NOW - 86400 * 2)
out, replies = run([upd("/상태")])
S = replies[0][0].replace(layout.INDENT, "").split("\n")
print("\n".join(S))
check("C42 /상태: 마지막 수집 시각(12분 전)", any(x.startswith("마지막 수집: 12분 전 (") for x in S))
check("C43 /상태: 수집 실패 기록 없으면 '없음'", "수집 실패: 없음" in S)
check("C44 /상태: 감시 중 진입가 수", "감시 중 진입가: 27개" in S)
check("C45 /상태: 오늘 터치 알림 수(다른 종류·다른 날 제외)", "오늘 터치 알림: 2건" in S)
check("C46 /상태: 최근 7일 수집처별 건수", "TradingView: 25건" in S and "텔레그램: 1건" in S)
check("C47 /상태: 차단 쿨다운 표시", any(x.startswith("TradingView 차단: ") and x.endswith("까지") for x in S)
      and "텔레그램 차단: 없음" in S)
set_meta("last_collect_fail_at", str(NOW - 7200))
out, replies = run([upd("/health")])
check("C48 /health: 수집 실패 시각 표시", any(x.startswith("수집 실패: ") and "2시간 전" in x
                                       for x in replies[0][0].replace(layout.INDENT, "").split("\n")))
_all_text = "\n".join(t for t, _ in sent)
check("C49 어떤 답에도 판정 성적(승률·적중률) 없음",
      not any(w in _all_text for w in ("승률", "적중", "hit", "win")))

# ── 8. 깨진 meta 값 ──────────────────────────────────────────────────
for bad in ("{not json", '{"a": 1}', "null", '"SOL"', '[1, null, "<b>", "sol"]', ""):
    set_meta(cmds.META_MUTED, bad)
    with db.connect(TEST_DB) as conn:
        _m = cmds.is_muted(conn, "ETH")
    if _m:
        break
check("C50 깨진 제외 목록에서도 is_muted 예외 없이 False", not _m)
set_meta(cmds.META_MUTED, '[1, null, "<b>", "sol"]')
with db.connect(TEST_DB) as conn:
    check("C51 목록 안의 깨진 항목은 버리고 정상 항목만", cmds.is_muted(conn, "SOL"))
set_meta(cmds.META_MUTED, "{not json")
for bad in ("밤", "23", "23-", "99-3", "5-5", "{}"):
    set_meta(cmds.META_QUIET, bad)
    with db.connect(TEST_DB) as conn:
        _q = cmds.is_quiet_now(conn, kst(23, 30))
    if _q:
        break
check("C52 깨진 무음 설정에서도 is_quiet_now 예외 없이 False", not _q)
set_meta("last_collect_at", "<b>어제</b>")
set_meta("tv_blocked_until", "곧")
set_meta(cmds.META_OFFSET, "abc")
out, replies = run([upd("/상태"), upd("/제외"), upd("/무음"), upd("/제외 ETH")])
check("C53 meta 가 전부 깨져 있어도 네 명령 모두 답함", out["handled"] == 4 and len(replies) == 4
      and "<b>어제" not in replies[0][0] and json.loads(meta(cmds.META_MUTED)) == ["ETH"])


class _BadConn:
    def execute(self, *a, **kw):
        raise RuntimeError("DB 고장")


check("C54 DB 가 고장 나도 헬퍼는 False", cmds.is_muted(_BadConn(), "SOL") is False
      and cmds.is_quiet_now(_BadConn(), NOW) is False)

# ── 9. 수신 실패·토큰 노출 ───────────────────────────────────────────
def _fetch_boom(offset, limit=100):
    raise RuntimeError(f"HTTPSConnectionPool: /bot{TOKEN}/getUpdates 시간 초과")


_logs.lines.clear()
_off = meta(cmds.META_OFFSET)
with db.connect(TEST_DB) as conn:
    out = cmds.process_commands(conn, NOW, fetch_updates=_fetch_boom, send=_send)
check("C55 getUpdates 실패 시 예외 없이 빈 결과", out == {"handled": 0, "ignored": 0}
      and meta(cmds.META_OFFSET) == _off)
check("C56 실패 로그에 봇 토큰이 남지 않음", _logs.lines and not any(TOKEN in x for x in _logs.lines))


class _Resp:
    status_code = 401

    def json(self):
        return {"ok": False}


def _get_boom(url, params=None, timeout=None):
    raise cmds.requests.ConnectionError(f"Max retries exceeded with url: {url}")


for _fake_get, _label in ((_get_boom, "연결 오류"), (lambda url, params=None, timeout=None: _Resp(), "HTTP 401")):
    cmds.requests.get = _fake_get
    _logs.lines.clear()
    with db.connect(TEST_DB) as conn:
        out = cmds.process_commands(conn, NOW, send=_send)      # 기본 수신 경로
    check(f"C57 기본 수신 경로 {_label}: 예외 없음 + 토큰 미노출",
          out == {"handled": 0, "ignored": 0} and _logs.lines
          and not any(TOKEN in x for x in _logs.lines))
_seen = {}


def _get_ok(url, params=None, timeout=None):
    _seen.update(url=url, params=dict(params), timeout=timeout)
    r = _Resp()
    r.status_code = 200
    r.json = lambda: {"ok": True, "result": []}
    return r


cmds.requests.get = _get_ok
with db.connect(TEST_DB) as conn:
    cmds.process_commands(conn, NOW, send=_send)
check("C58 getUpdates 요청: offset=마지막+1 · timeout=0 · message 만 · 설정 타임아웃",
      _seen.get("params", {}).get("offset") == int(meta(cmds.META_OFFSET)) + 1
      and _seen["params"]["timeout"] == 0 and json.loads(_seen["params"]["allowed_updates"]) == ["message"]
      and _seen["timeout"] == settings.get("http_timeout_sec") and _seen["url"].endswith("/getUpdates"))
cmds.requests.get = _no_network


def _send_boom(text, reply_to_message_id=None):
    raise RuntimeError(f"bot{TOKEN} 발송 실패")


_logs.lines.clear()
u_sf = [upd("/제외 DOGE"), upd("/도움")]
with db.connect(TEST_DB) as conn:
    out = cmds.process_commands(conn, NOW, fetch_updates=lambda o, l=100: [u for u in u_sf if u["update_id"] >= o],
                                send=_send_boom)
    _doge = cmds.is_muted(conn, "DOGE")
check("C59 답장 발송이 실패해도 예외 없음 + 나머지 계속 + 같은 명령 재실행 안 함",
      out["handled"] == 2 and _doge and meta(cmds.META_OFFSET) == str(u_sf[-1]["update_id"])
      and not any(TOKEN in x for x in _logs.lines))

os.environ["TELEGRAM_CHAT_ID"] = ""
with db.connect(TEST_DB) as conn:
    out = cmds.process_commands(conn, NOW, fetch_updates=lambda o, l=100: [upd("/도움", chat="0")], send=_send)
check("C60 채팅방 설정이 없으면 아무것도 처리하지 않음", out == {"handled": 0, "ignored": 0})
os.environ["TELEGRAM_BOT_TOKEN"] = ""
with db.connect(TEST_DB) as conn:
    out = cmds.process_commands(conn, NOW)       # 주입 없음 — 네트워크를 쓰면 _no_network 가 터진다
check("C61 토큰이 없으면 네트워크 없이 끝", out == {"handled": 0, "ignored": 0})
os.environ["TELEGRAM_CHAT_ID"], os.environ["TELEGRAM_BOT_TOKEN"] = CHAT, TOKEN

# ── 10. 회차당 상한 ──────────────────────────────────────────────────
settings.SETTINGS["commands_max_per_cycle"] = 3
batch = [upd("/도움"), upd("잡담"), upd("/도움"), upd("/도움", chat="-1"), upd("/도움"),
         upd("/제외 LATE"), upd("/도움")]
out, replies = run(batch)
with db.connect(TEST_DB) as conn:
    _late = cmds.is_muted(conn, "LATE")
check("C62 회차당 상한(3)까지만 답함", out["handled"] == 3 and len(replies) == 3 and not _late)
check("C63 상한에 걸린 뒤의 메시지는 읽은 위치를 넘기지 않음",
      meta(cmds.META_OFFSET) == str(batch[4]["update_id"]))
out, replies = run(batch)
with db.connect(TEST_DB) as conn:
    check("C64 남은 명령은 다음 회차가 처리", out["handled"] == 2 and cmds.is_muted(conn, "LATE")
          and meta(cmds.META_OFFSET) == str(batch[-1]["update_id"]))
settings.SETTINGS["commands_max_per_cycle"] = 10

# ── 11. 연결: run_cycle.maybe_process_commands ───────────────────────
from scripts import run_cycle

_called = []
settings.SETTINGS["commands_enabled"] = False
check("C65 설정이 꺼져 있으면 호출하지 않음",
      run_cycle.maybe_process_commands(TEST_DB, runner=lambda c, n: _called.append(n)) == "off"
      and _called == [])
settings.SETTINGS["commands_enabled"] = True
check("C66 켜져 있으면 1회 호출", run_cycle.maybe_process_commands(
    TEST_DB, runner=lambda c, n: _called.append(n)) == "ok" and len(_called) == 1)


def _runner_boom(conn, now):
    raise RuntimeError("명령 처리 고장")


check("C67 처리기가 터져도 회차는 계속(failed)",
      run_cycle.maybe_process_commands(TEST_DB, runner=_runner_boom) == "failed")

for _p in (TEST_DB, TEST_DB + "-wal", TEST_DB + "-shm", _UNI):
    if os.path.exists(_p):
        os.remove(_p)
print()
print("전부 통과" if ok else "실패 있음")
sys.exit(0 if ok else 1)
