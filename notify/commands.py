"""
텔레그램 명령 (2027-01-01) — 대표가 채팅방에 `/대기`, `/제외 SOL` 같은 명령을 보내면
다음 회차가 읽어서 답한다.

구조: 봇은 상시 프로세스가 아니라 약 4분마다 한 번 도는 잡이라 웹훅을 받을 수 없다.
회차마다 Bot API `getUpdates` 를 1번 불러 그 사이 쌓인 메시지를 처리한다(답은 최대
한 회차 늦다). 어디까지 읽었는지는 meta `commands_last_update_id` 에 둔다.

보안:
- `message.chat.id` 가 TELEGRAM_CHAT_ID 와 **정확히 같은** 메시지만 처리한다. 봇에게
  말을 거는 것은 누구나 할 수 있으므로, 다른 채팅의 메시지는 답 없이 넘긴다(읽은 위치는
  전진 — 안 그러면 같은 메시지를 매 회차 다시 받는다).
- 봇 토큰은 로그·예외 문구에 남기지 않는다(notify/telegram.py 의 `_redact` 와 같은 원칙).
- 터치 판정 성적(승률·적중률)은 내부 전용이라 어떤 명령도 보여 주지 않는다.

다른 모듈이 쓰는 것: `is_muted(conn, symbol)`, `is_quiet_now(conn, now)` — 둘 다 어떤
경우에도 예외를 던지지 않는다(읽기 실패 = 제외 아님 / 무음 아님 → 종전 동작).
"""

import html
import json
import logging
import re
from datetime import datetime
from typing import Callable, Optional

import requests

from config import settings
from monitor import upbit
from notify import layout, telegram
from storage import db
from utils.time_kst import KST, day_kst, hhmm_kst

logger = logging.getLogger("alert.commands")

_UPDATES_API = "https://api.telegram.org/bot{token}/getUpdates"

META_OFFSET = "commands_last_update_id"
META_MUTED = "muted_coins"
META_QUIET = "quiet_hours"
# run_cycle.py / run_collect.py 가 쓰는 키 (이름만 공유 — 그 모듈들을 import 하지 않는다:
# run_collect 는 수집기 전체를 끌고 와 무겁고, 스크립트라 순환 위험이 있다)
_META_LAST_COLLECT = "last_collect_at"
_META_LAST_COLLECT_FAIL = "last_collect_fail_at"
_META_TV_BLOCKED = "tv_blocked_until"
_META_TG_BLOCKED = "tg_blocked_until"

_SYMBOL_RE = re.compile(r"^[A-Za-z0-9]{1,10}$")
_QUIET_RE = re.compile(r"^(\d{1,2})\s*시?\s*[-~]\s*(\d{1,2})\s*시?$")
_QUIET_OFF_WORDS = {"끔", "꺼", "해제", "off", "none", "0"}
_WATCH_MAX_LINES = 15
_MUTED_MAX = 200          # 목록이 끝없이 커지지 않게(답장 4096자 한도)
_GRADE_ORDER = {"S": 0, "A": 1, "B": 2, "C": 3, "D": 4}
_SOURCE_LABELS = {"tradingview": "TradingView", "telegram": "텔레그램"}

# 한글·영문 별칭 → 내부 명령 이름
_ALIASES = {
    "대기": "watch", "watch": "watch",
    "제외": "mute", "mute": "mute",
    "해제": "unmute", "unmute": "unmute",
    "상태": "health", "health": "health",
    "무음": "quiet", "quiet": "quiet",
    "도움": "help", "도움말": "help", "help": "help", "start": "help",
}

_HELP = layout.box("<b>쓸 수 있는 명령</b>", [
    "/대기: 감시 중인 진입가 보기",
    "/제외 SOL: 그 코인 알림 끄기",
    "/해제 SOL: 그 코인 다시 켜기",
    "/제외: 제외한 코인 보기",
    "/무음 23-8: 그 시간 소리 끄기",
    "/무음 끔: 무음 시간 해제",
    "/상태: 수집·알림 상태 보기",
    "/도움: 명령 목록 보기",
], [
    "영문 명령도 됩니다",
    "/watch /mute /unmute",
    "/quiet /health /help",
], ["답은 최대 몇 분 뒤에 옵니다"])


