"""2027-01-01 고도화로 새로 생긴 메시지를 테스트 채팅방에 한 번씩 보낸다(1회성 확인용).

- 운영 DB 는 **읽기 전용**으로만 연다(/대기·/상태 답장과 브리핑 추가 줄을 실제 값으로 보여 주기 위함).
  alerts_log·meta 에 아무것도 쓰지 않는다 — 테스트 발송이 운영 통계에 섞이지 않는다.
- 기본은 dry-run(출력만). 실제 발송은 `--send`.

보내는 것: ① 안내 ② 예시 터치 알림 ③ 그 알림에 붙는 무음 답글 4종(2차 진입가·목표 도달·횡보·
작성자 조기 종료) ④ 명령 답장 4종(/대기 /상태 /제외 /도움) ⑤ 모닝 브리핑 추가 줄 ⑥ 봇 멈춤 경보.
"""
import argparse
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import settings  # noqa: E402
from notify import commands, telegram  # noqa: E402
from notify import morning_brief as mb  # noqa: E402
from scripts import send_alert_preview as base  # noqa: E402
from scripts import watchdog  # noqa: E402

NOTICE = ("🧪 고도화 테스트 — 실제 알림 아님\n"
          "아래는 오늘 새로 생긴 메시지 예시입니다")
URL = base.REP["post_url"]


def _ro_conn():
    p = os.path.abspath(settings.get("db_path")).replace("\\", "/")
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def build() -> list:
    """[(라벨, 본문, 소리, 답글 여부)] — 답글 여부가 True 면 예시 터치 알림에 답글로 붙는다."""
    now = time.time()
    e = base.REP["entry_usd"] * base.USDT_KRW
    out = [("예시 터치 알림(기존 양식)", base.render(), "high", False),
           ("답글 · 2차 진입가", telegram.render_second_entry_reply("XRP", e * 0.96, e * 0.958, URL), "low", True),
           ("답글 · 1차 목표 도달", telegram.render_tp_partial_alert(
               "XRP", 1, 2, base.REP["tp_usd"] * base.USDT_KRW, e, post_url=URL,
               next_tp_krw=1.7704 * base.USDT_KRW, breakeven=True), "low", True),
           ("답글 · 횡보", telegram.render_stall_reply("XRP", 3.5 * 86400, e * 0.988, e, URL), "low", True),
           ("답글 · 작성자 조기 종료", telegram.render_cancel_reply("XRP", "채널", URL), "low", True)]
    try:
        conn = _ro_conn()
    except Exception as ex:  # noqa: BLE001
        print(f"DB 열기 실패 — 명령 답장·브리핑 예시는 생략: {type(ex).__name__}")
        conn = None
    if conn is not None:
        from monitor import upbit
        for name, arg in (("watch", ""), ("health", ""), ("mute", ""), ("help", "")):
            try:
                body = commands._reply_for(conn, now, name, arg, upbit.fetch_prices)
                out.append((f"명령 답장 · /{name}", body, "low", False))
            except Exception as ex:  # noqa: BLE001
                print(f"/{name} 예시 생략: {type(ex).__name__}: {ex}")
        try:
            rows = mb._movers_lines(conn, now, settings.get("http_timeout_sec"))
            if rows:
                out.append(("모닝 브리핑에 추가되는 줄", "\n".join(rows), "low", False))
        except Exception as ex:  # noqa: BLE001
            print(f"브리핑 예시 생략: {type(ex).__name__}: {ex}")
        conn.close()
    out.append(("봇 멈춤 경보(45분 넘게 회차가 없을 때)", watchdog.render_alert(52.0, now - 52 * 60),
                "low", False))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--send", action="store_true", help="텔레그램으로 실제 발송")
    a = ap.parse_args(argv)
    items = build()
    for label, body, _, _ in items:
        print(f"\n── {label}\n{body}")
    if not a.send:
        print("\n(dry-run — 발송하지 않음. 실제 발송은 --send)")
        return 0
    ok = bool(telegram.send(NOTICE, urgency="low"))
    parent = None
    for label, body, urgency, is_reply in items:
        time.sleep(1.2)
        text = body if parent is None else f"🧪 <b>{label}</b>\n{body}"
        mid = telegram.send(text, urgency=urgency if parent is None else "low",
                            reply_to_message_id=parent if is_reply else None)
        ok = ok and bool(mid)
        if parent is None:
            parent = mid
    print(f"\n발송 결과: {'전부 성공' if ok else '일부 실패'} ({len(items) + 1}통)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
