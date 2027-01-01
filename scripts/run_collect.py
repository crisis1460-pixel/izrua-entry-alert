#!/usr/bin/env python3
"""
수집 잡 엔트리포인트 (4시간마다 — cron-job.org → GitHub Actions).

흐름: 유니버스(top200∩업비트KRW) → 심볼별 TradingView 아이디어 → entry 추출
→ 등급 산정 → 레벨 DB 저장. entry 있는 글은 전부 저장(알림 필터는 가격체크 잡 담당).

사용:
  python scripts/run_collect.py                  # 전체 유니버스
  python scripts/run_collect.py --symbols BTC,LINK   # 지정 심볼만 (스모크 테스트)
  python scripts/run_collect.py --limit 5        # 상위 N개만
"""

import argparse
import json
import logging
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

from collector import coingecko, news_rank, telegram_source, tradingview, watcher_stats
from collector.extractor import (judgment_window_hours, nonsetup_reason, parse_setup,
                                 parse_timeframe_hours)
from collector.grading import calculate_grade_with_breakdown
from collector.locale_terms import to_english_labels
from config import settings
from notify import news_brief, telegram
from storage import db

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("alert.collect")

from utils.time_kst import KST as _KST, day_kst as _day_kst


# ── 글 삭제 감지 (2026-07-26, ACCURACY_DB_PLAN 안티게이밍) ──────────────
# 하루 총 요청 캡 (2026-07-27, 개발자B, 교차감사 m-A6 확정) ───────────────
# 왜 '게이트'가 아니라 '요청 수'를 세는가:
#   진전 게이트(last_deletion_check_day - n_checked>0 일 때만 set, 아래 함수 하단
#   주석 참고)는 "그날 최소 1건이라도 확정 판정이 나왔는가"만 본다. 전원 판정
#   보류(None)면 게이트가 안 걸려 다음 "수집 회차"(4시간마다, 하루 최대 6회)마다
#   재시도한다 - 그런데 그 재시도 한 번마다 최대 deletion_check_daily_limit(5)건의
#   실제 TradingView 요청을 태운다. 하루 예산 산식이 원래 "1회·최대 5요청"이었던
#   전제가 "6회차 × 5요청 = 최대 30요청/일"로 불어난다(수집 루프 앞단에 있어 403
#   기아를 앞당길 수 있다는 것도 양측 확증). 게이트를 "요청 성공 여부"가 아니라
#   "요청을 시도했는가"로 되돌리면 m-A2(원래 회귀 - 전원 보류 시 영구 0건)가
#   재발하므로, 게이트는 그대로 두고 완전히 별도 축인 '요청 총량'만 하루 단위로
#   하드 캡한다(설정값이 아니라 모듈 상수 - 사용자가 설정을 올려도 이 캡은
#   못 넘게 하는 것이 목적이라 settings 로 노출하지 않는다).
_DELETION_CHECK_REQ_COUNT_KEY_PREFIX = "deletion_check_req_count_"
_DELETION_CHECK_DAILY_REQUEST_CAP = 10  # 6회차×5요청(=30) 시나리오를 이 아래로 강제
_DELETION_CHECK_REQ_META_KEEP_DAYS = 3  # 이 캡은 '오늘'만 보므로 며칠치만 남기면 충분


def _check_deletions(conn, timeout: float) -> int:
    """종결된 레벨의 post_url 생존을 하루 상한만큼 확인. 반환: 삭제 확정 건수.
    하루 1회만 수행(수집이 4시간마다 도는 것과 별개로 - meta 로 날짜 게이트),
    확인 건수는 settings.deletion_check_daily_limit 로 제한한다(비용 방어).

    2026-07-27 수리(개발자B, 교차감사 m-A6 확정): 위 '진전 게이트'만으로는 전원
    판정 보류(None)가 이어지는 날 하루 최대 6회차 × 5요청 = 30요청까지 재시도가
    증폭될 수 있다(모듈 상수 설명 참고). 여기서는 그 재시도들이 하루 총
    _DELETION_CHECK_DAILY_REQUEST_CAP 건을 넘지 않도록 별도로 카운트·차단한다."""
    now = time.time()
    day = _day_kst(now)
    if db.get_meta(conn, "last_deletion_check_day") == day:
        return 0

    req_count_key = _DELETION_CHECK_REQ_COUNT_KEY_PREFIX + day
    used_today = int(db.get_meta(conn, req_count_key, "0") or "0")
    remaining_budget = _DELETION_CHECK_DAILY_REQUEST_CAP - used_today
    if remaining_budget <= 0:
        logger.info("[삭제확인] 하루 요청 캡(%d) 소진 - 오늘은 더 시도하지 않음(진전 게이트와 별개)",
                    _DELETION_CHECK_DAILY_REQUEST_CAP)
        return 0

    limit = min(settings.get("deletion_check_daily_limit"), remaining_budget)
    recheck_sec = settings.get("deletion_recheck_after_days") * 86400
    candidates = db.get_deletion_check_candidates(conn, limit, recheck_sec)
    if not candidates:
        db.set_meta(conn, "last_deletion_check_day", day)
        return 0
    n_deleted = n_checked = n_requests = 0
    blocked = False
    for i, cand in enumerate(candidates):
        if tradingview.is_blocked():
            logger.warning("[삭제확인] 차단 쿨다운 감지 - 남은 %d건 다음 회차로 연기",
                           len(candidates) - i)
            blocked = True
            break
        if i > 0:
            time.sleep(1.0)  # 상세 방문과 동일한 페이싱 원칙(모듈 sleep 계약 준수)
        result = tradingview.check_post_deleted(cand["post_url"], timeout)
        n_requests += 1  # 결과가 None 이어도 실제 요청은 나갔으므로 캡에는 반영한다
        if result is None:
            continue  # 판정 보류 - deleted_checked_at 갱신 안 함, 다음 순번에 재확인
        db.mark_deletion_checked(conn, cand["id"], result, now)
        n_checked += 1
        if result:
            n_deleted += 1
            logger.info("[삭제확인] 삭제 확정: id=%s author=%s", cand["id"], cand.get("author"))
    if n_requests:
        db.set_meta(conn, req_count_key, str(used_today + n_requests))
    # 2026-07-26 실전 버그 수리: 차단으로 중도 break 했을 때도 게이트를 set 해버려서,
    # "0건 확인"인데 하루 게이트가 소진되고 후보(그날 26건)가 통째로 다음날로
    # 밀리는 사고가 있었다. 로그 문구("다음 회차로 연기")대로, 차단 시엔 게이트를
    # set 하지 않는다 - 정상 순회 완료(또는 애초에 후보 없음)일 때만 하루 게이트 소진.
    #
    # 2026-07-27 수리(개발자B, 교차감사 A-M2 확정): 위 수정만으로는 부족했다 - 결과가
    # 전부 None(판정 보류, tradingview.check_post_deleted 가 "모르겠다"고 응답)이면
    # 차단이 아니어도(blocked=False) 정상 순회를 '완료'한 것으로 처리돼 게이트가
    # 소진됐다. 그런데 None 은 deleted_checked_at 을 갱신 안 하므로(위 continue 참고)
    # 후보 정렬(get_deletion_check_candidates 의 "미확인 우선, collected_at ASC")이
    # 결정적이라 다음날도 '같은' 후보 5건이 다시 뽑히고 또 전부 None 이면 - 게이트만
    # 매일 태워지고 실제 확인은 영원히 0건이었다(3일째 실적 0건의 근본 원인).
    # 이제 "진전이 있었을 때만"(n_checked > 0) 게이트를 태운다 - 후보가 아예 없던
    # 경우는 위에서 이미 별도로 처리·반환했으므로 여기 도달했다는 것 자체가
    # "후보는 있었다"는 뜻이라 원래 기준(n_checked > 0 or not candidates)이 자연히
    # n_checked > 0 하나로 좁혀진다.
    # 전원 None 이어도 게이트를 안 태우면 다음 "수집 회차"(cron 4시간 간격)가 바로
    # 재시도한다 - 무한 재시도가 아니라 하루 최대 6회(24h / 4h)로 유계돼 있다.
    if not blocked and n_checked > 0:
        db.set_meta(conn, "last_deletion_check_day", day)
    if n_checked:
        logger.info("[삭제확인] %d건 확인 (삭제 %d건)", n_checked, n_deleted)
    return n_deleted


# ── TradingView 확정 차단 즉시 알림 (2026-07-26 과제2) ─────────────────
# 날짜별 카운터 meta 키 접두사 - 경보 발송(_maybe_alert_block)과 정리
# (_prune_tv_block_alert_meta) 양쪽에서 공유해 접두사가 어긋날 일이 없게 한다.
_TV_BLOCK_ALERT_KEY_PREFIX = "tv_block_alert_count_"