# ── 공개 헬퍼 ────────────────────────────────────────────────────────

def _load_muted(conn) -> list:
    """제외 코인 목록(대문자 심볼, 저장 순서 유지). 값이 깨졌으면 빈 목록."""
    try:
        raw = db.get_meta(conn, META_MUTED)
        data = json.loads(raw) if raw else []
    except Exception:  # noqa: BLE001 - 깨진 값/DB 오류 = 제외 없음(종전 동작)
        return []
    if not isinstance(data, list):
        return []
    out = []
    for s in data:
        if isinstance(s, str) and _SYMBOL_RE.match(s) and s.upper() not in out:
            out.append(s.upper())
    return out


def is_muted(conn, symbol) -> bool:
    """대표가 `/제외` 한 코인인가. 어떤 실패에도 False(= 알림을 막지 않는다)."""
    try:
        return bool(symbol) and str(symbol).upper() in _load_muted(conn)
    except Exception:  # noqa: BLE001
        return False


def _parse_quiet(raw) -> Optional[tuple]:
    """"23-8" → (23, 8). 형식이 아니거나 시작=끝이면 None."""
    if not isinstance(raw, str):
        return None
    m = _QUIET_RE.match(raw.strip())
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    if start > 24 or end > 24:
        return None
    start, end = start % 24, end % 24
    return None if start == end else (start, end)


def is_quiet_now(conn, now: float) -> bool:
    """지금(KST)이 대표가 정한 무음 시간인가. 23-8 처럼 자정을 넘는 구간도 처리.
    설정이 없거나 깨졌거나 읽기에 실패하면 False(= 종전대로 소리 냄)."""
    try:
        span = _parse_quiet(db.get_meta(conn, META_QUIET))
        if not span:
            return False
        start, end = span
        hour = datetime.fromtimestamp(now, tz=KST).hour
        if start < end:
            return start <= hour < end
        return hour >= start or hour < end
    except Exception:  # noqa: BLE001
        return False


# ── 명령별 답 만들기 ─────────────────────────────────────────────────

def _esc(v) -> str:
    return html.escape(str(v), quote=False)