# 차단 쿨다운 만료 epoch 영속화 키 (2026-07-28) — 모듈 전역 변수는 회차(프로세스)를
# 못 넘어 "30분 쿨다운"이 지켜지지 않았다. collector.tradingview.restore_block_state 참고.
_TV_BLOCKED_UNTIL_KEY = "tv_blocked_until"
_TG_BLOCKED_UNTIL_KEY = "tg_blocked_until"  # 2026-07-28 수리: telegram_source 대칭 영속화

# 수집 순환 재개 지점(원본 유니버스 기준 절대 인덱스) — 차단 기아 방지 (2026-07-27)
_UNIVERSE_OFFSET_META = "collect_universe_offset"
_TV_DETAIL_CHECKED_META = "tv_detail_checked"   # {url: 연 시각} — 잘림 보강 재방문 방지


def _load_detail_checked(conn, now: float) -> dict:
    """한 번 상세를 연 URL 기록(meta). 보관 기간이 지난 것은 버린다. 깨졌으면 빈 dict."""
    keep = float(settings.get("tv_detail_checked_keep_days") or 9) * 86400
    try:
        raw = json.loads(db.get_meta(conn, _TV_DETAIL_CHECKED_META) or "{}")
        return {u: float(t) for u, t in raw.items() if now - float(t) < keep}
    except (TypeError, ValueError, AttributeError):
        return {}


def _known_post_urls(conn, now: float) -> set:
    """이미 levels 에 들어온 TradingView 글 URL(최근 보관 기간) — 상세를 다시 열 필요 없다."""
    keep = float(settings.get("tv_detail_checked_keep_days") or 9) * 86400
    rows = conn.execute(
        "SELECT post_url, raw_text FROM levels WHERE post_url IS NOT NULL AND collected_at >= ?",
        (now - keep,)).fetchall()
    cap = int(settings.get("tv_list_desc_cap") or 0)
    out = set()
    for url, raw in rows:
        # 잘린 본문(500자)에서 만들어진 레벨은 제외 — 전문을 한 번 받아 TP·손절을 채운다.
        desc = raw.split("\n", 1)[1] if raw and "\n" in raw else ""
        if raw and cap > 0 and cap - 5 <= len(desc) <= cap + 5:
            continue
        out.add(url)
    return out


def _save_universe_offset(conn, offset: int, done_i: int, total: int) -> None:
    """수집 루프의 재개 지점을 '원본 유니버스 기준 절대 인덱스'로 meta 에 기록한다.

    2026-07-27 교차감사 M1: 예전엔 이 저장이 루프 '뒤'에만 있어서, 하드킬
    (run_cycle.py 의 subprocess timeout 12분)로 프로세스가 죽으면 저장 자체가
    실행되지 않았고 - 설령 실행됐어도 회차 전체가 한 트랜잭션이라 함께 롤백됐다.
    그래서 다음 회차가 같은 지점을 또 돌았다. 이제 중간 커밋마다 함께 기록한다.

    done_i = 회전된 목록에서 '방금 처리를 마친' 심볼의 인덱스 → 재개는 그 다음부터.
    한 바퀴를 다 돌았으면(done_i+1 == total) 0 — 루프 뒤의 완주 처리와 같은 값이라
    "중간 커밋이 마지막 심볼에 걸린 회차"만 재개 지점이 달라지는 모순이 안 생긴다.
    """
    nxt = done_i + 1
    value = "0" if nxt >= total else str((offset + nxt) % total)
    db.set_meta(conn, _UNIVERSE_OFFSET_META, value)


def _maybe_alert_block(conn, now: float) -> None:
    """이번 수집 주기 중 확정 차단(403/429/캡차/1020)이 감지됐으면 하루 상한 내에서
    즉시 경고. 수집 급감 경고(24시간 뒤에야 울림)보다 빠른 신호 - 단 사용자가
    알림 과다를 싫어하므로 하루 1회(tv_block_alert_daily_limit=1)로 강하게 억제."""
    reason = tradingview.hard_block_detected()
    if reason is None:
        return
    day = _day_kst(now)
    limit = settings.get("tv_block_alert_daily_limit")
    if limit <= 0:
        return
    sent_today = int(db.get_meta(conn, _TV_BLOCK_ALERT_KEY_PREFIX + day, "0") or "0")
    if sent_today >= limit:
        return
    text = telegram.render_tv_block_alert(reason)
    if telegram.send(text):
        db.set_meta(conn, _TV_BLOCK_ALERT_KEY_PREFIX + day, str(sent_today + 1))
        logger.warning("[차단경보] 확정 차단(%s) 감지 - 경고 발송(오늘 %d/%d회)",
                       reason, sent_today + 1, limit)


def _prune_daily_counter_meta_by_prefix(conn, prefix: str, day: str, keep_days: int) -> int:
    """접두사_YYYY-MM-DD 형태 날짜별 카운터 meta 키 정리 공통 구현(내부 헬퍼).

    LIKE 대신 substr 두 번으로 접두사를 자른다 - 접두사 안에 '_' 가 있어 LIKE
    패턴으로 쓰면 SQL 와일드카드(임의 1글자)로 해석돼 의도보다 헐겁게 매칭된다.
    남은 부분은 ISO 날짜(YYYY-MM-DD)라 사전식 문자열 비교가 곧 시간순 비교와
    같다(storage.db.prune_daily_stats 와 동일한 컷오프 계산 방식). 반환: 삭제한
    키 개수."""
    cutoff = (datetime.fromisoformat(day) - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    prefix_len = len(prefix)
    cur = conn.execute(
        "DELETE FROM meta WHERE substr(key, 1, ?) = ? AND substr(key, ?) < ?",
        (prefix_len, prefix, prefix_len + 1, cutoff),
    )
    return cur.rowcount


def _prune_tv_block_alert_meta(conn, day: str, keep_days: int) -> int:
    """날짜별 차단경보 카운터(tv_block_alert_count_YYYY-MM-DD) meta 키 정리
    (2026-07-26 과제2 - 감사 minor). 날짜가 지나도 옛 키가 안 지워지면 meta
    테이블이 무한 증가한다. storage/db.py 에 범용 prune 헬퍼를 새로 얹지 않고
    (개발자 A 병렬 작업 중 - 파일 경계 원칙) 이 파일 안에서 직접 SQL로 해결한다.

    2026-07-27 - 삭제확인 요청캡(_DELETION_CHECK_REQ_COUNT_KEY_PREFIX) 정리에도
    같은 SQL 이 필요해져 공통부를 _prune_daily_counter_meta_by_prefix 로 뽑았다.
    이 함수는 그 얇은 래퍼로 남긴다 - scripts/test_cycle.py(다른 세션 소유)가 이
    이름·시그니처(conn, day, keep_days)를 직접 호출하므로 변경 금지. 매 수집
    회차 가볍게 수행. 반환: 삭제한 키 개수."""
    return _prune_daily_counter_meta_by_prefix(conn, _TV_BLOCK_ALERT_KEY_PREFIX, day, keep_days)


# ── 진입가 sanity 용 현재가 폴백 (2026-09-13 B1) ────────────────────────
# 왜 필요한가: 08-17 부터 collector.coingecko.build_universe 는 업비트 KRW 전 종목을
# 유니버스로 쓰고, CoinGecko 상위 N 밖 코인은 price_usd=None 으로 편입한다. 그런데
# collector.extractor._sanity 는 "현재가를 모르면 통과"(판단보류)라서, 그 코인들은
# 진입가 sanity 관문이 통째로 사라진 상태였다. 실제 사고: Roddy01SIGNALSPROVIDER
# 채널의 "Entry point: yellow … 👉Leverage … 12.5" 글에서 레버리지 배수 12.5 가
# GMT/MOODENG/MASK/KNC 의 진입가로 저장돼 즉시 터치 판정 → 오알림 5건.
# 해법: CoinGecko 달러가가 없으면 업비트 KRW 현재가 ÷ USDT-KRW 환율로 USD 현재가를
# 만들어 sanity 에 쓴다. 환율·시세는 수집 루프 전체에서 이미 1회만 조회하므로
# (동명이인 가드가 쓰는 그 조회) 코인당 추가 API 호출은 0 이다.
def _usd_price_fallback(upbit_krw_price, usdt_krw):
    """업비트 KRW 현재가 ÷ USDT-KRW 환율 → USD 현재가 추정. 불가하면 None.

    None 을 돌려주면 호출부는 종전 동작(sanity 판단보류=통과)으로 되돌아간다 —
    조회 실패가 수집 자체를 막아선 안 되기 때문(fail-open). 그 경우 호출부가
    logger.warning 을 남긴다."""
    try:
        if not upbit_krw_price or not usdt_krw:
            return None
        if upbit_krw_price <= 0 or usdt_krw <= 0:
            return None
        return upbit_krw_price / usdt_krw
    except TypeError:
        return None


def _sanity_price(coin: dict):
    """이 코인의 진입가 sanity 기준가(USD). CoinGecko 달러가 우선, 없으면 폴백.

    폴백 키(price_usd_fallback)는 main() 이 유니버스에 심는다. 등급 산정에 쓰는
    current_price 는 일부러 손대지 않는다 — 배점표의 의미(CoinGecko 기준가)를
    바꾸지 않고 sanity 관문만 되살리는 것이 이 수리의 범위다."""
    return coin.get("price_usd") or coin.get("price_usd_fallback")


# ── 글 1건 → 레벨 저장 (입력원 공통 경로) ──────────────────────────────
def _ingest_idea(conn, coin: dict, idea: dict, author_stats: dict, timeout: float,
                 source: str = "tradingview", lookup_followers: bool = True,
                 skip_counts: dict = None, entry_override: float = None):
    """글 1건을 파싱→등급→저장까지 처리. 반환 (셋업 있었나, 신규 저장인가).

    2026-07-26 수리: 글 1건의 파싱/등급/저장 오류가 사이클 전체 커밋을 굴리지 못하게
    격리 - collector/tradingview.py _items_to_ideas 의 아이템별 격리 원칙을 하류
    (파싱~저장)까지 확장한다. 실패 건은 로그만 남기고 다음 아이디어로 계속.

    2026-07-27 카드 #14: 텔레그램 소스가 같은 하류(파서→등급→클러스터→적중DB)를
    무수정 재사용하도록 이 함수로 뽑았다. 입력원별로 갈리는 건 딱 둘 —
      · source: levels.source 에 남겨 사후에 "어느 소스가 잘 맞나"를 가른다.
      · lookup_followers: 팔로워 조회는 TradingView 프로필 페이지 전용이라
        텔레그램 채널 작성자에 대고 부르면 무의미한 TV 요청(=차단 위험)만 늘어난다.

    skip_counts: 호출자가 넘기면 {"short": N} 로 스킵 건수를 누적(집계용, 선택).
    """
    try:
        text = f"{idea['title']}\n{idea['description']}"
        # sanity 기준가는 CoinGecko 달러가 → 업비트 폴백가 순 (2026-09-13 B1).
        # 작성자 방향 태그(TradingView direction 1/2)를 추출기에 넘긴다 (2026-09-27
        # 감사 C-D ①). 태그가 없으면(텔레그램·중립 0) 종전 호출 그대로 — 인자를 아예
        # 안 넘겨 구 시그니처 대역(테스트 목)과도 호환된다.
        _tv_dir = idea.get("direction")
        if _tv_dir in ("long", "short"):
            setup = parse_setup(text, current_price=_sanity_price(coin), direction_hint=_tv_dir)
        else:
            setup = parse_setup(text, current_price=_sanity_price(coin))
        if not setup or not setup.get("entry"):
            return False, False
        # 분할 진입의 2차 진입가 (2027-01-01) — 같은 글의 손절·목표를 그대로 쓰고 진입가만
        # 바꾼 레벨을 하나 더 만든다. 롱이고, 1차보다 낮고(최대 30%), 손절보다 높을 때만.
        if entry_override is not None:
            _e1, _sl1 = setup["entry"], setup.get("sl")
            if (setup.get("direction") != "long" or not (_e1 * 0.7 <= entry_override < _e1)
                    or (_sl1 and entry_override <= _sl1)):
                return True, False
            setup = dict(setup, entry=entry_override)
        # 비셋업 글 스킵 (2026-09-27 감사 C-R/C-C, 스위치 extract_nonsetup_skip) —
        # 결과보고·"NOT signals"·본문 티커 불일치. short 스킵과 같은 반환 규약:
        # had_setup=True 로 돌려 텔레그램 루프가 뉴스로 오분류하지 않게 한다.
        _ns = nonsetup_reason(text, coin.get("symbol"))
        if _ns:
            logger.info("[수집] %s 비셋업 글 스킵(%s): %s", coin.get("symbol"), _ns,
                        idea.get("url"))
            if skip_counts is not None:
                skip_counts["nonsetup"] = skip_counts.get("nonsetup", 0) + 1
            return True, False
        # short 시그널 수집 배제 (2026-09-13 Q3, 사용자 결정) — 근거는
        # config/settings.py "collect_short_enabled" 주석 참고: short 119건이
        # 터치/알림 0건이었고 monitor/price_check.py 는 애초에 long 만 감시한다.
        # 팔로워 조회·등급 산정·저장 전에 걸러 비용을 아낀다. had_setup=True 로
        # 돌려줘야(=False 아님) 텔레그램 루프의 `had_setup is False` 뉴스 알림
        # 분기가 정상 시그널을 뉴스로 오분류하지 않는다.
        if setup["direction"] == "short" and not settings.get("collect_short_enabled"):
            if skip_counts is not None:
                skip_counts["short"] = skip_counts.get("short", 0) + 1
            return True, False
        stats_row = author_stats.get(idea.get("author") or "", {})
        _db_followers = stats_row.get("followers")
        followers = _db_followers if _db_followers is not None else idea.get("author_followers")
        if followers is None and lookup_followers and idea.get("author"):
            followers = tradingview.fetch_author_followers(idea["author"], timeout)
        # 팔로워 하한 (2027-01-01 대표 결정 "팔로워 너무 적으면 제외", 기준 30명).
        # 근거: 09-28 이후 확정 터치 215건 중 30명 미만은 63건 중 6건 도달(10%),
        # 그 위 구간은 17~33%. 팔로워를 모르는 글(조회 예산 소진·텔레그램)은 통과.
        _min_f = settings.get("collect_min_followers") or 0
        if (source == "tradingview" and _min_f and followers is not None
                and followers < _min_f):
            if skip_counts is not None:
                skip_counts["low_follower"] = skip_counts.get("low_follower", 0) + 1
            return True, False
        # 작성자 실적 가점 (2026-08-01 S10 v3 안2) — 자기 DB 종결 실적을 채점 직전
        # 조회해 전달. 콜드스타트(n<5)는 grading 쪽 게이트가 0점(중립) 처리.
        closed_n, closed_hits = db.author_closed_stats(conn, idea.get("author"))
        grade, score, rr, bd = calculate_grade_with_breakdown(
            followers, setup["direction"], setup["entry"],
            setup.get("sl"), setup.get("tp"), coin.get("price_usd"),
            author_closed_n=closed_n, author_closed_hits=closed_hits,
            tp_ladder_count=setup.get("tp_ladder_count"),  # 2026-08-15 v5 사다리 감점
        )
        tf_hours = parse_timeframe_hours(text)
        level = {
            "signal_key": db.make_signal_key(
                coin["symbol"], setup["entry"], idea.get("author"), idea.get("url"),
                source=source),
            "judgment_window_hours": judgment_window_hours(
                tf_hours, setup["entry"], setup.get("tp")),
            "timeframe_hours": tf_hours,
            "raw_text": text,  # 원문 저장 → 파서 개선 시 재파싱 치유 (reparse_all)
            "coin_symbol": coin["symbol"],
            "ticker": coin["ticker"],
            "direction": setup["direction"],
            "entry_usd": setup["entry"],
            "sl_usd": setup.get("sl"),
            "tp_usd": setup.get("tp"),
            "tp_ladder_count": setup.get("tp_ladder_count") or 0,  # 표시 전용(1/N단계)
            "tps_usd": json.dumps(setup.get("tps_all") or []),     # 전체 TP 목록 JSON
            "rr": round(rr, 2) if rr is not None else None,
            "grade": grade,
            "score": score,
            "score_breakdown": json.dumps(bd),
            "grade_ver": settings.get("grade_formula_ver"),
            "author": idea.get("author"),
            "author_followers": followers,
            "author_hit_rate": stats_row.get("hit_rate"),
            "author_hit_count": stats_row.get("hit_count"),
            # author_stats 전체가 비면(토큰 없음/아티팩트 로드 실패) '알 수 없음' —
            # None 을 흘려 upsert COALESCE 가 기존 값을 보존한다. 로드 성공 시 부재
            # 작성자는 진짜 비화이트(False → 0 확정). (2026-08-07 재검토 C1 재수정)
            "author_whitelisted": (stats_row.get("whitelisted", False)
                                   if author_stats else None),
            "mcap_rank": coin.get("rank"),
            "mcap_tier_icon": coin.get("tier_icon"),
            "post_url": idea.get("url"),
            "post_age_minutes": idea.get("age_minutes"),
            "collected_at": time.time(),
            "source": source,
        }
        # 무장 상태를 **수집 시점 가격**으로 바로 기록 (2026-09-27 리뷰 #1).
        # 종전엔 다음 가격체크 회차의 현재가로 첫 판정하면서 armed_at=collected_at 을
        # 찍어, (A) 진입가 아래에서 수집된 뒤 그 사이 위로 올라가면 수집 직후 저가로
        # 즉시 터치되고 (B) 위에서 수집돼 실제로 닿은 뒤 다시 내려가 있으면 armed=0 으로
        # 잠겨 진짜 터치가 사라졌다(08-15 이후 복원: A 7건 · B 3건). 기준가는 sanity 와
        # 업비트 환산가(아래). 가격 미상이면 None → 가격체크 첫 판정.
        # 기준가는 가격체크와 같은 업비트 환산가. 없으면 CoinGecko 가로 하되 진입가
        # ±3% 안이면 기준 차이로 뒤집힐 수 있어 None(가격체크 첫 판정)으로 둔다.
        _e = setup.get("entry")
        # 업비트가도 회차 시작에 한 번 받은 값이라 저장 시점(수집 ~10분 뒤)과 어긋난다 —
        # 진입가 ±3% 안이면 둘 다 보류(09-28 디버깅: 수집 중 급락 시 즉시터치 재발 경로).
        _p_now = coin.get("upbit_usd") or _sanity_price(coin)
        if _p_now and _e and abs(_p_now - _e) / _e < 0.03:
            _p_now = None
        if _p_now and _e and settings.get("watch_arming_enabled"):
            _up = (_p_now <= _e) if setup["direction"] == "short" else (_p_now >= _e)
            level["armed"] = 1 if _up else 0
            level["armed_at"] = level["collected_at"] if _up else None
        _is_new = bool(db.upsert_level(conn, level))
        if entry_override is not None and _is_new:
            conn.execute("UPDATE levels SET entry_seq=2 WHERE signal_key=?",
                         (level["signal_key"],))
        return True, _is_new
    except Exception as e:  # noqa: BLE001 - 글 1건 오류가 사이클 전체를 막으면 안 됨
        logger.warning("[%s] 아이디어 1건 처리 실패 - 스킵: %s", coin.get("symbol"), e)
        return None, False


# ── 텔레그램 공개채널 수집 (2026-07-27 기획 카드 #14) ──────────────────
# 기사 제목에 대문자 약어로 흔히 쓰이는 업비트 티커(09-29 리뷰): "new ATH above $130,000"(All-Time
# High), "ARK Invest", "ZK roadmap"(zero-knowledge), "MLK Day", "AI"·"ID" 등은 _AMBIGUOUS_SYMBOLS 쪽.
_RSS_ACRONYM_TICKERS = frozenset({"ATH", "ARK", "ZK", "MLK", "CEO", "USD", "ETF", "SEC", "DAO",
                                  "NFT", "API", "GDP", "CPI", "IPO", "TVL", "OI", "UP"})


def _rss_symbol(title: str, desc: str, known: list, name_idx: dict):
    """기사 1건의 주제 코인 — 제목 기준(2026-09-29). 기사 산문은 여러 코인을 지나가며 언급하므로
    텔레그램 글처럼 본문 전체에서 대소문자 무시로 티커를 찾으면 오탐이 난다(실측: "The Opposite
    of Trump" → TRUMP, "Bitcoin ETFs draw $2.4B …" 본문의 XRP 언급 → XRP).
      ① 제목의 **대문자 그대로** 티커($ 허용)가 정확히 1개 → 그 코인
      ② 아니면 이름 매칭(match_coin_name: 제목 등장 또는 본문 2회↑, 불용어·'-based' 제외)
      ③ 아니면 None → 호출부가 🌐 시장 뉴스 판정."""
    import re as _re
    from notify import news_brief as _nb, news_parse as _np
    found = set()
    for sym in known:
        if not sym or len(sym) < 2 or sym.upper() in _nb._AMBIGUOUS_SYMBOLS \
                or sym.upper() in _RSS_ACRONYM_TICKERS:
            continue
        if _re.search(r"(?<![A-Za-z0-9$])\$?" + _re.escape(sym.upper()) + r"(?![A-Za-z0-9])", title):
            found.add(sym)
    if len(found) == 1:
        return next(iter(found))
    if len(found) > 1:
        return None
    return _np.match_coin_name(f"{title}\n{desc}", name_idx)


def _collect_rss_news(conn, universe: list, timeout: float) -> tuple:
    """영문 뉴스 RSS → 뉴스 큐 (2026-09-29 대표 승인). 반환 (항목 수, 적재 수).

    뉴스 전용 — 셋업(진입가) 파싱은 하지 않는다. 티커가 본문에 있으면 코인 뉴스 경로
    (maybe_send_news_brief), 없으면 이름 매칭·🌐 시장 경로(maybe_send_unmatched_news).
    두 경로 모두 48h 신선도·업비트 유니버스·상한(채널=피드 이름)·쿨다운이 그대로 걸린다."""
    if not settings.get("rss_news_enabled") or not settings.get("news_alert_enabled"):
        return 0, 0
    from collector import rss_source
    feeds = settings.get("rss_news_feeds") or []
    known = [u["symbol"] for u in universe]
    from notify import news_parse as _np
    name_idx = _np.build_name_index(universe)
    max_age = settings.get("news_max_age_hours") or None
    n_items = n_queued = 0
    for feed in feeds:
        try:
            name, url = feed[0], feed[1]
        except (TypeError, IndexError):
            continue
        items = rss_source.fetch_items(name, url, timeout, max_age_hours=max_age,
                                       max_items=settings.get("rss_news_max_items") or 30)
        n_items += len(items)
        for it in items:
            try:
                symbol = _rss_symbol(it.get("title") or "", it.get("description") or "",
                                     known, name_idx)
                if symbol:
                    # 해킹 기사는 코인이 피해 주체가 아닌 경우가 대부분이다("hacker swaps ETH via
                    # THORChain" = Bitget 해킹) — "이더리움에서 해킹 피해"로 쓰지 않게 🌐 시장으로 보낸다.
                    _ev = _np.classify_event(f"{it.get('title') or ''}\n{it.get('description') or ''}")
                    if _ev and _ev.get("type") == "hack":
                        symbol = None
                if not symbol:
                    res = news_brief._maybe_market_news(conn, it, name)
                    n_queued += 1 if res in ("queued", "ok") else 0
                    continue
                res = news_brief.maybe_send_news_brief(conn, it, symbol, name)
                n_queued += 1 if res in ("queued", "ok") else 0
            except Exception as e:  # noqa: BLE001 - 항목 1건 격리
                logger.warning("[rss] %s 항목 처리 실패(무시): %s", name, e)
        conn.commit()
    logger.info("[rss] 피드 %d개: 기사 %d건 → 뉴스 적재 %d건", len(feeds), n_items, n_queued)
    return n_items, n_queued


def _tg_hyped_urls(posts: list, known: list) -> set:
    """같은 코인의 결과 글("Smashed TP1 ✅")이 30분 안에 뒤따른 신호 글의 URL 집합.
    신호와 달성 글을 거의 동시에 올리는 사후 게시를 거른다(2027-01-01 실측:
    CryptoSignals 11건 중 2건). 시각을 모르는 글은 판단하지 않는다."""
    win = float(settings.get("telegram_hype_window_sec") or 0)
    if win <= 0:
        return set()
    rows = []
    for p in posts:
        try:
            text = f"{p.get('title') or ''}\n{p.get('description') or ''}"
            sym = telegram_source.match_symbol(text, known)
            rows.append((sym, p.get("published_at"), telegram_source.looks_like_result(text),
                         p.get("url")))
        except Exception:  # noqa: BLE001
            continue
    out = set()
    for sym, ts, is_res, url in rows:
        if not sym or is_res or not ts or not url:
            continue
        for sym2, ts2, is_res2, _u in rows:
            if is_res2 and sym2 == sym and ts2 and 0 <= ts2 - ts <= win:
                out.add(url)
                break
    return out


def _collect_tv_feed(conn, universe: list, author_stats: dict, timeout: float,
                     max_age_hours, skip_counts: dict = None):
    """TradingView 전체 글 피드(영어 + 언어판) 수집. 반환 (글수, 셋업수, 신규수, 연 URL 목록).

    심볼별 루프 '앞'에서 돈다: 새 글을 올라온 회차에 바로 잡기 위함(심볼 루프는 310개를
    한 바퀴 도는 데 하루 넘게 걸려, 그 사이 진입가에 먼저 닿으면 놓친다). 같은 글을 심볼
    루프가 다시 만나도 signal_key 가 같아 중복 행은 생기지 않는다. 실패는 전부 격리."""
    if not settings.get("tv_feed_enabled"):
        return 0, 0, 0, []
    by_symbol = {u["symbol"]: u for u in universe}
    if skip_counts is None:
        skip_counts = {}
    page_sleep = float(settings.get("tv_feed_page_sleep_sec") or 4.0)
    picked = []
    n_posts = 0
    for k, (locale, pages) in enumerate(settings.get("tv_feed_locales") or []):
        if tradingview.is_blocked():
            break
        if k > 0:
            time.sleep(page_sleep)
        ideas, blocked = tradingview.fetch_market_feed(timeout, locale, pages, page_sleep)
        n_posts += len(ideas)
        for idea in ideas:
            if idea.get("symbol") not in by_symbol:
                continue    # 업비트 원화 마켓에 없는 코인
            if idea.get("direction") == "short" and not settings.get("collect_short_enabled"):
                continue    # 숏 태그 글은 상세 예산을 쓰기 전에 버린다
            picked.append(idea)
        if blocked:
            break
    if not picked:
        return n_posts, 0, 0, []
    ideas = tradingview.finish_feed_ideas(
        picked, timeout, max_age_hours, int(settings.get("tv_feed_detail_budget") or 0))
    visited = tradingview.pop_detail_visited()
    n_setup = n_new = 0
    for idea in ideas:
        if idea.get("truncated"):
            continue        # 본문이 잘린 채인 글은 저장하지 않는다(다음 회차에 전문을 받는다)
        if idea.get("locale") and idea["locale"] != "en":
            idea = dict(idea)
            idea["title"] = to_english_labels(idea.get("title") or "")
            idea["description"] = to_english_labels(idea.get("description") or "")
        had_setup, is_new = _ingest_idea(conn, by_symbol[idea["symbol"]], idea, author_stats,
                                         timeout, skip_counts=skip_counts)
        n_setup += 1 if had_setup else 0
        n_new += 1 if is_new else 0
    logger.info("[tv] 전체 글 피드: 글 %d건 → 대상 %d건 → 셋업 %d건 → 신규 %d건 (상세 %d회)",
                n_posts, len(picked), n_setup, n_new, len(visited))
    return n_posts, n_setup, n_new, visited


_TG_CANCEL_SEEN_META = "tg_cancel_replied_urls"


def _handle_tg_cancel(conn, post: dict, symbol: str, channel: str) -> int:
    """취소 글 1건 처리: 대기 진입가 만료 + 이미 나간 알림에는 무음 답글 1회. 반환 만료 건수.
    만료는 멱등이라 같은 글을 다시 읽어도 무해하고, 답글만 글 URL 로 중복을 막는다."""
    try:
        ts = float(post.get("published_at") or 0) or time.time()
    except (TypeError, ValueError):
        ts = time.time()
    win = float(settings.get("telegram_cancel_window_hours") or 168) * 3600
    author = post.get("author") or channel
    n, mids = db.cancel_levels_by_author(conn, symbol, author, ts, since_ts=ts - win)
    if n:
        logger.info("[tg] %s %s 작성자 취소 글 - 대기 진입가 %d건 만료", channel, symbol, n)
    url = post.get("url") or ""
    from notify import commands as _cmds
    if mids and url and not _cmds.is_muted(conn, symbol):   # /제외 코인은 답글도 끈다
        try:
            seen = json.loads(db.get_meta(conn, _TG_CANCEL_SEEN_META, "[]") or "[]")
            if not isinstance(seen, list):
                seen = []
        except ValueError:
            seen = []
        if url not in seen:
            from notify import telegram as _tg
            for mid in mids:
                _tg.send(_tg.render_cancel_reply(symbol, author, url), urgency="low",
                         reply_to_message_id=mid)
            db.set_meta(conn, _TG_CANCEL_SEEN_META, json.dumps((seen + [url])[-200:]))
    return n


def _collect_telegram(conn, universe: list, author_stats: dict, timeout: float,
                      max_age_hours, skip_counts: dict = None):
    """공개채널 화이트리스트를 돌며 글을 수집·저장. 반환 (글수, 셋업수, 신규수).

    skip_counts: 넘기면 {"short": N} 으로 short 스킵 건수를 누적(집계용, 선택).
    반환 튜플 자리수는 기존 호출부(scripts/test_resilience.py 카드14 T5/T6)가
    `== (a, b, c)` 로 직접 비교하므로 절대 늘리지 않는다 — 집계는 이 인자로만.

    ⚠️ 기본 OFF·빈 화이트리스트가 이 기능의 안전장치다 — settings 의
    telegram_source_enabled 가 False 이거나 telegram_source_channels 가 비어 있으면
    **요청 한 건도 나가지 않고 즉시 0 을 반환한다**. 배포만으로는 동작이 전혀
    변하지 않아야 한다(채널 목록은 사장님 승인 사항).

    TradingView 수집 루프 '뒤에' 둔다: 주 입력원이 예산·시간을 먼저 쓰고, 보조
    입력원이 남은 시간에 붙는 구조. 텔레그램 차단은 TradingView 와 완전히 독립이라
    (다른 호스트) 한쪽 차단이 다른 쪽을 막지 않는다.
    """
    if not settings.get("telegram_source_enabled"):
        return 0, 0, 0
    channels = [c for c in (settings.get("telegram_source_channels") or []) if c]
    if not channels:
        logger.info("[tg] 채널 화이트리스트가 비어 있음 - 수집 생략")
        return 0, 0, 0

    # 심볼 해석용 인덱스. 채널 글은 어느 코인 얘기인지 본문을 봐야 알기 때문에
    # 유니버스(= 업비트 KRW 상장 ∩ 시총 상위) 안에서만 찾는다 — 추적 대상이 아닌
    # 코인의 레벨을 만들어 봐야 가격체크가 조회할 티커가 없다.
    by_symbol = {u["symbol"]: u for u in universe}
    known = list(by_symbol)

    sleep_sec = settings.get("telegram_source_sleep_sec")
    max_posts = settings.get("telegram_source_max_posts")
    n_posts = n_setup = n_new = n_unmatched = 0
    if skip_counts is None:
        skip_counts = {}

    for i, channel in enumerate(channels):
        if telegram_source.is_blocked():
            logger.warning("[tg] 차단 쿨다운 감지 - 남은 %d개 채널 다음 회차로 이월",
                           len(channels) - i)
            break
        if i > 0:
            time.sleep(sleep_sec)   # 비공식 경로 - 공격적으로 긁지 않는다
        posts = telegram_source.fetch_posts(
            channel, timeout, max_age_hours=max_age_hours, max_posts=max_posts)
        n_posts += len(posts)
        _hyped = _tg_hyped_urls(posts, known)
        for post in posts:
            # 글 1건 격리는 TradingView 루프와 동일 원칙 — 심볼 해석 실패는 예외가
            # 아니라 '해당 없음'이라 조용히 넘긴다(시황글·잡담이 대부분일 것).
            try:
                symbol = telegram_source.match_symbol(
                    f"{post.get('title') or ''}\n{post.get('description') or ''}", known)
            except Exception as e:  # noqa: BLE001
                logger.warning("[tg] %s: 심볼 해석 실패 - 스킵: %s", channel, e)
                continue
            if not symbol:
                n_unmatched += 1
                # 뉴스 v2 S3 (2026-09-27): 티커 없는 글 — 코인 이름 매칭 → 안 되면 🌐 시장 뉴스.
                # 셋업 수집과 무관한 뉴스 경로라 실패는 격리(수집 회차를 죽이지 않음).
                try:
                    news_brief.maybe_send_unmatched_news(conn, post, channel, universe)
                except Exception as e:  # noqa: BLE001
                    logger.warning("[tg] %s 이름/시장 뉴스 실패(무시): %s", channel, e)
                continue
            _raw = f"{post.get('title') or ''}\n{post.get('description') or ''}"
            # 작성자 조기 종료·취소 글 (2027-01-01) — 그 채널·코인의 앞선 신호를 거둔다.
            if settings.get("telegram_cancel_enabled") and telegram_source.looks_like_cancel(_raw):
                try:
                    _handle_tg_cancel(conn, post, symbol, channel)
                except Exception as e:  # noqa: BLE001
                    logger.warning("[tg] %s %s 취소 글 처리 실패(무시): %s", channel, symbol, e)
                skip_counts["tg_cancel"] = skip_counts.get("tg_cancel", 0) + 1
                continue
            if telegram_source.looks_like_result(_raw) or post.get("url") in _hyped:
                # 지난 거래 후기, 또는 게시 30분 안에 "목표 달성"이 붙은 신호(사후 게시 의심).
                skip_counts["tg_result"] = skip_counts.get("tg_result", 0) + 1
                continue
            _sig = dict(post)
            _sig["title"] = telegram_source.normalize_signal_text(post.get("title") or "")
            _sig["description"] = telegram_source.normalize_signal_text(post.get("description") or "")
            had_setup, is_new = _ingest_idea(
                conn, by_symbol[symbol], _sig, author_stats, timeout,
                source="telegram", lookup_followers=False, skip_counts=skip_counts)
            n_setup += 1 if had_setup else 0
            n_new += 1 if is_new else 0
            # 분할 진입의 2차 진입가도 레벨로 (2027-01-01)
            if had_setup and settings.get("second_entry_enabled"):
                _e2 = telegram_source.second_entry(_raw)
                if _e2:
                    _, _new2 = _ingest_idea(
                        conn, by_symbol[symbol], _sig, author_stats, timeout,
                        source="telegram", lookup_followers=False, skip_counts=skip_counts,
                        entry_override=_e2)
                    n_new += 1 if _new2 else 0
            # 뉴스·시황 요약 알림 (2026-08-17) — 매매 셋업 파싱 실패지만 심볼은
            # 매칭된 게시글(시황·뉴스)을 별도 알림. 상한·쿨다운·설정 스위치는
            # notify/news_brief.py 내부에서 처리. 전 실패 격리.
            # `is False` 엄격 비교(리뷰 확인): had_setup 은 성공=True / parse 실패=
            # False / _ingest_idea 내부 예외=None. None(예외) 을 뉴스로 오라벨하면
            # 유효 Entry+TP+SL 시그널이 SL/TP 없는 뉴스 카드로 발사됨.
            if had_setup is False:
                try:
                    news_brief.maybe_send_news_brief(conn, post, symbol, channel)
                except Exception as e:  # noqa: BLE001
                    logger.warning("[tg] %s %s 뉴스 알림 실패(무시): %s",
                                   channel, symbol, e)

        # 채널 1개 끝날 때마다 확정 (2026-07-27 교차감사 M1). TradingView 루프와 같은
        # 이유 — 여기도 하드킬 사정권이고(채널당 5초 페이싱 × 채널 수), 채널 목록이
        # 늘어날수록 한 트랜잭션에 묶인 구간이 길어진다. 채널이 1개면 사실상 무비용.
        conn.commit()

    if n_posts:
        logger.info("[tg] 채널 %d개: 글 %d건(심볼 미해석 %d) → 셋업 %d건 → 신규 %d건",
                    len(channels), n_posts, n_unmatched, n_setup, n_new)
    return n_posts, n_setup, n_new


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", help="콤마구분 심볼 (지정 시 유니버스 대신 사용)")
    ap.add_argument("--limit", type=int, help="유니버스 상위 N개만")
    ap.add_argument("--telegram-only", action="store_true",
                    help="텔레그램 채널만 수집(전체 수집 사이의 빠른 수집, 2027-01-01)")
    args = ap.parse_args()

    t0 = time.time()
    timeout = settings.get("http_timeout_sec")
    db_path = settings.get("db_path")
    db.init_db(db_path)
    tradingview.reset_detail_budget()

    # 2026-07-26 수리: build_universe() 가 신선 캐시도 없이 네트워크 예외를 던지면
    # (coingecko 쪽 예외처리 부재였음) 이 회차 전체가 죽는다 - 실패는 로그만 남기고
    # 이번 회차 수집을 스킵(빈 유니버스), 다음 회차(4h 뒤)에 재시도.
    try:
        universe = coingecko.build_universe()
    except Exception as e:  # noqa: BLE001 - 유니버스 실패가 프로세스를 죽이면 안 됨
        logger.warning("유니버스 갱신 실패 - 이번 수집 회차 스킵: %s", e)
        return 0
    logger.info("유니버스 %d개", len(universe))

    if args.symbols:
        want = {s.strip().upper() for s in args.symbols.split(",")}
        universe = [u for u in universe if u["symbol"] in want]
    if args.limit:
        universe = universe[: args.limit]

    # 심볼 동명이인 가드 (2026-07-24 감사): CoinGecko 코인 A 와 업비트의 같은 심볼
    # 다른 코인 B 가 묶이면 엉뚱한 자산에 레벨을 붙인다 — CG 달러가 × 환율 vs 업비트
    # 원화가가 ±40% 넘게 어긋나면 다른 자산으로 보고 이번 주기 제외.
    # (필터 이후에 두어 --symbols 스모크 시 전체 마켓 조회 낭비를 막음, 감사 #7)
    #
    # 2026-09-13 B1: 같은 조회(시세 1콜 + 환율)로 '진입가 sanity 폴백가'도 함께
    # 심는다. 새 API 호출은 0 — 동명이인 가드가 이미 유니버스 전 티커를 한 번에
    # 받아오므로, 그 결과를 재사용해 price_usd 가 None 인 코인에 USD 환산가를
    # 붙여둘 뿐이다. 여기서 한 번만 계산하고 수집 루프는 코인 dict 만 읽는다.
    try:
        from monitor import upbit as upbit_api
        tickers = [u["ticker"] for u in universe] + ["KRW-USDT"]
        krw_prices = upbit_api.fetch_prices(tickers, timeout)
        usdt_krw = krw_prices.get("KRW-USDT")
        if usdt_krw:
            kept = []
            n_fallback = n_no_price = 0
            for u in universe:
                upbit_p, cg_p = krw_prices.get(u["ticker"]), u.get("price_usd")
                # 무장 판정용 업비트 달러 환산가 — 가격체크(업비트 KRW/usdt_krw)와 같은
                # 기준으로 armed 를 찍기 위해(09-27 디버깅: CoinGecko 기준이면 김프·지연만큼
                # 즉시터치(A)가 되살아난다).
                _ub = _usd_price_fallback(upbit_p, usdt_krw)
                if _ub:
                    u["upbit_usd"] = _ub
                if upbit_p and cg_p:
                    expected = cg_p * usdt_krw
                    if abs(upbit_p - expected) / expected > 0.40:
                        logger.warning("동명이인 의심 제외: %s (업비트 %.6g원 vs 예상 %.6g원)",
                                       u["symbol"], upbit_p, expected)
                        continue
                if not cg_p:
                    fb = _usd_price_fallback(upbit_p, usdt_krw)
                    if fb:
                        u["price_usd_fallback"] = fb
                        n_fallback += 1
                    else:
                        n_no_price += 1
                kept.append(u)
            universe = kept
            if n_fallback or n_no_price:
                logger.info("[sanity] CoinGecko 달러가 없는 %d개 중 %d개에 업비트 폴백가 적용",
                            n_fallback + n_no_price, n_fallback)
            if n_no_price:
                # 시세를 못 얻은 코인은 종전 동작(sanity 판단보류=통과)으로 남는다.
                logger.warning("[sanity] 현재가 미확보 %d개 - 진입가 sanity 판단보류(종전 동작)",
                               n_no_price)
        else:
            logger.warning("[sanity] USDT-KRW 환율 조회 실패 - 진입가 sanity 폴백 생략(종전 동작)")
    except Exception as e:  # noqa: BLE001 - 가드 실패가 수집을 막으면 안 됨
        logger.warning("동명이인 가드/진입가 sanity 폴백 생략(오류): %s", e)

    # 텔레그램 빠른 수집은 작성자 통계(TradingView 작성자용 아티팩트)를 쓰지 않는다.
    author_stats = {} if args.telegram_only else watcher_stats.load_author_stats()

    n_posts = n_new = n_setup = n_ingest_errors = 0
    # short 시그널 스킵 집계 (2026-09-13 Q3) - TV·텔레그램 두 경로가 같은 dict 를
    # 공유해 _ingest_idea 호출마다 누적한다(반환 튜플 자리수는 안 건드림).
    skip_counts = {}
    sleep_sec = settings.get("tv_fetch_sleep_sec")
    # 랜덤 지터 상한 (2026-08-02) — 고정 간격 봇 패턴 희석. min>max 설정 실수는
    # 지터 없는 고정 간격으로 강등(방어적). 테스트는 양쪽 다 0 으로 덮어쓴다.
    sleep_max = max(sleep_sec, settings.get("tv_fetch_sleep_max_sec") or 0.0)
    night_sleep_sec = settings.get("tv_night_sleep_sec") or sleep_sec
    night_sleep_max = max(night_sleep_sec, settings.get("tv_night_sleep_max_sec") or 0.0)
    max_age_h = settings.get("max_post_age_hours")
    # 자체 시간 예산 (2026-08-15 수리) — 24시간 슬로우 페이싱(15s 평균)으로 완주가
    # ~20분이 되면서 매 회차 run_cycle 12분 하드킬에 걸리던 문제. 하드킬은 실패
    # 마킹이라 last_collect_at 이 안 찍혀 정지 경고 오탐 + 루프 뒤 뒷정리(만료·
    # 재파싱·삭제감지) 전면 정지였다. 예산 소진 시 차단 이탈과 같은 정상 경로
    # (stopped_at → 순환 이월)로 스스로 멈춘다. t0(프로세스 시작) 기준 — 하드킬
    # 시계와 같은 기준점이라 유니버스 갱신·삭제감지가 오래 걸린 회차도 안전하다.
    tv_deadline_sec = float(settings.get("collect_tv_deadline_sec") or 570)

    with db.connect(db_path) as conn:
        # 작성자 통계 수신 실패 기록(2027-01-01) — 연속 실패 횟수·마지막 성공 시각을 meta 에.
        try:
            if not args.telegram_only:      # 빠른 수집은 작성자 통계를 받지 않는다
                watcher_stats.record_fetch_health(conn, author_stats)
        except Exception as e:  # noqa: BLE001 - 기록 실패가 수집을 막으면 안 됨
            logger.warning("[watcher] 수신 실패 기록 생략(오류): %s", e)
        # ── 차단 쿨다운 복원 (2026-07-28 수리) ──────────────────────────────
        # 회차마다 새 프로세스라 tradingview._blocked_until 이 0 으로 리셋된다 →
        # "30분 쿨다운"이 사실상 한 회차 안에서만 유효했다. 여기서 DB 값을 실어
        # 회차 경계를 넘긴다. 반드시 삭제감지·수집 루프보다 **앞**이어야 한다 —
        # 뒤에 두면 이번 회차가 이미 밴 벽에 요청을 쏜 뒤라 복원의 의미가 없다.
        _saved_block = db.get_meta(conn, _TV_BLOCKED_UNTIL_KEY, "0")
        try:
            tradingview.restore_block_state(float(_saved_block or 0))
        except (TypeError, ValueError):
            logger.warning("[차단쿨다운] 저장값 해석 실패(무시): %r", _saved_block)
        if tradingview.is_blocked():
            logger.warning("[차단쿨다운] 이전 회차 차단 유효 - %.0f초 남음",
                           tradingview.blocked_until() - time.time())
        # 2026-07-28 수리: telegram_source 도 동일한 패턴으로 복원(tradingview 와 대칭).
        _saved_tg_block = db.get_meta(conn, _TG_BLOCKED_UNTIL_KEY, "0")
        try:
            telegram_source.restore_block_state(float(_saved_tg_block or 0))
        except (TypeError, ValueError):
            logger.warning("[TG차단쿨다운] 저장값 해석 실패(무시): %r", _saved_tg_block)
        if telegram_source.is_blocked():
            logger.warning("[TG차단쿨다운] 이전 회차 차단 유효 - %.0f초 남음",
                           telegram_source.blocked_until() - time.time())

        # ── 글 삭제 감지(과제1) — 하루 1회, 종결 레벨만, 상한 건수만 순환 확인.
        #
        # ⚠️ 이 호출은 반드시 심볼 수집 루프보다 **앞**에 있어야 한다. 뒤로 옮기면
        # 기능이 구조적으로 영원히 실행되지 않는다 — 2026-07-27 프로덕션 실증:
        #   ① 수집 루프 도중 TradingView 가 차단을 건다(실측 26~61번째 심볼에서 403,
        #      → 모듈 전역 30분 쿨다운).
        #   ② 루프 뒤에 있던 _check_deletions 는 첫 후보에서 is_blocked()==True 라
        #      즉시 break → 0건 확인.
        #   ③ 하루 게이트를 소진하지 않는 수정(2026-07-26) 덕에 다음 회차에 재시도
        #      하지만, 다음 회차도 똑같이 루프에서 먼저 차단돼 **같은 자리에서 영원히
        #      기아**. 실제로 deleted_checked_at 이 배포 후 이틀째 0건이었다.
        # 비용 대비도 명확하다: 삭제 확인은 하루 1회·최대 5요청(deletion_check_daily_limit)
        # 이라 81심볼 수집에 비하면 무시할 수준이고, 그 5요청 때문에 수집이 조금 일찍
        # 차단될 위험보다 안티게이밍 기능이 아예 안 도는 손실이 훨씬 크다.
        # (직전 회차의 쿨다운이 아직 안 끝난 채로 회차가 시작된 경우엔 여기서도 그대로
        #  break 하고 게이트를 소진하지 않는다 — 그건 정상 동작이다.)
        # ── 텔레그램 빠른 수집 (2027-01-01) — 전체 수집 사이에 채널만 읽고 끝낸다.
        # TradingView·RSS·뒷정리는 건드리지 않는다(전체 수집 회차가 그대로 맡는다).
        if args.telegram_only:
            tg_posts, tg_setup, tg_new = _collect_telegram(
                conn, universe, author_stats, timeout, max_age_h, skip_counts=skip_counts)
            db.set_meta(conn, _TG_BLOCKED_UNTIL_KEY, str(telegram_source.blocked_until()))
            conn.commit()
            logger.info("텔레그램 빠른 수집 완료(%.0f초): 글 %d건 → 셋업 %d건 → 신규 %d건",
                        time.time() - t0, tg_posts, tg_setup, tg_new)
            return 0
        n_deleted = _check_deletions(conn, timeout)

        # ── 중간 커밋 #1: 삭제확인 결과 확정 (2026-07-27 교차감사 M1) ─────────
        # 여기 아래(수집 루프)는 run_cycle.py 가 subprocess timeout 12분으로 **하드킬**
        # 할 수 있는 구간이고, 하드킬은 열린 트랜잭션을 통째로 롤백시킨다. 예전엔 실제
        # TradingView 요청(하루 최대 5건)을 써서 얻은 deleted_checked_at 갱신이 수집분과
        # 함께 증발했다 — 하루 상한이 있어 그 손실은 곧 '그날 삭제확인 0건'이다.
        #
        # '진전 게이트'(n_checked>0 일 때만 하루 게이트 set — 2026-07-27 개발자B 수리)와
        # 모순되지 않는다: 게이트와 그 근거인 deleted_checked_at 이 **같은 커밋**에 함께
        # 들어가므로 "게이트만 타고 진전은 없는" 상태가 생길 수 없다. 반대로 뒤이은
        # 수집 루프가 죽어도 이미 확인한 사실을 되돌릴 이유가 없다(글 생존 여부 확인은
        # 수집 성패와 독립적인 사실이다).
        conn.commit()

        # ── 수집 순환 (2026-07-27): 유니버스는 시총 내림차순 '고정'이라, 차단으로
        # 중도 이탈하면 매번 앞쪽 대형주만 수집되고 꼬리는 영원히 조회되지 않는
        # 기아가 생긴다(실측: 쿠키 등록 후에도 61번째에서 403 → 하위 21개 0회 조회
        # 확정 경로). 멈춘 지점을 meta 에 남겨 다음 회차에 그 지점부터 이어받는다 —
        # 차단이 반복돼도 두세 회차(8~12h)면 전체가 한 바퀴 돈다. 완주하면 0 으로
        # 리셋해 평상시엔 기존 순서(대형주 우선) 그대로. --symbols/--limit(수동
        # 진단)는 순환을 읽지도 쓰지도 않는다. 차단을 '유발한' 심볼은 다음 재개
        # 지점에서 한 칸 앞이라 이번 바퀴를 건너뛸 수 있는데, 판별이 불가능하므로
        # (fetch_ideas 는 차단이어도 빈 목록) 다음 바퀴에 자연 회복되게 둔다.
        rotate = not args.symbols and not args.limit and len(universe) > 1
        offset = 0
        if rotate:
            try:
                offset = int(float(db.get_meta(conn, _UNIVERSE_OFFSET_META, "0") or 0))
            except (TypeError, ValueError):
                offset = 0
            offset %= len(universe)
            if offset:
                universe = universe[offset:] + universe[:offset]
                logger.info("수집 순환 재개: %d번째(%s)부터 (직전 회차 차단 이월분)",
                            offset + 1, universe[0]["symbol"])

        # 목록 본문 500자 잘림 보강(2026-12-01) — 이미 수집됐거나 한 번 열어 본 글은 상세를
        # 다시 열지 않는다. 실패해도 수집은 계속(보강만 꺼진 상태로).
        detail_checked = {}
        try:
            detail_checked = _load_detail_checked(conn, t0)
            tradingview.set_detail_skip_urls(set(detail_checked) | _known_post_urls(conn, t0))
        except Exception as e:  # noqa: BLE001
            logger.warning("[tv] 상세 스킵 목록 준비 실패(무시): %s", e)
        n_detail_full = 0
        n_truncated_skipped = 0

        # 중간 커밋 주기 (2026-07-27 교차감사 M1). 0/음수 설정도 최소 1로 막아
        # "커밋이 영영 안 도는" 설정 실수를 구조적으로 불가능하게 한다.
        commit_every = max(1, int(settings.get("collect_commit_every_symbols")))

        # ── 전체 글 피드 (2027-01-01) — 심볼 루프보다 먼저, 실패 격리 ──
        try:
            f_posts, f_setup, f_new, f_visited = _collect_tv_feed(
                conn, universe, author_stats, timeout, max_age_h, skip_counts=skip_counts)
            n_posts += f_posts
            n_setup += f_setup
            n_new += f_new
            if f_visited:
                n_detail_full += len(f_visited)
                for _u in f_visited:
                    detail_checked[_u] = time.time()
                db.set_meta(conn, _TV_DETAIL_CHECKED_META, json.dumps(detail_checked))
            conn.commit()
        except Exception as e:  # noqa: BLE001
            logger.warning("[tv] 전체 글 피드 수집 실패(무시): %s", e)

        stopped_at = None
        for i, coin in enumerate(universe):
            if time.time() - t0 > tv_deadline_sec:
                stopped_at = i
                logger.warning("수집 시간 예산(%.1f분) 소진 - 남은 %d개 심볼 다음 회차로 이월",
                               tv_deadline_sec / 60, len(universe) - i)
                break
            if tradingview.is_blocked():
                stopped_at = i
                logger.warning("차단 쿨다운 감지 - 남은 %d개 심볼 다음 회차로 이월",
                               len(universe) - i)
                break
            ideas = tradingview.fetch_ideas(coin["symbol"], timeout, max_age_hours=max_age_h)
            n_posts += len(ideas)
            _visited = tradingview.pop_detail_visited()
            if _visited:
                n_detail_full += len(_visited)
                for _u in _visited:
                    detail_checked[_u] = time.time()
                db.set_meta(conn, _TV_DETAIL_CHECKED_META, json.dumps(detail_checked))

            for idea in ideas:
                if idea.get("truncated"):
                    # 본문이 잘린 채인 글은 저장하지 않는다 — 전문을 받은 회차에만 처리.
                    n_truncated_skipped += 1
                    continue
                had_setup, is_new = _ingest_idea(conn, coin, idea, author_stats, timeout,
                                                 skip_counts=skip_counts)
                if had_setup is None:
                    n_ingest_errors += 1
                n_setup += 1 if had_setup else 0
                n_new += 1 if is_new else 0

            # ── 중간 커밋 #2: 심볼 N개마다 수집분 + 재개 지점을 함께 확정 ────────
            # 하드킬(12분 timeout)로 죽어도 잃는 건 '마지막 배치'뿐이다. 재개 지점을
            # 커밋과 같은 시점에 쓰는 게 핵심 — 수집분만 살고 offset 이 뒤처지면 다음
            # 회차가 이미 받은 구간을 다시 돌고(시간 낭비), 반대면 구간을 건너뛴다.
            # 재실행 안전성(멱등): 같은 글은 db.make_signal_key 로 결정적인 키를 만들고
            # levels.signal_key 는 스키마상 UNIQUE, upsert_level 은 그 키로 먼저 조회해
            # 있으면 UPDATE 한다 — 중간 커밋 뒤 같은 구간을 재수집해도 중복 행은
            # 구조적으로 생길 수 없다(DB 제약 + 코드 양쪽에서 보장).
            if (i + 1) % commit_every == 0:
                if rotate:
                    _save_universe_offset(conn, offset, i, len(universe))
                conn.commit()

            if i < len(universe) - 1:
                _kst_hour = (datetime.now(timezone.utc) + timedelta(hours=9)).hour
                if 0 <= _kst_hour < 8:
                    time.sleep(random.uniform(night_sleep_sec, night_sleep_max))
                else:
                    time.sleep(random.uniform(sleep_sec, sleep_max))

        # 순환 지점 저장 — 완주면 0(평상시 대형주 우선 복원), 차단 이탈이면 그 지점.
        # (offset + stopped_at) 은 회전 전 원본 목록 기준 절대 위치로 환산한 값.
        # 중간 커밋이 이미 써둔 값보다 항상 앞서거나 같으므로(마지막 배치 이후 진행분을
        # 반영) 여기서 덮어쓰는 게 맞다. 차단 이탈은 하드킬과 달리 정상 흐름이라
        # 이 지점까지 도달한다.
        if rotate:
            if stopped_at is None:
                db.set_meta(conn, _UNIVERSE_OFFSET_META, "0")
            else:
                db.set_meta(conn, _UNIVERSE_OFFSET_META,
                            str((offset + stopped_at) % len(universe)))
        conn.commit()

        if n_detail_full or n_truncated_skipped:
            logger.info("[tv] 잘린 본문: 전문 보강 %d건 · 잘린 채 보류 %d건", n_detail_full, n_truncated_skipped)

        # ── 두 번째 입력원: 텔레그램 공개채널 (2026-07-27 카드 #14) ─────────
        # TradingView 루프 뒤에 붙인다. 기본 OFF·빈 화이트리스트라 사장님이 채널을
        # 넣기 전까지는 이 호출이 요청 없이 즉시 0 을 반환한다(동작 변화 0).
        tg_posts, tg_setup, tg_new = _collect_telegram(
            conn, universe, author_stats, timeout, max_age_h, skip_counts=skip_counts)
        n_posts += tg_posts
        n_setup += tg_setup
        n_new += tg_new

        # ── 뉴스 전용 입력원: 영문 RSS (2026-09-29) — 셋업 수집과 무관, 실패 격리 ──
        try:
            _collect_rss_news(conn, universe, timeout)
        except Exception as e:  # noqa: BLE001
            logger.warning("[rss] 뉴스 수집 실패(무시): %s", e)
        # ── 시장 주요 뉴스 순위 (2027-01-01) — 알림의 📰 줄. 실패 격리 ──
        try:
            # 수집 회차 제한(12분)이 가까우면 건너뛴다 — 저장된 뉴스는 9시간까지 그대로 쓰인다.
            if time.time() - t0 < float(settings.get("news_rank_latest_start_sec")):
                news_rank.refresh(conn, timeout)
        except Exception as e:  # noqa: BLE001
            logger.warning("[뉴스순위] 갱신 실패(무시): %s", e)
        conn.commit()
        n_short_skipped = skip_counts.get("short", 0)

        # ── 뒷정리 구간 ─────────────────────────────────────────────────
        # ⚠️ 아래 셋은 하드킬로 아예 실행되지 않아도 데이터 정합이 깨지지 않는다
        # (2026-07-27 M1 경계 검토):
        #  · reparse_all — 활성 레벨을 '현재 파서'로 다시 계산하는 치유라 멱등이고,
        #    다음 회차가 같은 행들을 그대로 다시 훑는다(밀린 만큼만 늦어짐).
        #  · expire_old — 만료는 collected_at 경과 시간 기준이라 늦게 돌아도 결과가
        #    같다(시각이 아니라 조건으로 판정). 4시간 늦게 만료되는 것뿐.
        #  · stats — 로그용 읽기 전용.
        # 즉 중간 커밋으로 "수집분만 살고 뒷정리는 안 된" 상태가 남아도 무해하다.
        try:
            reparsed = db.reparse_all(conn)
            expired = db.expire_old(
                conn, settings.get("level_expiry_hours") * 3600,
                long_age_sec=(settings.get("level_expiry_long_hours") or 0) * 3600,
                long_min_tf_hours=settings.get("level_expiry_long_min_tf_hours") or 0)
            st = db.stats(conn)
        except Exception as e:  # noqa: BLE001 - 뒷정리 실패가 쿨다운 영속화를 막으면 안 된다
            logger.error("뒷정리(reparse/expire/stats) 실패: %s: %s", type(e).__name__, e,
                         exc_info=True)
            reparsed, expired, st = 0, 0, "(오류)"

        # 확정 차단 감지 시 즉시 경보(과제2) - 위 심볼 루프 도중 차단으로 조기 종료
        # 됐어도 hard_block_detected() 는 주기 내내 유지되므로 여기서 잡힌다.
        now_block = time.time()
        _maybe_alert_block(conn, now_block)

        # 이번 회차에 걸린 쿨다운을 다음 회차로 넘긴다(2026-07-28 수리). 위
        # _maybe_alert_block 뒤에 두는 이유는 없고 순서 무관하지만, 차단 관련
        # 처리를 한자리에 모아 읽기 쉽게 뒀다. 만료 시각이 과거면 저장해도 무해하다
        # (is_blocked() 가 현재시각과 비교하므로 자동으로 '차단 아님'이 된다).
        db.set_meta(conn, _TV_BLOCKED_UNTIL_KEY, str(tradingview.blocked_until()))
        db.set_meta(conn, _TG_BLOCKED_UNTIL_KEY, str(telegram_source.blocked_until()))

        # 차단경보 meta 키 정리(과제2, 2026-07-26 감사 minor) - 날짜별 카운터가 영영
        # 안 지워지는 문제 방지. 매 수집 회차 가볍게 수행(비용 무시할 수준).
        _prune_tv_block_alert_meta(conn, _day_kst(now_block),
                                   settings.get("tv_block_alert_meta_keep_days"))

        # 삭제확인 요청캡 meta 키 정리(2026-07-27, 개발자B, 교차감사 m-A6) - 위와
        # 동일한 이유로 날짜별 카운터가 무한 증가하지 않게 함께 정리한다(공통 SQL은
        # _prune_daily_counter_meta_by_prefix 로 공유 - 위 함수 docstring 참고).
        _prune_daily_counter_meta_by_prefix(conn, _DELETION_CHECK_REQ_COUNT_KEY_PREFIX,
                                            _day_kst(now_block),
                                            _DELETION_CHECK_REQ_META_KEEP_DAYS)

        # 마지막 확정 (2026-07-27 M1). 컨텍스트 종료 시에도 커밋되지만 명시한다 —
        # _maybe_alert_block 은 '발송 성공 후' 카운터를 올리므로, 발송과 커밋 사이에
        # 죽으면 다음 회차가 같은 차단 경보를 한 번 더 보낸다. 그 창을 최소화한다.
        conn.commit()

        # (글 삭제 감지 _check_deletions 는 이 자리에 있었다 → 2026-07-27 수집 루프
        #  '앞'으로 이동. 이유는 위 호출부 주석 참고 — 되돌리면 다시 기아가 된다.)

    logger.info(
        "수집 완료(%.0f초): 글 %d건 → 셋업 %d건 → 신규 %d건 / 오류 %d건 / short 스킵 %d건 / "
        "재파싱치유 %d건 / 만료 %d건 / 삭제감지 %d건 / DB %s",
        time.time() - t0, n_posts, n_setup, n_new, n_ingest_errors, n_short_skipped,
        reparsed, expired, n_deleted, st,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