def _fmt_when(raw, now: float) -> str:
    """meta 에 저장된 시각(epoch 문자열) → '12분 전 (22:31)' · 하루가 지나면 '3일 전 (12-29)'."""
    if not raw:
        return "기록 없음"
    try:
        ts = float(raw)
        if ts <= 0:                      # 0 = 한 번도 없었음(1970년으로 찍히던 표시 버그)
            return "기록 없음"
        stamp = datetime.fromtimestamp(ts, tz=KST).strftime("%H:%M" if 0 <= now - ts < 86400 else "%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return _esc(str(raw)[:30])
    mins = max(0, int((now - ts) // 60))
    if mins < 60:
        ago = f"{mins}분 전"
    elif mins < 48 * 60:
        ago = f"{mins // 60}시간 전"
    else:
        ago = f"{mins // 1440}일 전"
    return f"{ago} ({stamp})"


def _known_symbol(conn, sym: str) -> bool:
    """수집된 적이 있거나(levels) 유니버스 캐시에 있는 코인인가. 판정 불가는 True
    (모른다고 잘못 말하느니 말을 아낀다)."""
    try:
        if conn.execute("SELECT 1 FROM levels WHERE coin_symbol=? LIMIT 1", (sym,)).fetchone():
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        from notify import news_brief
        ranks = news_brief.load_mcap_ranks()
    except Exception:  # noqa: BLE001
        ranks = None
    if ranks is None:
        return True
    return sym in ranks


def _cmd_watch(conn, now: float, fetch_prices: Callable) -> str:
    levels = [lv for lv in db.get_active_levels(conn, direction="long")
              if lv.get("coin_symbol") and (lv.get("entry_usd") or 0) > 0]
    if not levels:
        return layout.box("<b>감시 중인 진입가가 없습니다</b>")
    n_coins = len({lv["coin_symbol"] for lv in levels})
    head = f"<b>감시 중 진입가 {len(levels)}개</b>"

    prices = {}
    try:
        markets = sorted({lv["ticker"] for lv in levels if lv.get("ticker")})
        prices = fetch_prices(markets + ["KRW-USDT"], settings.get("http_timeout_sec")) or {}
    except Exception as e:  # noqa: BLE001 - 가격 없이 등급순으로 답한다
        logger.warning("[명령] 현재가 조회 실패(거리 없이 답함): %s", type(e).__name__)
    usdt = prices.get("KRW-USDT")

    rows = {}   # 코인별 가장 가까운 진입가 1개
    if usdt:
        for lv in levels:
            cur = prices.get(lv.get("ticker"))
            if not cur or cur <= 0:
                continue
            entry_krw = lv["entry_usd"] * usdt
            dist = (entry_krw - cur) / cur * 100
            best = rows.get(lv["coin_symbol"])
            if best is None or abs(dist) < abs(best[0]):
                rows[lv["coin_symbol"]] = (dist, entry_krw, lv.get("grade"))
    if rows:
        ordered = sorted(rows.items(), key=lambda kv: (abs(kv[1][0]), kv[0]))
        intro = [f"코인 {n_coins}개", "현재가에서 가까운 순", "괄호: 현재가에서 진입가까지"]
        lines = []
        for sym, (dist, entry_krw, grade) in ordered[:_WATCH_MAX_LINES]:
            line = f"{_esc(sym)} {telegram._krw_fmt(entry_krw)}원 ({dist:+.1f}%)"
            lines.append(line + (f" · {_esc(grade)}" if grade else ""))
        rest = len(ordered) - _WATCH_MAX_LINES
        no_price = n_coins - len(ordered)
    else:
        # 가격을 못 받았다 — 거리 없이 등급 높은 순(같은 코인은 등급 가장 높은 것)
        for lv in levels:
            rank = _GRADE_ORDER.get(lv.get("grade"), 9)
            best = rows.get(lv["coin_symbol"])
            if best is None or rank < best[0]:
                rows[lv["coin_symbol"]] = (rank, lv["entry_usd"], lv.get("grade"))
        ordered = sorted(rows.items(), key=lambda kv: (kv[1][0], kv[0]))
        intro = ["현재가를 못 받아 등급순입니다"]
        lines = []
        for sym, (_rank, entry_usd, grade) in ordered[:_WATCH_MAX_LINES]:
            line = f"{_esc(sym)} ${entry_usd:,.6g}"
            lines.append(line + (f" · {_esc(grade)}" if grade else ""))
        rest = len(ordered) - _WATCH_MAX_LINES
        no_price = 0
    tail = [f"그 외 코인 {rest}개" if rest > 0 else "",
            f"현재가 없는 코인 {no_price}개 제외" if no_price > 0 else ""]
    return layout.box(head, intro, lines, tail)


def _clean_symbol(arg: str) -> Optional[str]:
    sym = arg.strip().upper()
    if sym.startswith("KRW-"):
        sym = sym[4:]
    return sym if _SYMBOL_RE.match(sym) else None


def _muted_list_text(muted: list) -> str:
    if not muted:
        return layout.box("<b>제외한 코인이 없습니다</b>", ["끄는 법: /제외 SOL"])
    return layout.box(f"<b>제외한 코인 {len(muted)}개</b>", [" · ".join(muted)],
                      ["되돌리는 법: /해제 SOL"])


def _cmd_mute(conn, arg: str) -> str:
    muted = _load_muted(conn)
    if not arg:
        return _muted_list_text(muted)
    sym = _clean_symbol(arg)
    if not sym:
        return layout.box("<b>코인 이름을 확인해 주세요</b>", ["영문·숫자 1~10자", "예: /제외 SOL"])
    if sym in muted:
        return layout.box("<b>이미 제외한 코인입니다</b>", [f"코인: {sym}"])
    if len(muted) >= _MUTED_MAX:
        return layout.box(f"<b>제외 목록이 가득 찼습니다</b>", [f"최대 {_MUTED_MAX}개", "줄이는 법: /해제 SOL"])
    muted.append(sym)
    db.set_meta(conn, META_MUTED, json.dumps(muted))
    warn = [] if _known_symbol(conn, sym) else ["지금 목록에 없는 코인입니다", "이름을 확인해 주세요"]
    return layout.box("<b>이 코인 알림을 껐습니다</b>", [f"코인: {sym}", f"되돌리는 법: /해제 {sym}"], warn)


def _cmd_unmute(conn, arg: str) -> str:
    muted = _load_muted(conn)
    if not arg:
        return layout.box("<b>되돌릴 코인을 보내 주세요</b>", ["예: /해제 SOL"],
                          ["지금 제외한 코인", " · ".join(muted) or "없음"])
    sym = _clean_symbol(arg)
    if not sym:
        return layout.box("<b>코인 이름을 확인해 주세요</b>", ["영문·숫자 1~10자", "예: /해제 SOL"])
    if sym not in muted:
        return layout.box("<b>제외 목록에 없습니다</b>", [f"코인: {sym}"])
    muted.remove(sym)
    db.set_meta(conn, META_MUTED, json.dumps(muted))
    return layout.box("<b>알림을 다시 켰습니다</b>", [f"코인: {sym}"])


def _cmd_quiet(conn, arg: str) -> str:
    if not arg:
        span = _parse_quiet(db.get_meta(conn, META_QUIET))
        if not span:
            return layout.box("<b>무음 시간이 없습니다</b>", ["정하는 법: /무음 23-8"])
        return layout.box(f"<b>무음 시간 {span[0]}시~{span[1]}시</b>", ["해제하는 법: /무음 끔"])
    if arg.strip().lower() in _QUIET_OFF_WORDS:
        db.set_meta(conn, META_QUIET, "")
        return layout.box("<b>무음 시간을 해제했습니다</b>")
    span = _parse_quiet(arg)
    if not span:
        return layout.box("<b>이렇게 보내 주세요</b>", ["/무음 23-8: 23시부터 8시까지", "/무음 끔: 무음 시간 해제"])
    db.set_meta(conn, META_QUIET, f"{span[0]}-{span[1]}")
    return layout.box(f"<b>무음 시간 {span[0]}시~{span[1]}시</b>",
                      ["터치 알림을 소리 없이 보냅니다", "해제하는 법: /무음 끔"])


def _block_text(conn, key: str, now: float) -> str:
    try:
        until = float(db.get_meta(conn, key) or 0)
    except (TypeError, ValueError):
        until = 0.0
    if until > now:
        return f"{hhmm_kst(until)}까지"
    return "없음"


def _cmd_health(conn, now: float) -> str:
    n_active = len(db.get_active_levels(conn, direction="long"))
    n_touch = db.count_all_alerts_today(conn, day_kst(now), kind="touch")
    fail = db.get_meta(conn, _META_LAST_COLLECT_FAIL)
    status = [
        f"마지막 수집: {_fmt_when(db.get_meta(conn, _META_LAST_COLLECT), now)}",
        f"수집 실패: {_fmt_when(fail, now) if fail else '없음'}",
        f"감시 중 진입가: {n_active}개",
        f"오늘 터치 알림: {n_touch}건",
    ]
    rows = conn.execute(
        "SELECT COALESCE(NULLIF(source, ''), 'tradingview') AS src, COUNT(*) AS n "
        "FROM levels WHERE collected_at >= ? GROUP BY src ORDER BY n DESC, src",
        (now - 7 * 86400,)).fetchall()
    week = ["최근 7일 신규 수집"]
    week += [f"{_esc(_SOURCE_LABELS.get(r['src'], r['src']))}: {r['n']}건" for r in rows[:12]] or ["없음"]
    span = _parse_quiet(db.get_meta(conn, META_QUIET))
    return layout.box("<b>봇 상태</b>", status, week, [
        f"TradingView 차단: {_block_text(conn, _META_TV_BLOCKED, now)}",
        f"텔레그램 차단: {_block_text(conn, _META_TG_BLOCKED, now)}",
        f"제외 코인: {len(_load_muted(conn))}개",
        f"무음 시간: {f'{span[0]}시~{span[1]}시' if span else '없음'}"])


def _parse_command(text) -> Optional[tuple]:
    """'/대기@봇이름 인자' → ('대기', '인자'). 명령이 아니면 None."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text.startswith("/") or len(text) < 2:
        return None
    head, _, arg = text.partition(" ")
    name = head[1:].split("@", 1)[0].strip().lower()
    if not name:
        return None
    return name, arg.strip()


def _reply_for(conn, now: float, name: str, arg: str, fetch_prices: Callable) -> str:
    cmd = _ALIASES.get(name)
    if cmd == "watch":
        return _cmd_watch(conn, now, fetch_prices)
    if cmd == "mute":
        return _cmd_mute(conn, arg)
    if cmd == "unmute":
        return _cmd_unmute(conn, arg)
    if cmd == "health":
        return _cmd_health(conn, now)
    if cmd == "quiet":
        return _cmd_quiet(conn, arg)
    if cmd == "help":
        return _HELP
    return layout.box("<b>모르는 명령입니다</b>", [f"보낸 명령: /{_esc(name[:16])}", "/도움 을 보내면 목록이 나옵니다"])


# ── 수신·발송 ────────────────────────────────────────────────────────

def _default_fetch_updates(offset: int, limit: int = 100) -> list:
    """getUpdates 1콜. 실패는 RuntimeError(토큰이 지워진 문구)로 알린다."""
    token = settings.secret("TELEGRAM_BOT_TOKEN")
    params = {"timeout": 0, "limit": limit, "allowed_updates": json.dumps(["message"])}
    if offset:
        params["offset"] = offset
    try:
        resp = requests.get(_UPDATES_API.format(token=token), params=params,
                            timeout=settings.get("http_timeout_sec"))
        data = resp.json() if resp.status_code == 200 else None
    except Exception as e:  # noqa: BLE001 - 예외 문구에 요청 URL(토큰)이 실릴 수 있다
        raise RuntimeError(telegram._redact(f"{type(e).__name__}: {e}", token)) from None
    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError(f"getUpdates HTTP {resp.status_code}")
    result = data.get("result")
    return result if isinstance(result, list) else []


def _default_send(text: str, reply_to_message_id=None):
    return telegram.send(text, urgency="low", reply_to_message_id=reply_to_message_id)


def _save_offset(conn, update_id: int) -> None:
    db.set_meta(conn, META_OFFSET, str(update_id))
    conn.commit()   # 회차 뒷부분이 죽어도 같은 명령에 두 번 답하지 않게 바로 확정


def process_commands(conn, now: float, fetch_updates: Optional[Callable] = None,
                     send: Optional[Callable] = None,
                     fetch_prices: Optional[Callable] = None) -> dict:
    """쌓인 텔레그램 메시지를 읽어 명령에 답한다. 회차당 1번. 예외를 던지지 않는다.

    fetch_updates(offset, limit) -> update 목록 / send(text, reply_to_message_id) /
    fetch_prices(markets, timeout) -> {market: 원화가격} 는 테스트 주입용.
    반환 {"handled": 답한 명령 수, "ignored": 넘긴 메시지 수}.
    """
    out = {"handled": 0, "ignored": 0}
    token = ""
    try:
        token = settings.secret("TELEGRAM_BOT_TOKEN")
        chat_id = settings.secret("TELEGRAM_CHAT_ID")
        if fetch_updates is None and (not token or not chat_id):
            return out          # 토큰 없는 환경(로컬·테스트)에서는 네트워크를 쓰지 않는다
        if not chat_id:
            return out          # 누구 명령인지 확인할 수 없으면 아무것도 처리하지 않는다
        fetch_updates = fetch_updates or _default_fetch_updates
        send = send or _default_send
        fetch_prices = fetch_prices or upbit.fetch_prices
        max_handle = int(settings.get("commands_max_per_cycle"))
        max_age = float(settings.get("commands_max_age_sec"))

        try:
            last_id = int(db.get_meta(conn, META_OFFSET) or 0)
        except (TypeError, ValueError):
            last_id = 0         # 깨진 값 — 처음부터(텔레그램이 보관 중인 것만 온다)
        updates = fetch_updates(last_id + 1 if last_id else 0, 100)
        if not isinstance(updates, list):
            return out

        consumed = False
        for upd in updates:
            if out["handled"] >= max_handle:
                break           # 남은 것은 다음 회차에(읽은 위치를 넘기지 않는다)
            try:
                uid = int(upd["update_id"])
            except Exception:  # noqa: BLE001 - 형식이 다른 항목은 위치를 알 수 없어 건너뜀
                continue
            if last_id and uid <= last_id:
                continue
            msg = upd.get("message") if isinstance(upd.get("message"), dict) else {}
            chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
            parsed = _parse_command(msg.get("text"))
            try:
                age = now - float(msg.get("date") or 0)
            except (TypeError, ValueError):
                age = max_age + 1
            if str(chat.get("id")) != str(chat_id) or parsed is None or age > max_age:
                out["ignored"] += 1
                _save_offset(conn, uid)
                last_id, consumed = uid, True
                continue
            try:
                reply = _reply_for(conn, now, parsed[0], parsed[1], fetch_prices)
            except Exception as e:  # noqa: BLE001 - 명령 하나의 실패가 나머지를 막지 않게
                logger.warning("[명령] /%s 처리 실패: %s", parsed[0][:20],
                               telegram._redact(f"{type(e).__name__}: {e}", token))
                reply = "처리하지 못했습니다. 잠시 뒤 다시 보내 주세요."
            # 읽은 위치를 먼저 확정한 뒤 답한다 — 답 발송이 실패해도 같은 명령을
            # 다음 회차에 다시 실행하지 않는다(대표가 다시 보내면 된다).
            _save_offset(conn, uid)
            last_id, consumed = uid, True
            out["handled"] += 1
            try:
                send(reply, msg.get("message_id"))
            except Exception as e:  # noqa: BLE001
                logger.warning("[명령] 답장 발송 실패: %s",
                               telegram._redact(f"{type(e).__name__}: {e}", token))

        if consumed:
            # 텔레그램 쪽에도 '여기까지 읽음'을 알린다 — meta 는 잡이 끝난 뒤 커밋백돼야
            # 다음 회차로 넘어가므로, 잡이 중간에 죽으면 같은 명령을 다시 받게 된다.
            try:
                fetch_updates(last_id + 1, 1)
            except Exception:  # noqa: BLE001 - 확인 실패는 무해(다음 회차가 offset 으로 거른다)
                pass
        if out["handled"] or out["ignored"]:
            logger.info("[명령] 처리 %d건 · 넘김 %d건", out["handled"], out["ignored"])
    except BaseException as e:  # noqa: BLE001 - 명령 처리가 회차를 죽이면 안 된다
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        logger.warning("[명령] 확인 실패(다음 회차에 다시): %s",
                       telegram._redact(f"{type(e).__name__}: {e}", token))
    return out
