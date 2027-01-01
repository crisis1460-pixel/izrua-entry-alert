"""
가격체크 잡 — 활성 레벨 vs 업비트 실시간 가격, 예고/터치 판정 후 알림.

확정 설계(ALERT_BOT_PLAN v3):
- 대상: long 레벨만 (하방 터치 = 매수 관점 알림)
- 클러스터: 같은 코인에서 엔트리가 서로 ±cluster_band_pct 이내인 레벨을 병합.
  트리거 기준가는 클러스터 상단 엔트리. 알림은 클러스터당 1회.
- 예고: 위에서 하락해 상단엔트리 +preview_band_pct 이내 진입 시 1회
- 본알림: 상단엔트리 터치/하향돌파 시 1회. 직전 체크 이후 1분봉 저가로 소급 판정
  (스파이크 놓침 방지). 예고와 동시 감지되면 본알림만.
- 알림 필터: 대표(최고점수) 레벨 등급 min_grade 이상 + 코인당 하루 상한.
  필터로 알림이 생략돼도 상태 전이는 수행(재알림 방지 원칙 유지).
- entry 는 USD 저장 → 체크 시점 KRW-USDT 환율로 환산 비교(환율 변동 반영,
  upbit_bot watcher_feed 검증 방식).
"""

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from analytics import clustering, ranking  # 순수 수학 모듈 (프로젝트 import 0 — 순환 없음)
from collector import news_rank, watcher_stats
from config import settings
from monitor import announcements, binance, upbit
from notify import telegram
from storage import alert_ledger, db

logger = logging.getLogger("alert.price_check")

from utils.time_kst import KST as _KST

# 직전 체크 시각은 DB meta 에 저장한다(2026-07-24 감사 #3). 예전엔 cache/ 임시파일에
# 뒀는데 커밋백 대상이 아니라 러너 재체크아웃마다 소실 → 소급창이 늘 기본값(45분)에
# 고착돼 15분봉 다운타임 폴백이 사문화됐다. meta 는 data/levels.db 안이라 커밋백으로
# 이어달리기된다. 갱신은 어차피 매 회차 다른 상태변화와 함께 커밋되므로 추가 소음 없음.
def _load_last_check(conn):
    try:
        v = db.get_meta(conn, "last_check_at")
        return float(v) if v else None
    except (ValueError, TypeError):
        return None


def _save_last_check(conn, ts: float) -> None:
    db.set_meta(conn, "last_check_at", str(ts))


# ── 하트비트와 워터마크 분리 (2026-07-27 2차 교차검토 M-A1) ──────────────────
# last_check_at 한 키가 두 의미를 겸직하고 있었다:
#   (a) **스캔 워터마크** — "어디까지 소급 검출했나"(run_once 의 since_min 계산)
#   (b) **기동 하트비트** — "회차가 마지막으로 깨어난 때"(공백 감시·show_status)
# 겸직 자체가 사고를 만들었다: 환율 실패 회차가 터치를 하나도 검출하지 않고도 (b)
# 목적으로 이 값을 전진시키자, 그 구간이 **영원히 스캔되지 않는** 상태가 됐다
# (재현: 업비트 장애 2시간 → 복구 회차 since_min 이 124분이어야 하는데 4분,
#  미스캔 7,080초). 하필 그 보장이 필요한 유일한 상황에서 소급 검출이 무력화된다.
#
# 분리 방향은 "(b) 를 새 키로 옮긴다" — (a) 를 옮기면 저장된 값의 의미가 바뀌어
# 마이그레이션이 필요하지만, (b) 를 옮기면 기존 값이 그대로 (a) 로 유효해
# 마이그레이션 비용이 0 이다. 키 작명은 run_cycle.py 의 last_collect_at /
# last_weekly_report_at 과 같은 결.
_LAST_CYCLE_META = "last_cycle_at"

# 재발송 차단 창(2026-07-28). 이 시간 안에 같은 (코인·종류·레벨묶음) 알림이 이미
# 나갔으면 다시 보내지 않는다 — 회차 경합으로 상태 전이를 못 본 회차의 최종 방어선.
# 왜 10분인가: 실측 중복 간격은 45~60초였지만, 경합 폭은 앞 회차가 늦게 끝날수록
# 커진다(수집 회차는 6~10분). 그 최악 구간을 덮는 값이다. 부작용이 없는 이유 —
# 터치는 알림과 동시에 status 가 종결돼 정상 경로에서 재발송이 아예 없고, 예고는
# dup_preview 가 이미 막는다. 즉 이 창에 걸리는 건은 정의상 경합 재발송뿐이다.
_RESEND_BLOCK_SEC = settings.get("resend_block_sec")


def _load_last_cycle(conn):
    try:
        v = db.get_meta(conn, _LAST_CYCLE_META)
        return float(v) if v else None
    except (ValueError, TypeError):
        return None


def _save_last_cycle(conn, ts: float) -> None:
    db.set_meta(conn, _LAST_CYCLE_META, str(ts))


from utils.time_kst import day_kst as _day_kst


# ── 수집 급감(조용한 고장) 감지 (2026-07-26) ──────────────────────────
# cron 초록불 + Actions 초록불 + 신규 수집 0건이 3일 지속된 사고를 계기로 추가.
# 수집 잡(run_collect.py) 자체가 죽어도 이 잡(price_check, 2분 주기)이 살아있으면
# 감지되도록 여기 둔다. DB 쓰기는 meta 뿐이라 가볍고, 하루 1회 넘게 보내지 않는다.
def _check_collect_silence(conn, now: float, cfg_get) -> bool:
    day = _day_kst(now)
    if db.get_meta(conn, "collect_silence_warned_date") == day:
        return False  # 오늘 이미 경고 발송함 - 중복 방지

    window_sec = cfg_get("collect_silence_window_hours") * 3600
    baseline_days = cfg_get("collect_silence_baseline_days")
    recent = conn.execute(
        "SELECT COUNT(*) FROM levels WHERE collected_at >= ?", (now - window_sec,)
    ).fetchone()[0]
    if recent > 0:
        return False  # 정상 - 최근 수집 있음

    baseline_start = now - window_sec - baseline_days * 86400
    prior = conn.execute(
        "SELECT COUNT(*) FROM levels WHERE collected_at >= ? AND collected_at < ?",
        (baseline_start, now - window_sec),
    ).fetchone()[0]
    baseline_avg = prior / baseline_days if baseline_days else 0
    if baseline_avg < cfg_get("collect_silence_min_baseline_avg"):
        return False  # 원래도 조용했던 기간(신규 프로젝트 등) - 오탐 방지

    # 2026-07-27 수리(개발자B, 교차감사 A-m2 확정): send→meta 를 meta→commit→send 로
    # 뒤집는다. 예전 순서(발송 성공 뒤에 meta 기록)는, 이 함수가 걸린 같은 회차의
    # '뒤쪽' 처리(적중판정·해시체인 검증 등, run_once 전체가 하나의 with-블록)에서
    # 크래시·타임아웃이 나면 그 with-블록의 최종 commit 이 롤백되면서 방금 쓴
    # meta 도 함께 증발했다 - 다음 회차가 "오늘 아직 경고 안 보냄"으로 오판해
    # 중복 발송했다. 진입 알림 쪽에 이미 확정된 원칙(2026-07-24: "발송·기록 즉시
    # 확정")을 그대로 승계한다: meta 를 먼저 쓰고 즉시 commit 해두면, 이후 send 가
    # 실패하거나 같은 회차 뒤쪽이 죽어도 "오늘 이미 처리함" 기록은 살아남는다.
    # 대가는 "meta 는 찍혔는데 실제 전송은 실패"할 가능성인데, 하루 1회 경보는
    # 다음 날 자연 재시도되는 게 정상 동작이고(사용자 결정) 중복 발송(스팸)이
    # 미발송(침묵)보다 이 봇에서는 더 나쁘다는 게 확정 원칙이다 - 아래
    # _check_price_check_gap/_check_outcome_chain 도 동일 순서로 통일한다(이 파일
    # 안에서 세 워쳐독의 패턴이 엇갈려 있던 게 이번 수리 대상이었다). 다음에
    # 네 번째 워쳐독을 추가할 때도 이 순서를 그대로 승계할 것.
    db.set_meta(conn, "collect_silence_warned_date", day)
    conn.commit()
    # 장애 경보 3종(수집급감·회차공백·체인불일치)은 **유음을 유지한다**. 기획 카드 #6 은
    # "시스템 경보도 무음"을 제안했지만 이 봇의 실패 양상과 맞지 않는다 — 07-23~26 에
    # 수집이 3일간 멈췄는데 아무도 몰랐던 이유가 정확히 '조용해서'였다. 알림이 안 오는
    # 것과 봇이 죽은 것을 사용자가 구분할 유일한 수단이 이 경보다. 빈도도 각 하루 1회
    # 상한이라 소음원이 아니다(소음원은 예고 알림이었고 그쪽을 무음으로 돌렸다).
    text = telegram.render_collect_silence_alert(
        cfg_get("collect_silence_window_hours"), baseline_avg)
    if telegram.send(text):
        logger.warning("[체크] 수집 급감 경고 발송 (직전 %.1f건/일 -> 최근 0건)", baseline_avg)
        return True
    return False


# ── 가격체크 회차 자체 정지(공백) 감시 (2026-07-27 기획 카드 #2 과제2) ────────
# cron-job.org(주 경로, 2분)와 GH schedule(백업, 30분, price-check.yml)이 둘 다
# 죽으면 이 파일 자체가 실행되지 않으므로, '회차가 도는 동안' 자기 정지를 스스로
# 감지할 방법은 없다 - 유일한 관측 지점은 "다음에 살아난 회차가 직전 last_check_at
# 과 지금의 차이(공백)를 사후에 재구성"하는 것뿐이다. _load_last_check/_save_last_check
# 가 이미 meta.last_check_at 을 매 회차 갱신해두므로, 그 값을 새 함수를 추가하지 않고
# 재사용한다(요구사항: storage/db.py 는 get_meta/set_meta 호출만).
#
# GH schedule 백업이 있어도 공백이 최대 수십 분까지는 정상 범위다(설정값
# price_check_gap_alert_minutes 주석 참고) - 임계값을 그 위로 넉넉히 잡아 "백업만으로
# 도는 정상 상황"을 오탐하지 않는다. 하루 1회만 경보(다른 감시들과 동일 게이트 패턴).
def _runner_queue_wait_min() -> Optional[float]:
    """price-check.yml 이 잰 '러너 배정 대기'(분). 회차는 자기가 대기열에 얼마나 앉아
    있었는지 알 수 없어 워크플로가 run_started_at 과 실행 시각의 차이를 env 로 넘긴다.
    로컬 실행·측정 실패·이상값이면 None → 경고 문구는 종전 그대로."""
    raw = os.getenv("RUNNER_QUEUE_WAIT_MIN", "").strip()
    if not raw:
        return None
    try:
        v = float(raw)
    except ValueError:
        return None
    return v if v >= 0 else None


def _check_price_check_gap(conn, now: float, cfg_get) -> bool:
    # 2026-07-27 M-A1: 이 감시가 보는 건 **하트비트**(last_cycle_at)다 - "회차가
    # 깨어났는가"를 묻는 것이지 "스캔에 성공했는가"가 아니다(후자는 last_check_at).
    # last_check_at 폴백은 **영구 보존**한다: 배포 첫 회차뿐 아니라, 커밋백 실패로
    # 회차 DB 가 옛 스냅샷으로 되돌아가면 last_cycle_at 이 다시 사라질 수 있다.
    # 폴백이 없으면 그때마다 gap 감시가 1회 침묵한다(비용은 2줄).
    prev = _load_last_cycle(conn)
    if prev is None:
        prev = _load_last_check(conn)
    if prev is None:
        return False  # 최초 회차(신규 DB) - 비교 대상이 없으니 고장 판정 불가
    gap_min = (now - prev) / 60.0
    if gap_min < 0:
        return False  # 시계 역행/수동 편집 - 신뢰하지 않는다(다른 due 판정과 동일 원칙)

    # 마지막 공백은 매 회차 덮어쓰기, 최장 공백은 역대 최댓값만 갱신 - 둘 다
    # show_status 건강 상태 섹션에 그대로 노출된다(순수 기록, 알림/필터 무관).
    db.set_meta(conn, "last_price_check_gap_min", f"{gap_min:.1f}")
    prev_max_raw = db.get_meta(conn, "max_price_check_gap_min")
    try:
        prev_max = float(prev_max_raw) if prev_max_raw else 0.0
    except (TypeError, ValueError):
        prev_max = 0.0
    if gap_min > prev_max:
        db.set_meta(conn, "max_price_check_gap_min", f"{gap_min:.1f}")
        db.set_meta(conn, "max_price_check_gap_at", str(now))

    threshold = cfg_get("price_check_gap_alert_minutes")
    if gap_min < threshold:
        return False

    day = _day_kst(now)
    if db.get_meta(conn, "price_check_gap_warned_date") == day:
        return False  # 오늘 이미 경고 발송함 - 중복 방지(collect_silence 와 동일 패턴)

    # 2026-07-27 수리(A-m2): meta→commit→send 순서 통일 - 이유는 위
    # _check_collect_silence 상단 주석 참고(같은 회차 뒤쪽 처리가 죽어도 "오늘 이미
    # 처리함" 기록은 살아남아야 한다는 원칙). 이 파일 안 세 워쳐독
    # (수집급감/가격체크공백/해시체인)이 이제 전부 동일 순서다.
    db.set_meta(conn, "price_check_gap_warned_date", day)
    conn.commit()
    queue_wait = _runner_queue_wait_min()
    text = telegram.render_price_check_gap_alert(gap_min, threshold, queue_wait_min=queue_wait)
    if telegram.send(text):
        logger.warning("[체크] 가격체크 공백 경고 발송 (직전 공백 %.1f분 > 임계 %.1f분, 러너 대기 %s)",
                       gap_min, threshold,
                       "미측정" if queue_wait is None else f"{queue_wait:.0f}분")
        return True
    return False


# ── 적중 DB 해시체인 무결성 검증 (2026-07-27 기획 카드 #3) ────────────────
# 하루 1회만(meta 날짜 게이트, _check_collect_silence/_check_deletions 와 동일
# 패턴) storage.db.verify_outcome_chain 을 돌려 사후 행 변조·유실을 자가 감지한다.
# 판정 자체와 무관한 부가 안전장치라 - 검증이 실패하거나 예외를 던져도 이 회차
# (run_once, 2분 주기 핫패스)는 절대 죽으면 안 된다. 호출부에서 예외를 전부 삼킨다.
_OUTCOME_CHAIN_CHECK_META = "last_outcome_chain_check_day"


def _check_outcome_chain(conn, now: float, day: str) -> bool:
    """하루 게이트 통과 시에만 체인 전체를 재계산 검증. 불일치 발견 시 경보 1회.
    반환: 경보를 실제로 발송했으면 True(테스트/요약용).

    verify_outcome_chain 자체가 예외를 던져도(예상 밖 DB 상태 등) 여기서 삼키고
    게이트를 오늘 것으로 마감한다 - 그래야 지속되는 내부 버그가 2분마다 매 회차
    같은 예외를 반복시키는 소음이 되지 않는다(호출부 run_once 의 try/except 는
    그래도 이중 방어로 남겨둔다)."""
    if db.get_meta(conn, _OUTCOME_CHAIN_CHECK_META) == day:
        return False  # 오늘 이미 검증함 - 중복 방지
    try:
        mismatch = db.verify_outcome_chain(conn)
    except Exception as e:  # noqa: BLE001 - 검증 실패가 회차를 죽이면 안 됨
        logger.warning("[체크] 해시체인 재계산 중 예외(무시): %s", e)
        db.set_meta(conn, _OUTCOME_CHAIN_CHECK_META, day)
        conn.commit()  # 2026-07-27 수리(A-m2): 아래 정상 경로와 동일하게 즉시 확정 -
        # 이 분기는 send 로 이어지진 않지만, 같은 회차 뒤쪽이 죽었을 때도 "오늘
        # 검증 시도함"(그리고 실패함) 기록이 살아남아야 다음 회차가 같은 예외를
        # 반복하며 매번 소음을 내지 않는다.
        return False
    db.set_meta(conn, _OUTCOME_CHAIN_CHECK_META, day)  # 정상이든 불일치든 오늘은 1회로 끝
    # 2026-07-27 수리(A-m2): 이 함수는 원래도 meta 를 send 보다 먼저 썼지만 commit
    # 시점이 없어, run_once 전체를 감싸는 with-블록이 뒤쪽에서 롤백되면 이 meta 도
    # 함께 사라졌다 - _check_collect_silence/_check_price_check_gap 과 순서(meta→
    # commit→send)를 맞춘다(이 파일 안 세 워쳐독 패턴 통일이 이번 수리의 목적).
    conn.commit()
    if mismatch is None:
        return False
    logger.warning("[체크] 적중 DB 해시체인 불일치 감지 - level_id=%s reason=%s",
                   mismatch.get("level_id"), mismatch.get("reason"))
    return telegram.send(telegram.render_outcome_chain_alert(mismatch))


def _build_clusters(levels: list, band_pct: float) -> list:
    """엔트리 내림차순 greedy 병합. 반환: [ [level,...](entry 내림차순), ... ]

    2026-07-26 리팩터: 규칙 본체는 analytics.clustering.build_clusters 로 옮겨
    정본(canonical)을 그쪽 하나로 통일했다(주간 리포트 쪽 confluence 집계와 동일
    정의 보장 — 예전엔 이 함수와 클러스터링 모듈에 같은 규칙이 두 곳 있었다).
    실시간 경로는 window_sec 제약이 필요 없으므로(항상 '지금 동시에 살아있는'
    레벨만 넘어옴) 시간 인자 없이 위임한다 — 동작은 이전과 완전히 동일
    (scripts/test_price_logic.py 클러스터 회귀 테스트로 증명)."""
    return clustering.build_clusters(levels, band_pct)


def _coin_band(base_pct: float, day_range, cfg_get) -> float:
    """코인의 당일 변동 폭에 맞춘 묶음 범위(%) (2027-01-01).

    종전엔 모든 코인이 1% 고정이라, 하루 15%씩 움직이는 코인의 1.5% 떨어진 두 진입가가
    따로 알림이 됐다. 당일 변동 폭이 기준(5%)의 몇 배인지만큼 넓히되 1~3배로 제한한다.
    변동 폭을 모르면(조회 실패·테스트) 종전 값 그대로."""
    try:
        if not cfg_get("cluster_band_dynamic") or not day_range or day_range <= 0:
            return base_pct
        ref = float(cfg_get("cluster_band_ref_range") or 0.05)
        mult = max(1.0, min(float(cfg_get("cluster_band_max_mult") or 3.0), day_range / ref))
        return base_pct * mult
    except Exception:  # noqa: BLE001
        return base_pct


def _record_touch_extra(conn, ids, coin: str, current_krw, cfg_get) -> None:
    """터치 알림이 나간 순간의 참고 값 2가지를 **기록만** 한다 (2027-01-01).
    · 빗썸 시세와의 차이(%) — 업비트만 순간적으로 튄 값이었는지 나중에 가려 보기 위함
    · 최근 1시간 선물 강제청산 건수(롱/숏, OKX 공개) — 등급 재설계의 후보 항목
    알림 내용·발송 여부에는 영향이 없고, 실패는 전부 삼킨다."""
    if not cfg_get("touch_extra_record_enabled"):
        return
    timeout = cfg_get("http_timeout_sec")
    gap = liq = None
    try:
        gap = upbit.bithumb_gap_pct(coin, current_krw, timeout)
    except Exception as e:  # noqa: BLE001
        logger.info("[체크] %s 빗썸 비교 실패(무시): %s", coin, e)
    try:
        liq = binance.fetch_okx_liquidations_1h(coin, timeout)
    except Exception as e:  # noqa: BLE001
        logger.info("[체크] %s 청산 조회 실패(무시): %s", coin, e)
    try:
        db.record_touch_extra(conn, ids, gap, liq)
    except Exception as e:  # noqa: BLE001
        logger.warning("[체크] %s 참고 값 기록 실패(무시): %s", coin, e)


def _rep(cluster: list, current_usd: float = 0.0) -> dict:
    """대표 레벨 = 터치 시점 재채점 등급점수 최고 (필터·표시 기준).

    current_usd 가 주어지면 모든 멤버를 재채점해 비교 — 수집 시점 score 를 그대로
    쓰면 수집 후 가격 변동으로 근접도 점수가 달라진 멤버를 잘못 선택할 수 있다.
    단일 멤버 클러스터 또는 current_usd=0 이면 수집 시점 score 로 폴백(경량 경로).
    동점 시 진입가 최고 → 최신 수집 → id 순 (완전 결정, list 순서 의존 제거)."""
    if not current_usd or len(cluster) == 1:
        return max(cluster, key=lambda l: (l.get("score") or 0, l.get("entry_usd") or 0, l.get("collected_at") or 0, l.get("id") or 0))
    from collector.grading import regrade_current  # 순환 import 방지 지연 로드
    return max(cluster, key=lambda l: (regrade_current(l, current_usd)[1], l.get("entry_usd") or 0, l.get("collected_at") or 0, l.get("id") or 0))


def _tp_distance_penalty(direction: str, entry, target) -> float:
    """'목표 거리 감점' 폭(양수)만 돌려준다 — 관찰집계의 되돌림 판정 전용.

    2026-07-26 사용자 결정: 감점이 없었으면 알림이 나갔을 억제 건수를 기록한다.
    최초엔 규칙을 여기 복제했으나(당시 grading.py 를 다른 개발자가 편집 중),
    같은 날 배점표가 grading.TP_DISTANCE_BANDS 로 단일화되면서 위임으로 정리했다 —
    출처가 하나뿐이라 드리프트 자체가 발생할 수 없다."""
    from collector.grading import tp_distance_points  # 순환 import 방지 지연 로드
    # has_rr=True → 감점 구간(<5%)만 반환하고 보상 구간(5%+)은 0 반환.
    # (이 함수의 용도는 '감점 폭 역산' 하나뿐 — 등급 채점은 항상 has_rr=False)
    return -tp_distance_points(direction, entry, target, has_rr=True)


def _arming_since(conn, cfg_get, now: float) -> float:
    """무장 기능 최초 활성 시각(epoch) — 레거시 관용의 기준선 (2026-09-27 S1).

    meta.arming_since 가 있으면 그 값. 없으면 settings `watch_arming_since_ts`
    (운영 DB 에서 무장이 처음 기록된 회차 시각으로 확정한 값)를, 그것도 없으면
    now 를 meta 에 1회 기록하고 쓴다. 이 시각 **이전** 수집 행만 첫 판정 관용을
    받는다. meta 기록 실패는 회차를 막지 않는다(값은 이번 회차에 그대로 사용)."""
    raw = db.get_meta(conn, "arming_since")
    try:
        if raw:
            return float(raw)
    except (TypeError, ValueError):
        logger.warning("[체크] meta.arming_since 파싱 실패(%r) — 재설정", raw)
    since = float(cfg_get("watch_arming_since_ts") or now)
    try:
        db.set_meta(conn, "arming_since", repr(since))
        conn.commit()
    except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
        logger.warning("[체크] meta.arming_since 기록 실패(무시하고 진행): %s", e)
    return since


def _arm_floor(lv: dict) -> float:
    """터치 판정에 인정할 캔들의 시작 시각 하한 (2026-09-27 무장 게이트 ①).

    종전엔 collected_at 하나였다(레벨이 존재하기 전 가격으로 터치되던 문제 방어).
    무장 게이트가 붙은 뒤로는 **무장 이후** 캔들만 인정해야 한다: 진입가 아래에서
    수집된 레벨이 나중에 진입가 위로 올라와 무장하면, 무장 전 저가(=수집 당시의
    낮은 가격)가 캔들 창에 그대로 남아 있어 무장 직후 회차에서 곧바로 '터치'로
    읽힌다 — 버그를 한 회차 늦게 재현하는 셈이다. 그래서 하한은 두 시각의 **큰
    쪽**이다. armed_at 이 NULL(스위치 OFF·레거시 관용 경로)이면 종전과 동일."""
    return max(float(lv.get("collected_at") or 0.0), float(lv.get("armed_at") or 0.0))


def _touch_quality(candles, collected_at: float, trigger_krw: float, now: float):
    """터치 캔들의 관통 깊이(%)·종가 이탈(0/1) — (2026-08-15 Tier1) **기록 전용**.

    터치 캔들 = 수집(collected_at) 이후 시작한 첫 캔들 중 저가가 트리거(그 레벨
    자신의 엔트리 KRW) 이하인 것 — 터치 검출(_eff_low)과 동일한 수집 이후 원칙.
    반환 (penetration_pct, closed_below). 캔들이 없거나(현재가 단독 감지) 터치
    캔들을 못 찾으면 (None, None). 종가는 fetch_range_since 5-튜플 확장 이후에만
    존재 — 구 4-튜플(테스트 스텁 등)이면 closed_below 만 None(len 가드).

    진행 중 캔들 배제 (2026-08-16 리뷰 Fix1): 실시간 감지의 터치 캔들은 대부분
    '지금 진행 중인' 1분봉이라 c[4]가 잠정 종가다 — 그대로 기록하면 closed_below
    가 1 쪽으로, 관통 깊이는 얕은 쪽으로 체계적 편향되고 최초기록우선(IS NULL)
    이라 영구 고착된다. 터치 캔들은 **완성된 경우(c[1] <= now)에만** 인정하고,
    첫 터치 캔들이 진행 중이면 (None, None) — 뒤쪽 캔들로 넘어가지 않는다
    (첫 터치 캔들이 아닌 캔들의 품질은 이 지표의 정의가 아니다). NULL 로 남은
    건은 _backfill_touch_quality 가 다음 회차들에서 완성 캔들로 소급 기록한다.
    필터·알림·판정 어디에도 쓰지 않는다 — 꼬리 스침 vs 종가 안착 사후 분석용."""
    if not candles or not trigger_krw or trigger_krw <= 0:
        return None, None
    for c in candles:
        if c[0] >= (collected_at or 0) and c[3] <= trigger_krw:
            if c[1] > now:
                return None, None  # 진행 중 캔들 — 백필 대상 (잠정값 기록 금지)
            pen = (trigger_krw - c[3]) / trigger_krw * 100
            close = c[4] if len(c) > 4 else None
            closed = None if close is None else (1 if close <= trigger_krw else 0)
            return pen, closed
    return None, None


def _backfill_supply_1h(conn, now: float, timeout: float) -> None:
    """터치 후 1h 수급 재판정 소급 기록 (2026-08-16 F6) — 회차당 최대 5행.

    touched_at 기준 1~2h 사이이고 touch_supply_1h 가 NULL 인 행에 대해
    fetch_deriv_snapshot + fetch_cvd_ratio 로 시점 수급을 재계산해 저장한다.
    무거운 옵션/청산/DXY/매크로 컨텍스트는 생략(캐시 없음 — 추가 콜 0 원칙);
    펀딩·OI·CVD 세 신호만으로 라벨이 결정되는 경우가 대부분이다.
    모든 예외를 행 단위로 삼킨다 — 이 기능이 2분 핫패스를 죽이면 안 된다."""
    pending = db.get_supply_1h_pending(conn, now)
    for row in pending:
        coin = row["coin_symbol"]
        try:
            _deriv = binance.fetch_deriv_snapshot(coin, timeout)
            if not _deriv:
                continue
            _funding = _deriv.get("fr")
            _pchg = _deriv.get("pchg")
            _oi_now = _deriv.get("oi")
            _oi_chg = None
            if _oi_now:
                _oi_base = db.get_oi_baseline(conn, coin, now)
                if _oi_base:
                    _oi_chg = (_oi_now - _oi_base) / _oi_base * 100
            _cvd = binance.fetch_cvd_ratio(coin, timeout)
            verdict = binance.derive_supply_verdict(
                _funding, _oi_chg, _pchg, cvd_ratio=_cvd)
            if verdict[0] is not None:
                db.record_supply_1h(conn, row["id"], f"{verdict[0]}|{verdict[1]}")
        except Exception as e:  # noqa: BLE001
            logger.warning("[체크] %s 1h 수급 재판정 실패(무시): %s", coin, e)


def _backfill_touch_quality(conn, now: float, usdt_krw, get_range_fn) -> None:
    """터치 품질(관통/종가이탈) NULL 소급 기록 — (2026-08-16 리뷰 Fix1b) 회차당 1회.

    _touch_quality 가 진행 중 캔들을 거부하면서(위) 실시간 터치는 대부분 첫
    회차에 NULL 로 남는다 — 여기서 '터치 캔들이 확실히 완성된'(touched_at 이
    now-60 이전) 행만 골라 완성 캔들로 채운다. 상한 21600초(6h) = 15분봉 폴백
    없이 1분봉 창(최대 200분)을 훨씬 넘는 다운타임 잔여분은 포기(오래된 건은
    분석 가치 대비 콜 비용이 안 맞는다 — fail-safe 로 영구 NULL 허용).

    기준가는 각 레벨 **자신의** 엔트리(entry_usd × 현재 usdt_krw) — 클러스터
    상단이 아니다(Fix2 per-member 원칙과 동일 축). 터치 시점과 현재의 환율
    드리프트(6h 내 <1%)로 관통이 미세 음수가 될 수 있어 0 으로 클램프한다.

    캔들 예산: 회차당 최대 5행 × 1콜 = **+5콜 상한, 대기 행이 있을 때만** —
    run_once 의 감시/판정 예산(30/40콜)과 별도지만 총량이 작아 안전하다.
    쓰기는 db.set_touch_quality 의 IS NULL 가드 경유(멱등 — 경합·재실행 무해).
    모든 예외는 삼킨다 — 이 기능이 2분 핫패스를 죽이면 안 된다."""
    if not usdt_krw:
        return
    rows = db.get_touch_quality_pending(conn, now - 21600, now - 60, limit=5)
    for lv in rows:
        try:
            entry = lv.get("entry_usd") or 0
            touched_at = lv.get("touched_at")
            if entry <= 0 or not touched_at:
                continue
            e_krw = entry * usdt_krw
            minutes = int((now - touched_at + 59) // 60) + 3  # ceil + 여유 3분
            candles = get_range_fn(lv["ticker"], minutes)
            if not candles:
                continue
            for c in candles:
                # touched_at 은 터치 캔들의 종료 시각(t_anchor) — 그 캔들 자신은
                # c[0] < touched_at <= c[1] 로 특정된다.
                if c[0] < touched_at <= c[1]:
                    pen = max(0.0, (e_krw - c[3]) / e_krw * 100)  # 환율 드리프트 클램프
                    close = c[4] if len(c) > 4 else None
                    closed = None if close is None else (1 if close <= e_krw else 0)
                    db.set_touch_quality(conn, lv["id"], pen, closed)
                    break
        except Exception as e:  # noqa: BLE001 - 소급 기록 실패가 회차를 죽이면 안 됨
            logger.warning("[체크] %s 터치 품질 백필 실패(무시): %s",
                           lv.get("ticker"), e)


def _post_age_hours(lv: dict, touched_at) -> Optional[float]:
    """글 발행→터치 경과 시간(h) — (2026-08-16 Tier2) **기록 전용** 비정규화 값.

    = (터치시각 - 수집시각)/3600 + (수집 시점 글 나이 post_age_minutes)/60.
    collected_at 은 봇이 글을 발견한 시각일 뿐이라, 발행 기준 나이는 수집 시점에
    이미 흘러 있던 post_age_minutes 를 더해야 나온다. 신선도 창(168h) 조이기의
    근거 데이터(시들음 분석) — 알림·필터·판정 어디에도 쓰지 않는다.
    수집 시각이 없으면 None (계산 불능 — fail-safe). 터치 시각은 각 레벨의
    t_anchor(실제 도달한 첫 캔들의 종료 시각, 2026-08-16 리뷰 Fix3) — 종전의
    회차 시각(now)은 다운타임 소급 터치에서 실제 터치보다 최대 수 시간 뒤라
    글나이를 부풀렸다. 이제 audit_dump 의 touched_at 기준과 일치한다."""
    col = lv.get("collected_at")
    if not col or not touched_at:
        return None
    try:
        return (touched_at - col) / 3600.0 + (lv.get("post_age_minutes") or 0) / 60.0
    except (TypeError, ValueError):
        return None


def _touch_sound_urgency(rep_grade, cfg_get) -> str:
    """터치 본알림 유/무음 결정 (2026-08-15 C등급 무음 푸시 — 사용자 승인 Tier1).

    대표 레벨의 **재채점** 등급(min_grade 필터가 실제로 본 그 값)이
    alert_sound_min_grade 이상이면 유음("high"), 미만이면 무음("low" →
    telegram.send 가 disable_notification=true). 메시지 내용·양식·발송 여부는
    전부 불변 — 소리만 갈린다. 예고는 이 함수와 무관하게 종전대로 무음.
    근거(research_2026-08-15_alert_quality.md): 유음 푸시 예산을 B급 이상에만."""
    from collector.grading import meets_min_grade  # 순환 import 방지 지연 로드
    return "high" if meets_min_grade(
        rep_grade or "D", cfg_get("alert_sound_min_grade")) else "low"


def _tp_dispatch(text: str, urgency: str, cfg_get, reply_to: int = None,
                 conn=None, kind: str = None, coin: str = None) -> tuple:
    """TP 알림 발송 디스패치 (2026-09-13 A안). 반환 (성공여부, sent플래그).

    tp_alert_send_enabled=False 면 **telegram.send 만 생략**하고 (True, 0) 을
    돌려준다 — 즉 발송 성공과 동일하게 취급한다. 이게 핵심 계약이다: 호출부는
    실패 시 인덱스 롤백 + set_pending_tp 로 다음 회차 재시도를 걸어두므로,
    OFF 를 '실패'로 흘리면 매 회차 재시도하는 무한 루프에 빠지고 pending_tp 가
    영구 잔류해 stale-force-hit 방어까지 흔든다.
    sent 플래그는 alerts_log.sent 에 그대로 실려 '기록은 됐지만 발송은 안 됨'을
    구분한다. 나머지(CAS 전진·record_alert·ledger·resolve_outcome)는 전부 종전대로.
    """
    if cfg_get("tp_alert_send_enabled"):
        return bool(telegram.send(text, urgency=urgency)), 1
    # 2027-01-01 대표 결정: 목표 도달을 터치 알림의 **무음 답글**로 붙인다. 터치 알림이
    # 없던 건(reply_to 없음)은 종전대로 발송하지 않는다.
    if cfg_get("tp_reply_enabled") and reply_to:
        # 한 알림에 여러 글이 묶이면 글마다 같은 단계 답글이 붙는다 → 메시지당 단계별 1회만.
        if conn is not None and kind:
            if _reply_muted(conn, coin):
                return True, 0
            if not db.followup_claim(conn, reply_to, kind):
                return True, 0
            conn.commit()
            if telegram.send(text, urgency="low", reply_to_message_id=reply_to):
                return True, 1
            db.followup_release(conn, reply_to, kind)
            conn.commit()
            return False, 1
        return bool(telegram.send(text, urgency="low", reply_to_message_id=reply_to)), 1
    return True, 0


def _reply_muted(conn, coin) -> bool:
    """대표가 /제외 로 끈 코인인가 — 답글도 함께 끈다(2027-01-01 대표 결정). 기록·판정은 그대로."""
    from notify import commands   # 지연 import (순환 방지)
    return commands.is_muted(conn, coin)


def _followup_reply(conn, lv: dict, kind: str, text: str, cfg_get) -> bool:
    """터치 알림에 무음 답글 1건 (2027-01-01). 메시지당 종류별 1회. 모든 실패는 삼킨다 —
    답글이 판정·종결·회차를 막으면 안 된다."""
    try:
        mid = db.get_touch_message_id(conn, lv["id"])
        if not mid or _reply_muted(conn, lv.get("coin_symbol")) \
                or not db.followup_claim(conn, mid, kind):
            return False
        conn.commit()          # 차례를 먼저 확정(회차 겹침에서 중복 발송 차단)
        if telegram.send(text, urgency="low", reply_to_message_id=mid):
            logger.info("[답글] %s %s (msg=%d)", lv.get("coin_symbol"), kind, mid)
            return True
        db.followup_release(conn, mid, kind)
        conn.commit()
        return False
    except Exception as e:  # noqa: BLE001
        logger.warning("[답글] %s %s 실패(무시): %s", lv.get("coin_symbol"), kind, e)
        return False


# ── 결과 이모지 반응 (2026-09-22 Q4 사용자 결정) ────────────────────────────
# 우선순위: 좋은 결과가 나쁜 결과에 **덮이지 않는다**. 클러스터 형제는 같은
# touch_message_id 를 공유하는데(터치 본알림 1건), 형제마다 판정 시점·결과가
# 다르므로 순서를 정하지 않으면 최종 완주(🏆) 뒤에 형제의 손절(👎)이 덮어쓴다.
# 앞쪽일수록 강함 — 이미 같거나 더 강한 반응이 달려 있으면 새 반응을 달지 않는다.
_REACTION_PRIORITY = ("hit", "tp_partial", "timeboxed_win", "fail")


def _react(conn, lv: dict, key: str, cfg_get) -> bool:
    """터치 본알림 메시지에 결과 이모지 반응을 단다. 성공 시 True (2026-09-22 Q4).

    - `tp_alert_send_enabled`(현 운영값 False)와 **무관하게** 동작한다 — 반응은
      '발송'이 아니라 이미 보낸 메시지의 속성이고, 새 알림이 0건이기 때문이다.
    - touch_message_id 가 없는 레벨(억제 터치·발송 실패·기능 배포 이전 과거 행)은
      조용히 건너뛴다.
    - 이미 같거나 더 강한 반응이 달려 있으면 건너뛴다(_REACTION_PRIORITY).
    - **모든 실패는 삼킨다**: 반응이 판정·종결·회차를 막으면 절대 안 된다."""
    try:
        if not cfg_get("result_reaction_enabled"):
            return False
        if key == "fail" and not cfg_get("result_reaction_fail_enabled"):
            return False   # 손절 표시만 따로 끄는 스위치(사용자 취향 분리)
        emoji = (cfg_get("result_reaction_emoji") or {}).get(key)
        if not emoji:
            return False
        mid = db.get_touch_message_id(conn, lv["id"])
        if not mid:
            return False   # 억제 터치·발송 실패·구 행 — 조용히 스킵
        try:
            rank = _REACTION_PRIORITY.index(key)
        except ValueError:
            return False
        for prev in db.get_touch_reactions(conn, mid):
            if prev in _REACTION_PRIORITY and _REACTION_PRIORITY.index(prev) <= rank:
                return False   # 이미 같거나 더 좋은 결과가 달려 있다
        if not telegram.set_reaction(mid, emoji):
            return False
        db.set_touch_reaction(conn, mid, key)
        conn.commit()
        logger.info("[적중판정] %s 결과 반응 %s (msg=%d)",
                    lv.get("coin_symbol"), emoji, mid)
        return True
    except Exception as e:  # noqa: BLE001 - 반응 실패는 무조건 무해해야 한다
        logger.warning("[적중판정] 결과 반응 실패(무시): %s", e)
        return False


def _tp_cluster_dup(lv: dict, all_touched: list, kind: str, db_path: str,
                    band_pct: float, since: float) -> bool:
    """클러스터 형제 레벨이 이미 같은 TP 종류를 최근 발송했는지 확인.

    pairwise 거리 비교 — greedy top-down build_clusters 의 밴드 비대칭(m-5)으로
    경계 형제가 다른 클러스터에 배치되는 문제를 방지한다. 중복 차단 용도이므로
    pairwise 가 greedy 보다 보수적(=더 넓게 차단)인 것이 올바른 방향이다."""
    entry = lv.get("entry_usd") or 0
    if entry <= 0:
        return False
    coin = lv["coin_symbol"]
    lid = lv["id"]
    for sibling in all_touched:
        if sibling["id"] == lid or sibling["coin_symbol"] != coin:
            continue
        sib_entry = sibling.get("entry_usd") or 0
        if sib_entry <= 0:
            continue
        hi, lo = max(entry, sib_entry), min(entry, sib_entry)
        if (hi - lo) / hi * 100 > band_pct:
            continue
        if alert_ledger.recent_exists(
                db_path, coin, kind, [sibling["id"]], since):
            return True
    return False


def _magnify_feasible(scan_from: float, c_end: float, cfg_get) -> bool:
    """체결내역 재검사를 '시도할 수 있는' 구간인지 — 예산과 무관한 길이 제약만 본다.

    magnify_order 가 이 함수로 조기 반환하므로 규칙의 출처는 여기 하나다. 호출부는
    같은 판정을 관찰집계 분류(ambiguous_skipped = 체결내역을 아예 못 봄)에만 쓴다."""
    return c_end - scan_from <= cfg_get("bar_magnifier_max_span_sec")


def magnify_order(ticker: str, scan_from: float, c_end: float,
                  tp_krw: float, sl_krw: float, cfg_get) -> Optional[str]:
    """동시터치 캔들을 체결내역으로 '확대'해 TP·SL 도달 순서를 판별 (Bar Magnifier).

    반환 'hit' | 'miss' | None(판별 불가 → 호출부는 기존 보수적 처리를 유지).

    왜 체결내역인가: 업비트 공개 API의 최소 캔들 단위가 1분이라 '하위 봉'이 없다.
    개별 체결 틱이 사실상 최하위 타임프레임이고, 그 안에는 밀리초 시각과 체결
    일련번호가 있어 같은 1분 안의 실제 순서를 그대로 복원할 수 있다.

    비용: ambiguous 가 발생한 순간에만(정상 회차엔 0콜) 최대 max_pages 콜.
    체결내역은 캔들과 레이트리밋 그룹이 분리돼 있어 판정용 캔들 예산과 무관하다.

    scan_from 은 max(캔들 시작, 터치 시각) — 터치 이전 체결이 순서 판정에 섞이지
    않게 한다(캔들 스캔부의 '터치 이후만' 원칙과 동일, 2026-07-26 감사 major2 취지).
    """
    if not _magnify_feasible(scan_from, c_end, cfg_get):
        return None
    trades = upbit.fetch_trades_window(
        ticker, scan_from, c_end, cfg_get("http_timeout_sec"),
        max_pages=cfg_get("bar_magnifier_max_pages"))
    if not trades:
        return None
    for _ts, price in trades:            # 시간 오름차순 — 먼저 닿은 쪽이 승부를 결정
        if tp_krw > 0 and price >= tp_krw:
            return "hit"
        if sl_krw > 0 and price <= sl_krw:
            return "miss"
    # 구간은 덮었는데 어느 쪽에도 안 닿았다 = 캔들 고저와 불일치(경계/데이터 이상).
    # 억지로 결론 내지 않고 보수적 처리로 되돌린다.
    return None


def _below_follower_floor(lv: dict) -> bool:
    """TradingView 작성자 팔로워가 collect_min_followers 미만인가. 모르면 False."""
    floor = settings.get("collect_min_followers") or 0
    fw = lv.get("author_followers")
    return bool(floor and fw is not None and fw < floor
                and (lv.get("source") or "tradingview") == "tradingview")


def run_once(now: float | None = None) -> dict:
    """1회 체크. 반환 요약 dict (테스트/로그용)."""
    now = now if now is not None else time.time()
    cfg_get = settings.get
    db_path = cfg_get("db_path")
    db.init_db(db_path)

    summary = {"checked": 0, "previews": 0, "touches": 0, "suppressed": 0}

    with db.connect(db_path) as conn:
        # 가격체크 회차 자체 정지 감시 (카드 #2 과제2) - 반드시 이 회차가 last_check_at
        # 을 갱신하기 '전'에 돌아야 직전 값과의 공백을 잴 수 있다. 다른 부가 감시와
        # 동일하게 통째로 격리 - 이 기능의 버그가 2분 핫패스를 죽이면 안 된다.
        try:
            if _check_price_check_gap(conn, now, cfg_get):
                summary["price_check_gap_alert"] = True
        except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
            logger.warning("[체크] 가격체크 공백 감시 실패(무시하고 진행): %s", e)

        # 기동 하트비트 갱신 (2026-07-27 M-A1). 반드시 gap 판정 **뒤** — gap 은 직전
        # 값과의 차이를 재기 때문이다. 즉시 commit 하는 이유는 A-m2 로 확립한
        # meta→commit 패턴 승계: "이 회차가 깨어났다"는 사실은 회차가 나중에 어떻게
        # 죽든(환율 실패·타임아웃·하드킬) 남아야 다음 회차가 거짓 공백 경보를 안 낸다.
        _save_last_cycle(conn, now)
        conn.commit()

        # 수집 급감 감시는 활성 레벨 유무와 무관하게 매 회차 수행(조용한 고장 감지가
        # 목적이라, 아래 "대상 없음" 조기 반환보다 먼저 돌아야 한다).
        # 2026-07-27 수리(m-A7): 나머지 두 워쳐독과 같은 try 격리를 붙인다 - 순서는
        # meta→commit→send 로 통일돼 있었지만 격리만 이 하나가 맨몸이었다.
        # render_collect_silence_alert 나 db.get_meta 가 던지면 2분 핫패스가 통째로
        # 죽는다("회차 생존 최우선" 원칙은 세 워쳐독에 동일하게 적용된다).
        try:
            if _check_collect_silence(conn, now, cfg_get):
                summary["collect_silence_alert"] = True
        except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
            logger.warning("[체크] 수집 급감 감시 실패(무시하고 진행): %s", e)

        # 거래소 리스크 공지 감시 (카드 #5) — 유의종목/거래지원 종료를 감지해 경보 +
        # 해당 코인 대기 레벨 만료. 비문서화 API 를 쓰므로 예외를 여기서 완전히
        # 격리한다: 이 기능이 어떻게 실패하든 가격체크 회차는 계속 돌아야 한다.
        # 위치는 만료·활성조회 '앞' — 이번 회차부터 위험 코인의 알림이 멈추도록.
        try:
            ann = announcements.check_announcements(conn, now, cfg_get)
            if ann.get("alerted"):
                summary["announcement_alerts"] = ann["alerted"]
                summary["announcement_expired"] = ann["expired"]
        except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
            logger.warning("[체크] 공지 감시 실패(무시하고 진행): %s", e)

        expired = db.expire_old(
            conn, cfg_get("level_expiry_hours") * 3600, now,
            long_age_sec=(cfg_get("level_expiry_long_hours") or 0) * 3600,
            long_min_tf_hours=cfg_get("level_expiry_long_min_tf_hours") or 0)
        if expired:
            logger.info("[체크] 만료 처리 %d건", expired)

        levels = db.get_active_levels(conn, direction="long")
        unresolved = db.get_unresolved_touched(conn)  # 적중판정 대상 (활성과 별개)
        ret_pending = db.get_ret_pending(conn, now)   # 24/72h 수익률 기록 대상 (종결 무관)
        if not levels and not unresolved and not ret_pending:
            # 2026-07-27 M-A1: 이 경로는 워터마크를 전진시켜도 된다(위 환율 실패
            # 경로와 겉모습만 같고 성질이 다르다). 스캔 대상이 애초에 0건이라
            # 놓칠 터치가 없고, 이후 새로 수집되는 레벨은 _eff_low 가 collected_at
            # 이후 캔들만 인정하므로 워터마크가 앞서 있어도 손실이 없다.
            _save_last_check(conn, now)
            logger.info("[체크] 활성/판정/수익률 대상 레벨 없음")
            return summary

        # 직전 체크 시각 → 소급 저가 판정 구간. 2026-07-24 감사 #3: last_check 를
        # data/meta 에 영속화(러너 재체크아웃에도 보존)해 실제 다운타임을 반영 →
        # 200분 초과 시 15분봉 폴백이 실제로 발동한다(예전엔 항상 45분 고정이라 사문화).
        last = _load_last_check(conn)
        since_min = int((now - last) / 60) + 2 if last else 45
        # 시계 역행/스냅샷 복원으로 last > now 인 경우: 기본값(45분)으로 폴백.
        # 안 그러면 target_start 가 미래 → 모든 캔들 필터 미매칭 → 조용한 감지 실패.
        if since_min < 1:
            logger.warning("[체크] since_min<1 감지(last=%s, now=%s) - 기본 45분 폴백", last, now)
            since_min = 45

        by_ticker: dict = {}
        for lv in levels:
            by_ticker.setdefault(lv["ticker"], []).append(lv)

        # 시세는 활성 + 미종결 + 수익률대기 티커 모두 — 활성 레벨이 사라진 코인의
        # 미종결 건도 판정되고, 조기 종결 건도 24/72h 수익률이 유실되지 않도록
        # (2026-07-24 감사 #1: ret 대기 티커 누락으로 조기종결 건 수익률 영구 NULL)
        # + 거래량 감시 티커 (2026-07-31 2인검토 B-2): 밴드 있는 감시 행은 시세
        # 미보유 시 판정을 유예하는데, 시세 공급이 위 세 집합에 암묵 결합돼 있어
        # 소급 터치 지연 시 감시 말미가 유예로 표류할 수 있었다 — 직접 합집합.
        vw_tickers = set()
        if cfg_get("volume_spike_enabled"):
            vw_tickers = {r["ticker"] for r in db.get_volume_watch_active(
                conn, now, cfg_get("volume_spike_watch_hours") * 3600)}
        markets = sorted(set(by_ticker.keys())
                         | {lv["ticker"] for lv in unresolved}
                         | {lv["ticker"] for lv in ret_pending}
                         | vw_tickers)
        prices = upbit.fetch_prices(markets + ["KRW-USDT"], cfg_get("http_timeout_sec"))
        usdt_krw = prices.get("KRW-USDT")
        if not usdt_krw:
            logger.warning("[체크] KRW-USDT 환율 조회 실패 - 이번 회차 건너뜀")
            # 2026-07-27 M-A1: 이 경로는 last_check_at 을 **절대 전진시키지 않는다.**
            # 여기서 반환하는 회차는 터치 검출을 하나도 하지 않는데, 워터마크를
            # 전진시키면 그 구간이 영원히 스캔되지 않는다(재현: 업비트 장애 2시간 =
            # 환율 실패 60회차 → 복구 회차의 since_min 이 124분이어야 하는데 4분,
            # 미스캔 7,080초). usdt_krw 를 못 얻는 상황은 곧 업비트 API 가 흔들리는
            # 때이므로, "장애 중에 난 터치를 복구 후 소급 검출한다"는 보장이 하필 그
            # 보장이 필요한 유일한 상황에서 무력화된다.
            # 앞선 커밋(b965926)이 여기에 _save_last_check 를 둔 목적 — "거짓 공백
            # 경보 제거" — 은 위에서 갱신한 last_cycle_at 이 이미 달성했다.
            # 되돌린 게 아니라 옮긴 것이다.
            return summary

        preview_band = cfg_get("preview_band_pct") / 100.0
        cluster_band = cfg_get("cluster_band_pct")
        _day_ranges = upbit.last_day_ranges()   # fetch_prices 응답의 부산물(추가 호출 0)
        min_grade = cfg_get("alert_min_grade")
        daily_cap = cfg_get("alert_max_per_coin_per_day")
        global_daily_cap = cfg_get("alert_max_global_per_day")
        day = _day_kst(now)
        # 관찰 집계(스프린트5) — 알림 발송과 무관하게 조용히 누적만 한다. 필터로
        # 억제돼도 여기엔 반드시 잡힌다(방금 들어간 TP 근접도 감점의 효과 측정 등).
        obs = {"touches_total": 0, "previews_total": 0, "suppressed_grade": 0,
               "suppressed_cap": 0, "suppressed_global_cap": 0,
               "suppressed_dup": 0, "suppressed_send_fail": 0,
               "suppressed_grade_tp_penalty_only": 0, "suppressed_tp_too_close": 0,
               "preview_dwell": 0,
               "ambiguous_magnified": 0, "ambiguous_unresolved": 0,
               "ambiguous_skipped": 0, "suppressed_timeframe": 0,
               # suppressed_tp_gate: _judge_outcomes 가 실제 증분(TP 단계 알림이 본알림
               # 게이트로 차단된 건수). 그 함수의 setdefault(945) 와 bump_daily_stats
               # 의 .get 폴백이 이미 방어하지만, 초기화 대칭성 유지(2026-08-03 감사).
               "suppressed_tp_gate": 0,
               # 토큰 언락 경고 해당 터치 건수 (2026-08-14). DeFiLlama 7일 내 5%+
               # 유통량 언락 예정 코인에서 터치가 발생한 횟수 — 사후 분석 전용.
               "token_unlock_warned": 0,
               # 감시 단계 진입가 sanity 로 끊어낸 레벨 수 (2026-09-13 B1).
               "expired_entry_insane": 0}
        budget = {"calls": 0}   # 캔들 호출 예산 (감시+판정 공유, 2026-07-24 카운터 수정)
        # 스캔 공백 표시(12-01 리뷰): 캔들을 못 본 티커가 있거나 터치 알림 발송이 실패한 회차는
        # 스캔 워터마크(last_check_at)를 전진시키지 않는다 — 다음 회차가 같은 구간을 다시 본다.
        scan_gap = {"hit": False}
        _wall0 = time.time()
        range_cache: dict = {}  # ticker → 캔들목록|False(실패 네거티브캐시) — 1콜 공유
        # 작성자 종결 실적 캐시 (2026-08-01 S10 v3) — author → (n, hits). 한 회차 안에서
        # 같은 작성자를 두 번 조회하지 않는다. 판정(_judge_outcomes)은 이 루프 '뒤'라
        # 회차 내 실적이 변하지 않아 캐시가 안전하다.
        author_stats_cache: dict = {}

        # ── 진입가 sanity 2차 방어선 (2026-09-13 B1) ────────────────────────
        # 수집 단계 sanity(collector.extractor._sanity)는 "현재가를 모르면 통과"라,
        # CoinGecko 달러가가 없는 코인에서는 관문이 통째로 비어 있었다. 실제로
        # 레버리지 배수(12.5)가 GMT/MOODENG/MASK/KNC 의 진입가로 저장돼 즉시 터치로
        # 판정되고 오알림 5건이 나갔다. 수집 쪽은 업비트 폴백가로 고쳤지만
        # (scripts/run_collect._sanity_price), ① 이미 감시 중인 오염 레벨을 자동으로
        # 치우고 ② 다른 경로로 또 새더라도 알림 직전에 한 번 더 막기 위해 여기에
        # 방어선을 둔다.
        #
        # ⚠️ 기준은 **비대칭**이다(2026-09-13 실측으로 대칭안을 폐기). 부호 있는
        # 이탈률 dev = (진입가KRW - 현재가)/현재가 로 방향을 갈라, 진입가가 현재가
        # 위면 watch_entry_max_above_pct(60), 아래면 watch_entry_max_below_pct(0=꺼짐)
        # 를 쓴다. 대칭 ±60% 였다면 정상 레벨 NEAR(id=685, 하단 이탈 56.7%)가 커트
        # 코앞이라 시세가 조금만 더 오르면 함께 죽는다 — 하단 이탈은 "가격이 올라
        # 아직 안 닿은" 정상 대기 상태이고 level_expiry_hours(7일)로 정리된다.
        # 반면 오염 레벨은 전부 상단이고 최소 이탈이 +2,552% 라 자릿수가 다르다.
        # (근거 수치 전문은 config/settings.py 의 두 키 주석 참고)
        #
        # 위치가 중요하다 — 반드시 터치·예고 판정 루프보다 **앞**이어야 한다.
        # 뒤에 두면 이번 회차 알림이 이미 나간 뒤에 만료하는 꼴이라 목적을 잃는다.
        # 대상은 활성(watching/previewed) 행뿐이고(db.expire_levels_by_ids 계약),
        # 시세를 못 얻은 티커는 판단보류로 건너뛴다(fail-open — 업비트 장애가
        # 멀쩡한 레벨을 쓸어버리면 안 된다).
        _entry_max_above = cfg_get("watch_entry_max_above_pct") or 0
        _entry_max_below = cfg_get("watch_entry_max_below_pct") or 0
        if _entry_max_above > 0 or _entry_max_below > 0:
            _insane_ids = []
            for _tkr, _tlevels in by_ticker.items():
                _cur = prices.get(_tkr)
                if not _cur or _cur <= 0:
                    continue
                for _lv in _tlevels:
                    _e_usd = _lv.get("entry_usd")
                    if not _e_usd or _e_usd <= 0:
                        continue
                    _e_krw = _e_usd * usdt_krw
                    _dev = (_e_krw - _cur) / _cur * 100.0
                    # dev 부호로 방향을 가른다. 해당 방향 허용폭이 0 이하면 그
                    # 방향은 검사하지 않는다(=그 레벨은 통과). dev==0 은 어느
                    # 쪽도 아니므로 자연히 통과한다.
                    _limit = _entry_max_above if _dev > 0 else _entry_max_below
                    if _limit <= 0 or abs(_dev) <= _limit:
                        continue
                    _insane_ids.append(_lv["id"])
                    logger.warning(
                        "[체크] 진입가 이상 감지 - 만료(entry_insane): %s id=%s "
                        "진입가 %.6g원 vs 현재가 %.6g원 (이탈 %+.1f%%, %s 허용 %.0f%%)",
                        _lv.get("coin_symbol"), _lv["id"], _e_krw, _cur, _dev,
                        "상단" if _dev > 0 else "하단", _limit)
            if _insane_ids:
                try:
                    _n_insane = db.expire_levels_by_ids(
                        conn, _insane_ids, "entry_insane", now)
                    conn.commit()
                    obs["expired_entry_insane"] += _n_insane
                    # 만료한 행은 이번 회차 판정·알림 대상에서 즉시 제외한다
                    # (DB 만 고치고 메모리 목록을 그대로 두면 이번 회차에 한해
                    #  오알림이 한 번 더 나간다 — 만료의 의미가 없어진다).
                    _drop = set(_insane_ids)
                    by_ticker = {t: [l for l in lvs if l["id"] not in _drop]
                                 for t, lvs in by_ticker.items()}
                    by_ticker = {t: lvs for t, lvs in by_ticker.items() if lvs}
                    logger.info("[체크] 진입가 sanity 만료 %d건", _n_insane)
                except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
                    logger.warning("[체크] 진입가 sanity 만료 실패(무시하고 진행): %s", e)

        # ── 무장(arming) 게이트 (2026-09-27 즉시터치 버그 수리 ①) ──────────────
        # 버그: 터치 판정이 "수집 이후 저가 ≤ 진입가" 하나뿐이라, **수집 시점에
        # 이미 현재가가 진입가 아래인 롱 레벨**이 2분 뒤 회차에서 곧바로 '터치'로
        # 발송됐다. 돌파 트리거 글("$1.42 BREAKOUT", 현재가 $1.17)이 전형 —
        # 1.42 를 위로 뚫으라는 뜻인데 판정부는 "저가 1.17 ≤ 1.42" 로 읽는다.
        # 실사례 SUI id=884: 진입 1,933원 vs 현재 1,590원(관통 17.5%)으로 발송.
        # 실측: 즉시터치(<10분)&관통>10% 33건 종결 승률 4.3% vs 정상 터치 60.9%.
        #
        # 규칙: 롱은 현재가가 진입가 **위**에 있는 것을 한 번 확인(=무장)한 뒤에만
        # 터치·예고 판정 대상이 된다. 그러면 "위에서 내려와 닿았다"는 터치의 원래
        # 의미가 회복되고, 돌파 트리거 글은 실제로 돌파할 때까지 기다린다.
        #
        # 위치는 진입가 sanity **뒤**, 클러스터 구성 **앞**이다. sanity 뒤인 이유:
        # 이미 만료된 오염 레벨에 무장 상태를 찍을 이유가 없다(set_armed 가 활성
        # 행만 갱신하므로 무해하지만, 로그가 지저분해진다). 클러스터 앞인 이유:
        # 무장 안 된 레벨이 클러스터에 섞이면 그 레벨의 엔트리가 상단(top_krw)이
        # 되어 클러스터 전체의 터치 판정 기준을 오염시킨다.
        #
        # 배포 첫 회차가 곧 백필이다 — armed IS NULL 인 기존 행이 아래 규칙으로
        # 자동 판정되므로 별도 스크립트가 필요 없다. 다만 NULL 첫 판정에만
        # watch_arm_tolerance_pct(2%) 관용을 둔다: 진입가 바로 아래에서 정상
        # 대기(예고 밴드 체류 등)하던 레벨까지 armed=0 으로 잠그면 정상 대기를
        # 벌주는 셈이다. 0 → 1 승격에는 관용이 없다(있으면 진입가 2% 아래에서
        # 무장해 버그가 축소 재발한다).
        #
        # short 는 대칭(current <= entry 로 무장). 현재 collect_short_enabled=False
        # 라 표본이 없지만, 켜질 때 이 게이트가 빠져 있으면 같은 버그가 반대
        # 방향으로 재발하므로 로직은 지금 넣어 둔다.
        #
        # 시세 미확보 티커는 판단보류(fail-open, sanity 와 같은 관례) — 다만 무장
        # 판정이 안 된 레벨은 아래 필터에서 이번 회차 대상에서 빠진다. 업비트
        # 장애로 시세가 없으면 애초에 터치 판정도 못 하므로 손실이 없다.
        #
        # 2026-09-27 S1 수리(감사 P0-3 / A-T2): 위 관용이 **모든 신규 레벨**에
        # 적용되고 있었다(신규 행도 INSERT 시 armed=NULL 이라 첫 판정이 항상
        # '레거시' 경로). 그 결과 진입가 0~2% 아래에서 수집된 글이 armed_at=
        # collected_at 으로 무장 → 수집 이후 저가로 즉시 터치됐다(147건·발송 30).
        # 이제 관용은 **무장 기능 최초 활성 시각(meta.arming_since) 이전에 수집된**
        # 행에만 준다. 그 외 신규 행의 첫 판정은 관용 0(current >= entry).
        # 또 관용 덕분에 무장한 경우(entry*(1-tol) <= current < entry)는 armed_at
        # = now 로 둔다(A-T2 추천 ②) — 현재가가 진입가 아래였던 레벨이라 수집
        # 이후 저가를 인정하면 같은 버그가 레거시 한정으로 재현된다.
        if cfg_get("watch_arming_enabled"):
            _arm_tol = (cfg_get("watch_arm_tolerance_pct") or 0.0) / 100.0
            _arm_since = _arming_since(conn, cfg_get, now)
            _arm_ids, _wait_ids = [], []
            for _tkr, _tlevels in by_ticker.items():
                _cur = prices.get(_tkr)
                if not _cur or _cur <= 0:
                    continue
                for _lv in _tlevels:
                    if _lv.get("armed") == 1:
                        continue          # 이미 무장 — 되돌리지 않는다
                    _e_usd = _lv.get("entry_usd")
                    if not _e_usd or _e_usd <= 0:
                        continue          # 진입가 없는 행은 어차피 클러스터에서 탈락
                    _e_krw = _e_usd * usdt_krw
                    _first = _lv.get("armed") is None   # 첫 판정
                    # 레거시 = 첫 판정이면서 무장 기능 활성 이전 수집분(관용 대상).
                    _legacy = _first and float(_lv.get("collected_at") or 0.0) < _arm_since
                    _tol = _arm_tol if _legacy else 0.0
                    if _lv.get("direction") == "short":
                        _armed_now = _cur <= _e_krw * (1 + _tol)
                        _by_tol = _armed_now and _cur > _e_krw
                    else:
                        _armed_now = _cur >= _e_krw * (1 - _tol)
                        _by_tol = _armed_now and _cur < _e_krw
                    if _armed_now:
                        # armed_at 은 첫 판정이면 collected_at, 승격(0 → 1)이면 now.
                        # 이 값이 터치 판정 캔들의 하한(_arm_floor)이 되므로 구분이
                        # 중요하다.
                        #  · 첫 판정(NULL → 1): 현재가가 진입가 위에 있는 정상 대기
                        #    레벨이다. 무장 조건을 수집 시점부터 만족했다고 보고
                        #    collected_at 을 쓴다 → 터치 판정 축이 **종전과 완전히
                        #    동일**해진다(이 기능 배포로 정상 레벨의 소급 터치 검출이
                        #    줄어들지 않는다). now 를 쓰면 매 신규 레벨이 수집 후 첫
                        #    회차의 소급 구간을 통째로 잃는다.
                        #  · 승격(0 → 1): 이 레벨은 **진입가 아래에 있었음이 기록으로
                        #    확정**돼 있다. 그 시절 저가로 터치되면 고치려는 버그가
                        #    한 회차 늦게 재현되므로 반드시 now 다.
                        #  · 관용 무장(레거시 & 진입가 0~tol% 아래, S1 수리): now.
                        #    현재가가 진입가 아래인 채 무장했으므로 수집 이후 저가를
                        #    인정하면 즉시터치가 재현된다.
                        # 2026-09-27 리뷰 #1: 신규 행은 수집 때 무장 여부가 기록되므로 여기 오는
                        # NULL 은 레거시(관용 대상)이거나 수집 시 가격 미상 행이다. 후자는 수집~
                        # 지금 사이 가격 경로를 모르므로 소급 없이 now 로 무장(오탐 방지).
                        _at = ((_lv.get("collected_at") or now)
                               if (_legacy and not _by_tol) else now)
                        _arm_ids.append((_lv["id"], _at))
                        _lv["armed"], _lv["armed_at"] = 1, _at
                        logger.info(
                            "[체크] 무장: %s id=%s 현재가 %.6g원 vs 진입가 %.6g원%s",
                            _lv.get("coin_symbol"), _lv["id"], _cur, _e_krw,
                            " (레거시 관용 %.1f%%, armed_at=now)" % (_arm_tol * 100) if _by_tol else "")
                    elif _first:
                        _wait_ids.append((_lv["id"], None))
                        _lv["armed"] = 0
                        logger.info(
                            "[체크] 무장 대기: %s id=%s 현재가 %.6g원 < 진입가 %.6g원 "
                            "(진입가 위로 올라올 때까지 터치 판정 제외)",
                            _lv.get("coin_symbol"), _lv["id"], _cur, _e_krw)
            try:
                if _arm_ids:
                    db.set_armed(conn, _arm_ids, 1)
                if _wait_ids:
                    db.set_armed(conn, _wait_ids, 0)
                if _arm_ids or _wait_ids:
                    conn.commit()
                    summary["armed"] = len(_arm_ids)
                    summary["arm_waiting"] = len(_wait_ids)
            except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
                logger.warning("[체크] 무장 상태 기록 실패(무시하고 진행): %s", e)
            # 무장 안 된 레벨은 이번 회차 터치·예고 판정에서 제외한다. 감시
            # 상태(watching/previewed)는 유지되고 타임프레임 만료도 종전대로 —
            # 다음 회차에 진입가 위로 올라오면 무장하고 정상 경로로 복귀한다.
            by_ticker = {t: [l for l in lvs if l.get("armed") == 1]
                         for t, lvs in by_ticker.items()}
            by_ticker = {t: lvs for t, lvs in by_ticker.items() if lvs}

        # 순환 import 방지 지연 로드. grade_from_score 는 grading.py 를 고치지 않고
        # 이미 있는 순수 함수를 읽기 전용으로 재사용하는 용도(TP 감점 되돌림 판정).
        from collector.grading import grade_from_score, meets_min_grade, regrade_current
        from monitor import market_sentiment

        # 시장 심리(BTC.D/ALT.S/F&G)는 실제로 알림을 보낼 때만 1회 지연 조회
        # (1시간 meta 캐시 — 5분 주기 체크가 CoinGecko 한도를 갉아먹지 않게)
        sentiment_cache = {"loaded": False, "data": None}

        def _sentiment():
            if not sentiment_cache["loaded"]:
                sentiment_cache["loaded"] = True
                sentiment_cache["data"] = market_sentiment.get_sentiment(conn)
            return sentiment_cache["data"]

        # BTC 옵션·청산 컨텍스트 — 발송 시 1회 조회, 전 코인 공유 (BTC 시장 컨텍스트)
        _mkt_ctx = {"loaded": False, "options": None, "liq": None}

        def _market_context():
            if not _mkt_ctx["loaded"]:
                _mkt_ctx["loaded"] = True
                try:
                    from monitor import options
                    _mkt_ctx["options"] = options.fetch_btc_options_context(
                        cfg_get("http_timeout_sec"))
                except Exception as e:  # noqa: BLE001
                    logger.warning("[체크] BTC 옵션 조회 실패(무시): %s", e)
                try:
                    from monitor import liquidation
                    _mkt_ctx["liq"] = liquidation.fetch_btc_liq_context(
                        cfg_get("http_timeout_sec"))
                except Exception as e:  # noqa: BLE001
                    logger.warning("[체크] BTC 청산 클러스터 조회 실패(무시): %s", e)
            return _mkt_ctx

        # 매크로 환경 (DXY·FOMC/CPI·Hash Ribbons·BTC 레짐) — 발송 시 1회 조회, 전 코인 공유
        _macro_ctx = {"loaded": False, "dxy": None, "event": None, "hash_ribbons": None,
                      "regime_loaded": False, "btc_regime": None}

        # BTC 레짐 도장 (2026-08-16 Tier2 — 기록 전용). _macro_ctx 안에 살되 지연
        # 로드 플래그를 분리한 이유: 억제 터치의 스냅샷 기록에도 필요해서, 이것
        # 때문에 _macro_context() 전체(DXY·Hash Ribbons)를 깨우면 억제-전용 회차에
        # 부가 조회가 딸려온다(추가 API 콜 0 원칙). 레짐 자체는 meta 1h 캐시라
        # 시간당 업비트 BTC 일봉 1콜이 상한(승인된 예산). 실패는 None(fail-safe).
        def _btc_regime():
            if not _macro_ctx["regime_loaded"]:
                _macro_ctx["regime_loaded"] = True
                try:
                    from monitor import macro
                    _macro_ctx["btc_regime"] = macro.get_btc_regime(
                        conn, cfg_get("http_timeout_sec"))
                except Exception as e:  # noqa: BLE001
                    logger.warning("[체크] BTC 레짐 조회 실패(무시): %s", e)
            return _macro_ctx["btc_regime"]

        def _macro_context():
            if not _macro_ctx["loaded"]:
                _macro_ctx["loaded"] = True
                try:
                    from monitor import macro
                    _macro_ctx["dxy"] = macro.fetch_dxy(conn, cfg_get("http_timeout_sec"))
                    _macro_ctx["event"] = macro.get_nearby_macro_event(conn=conn)
                except Exception as e:  # noqa: BLE001
                    logger.warning("[체크] 매크로 조회 실패(무시): %s", e)
                try:
                    from monitor import hash_ribbons
                    if cfg_get("hash_ribbons_enabled"):
                        _macro_ctx["hash_ribbons"] = hash_ribbons.fetch_hash_ribbons(
                            conn, cfg_get("http_timeout_sec"))
                except Exception as e:  # noqa: BLE001
                    logger.warning("[체크] Hash Ribbons 조회 실패(무시): %s", e)
                _btc_regime()  # 레짐도 회차 1회 함께 로드 (이미 로드됐으면 no-op)
            return _macro_ctx

        # 거래량 순위도 발송 시에만 1회 조회해 이번 회차 알림들이 공유 (조회 시점 기준)
        vol_cache = {"loaded": False, "ranks": {}}

        def _volume_ranks():
            if not vol_cache["loaded"]:
                vol_cache["loaded"] = True
                vol_cache["ranks"] = upbit.fetch_volume_ranks(cfg_get("http_timeout_sec"))
                # 업비트 시장경보 (2026-09-27 알림 항목 v3) — 같은 market/all 응답의
                # 부산물(추가 콜 0). None = 조회 실패/스텁(= '경고 없음'과 구분).
                try:
                    vol_cache["warnings"] = upbit.last_market_warnings()
                except Exception:  # noqa: BLE001
                    vol_cache["warnings"] = None
                # 알트 상승 비율(같은 배치 ticker 응답, 추가 콜 0) — 🌍 줄 꼬리 + 스냅샷.
                try:
                    vol_cache["alt_breadth"] = upbit.last_alt_breadth()
                except Exception:  # noqa: BLE001
                    vol_cache["alt_breadth"] = None
                if vol_cache.get("warnings") is None:
                    logger.info("[체크] 업비트 시장경보 조회 불가(경고 없음과 구분) - 표시·기록 생략")
            return vol_cache["ranks"]

        def _alt_breadth():
            _volume_ranks()
            return vol_cache.get("alt_breadth")

        def _upbit_warning_codes(ticker):
            """이 마켓의 경보 코드 list([] = 경보 없음) 또는 None(조회 불가)."""
            _volume_ranks()
            _w = vol_cache.get("warnings")
            if _w is None:
                return None
            return list(_w.get(ticker) or [])

        # 워쳐 코인별 SL률 — 발송 시 1회 조회, 전 코인 공유 (4h 인프로세스 캐시)
        _watcher_ctx = {"loaded": False, "coin_sl": {}}

        def _watcher_coin_sl():
            if not _watcher_ctx["loaded"]:
                _watcher_ctx["loaded"] = True
                try:
                    wd = watcher_stats.load_watcher_data(cfg_get("http_timeout_sec"))
                    _watcher_ctx["coin_sl"] = wd.get("coin_sl_rates") or {}
                except Exception as e:  # noqa: BLE001
                    logger.warning("[체크] 워쳐 SL률 조회 실패(무시): %s", e)
            return _watcher_ctx["coin_sl"]

        # 토큰 언락 경고 — 발송 시 1회 조회, 전 코인 공유 (DeFiLlama 6h 캐시)
        _unlock_ctx = {"loaded": False, "data": None}

        def _unlock_data():
            # 2026-09-13 B2: 스위치 존중 게이트. 종전엔 설정과 무관하게 호출돼
            # DeFiLlama 유료화(404/402) 이후에도 회차마다 죽은 HTTP 요청이 나갔다.
            # OFF 면 None(=조회 실패와 동일 취급)이라 하류 분기는 그대로 무해하다.
            if not cfg_get("token_unlock_enabled"):
                return None
            if not _unlock_ctx["loaded"]:
                _unlock_ctx["loaded"] = True
                try:
                    from monitor import token_events
                    _unlock_ctx["data"] = token_events.fetch_upcoming_unlocks(
                        conn, cfg_get("http_timeout_sec"))
                except Exception as e:  # noqa: BLE001
                    logger.warning("[체크] 토큰 언락 조회 실패(무시): %s", e)
            return _unlock_ctx["data"]

        def _get_range(ticker, limit):
            """캔들목록 조회 (예산·네거티브캐시 공유). 반환 목록|None."""
            cached = range_cache.get(ticker)
            if cached is not None:
                return cached or None
            if budget["calls"] >= limit:
                scan_gap["hit"] = True   # 예산 소진으로 못 본 티커 — 워터마크 보류(12-01 리뷰)
                return None
            budget["calls"] += 1
            # 창 길이는 **조회 시점** 기준으로 다시 잰다(12-01 리뷰): fetch_range_since 는 조회 순간의
            # 벽시계에서 minutes 를 빼는데, since_min 은 회차 시작 시각 기준이라 앞선 티커의 발송·조회가
            # 길어지면 뒤 티커는 직전 워터마크 이후 구간의 앞부분을 잃었다.
            _late_min = int(max(0.0, time.time() - _wall0) / 60) + (1 if time.time() - _wall0 > 30 else 0)
            rng = upbit.fetch_range_since(ticker, since_min + _late_min, cfg_get("http_timeout_sec"))
            if rng is None and getattr(upbit, "pop_range_failed", lambda m: False)(ticker):
                scan_gap["hit"] = True   # 조회 실패(무거래로 캔들이 없는 것과 구분) — 워터마크 보류
            range_cache[ticker] = rng if rng else False
            return rng

        # 엔트리 근접 순으로 순회 — 캔들 예산 소진 시 먼 티커부터 생략되게
        # (2026-07-24 감사: 임의 순서면 같은 코인이 반복적으로 밀릴 수 있었음)
        def _proximity(tlevels):
            cur = prices.get(tlevels[0]["ticker"]) or 0
            ents = [lv["entry_usd"] * usdt_krw for lv in tlevels if lv.get("entry_usd")]
            return min((abs(cur - e) / e for e in ents), default=9e9) if cur else 9e9

        for ticker, tlevels in sorted(by_ticker.items(), key=lambda kv: _proximity(kv[1])):
            current = prices.get(ticker)
            if not current:
                continue
            summary["checked"] += 1
            coin = tlevels[0]["coin_symbol"]

            # 소급 저가: 엔트리가 현재가의 +15% 이내에 있을 때만 캔들 소모
            need_low = any(
                lv["entry_usd"] * usdt_krw >= current * 0.85 for lv in tlevels if lv.get("entry_usd")
            )
            candles = _get_range(ticker, 30) if need_low else None

            def _eff_low(lv_):
                """레벨별 유효 저가 — max(collected_at, armed_at) 이후 시작한 캔들만 인정.
                (2026-07-26 감사 major3: 레벨이 존재하기 전 가격으로 터치·종결되던
                문제 — 다운타임 15분봉 폴백(최대 50h 소급) 직후 수집 시 재발 구조.
                2026-09-27 ①: 무장 전 저가 배제 — 사유는 _arm_floor 주석 참고)"""
                col = _arm_floor(lv_)
                lows = [c[3] for c in (candles or []) if c[0] >= col]
                return min([current] + lows)

            for cluster in _build_clusters(
                    tlevels, _coin_band(cluster_band, _day_ranges.get(ticker), cfg_get)):
                _top_entry_usd = cluster[0].get("entry_usd") or 0
                if not _top_entry_usd:
                    continue
                top_krw = _top_entry_usd * usdt_krw
                # 2026-09-27 리뷰 #3: 상단 멤버가 이번 회차에 승격(armed_at=now)하면 그 멤버의
                # 캔들 하한이 당겨져, 이미 무장된 하단 형제의 진짜 터치를 놓쳤다. 멤버별
                # 자기 하한·자기 진입가로 도달을 본다(무장 도입 전 동작과 같은 결과).
                touched = any(
                    l.get("entry_usd") and _eff_low(l) <= l["entry_usd"] * usdt_krw
                    for l in cluster)
                previewing = (not touched) and current <= top_krw * (1 + preview_band)
                if not (touched or previewing):
                    continue

                current_usd = current / usdt_krw

                # 작성자 실적 가점 주입 (2026-08-01 S10 v3 안2) — 반드시 아래
                # _rep(대표 선정)과 전 멤버 재채점 루프(M-1)보다 **앞**이어야 한다:
                # 둘 다 regrade_current 를 타므로, 키를 먼저 심어야 실적 가점이
                # 반영된 점수로 대표 선정·필터 판정이 이뤄진다. 조회 실패는 발송
                # 경로를 죽이지 않게 격리 — 미주입 레벨은 가점 0(구 산식과 동일).
                try:
                    for _lv in cluster:
                        _a = _lv.get("author")
                        if _a not in author_stats_cache:
                            author_stats_cache[_a] = db.author_closed_stats(conn, _a)
                        (_lv["author_closed_n"],
                         _lv["author_closed_hits"]) = author_stats_cache[_a]
                except Exception as e:  # noqa: BLE001 - 발송 경로 생존 최우선
                    logger.warning("[체크] %s 작성자 실적 조회 실패(가점 없이 진행): %s",
                                   coin, e)

                # 수집→터치 지연 감점 주입 (2026-09-22 v6 Q1) — 작성자 실적 주입과
                # 같은 이유로 _rep(대표 선정)·전 멤버 재채점보다 **앞**이어야 한다.
                # 둘 다 regrade_current 를 타고, regrade_current 는 명시 인자가
                # 없으면 레벨 dict 의 touch_delay_minutes 키를 보기 때문이다.
                # **터치에만** 실린다 — 예고(previewing)는 아직 닿지 않았으므로
                # 지연 자체가 정의되지 않는다(None → 감점 0).
                for _lv in cluster:
                    _col = _lv.get("collected_at")
                    _lv["touch_delay_minutes"] = (
                        max(0.0, (now - _col) / 60.0) if (touched and _col) else None)

                # 거래대금 순위 감점 주입 (2026-09-22 D2/R3) — 지연 감점과 **같은
                # 자리·같은 규약**이다(둘 다 regrade_current 의 dict 키 경로를
                # 타므로 _rep·전 멤버 재채점보다 앞이어야 한다). 터치에만 실린다 —
                # 예고는 아직 닿지 않아 '터치 시점 순위'가 정의되지 않는다.
                # _volume_ranks() 는 이번 회차 캐시이고, 터치 건은 어차피 아래
                # 억제 터치 기록 경로(m-8)에서 같은 캐시를 부르므로 **추가 API 콜 0**.
                # 조회 실패({})는 rank None → 감점 0 (무해 폴백).
                _vr_now = None
                if touched:
                    try:
                        _vr_now = _volume_ranks().get(ticker)
                    except Exception as e:  # noqa: BLE001 - 채점 부가입력, 경로 생존 우선
                        logger.warning("[체크] %s 거래대금 순위 조회 실패(감점 없이 진행): %s",
                                       coin, e)
                for _lv in cluster:
                    _lv["touch_volume_rank"] = _vr_now

                # 대표 후보 = 자기 진입가에 **도달한** 멤버 (2026-09-27 S2 T9/D3).
                # 터치는 클러스터 상단(cluster[0]) 기준이라 하단 멤버는 아직 자기
                # 진입가에 안 닿았을 수 있다(섀도). 그 멤버가 대표가 되면 알림의
                # 작성자·등급·목표가 '아직 체결 안 된 셋업'의 것이 된다(다중 발송
                # 10건 중 8). 도달 판정은 아래 touches 루프와 같은 식(_eff_low ≤
                # 자기 진입 KRW). 터치면 cluster[0] 은 항상 도달이라 후보가 빌 일은
                # 없지만 방어적으로 전 멤버 폴백. 예고는 도달 개념이 없어 종전대로.
                # 롤백: settings.alert_rep_reached_only=False.
                _rep_pool = cluster
                if touched and cfg_get("alert_rep_reached_only"):
                    _reached = [l for l in cluster if l.get("entry_usd")
                                and _eff_low(l) <= l["entry_usd"] * usdt_krw]
                    if _reached:
                        _rep_pool = _reached
                # 팔로워 하한 미달 글은 대표·승계 후보에서 뺀다(2027-01-01) — 안 빼면
                # 같은 진입가의 정상 작성자 글까지 알림이 막힌다. 전원 미달이면 그대로
                # 두고 아래 필터가 억제한다.
                _ok_pool = [l for l in _rep_pool if not _below_follower_floor(l)]
                if _ok_pool:
                    _rep_pool = _ok_pool
                rep = _rep(_rep_pool, current_usd)  # 재채점 기준 대표 선정
                ids = [l["id"] for l in cluster]
                kind = "touch" if touched else "preview"

                # 이미 예고한 클러스터는 밴드에 머무는 동안 매 회차 여기 도달한다.
                # 2026-07-26 감사 MAJOR-1: 예전엔 이 판정 '전에' previews_total 을 올려서
                # 밴드 체류 시간이 예고 건수로 둔갑했다(하루 머물면 최대 720배 부풀림).
                # 이제 '새로 발생한' 이벤트만 세고, 체류 회차는 별도 지표로 분리한다.
                dup_preview = kind == "preview" and any(
                    l["status"] == "previewed" for l in cluster)

                if not dup_preview:
                    # 관찰 집계: 필터 통과 여부와 무관한 원(raw) 이벤트 1건
                    obs["touches_total" if touched else "previews_total"] += 1

                if dup_preview:
                    obs["preview_dwell"] += 1   # 억제가 아니라 '밴드 체류 회차'
                    continue

                # 등급 재평가 (2026-07-26 감사: freeze 결함 수정) — calculate_grade 의
                # 가격근접도(최대 20점)는 채점 시점 가격 기준이라, 수집 당시 등급을 그대로
                # 쓰면 이후 가격이 entry 에 근접해 정작 알림이 가장 중요해진 순간에도
                # 여전히 옛 등급(D 등)에 갇혀 필터에서 배제된다(터치 52건 중 18건 사례).
                # DB 원본 grade/score 는 보존한다 — 판정(hit/miss/r_multiple)은 entry/sl/tp
                # 만으로 결정돼 등급과 무관하고, 수집 시점 등급은 그 자체로 사후분석
                # 가치(등급-실제성과 상관관계 검증)가 있어 덮어쓰지 않는 편이 낫다.
                # 클러스터 **전 멤버**를 재채점해 in-place 갱신 (S9 통합감사 M-1,
                # 2026-07-31): 예전엔 rep 하나만 갱신해서, 렌더러가 수집 score 로
                # 자체 재선정한 표시 대표가 필터·밴드 대표와 갈릴 수 있었다(표시
                # 등급도 stale). 전 멤버 갱신 + render_alert(rep=) 명시 전달로 봉쇄.
                for _lv in cluster:
                    _g, _s, _ = regrade_current(_lv, current_usd)
                    _lv["grade"], _lv["score"] = _g, _s

                # 알림 필터 (상태 전이는 필터와 무관하게 수행 — 재알림 방지)
                # 일일 상한은 터치(본알림)에만 적용 (2026-07-24 감사: 예고가 상한을
                # 소진해 정작 본알림이 영구 소실되던 문제 — 예고는 클러스터당 1회라
                # 자체 상한이 이미 있음)
                send_ok = meets_min_grade(rep.get("grade") or "D", min_grade)
                if not send_ok:
                    obs["suppressed_grade"] += 1
                    # suppressed_grade 의 부분집합(중복 카운트 아님) - TP 거리 감점만
                    # 되돌린 점수였다면 min_grade 를 통과했을 건. 방금 들어간 목표거리
                    # 감점의 억제 효과를 분리 측정하려는 관찰 지표(2026-07-26 결정).
                    tp_penalty = _tp_distance_penalty(
                        rep.get("direction"), rep.get("entry_usd"), rep.get("tp_usd"))
                    if tp_penalty > 0:
                        reverted_grade = grade_from_score((rep.get("score") or 0) + tp_penalty)
                        if meets_min_grade(reverted_grade, min_grade):
                            obs["suppressed_grade_tp_penalty_only"] += 1
                # 팔로워 하한 (2027-01-01 대표 결정, collect_min_followers): 하한 도입 전에
                # 수집돼 감시 중인 레벨도 같은 기준으로 알림에서 뺀다. 모르면 통과.
                if send_ok and _below_follower_floor(rep):
                    logger.info("[체크] %s 작성자 팔로워 %s명 - 하한 미달 알림 억제",
                                coin, rep.get("author_followers"))
                    send_ok = False
                # 타임프레임 필터: 스캘핑/단타(4H 미만) 아이디어 제외.
                # NULL(미명시)은 통과 — 대부분의 아이디어가 타임프레임을 밝히지 않으므로.
                if send_ok:
                    _min_tf = cfg_get("alert_min_timeframe_hours")
                    _tf = rep.get("timeframe_hours")
                    # 부동소수 여유(1e-9): '240m' → 240*(1/60) = 3.9999...→ 4h 필터
                    # 오억제 방지. 실제 분 단위로 4h 이상을 쓰는 사례는 드무나 안전 마진.
                    # timeframe_hours == 0 은 "미명시" 취급(2026-08-03 R1 감사): 08-03
                    # 이전 파서 버그로 저장된 0 값 + raw_text NULL 인 구세대 행은
                    # reparse_all 이 자가치유 못 해 영구 억제됐다 — NULL 과 동일
                    # 정책(=필터 통과)으로 방어.
                    if _min_tf and _tf is not None and _tf > 0 and _tf < _min_tf - 1e-9:
                        logger.info("[체크] %s 타임프레임 %.1fh < %.1fh 알림 억제",
                                    coin, _tf, _min_tf)
                        send_ok = False
                        obs["suppressed_timeframe"] += 1

                # 2026-07-29 판정 B안: 마지막 TP 기준 2% 미만 신호 억제(2026-07-30 5%→2% 조정).
                # 단일 TP < 2% → 초단타성 신호, 스윙 알림 불필요.
                # 다중 TP → 가장 먼 마지막 TP 기준으로 판단:
                #   TP1 이 가까워도 TP_last 가 2%+ 이면 스윙 사다리 셋업으로 허용.
                # TP 목록은 _volume_band_tps 재사용 (S9 통합감사 m-3, 2026-07-31):
                # 예전엔 raw tps_usd[-1] 을 직접 읽어 감시 밴드·다음 TP 표시와
                # 계보가 갈렸다(ETH 169 tp=2000/tps=[1975] 실사례). union+오염
                # 방어선+정렬 재보증을 한 출처로 통일. 유효 TP 없으면 종전대로 통과.
                if send_ok and (rep.get("entry_usd") or 0) > 0:
                    if not _b_swing_pass(rep):
                        # 형제 승계 (S9 통합감사 m-4, 2026-07-31 카드 확정): rep 가
                        # 초단타 필터에 걸려도 클러스터 안에 등급·스윙 필터를 모두
                        # 통과하는 형제(스윙감 목표 보유)가 있으면 대표를 승계해
                        # 발송한다 — 안 그러면 상태 전이(재알림 방지) 때문에
                        # 클러스터 전체가 영구 무알림. 승계 대표는 재채점 점수순.
                        def _heir_ok(l):
                            if not meets_min_grade(l.get("grade") or "D", min_grade):
                                return False
                            # 2026-09-27 S2 T10: _b_swing_pass 는 무TP 를 '통과'로
                            # 보므로 무TP 형제가 초단타 대표를 승계해 발송됐다
                            # (aid 522 ETH). 승계자는 유효 TP 가 있어야 한다.
                            if not _has_effective_tp(l):
                                return False
                            if not _b_swing_pass(l):
                                return False
                            _h_tf = l.get("timeframe_hours")
                            if _min_tf and _h_tf is not None and _h_tf > 0 and _h_tf < _min_tf - 1e-9:
                                return False
                            return True
                        # 승계 후보도 대표 후보와 같은 풀(자기 진입가 도달 멤버, T9).
                        heir = next(
                            (l for l in sorted(
                                (l for l in _rep_pool if l is not rep),
                                key=lambda l: -(l.get("score") or 0))
                             if _heir_ok(l)),
                            None)
                        if heir is not None:
                            logger.info("[체크] %s 대표 TP 스윙 미달 - 형제 승계 "
                                        "(%s -> %s)", coin,
                                        rep.get("author"), heir.get("author"))
                            rep = heir
                        else:
                            logger.info("[체크] %s TP 스윙 미달(클러스터 전체) 알림 억제",
                                        coin)
                            send_ok = False
                            obs["suppressed_tp_too_close"] += 1

                # TP 없는 글(judgment_mode='timeboxed') 터치 알림 배제
                # (2026-09-22 D1/R1 — 기획서 §2-1 D1, 사용자 결정).
                # 실측: TP·SL 둘 다 없는 글의 실현수익 평균 -2.37% / PF 0.60
                # (이상치 제외 n=78) — 세 판정축 중 유일한 음의 기대값이고
                # 발송분 31건 PF 0.13. 09-13 C 컷이 이미 사실상 차단하고 있어
                # 알림량 영향은 ≈0 이지만, 컷을 되돌리면 재발하므로 규칙으로
                # 못박는다(그래서 v6 관찰 기간에 켜도 안전하다).
                # 기준은 판정부(_judge_outcomes)와 **같은 유효 TP 정의**
                # (_volume_band_tps 의 오염 방어선 entry < tp <= entry*4) —
                # 판정이 'timeboxed' 로 떨어지는 집합과 정확히 일치시킨다.
                # 클러스터 **전 멤버**가 무TP 일 때만 억제한다: 형제 중 하나라도
                # TP 가 있으면 그 신호는 timeboxed 가 아니므로 종전대로 나간다.
                # 터치 기록·판정·MFE 추적은 아래에서 그대로 수행된다 — 알림만 끈다.
                if send_ok and kind == "touch" and cfg_get("alert_exclude_no_tp") \
                        and not any(_has_effective_tp(l) for l in _rep_pool):
                    logger.info("[체크] %s TP 없는 글(timeboxed) - 알림 억제(no_tp)", coin)
                    send_ok = False
                    summary["suppressed_no_tp"] = summary.get("suppressed_no_tp", 0) + 1
                    # 무음 기록 (2026-09-13 A안 패턴) — 사건 자체는 남긴다.
                    # kind 를 'touch' 가 아니라 'touch_no_tp' 로 두는 이유: 'touch'
                    # 로 쓰면 일일 상한(count_alerts_today)·재발송 차단·TP 단계
                    # 게이트(touch_alert_sent)가 전부 이 행을 '발송된 본알림'으로
                    # 오인해, 억제된 신호가 같은 코인의 정상 알림 슬롯을 잡아먹는다.
                    try:
                        db.record_alert(conn, coin, "touch_no_tp", ids, day, now, sent=0)
                    except Exception as e:  # noqa: BLE001 - 기록 실패가 터치 경로를 죽이면 안 됨
                        logger.warning("[체크] %s no_tp 무음 기록 실패(무시): %s", coin, e)

                # 관통 깊이 게이트 (2026-09-27 즉시터치 버그 수리 ② — **안전망**).
                # 무장 게이트(①)가 근본 원인을 막지만, 그 스위치가 꺼졌거나 수집
                # 경로가 또 바뀌어 진입가 한참 아래의 레벨이 다시 새면 알림 직전에
                # 한 번 더 끊는다. 두 겹으로 두는 것이 사용자 결정(①+② 동시 적용).
                #
                # 기준은 **현재가**다: pen = (진입가상단 - 현재가)/진입가상단 × 100.
                # touch_penetration_pct(_touch_quality)를 쓰지 않는 이유는 그 값이
                # 완성 캔들만 인정해 실시간 터치에서 대부분 NULL 이기 때문 —
                # 게이트의 입력으로는 쓸 수 없다(항상 통과해 버린다).
                # 억제 관례는 no_tp 게이트와 완전히 동일: send_ok=False + 무음
                # 기록 kind='touch_deep'(sent=0). 'touch' 로 쓰면 일일 상한·재발송
                # 차단·TP 단계 게이트가 이 행을 발송분으로 오인한다.
                # 터치 기록·판정·MFE 추적은 아래에서 그대로 수행된다.
                _pen_max = cfg_get("alert_touch_max_penetration_pct") or 0
                if send_ok and kind == "touch" and _pen_max > 0 and top_krw > 0:
                    _pen_now = (top_krw - current) / top_krw * 100.0
                    if _pen_now > _pen_max:
                        logger.info("[체크] %s 관통 %.1f%% > %.1f%% - 알림 억제"
                                    "(touch_deep, 진입가 %.6g원 vs 현재가 %.6g원)",
                                    coin, _pen_now, _pen_max, top_krw, current)
                        send_ok = False
                        summary["suppressed_deep_touch"] = \
                            summary.get("suppressed_deep_touch", 0) + 1
                        try:
                            db.record_alert(conn, coin, "touch_deep", ids, day, now, sent=0)
                        except Exception as e:  # noqa: BLE001 - 기록 실패가 터치 경로를 죽이면 안 됨
                            logger.warning("[체크] %s touch_deep 무음 기록 실패(무시): %s",
                                           coin, e)

                # 업비트 투자유의 차단 게이트 (2026-09-27 v3b 대표 확정): 상장폐지 직전
                # 코인 추천은 큰 문제 — market/all(isDetails=true) 회차 캐시 재사용(추가
                # 콜 0). 억제 관례는 no_tp·touch_deep 와 동일(send_ok=False + 무음 기록
                # kind='touch_warning'/'preview_warning', sent=0). 터치 기록·판정은 아래에서
                # 그대로. 조회 실패(None)는 fail-open — 수집 단계 제외·공지 감시가 1차 방어.
                if send_ok and cfg_get("alert_block_upbit_warning") and \
                        (kind == "touch" or cfg_get("preview_alert_enabled")):
                    try:
                        _gate_codes = _upbit_warning_codes(ticker)
                    except Exception as e:  # noqa: BLE001 - fail-open
                        logger.warning("[체크] %s 업비트 유의 조회 실패(fail-open): %s", coin, e)
                        _gate_codes = None
                    if _gate_codes and "WARNING" in _gate_codes:
                        logger.info("[체크] %s 업비트 투자유의 종목 - 알림 차단(%s_warning)",
                                    coin, kind)
                        send_ok = False
                        summary["suppressed_upbit_warning"] = \
                            summary.get("suppressed_upbit_warning", 0) + 1
                        try:
                            db.record_alert(conn, coin, f"{kind}_warning", ids, day, now, sent=0)
                        except Exception as e:  # noqa: BLE001 - 기록 실패가 터치 경로를 죽이면 안 됨
                            logger.warning("[체크] %s %s_warning 무음 기록 실패(무시): %s",
                                           coin, kind, e)

                # 대표가 텔레그램 /제외 로 끈 코인 (2027-01-01 명령) — 알림만 끈다.
                # 터치 기록·판정은 아래에서 그대로. 억제 관례는 위 유의 차단과 동일.
                from notify import commands as _tg_cmds   # 지연 import (순환 방지)
                if send_ok and _tg_cmds.is_muted(conn, coin):
                    logger.info("[체크] %s 대표 제외 코인 - 알림 끔(%s_muted)", coin, kind)
                    send_ok = False
                    summary["suppressed_muted"] = summary.get("suppressed_muted", 0) + 1
                    try:
                        db.record_alert(conn, coin, f"{kind}_muted", ids, day, now, sent=0)
                    except Exception as e:  # noqa: BLE001 - 기록 실패가 터치 경로를 죽이면 안 됨
                        logger.warning("[체크] %s %s_muted 무음 기록 실패(무시): %s",
                                       coin, kind, e)

                if send_ok and kind == "touch" and \
                        daily_cap and daily_cap > 0 and \
                        db.count_alerts_today(conn, coin, day, kind="touch") >= daily_cap:
                    logger.info("[체크] %s 일일 본알림 상한 도달 - 억제", coin)
                    send_ok = False
                    obs["suppressed_cap"] += 1

                # 전체 코인 합산 하루 알림 상한 (알림 피로 방지)
                if send_ok and kind == "touch" and \
                        global_daily_cap and global_daily_cap > 0 and \
                        db.count_all_alerts_today(conn, day, kind="touch") >= global_daily_cap:
                    logger.info("[체크] %s 글로벌 일일 알림 상한(%d) 도달 - 억제",
                                coin, global_daily_cap)
                    send_ok = False
                    obs["suppressed_global_cap"] += 1

                # 재발송 차단(2026-07-28 실사고 — DOT·ENA·AAVE 가 03:53·03:54 두 번).
                # 평시엔 status 전이(touched/previewed)가 막지만, 회차가 겹치면 뒤
                # 회차가 앞 회차 커밋 '이전' DB로 돌아 그 전이를 못 본다.
                #
                # 두 곳을 본다. DB(alerts_log)는 같은 회차 안에서 빠르지만 **경합에서
                # 지면 통째로 사라진다** — levels.db 는 바이너리라 커밋백이 전체 파일
                # 교체밖에 못 하기 때문(실측: 커밋 28e14a9 와 870e889 의 id 68~70 이
                # 같은 번호에 다른 내용). 그래서 NDJSON 원장을 함께 본다 — 이건 줄
                # 단위라 커밋백이 두 회차 것을 합집합으로 살릴 수 있다.
                # 창을 회차 간격이 아니라 넉넉히(10분) 잡는 이유: 경합 폭은 앞 회차가
                # 늦게 끝날수록 벌어지고(수집 회차는 6~10분), 같은 클러스터를 이 창
                # 안에 두 번 알릴 정당한 사유가 없다(터치는 상태가 종결되고 예고는
                # dup_preview 가 막는다).
                if send_ok and (alert_ledger.recent_exists(
                        db_path, coin, kind, ids, now - _RESEND_BLOCK_SEC)
                        or db.recent_alert_exists(
                            conn, coin, kind, ids, now - _RESEND_BLOCK_SEC)):
                    logger.warning("[체크] %s %s 최근 발송 이력 있음 - 재발송 차단", coin, kind)
                    send_ok = False
                    obs["suppressed_dup"] += 1

                # 접근 예고 발송 스위치 (2026-07-31 사용자 결정) — 예고를 보면 조기
                # 진입 유혹이 생겨 완전 제거. 발송·기록(record_alert/원장)만 끄고
                # 상태 전이(아래 mark_previewed)와 관찰 집계(previews_total 등)는
                # 유지한다. 위치가 중요하다: 등급/상한/재발송 필터 **뒤**라야 각
                # 필터의 obs 카운터 의미가 안 바뀌고(관찰 시계열 연속성), 발송 블록
                # **앞**이라야 예고용 부가 API 콜(52주·김프·심리·거래순위)까지
                # 통째로 절약된다. summary["previews"] 는 이제 항상 0 — 대신 아래
                # preview_disabled 카운터로 로그에서 구분하고, suppressed 에는
                # 합산하지 않는다(2026-07-31 감사 minor: suppressed 는 '필터 억제
                # +발송 실패'만 세던 눈검사 지표라 정책적 OFF 가 섞이면 오염된다).
                preview_off = False
                if send_ok and kind == "preview" and not cfg_get("preview_alert_enabled"):
                    logger.info("[체크] %s 예고 발송 꺼짐(preview_alert_enabled=False) - 상태 전이만", coin)
                    send_ok = False
                    preview_off = True
                    summary["preview_disabled"] = summary.get("preview_disabled", 0) + 1

                # 터치 시점 시장 심리 스냅샷 — send_ok 시 포착, mark_touched 에 전달
                _snap_sentiment = None
                _snap_kimchi = None
                _snap_volume_rank = None
                _snap_obi = None  # 호가 잔량비 — 발송/억제 양쪽 기록 경로 공용
                _snap_unlock_warn = None  # 토큰 언락 경고 — 내부 축적 전용
                _snap_mtf = None          # MTF 정렬 점수 — 내부 축적 전용
                _snap_atr = None          # ATR20%(일봉) — vol-스케일 라벨용 내부 축적 전용
                                          # (발송 경로 fetch_position_data 공유 시만 값,
                                          #  억제 터치는 None — 추가 API 콜 0 원칙)
                _snap_adx = None          # ADX14 — #5 히트맵 원천 (2026-08-17 F3)
                _snap_bbw_pctile = None   # BB Width 백분위(20/120) — 같은 원칙, 억제 터치=None
                _snap_dex = None          # DEX Screener 스냅샷(dict) — 2026-08-17, 매핑 없는
                                          # 네이티브 코인(XRP/ADA/BTC 등)·매핑 실패는 None,
                                          # 알림 배지·등급·기록 세 경로 전부 자연 스킵
                _snap_stwits = None       # StockTwits bullish_ratio (2026-08-17) — 태그 표본
                                          # 5건 미만·심볼 미존재 시 None (자연 스킵). 무등록
                                          # 200 req/hr, 발송당 1콜.
                _snap_stwits_n = None     # 위 태그 표본 수 — 알림 배지 표기 전용(S2 D10)
                # 알림 항목 v3 (2026-09-27) — 표시 + 소급 불가 스냅샷. 일봉 기반 두 값은
                # 발송 경로 fetch_position_data 공유(억제 터치 None), 경보는 회차 캐시.
                _snap_daily = {}          # {"rvol_d20", "low30_pct"}
                _snap_upbit_warn = None   # 경보 코드 list | None(조회 불가)
                _snap_post_move = None    # 글 게시 시각 가격 대비 현재가 %(4시간봉 근사)
                _snap_alt_breadth = None  # BTC 제외 KRW 종목 중 24h 상승 비율(%) — 회차 캐시
                _snap_addr_pct = None     # Coin Metrics 활성주소 30d 백분위 (2026-08-17) —
                                          # 무료 티어 커버 자산(BTC/ETH/XRP 등 18종)만 값,
                                          # 미커버는 None (자연 스킵). 24h DB 캐시로 알림당
                                          # 실효 API 콜 0~1.

                _alert_sent = False     # 이번 클러스터 알림이 실제로 나갔는가(12-01 리뷰)
                _send_failed = False    # 발송을 시도했는데 실패했는가
                if send_ok:
                    # 자체 적중 성적 주입 (표본 5건↑일 때만 렌더러가 표시 — 2단계 자동 발동)
                    # 2026-08-08 재검토(전체 감사): 아래 3개 DB 조회에 예외 격리가
                    # 빠져 있었다 — 바로 위 author_closed_stats 블록·바로 아래
                    # binance/upbit 조회는 전부 try/except 로 감싸는데 이 블록만
                    # 예외였다. 이 시점(send_ok=True)의 예외는 connect() 의 with
                    # 블록을 그대로 빠져나가 commit 없이 종료 → 이번 회차에서 이미
                    # 처리한 다른 티커의 터치·알림·daily_stats 까지 통째로 롤백되는
                    # 최악의 실패 모드였다. 실패해도 발송 자체는 계속 — 표시값만
                    # 미주입(렌더러가 자체 표시 게이트로 알아서 생략).
                    try:
                        for lv in cluster:
                            st = db.get_author_self_stats(conn, lv.get("author"))
                            lv["author_self_wins"], lv["author_self_losses"] = st["wins"], st["losses"]
                            # 🏅 배지 원천 (2026-09-27 S2 D12): 실제 TP 적중(hit) 건수
                            lv["author_self_tp_hits"] = st.get("tp_hits", 0)
                            lv["author_self_tp_closed"] = st.get("tp_closed", 0)  # 배지 분모(09-28)
                            lv["author_touched_n"] = st["touched"]
                            lv["author_untouched_expired"] = st["untouched_expired"]
                            # 자체 승률 줄 게이트용 n_eff (2026-07-26 카드: raw n≥5 →
                            # n_eff≥5. 최신성 가중 유효표본 — 데이터가 젊은 동안은 raw 동일)
                            # + 역신호 경고용 E_LB (2026-07-27). 주간 리포트·show_status 가
                            # 쓰는 것과 같은 analytics.ranking.author_metrics 를 그대로 부른다
                            # — 지표를 알림에서 따로 재구현하면 두 화면이 갈린다.
                            # get_author_outcome_rows 의 필터(outcome·touched_at NOT NULL)가
                            # author_metrics 내부 outc 필터와 동일해 neff_win 은 종전 값과 같다.
                            hl = cfg_get("rank_half_life_days")
                            _met = ranking.author_metrics(
                                db.get_author_outcome_rows(conn, lv.get("author")), now, hl)
                            lv["author_self_neff"] = _met["neff_win"]
                            lv["author_self_neff_r"] = _met["neff_r"]
                            lv["author_self_e_lb"] = _met["e_lb"]
                            lv["author_rank_min_neff"] = cfg_get("rank_min_neff")
                        # 알림 양식 v4: 손절가 없이도 세는 1차 목표 도달 기록
                        rep["author_tp1"] = db.get_author_tp1_record(conn, rep.get("author"))
                        # 대표 저자 평균 보유기간 주입 (표본 3건↑일 때만 표시)
                        _hold = db.get_author_avg_holding_days(conn, rep.get("author"))
                        if _hold is not None:
                            rep["author_avg_holding_days"] = _hold
                    except Exception as e:  # noqa: BLE001 - 회차 생존(커밋 보존) 최우선
                        logger.warning("[체크] %s 자체 성적 조회 실패(표시값 없이 진행): %s",
                                       coin, e)
                    # 52주 고저 + 김프 + 펀딩비는 발송 확정건에만 조회
                    week52 = None
                    try:
                        week52 = upbit.fetch_week52(ticker, cfg_get("http_timeout_sec"))
                    except Exception as e:  # noqa: BLE001
                        logger.warning("[체크] %s 52주 조회 실패(무시): %s", coin, e)
                    # 자리 판정 (2026-08-07 RSI, 08-08 MA 확장) — 발송 확정건에만
                    # 2콜(일/주봉, MA 는 일봉 공유라 추가 콜 0). 조회·계산 실패는
                    # (None,None) → 행 생략, 발송은 계속. MA 비교가는 터치 시점
                    # 현재가(KRW) — 캔들과 같은 단위.
                    _snap_position = None
                    _snap_ma200_above = None
                    _snap_mtf = None
                    try:
                        _pd = upbit.fetch_position_data(
                            ticker, cfg_get("http_timeout_sec"))
                        _snap_position = upbit.derive_position_verdict(
                            _pd["rsi_d"], _pd["rsi_w"], price=current,
                            ma20=_pd["ma20"], ma60=_pd["ma60"], ma120=_pd["ma120"],
                            rsi_4h=_pd["rsi_4h"])
                        if _snap_position[0] is None:
                            _snap_position = None
                        # 200일선 상/하 — 내부 축적 전용 (알림 무노출, 사용자 확정)
                        if _pd["ma200"] and current:
                            _snap_ma200_above = 1 if current >= _pd["ma200"] else 0
                        # MTF 정렬 점수 — 내부 축적 전용 (알림 무노출). 일봉 RSI +
                        # MA200 방향 일치도 — fetch_position_data 를 공유해 추가 콜 0.
                        _snap_mtf = upbit.derive_mtf_alignment(_pd, current)
                        # ATR20% (2026-08-16 Tier2) — 같은 일봉 응답 공유(추가 콜 0),
                        # 터치 스냅샷 기록 전용. 조회 실패 시 위 except 가 잡아 None.
                        _snap_atr = _pd.get("atr20_pct")
                        # 알림 항목 v3 (2026-09-27): 거래량 배율(전일÷20일)·30일 저점 —
                        # 같은 일봉 응답(d_ohlc) 재사용, 완성봉만(now 기준).
                        _snap_daily = upbit.daily_items(_pd.get("d_ohlc"), now, current)
                        # 글 이후 가격 이동 — 대표 글 게시 시각(수집 시각 − 수집 당시
                        # 글나이) 가격을 같은 4시간봉 응답으로 근사(추가 콜 0).
                        _pub_ts = None
                        if (rep.get("collected_at") is not None
                                and rep.get("post_age_minutes") is not None):
                            _pub_ts = (float(rep["collected_at"])
                                       - float(rep["post_age_minutes"]) * 60.0)
                        _snap_post_move = upbit.post_move_pct(
                            _pd.get("h4_ohlc"), _pub_ts, now, current,
                            max_age_days=cfg_get("alert_post_move_max_age_days"))
                        # F3 (2026-08-17): ADX + BB Width 백분위 — 알림 배지 및
                        # rep 표시 등급 재채점 입력. 필터(min_grade)는 위 재채점
                        # (line 820)에서 이미 통과 판정 완료 — 여기서는 표시 등급만
                        # 재조정(관찰 기간 필터 안정성 유지).
                        _snap_adx = _pd.get("adx14")
                        _snap_bbw_pctile = _pd.get("bb_width_pctile")
                    except Exception as e:  # noqa: BLE001
                        logger.warning("[체크] %s 자리 판정 실패(무시): %s", coin, e)
                        _snap_position = None
                        # _snap_adx/_snap_bbw_pctile 는 상위 스코프에서 None 초기화되어
                        # 있으므로 여기서 재초기화 불필요 (억제 터치 record 경로 안전).
                    kimchi = None
                    _snap_kimchi_delta = None
                    try:
                        usd_global = binance.fetch_usdt_price(coin, cfg_get("http_timeout_sec"))
                    except Exception as e:  # noqa: BLE001
                        logger.warning("[체크] %s Binance 가격 조회 실패(무시): %s", coin, e)
                        usd_global = None
                    if usd_global and usd_global > 0 and usdt_krw:
                        effective = current / usd_global
                        kimchi = (effective - usdt_krw) / usdt_krw * 100
                        # 김프 급변 표기 (2026-08-14): 이력 축적 + ~6h 전 대비 델타.
                        # 실패해도 화살표만 생략 — 발송 경로는 계속.
                        try:
                            _snap_kimchi_delta = db.push_kimchi_history(
                                conn, now, kimchi)
                        except Exception as e:  # noqa: BLE001
                            logger.warning("[체크] %s 김프 이력 실패(무시): %s", coin, e)
                    _snap_funding = None
                    _snap_funding_flip = None
                    _snap_supply = None
                    try:
                        _snap_funding = binance.fetch_funding_rate(coin, cfg_get("http_timeout_sec"))
                        # 레짐 전환 감지 (2026-08-03 스프린트08): 30일+ 지속 음수 →
                        # 최근 양수 플립 = 역사적 강한 반전 시그널. 배지만 첨부,
                        # 등급 산식에는 영향 없음(사용자 결정).
                        _hist = binance.fetch_funding_history(
                            coin, cfg_get("http_timeout_sec"), days=32)
                        _snap_funding_flip = binance.detect_funding_regime_flip(
                            _hist, min_neg_days=30)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("[체크] %s 펀딩 조회 실패(무시): %s", coin, e)
                    # CVD 비율 (2026-08-11) — 터치 확정건에만 1콜 (예고 경로는
                    # 기록 자체가 없어 조회도 생략 — 콜 낭비 방지).
                    # 2026-08-14 승격: 축적 전용 → 수급 판정 보정 입력으로도 사용
                    # (수치는 여전히 알림 무노출 — 라벨 이동에만 관여).
                    _snap_cvd = None
                    _snap_ls_ratio = None
                    _snap_top_trader = None
                    _snap_taker_ratio = None
                    if touched:
                        try:
                            _snap_cvd = binance.fetch_cvd_ratio(
                                coin, cfg_get("http_timeout_sec"), hours=4)
                        except Exception as e:  # noqa: BLE001
                            logger.warning("[체크] %s CVD 조회 실패(무시): %s", coin, e)
                        # 호가 잔량비 — 종전 mark_touched 기록 시점(아래)에서 이리로
                        # 상향 이동(2026-08-14): 수급 판정 보정에 쓰려면 렌더 전에
                        # 필요하다. 아래 기록 경로는 이 값을 재사용(중복 콜 0).
                        if cfg_get("orderbook_pressure_enabled"):
                            try:
                                _snap_obi = upbit.fetch_orderbook_ratio(
                                    ticker, cfg_get("http_timeout_sec"))
                            except Exception as e:  # noqa: BLE001
                                logger.warning("[체크] %s 호가 조회 실패(무시): %s", ticker, e)
                        try:
                            _snap_ls_ratio = binance.fetch_long_short_ratio(
                                coin, cfg_get("http_timeout_sec"))
                            _snap_top_trader = binance.fetch_top_trader_position_ratio(
                                coin, cfg_get("http_timeout_sec"))
                            _snap_taker_ratio = binance.fetch_taker_buy_sell_ratio(
                                coin, cfg_get("http_timeout_sec"))
                        except Exception as e:  # noqa: BLE001
                            logger.warning("[체크] %s 선물 포지션 조회 실패(무시): %s", coin, e)
                    # 수급 판정 (2026-08-07 사용자 결정): 펀딩+OI 를 결론 한 줄로.
                    # OI 24h 변화율은 자체 스냅샷(oi_history) 대비 — 기준 없으면
                    # (배포 후 첫 24h/미상장) derive 가 펀딩 단독으로 폴백한다.
                    # CVD·호가 보정(2026-08-14): 터치 경로만 값이 있고 예고 경로는
                    # None 전달 → 보정 없이 종전과 동일 판정.
                    _oi_chg = None
                    try:
                        _deriv = binance.fetch_deriv_snapshot(coin, cfg_get("http_timeout_sec"))
                        _pchg = (_deriv or {}).get("pchg")
                        _oi_now = (_deriv or {}).get("oi")
                        if _oi_now:
                            _oi_base = db.get_oi_baseline(conn, coin, now)
                            if _oi_base:
                                _oi_chg = (_oi_now - _oi_base) / _oi_base * 100
                        _mctx = _market_context()
                        _macro = _macro_context()
                        _sent = _sentiment()
                        _opt_ctx = _mctx.get("options")
                        _snap_supply = binance.derive_supply_verdict(
                            _snap_funding, _oi_chg, _pchg,
                            cvd_ratio=_snap_cvd, bid_ask_ratio=_snap_obi,
                            options_ctx=_opt_ctx,
                            liq_ctx=_mctx.get("liq"),
                            dxy=_macro["dxy"],
                            usdt_dominance=_sent.get("usdt_dominance") if _sent else None,
                            dvol=_opt_ctx.get("dvol") if _opt_ctx else None,
                            macro_event=_macro["event"],
                            hash_ribbons=_macro["hash_ribbons"])
                        if _snap_supply[0] is None:
                            _snap_supply = None
                    except Exception as e:  # noqa: BLE001
                        logger.warning("[체크] %s 수급 판정 실패(무시): %s", coin, e)
                        _snap_supply = None
                    _snap_sentiment = _sentiment()
                    _snap_kimchi = kimchi
                    _snap_volume_rank = _volume_ranks().get(ticker)
                    # 토큰 언락 경고 조회 — 내부 축적 전용 (알림 무노출).
                    # _unlock_data() 는 회차 캐시라 코인 수와 무관하게 API 1콜.
                    _snap_unlock_warn = None
                    try:
                        _unlocks = _unlock_data()
                        if _unlocks:
                            _snap_unlock_warn = _unlocks.get(coin.upper())
                    except Exception as e:  # noqa: BLE001
                        logger.warning("[체크] %s 언락 경고 조회 실패(무시): %s", coin, e)
                    # DEX Screener (2026-08-17) — 발송 확정 터치에만 1콜(무료 무키).
                    # CoinGecko `/coins/{id}` platforms 로 매핑 (24h 파일 캐시). 매핑
                    # 없는 네이티브(XRP/ADA/BTC 등)·조회 실패 시 None → 배지·등급·
                    # 기록 세 경로 자연 스킵. 예고 경로엔 미조회(콜 예산 절약).
                    if touched:
                        try:
                            from monitor import dexscreener, upbit_dex_mapping
                            _addr = upbit_dex_mapping.get_dex_address(
                                coin, cfg_get("http_timeout_sec"))
                            if _addr:
                                _snap_dex = dexscreener.fetch_token_stats(
                                    _addr, cfg_get("http_timeout_sec"))
                        except Exception as e:  # noqa: BLE001
                            logger.warning("[체크] %s DEX 조회 실패(무시): %s", coin, e)
                    # Coin Metrics 활성주소 백분위 (2026-08-17) — 발송 확정 터치에만
                    # 조회 시도. 미커버 자산(대부분 알트)은 함수 내부에서 즉시 None
                    # 반환(API 콜 0). 24h DB 캐시로 커버 자산도 하루 첫 알림만 실호출.
                    if touched:
                        try:
                            from monitor import coinmetrics
                            _snap_addr_pct = coinmetrics.fetch_active_addr_percentile(
                                coin, conn=conn, timeout=cfg_get("http_timeout_sec"))
                        except Exception as e:  # noqa: BLE001
                            logger.warning("[체크] %s Coin Metrics 조회 실패(무시): %s",
                                           coin, e)
                    # StockTwits 소셜 심리 (2026-08-17) — 발송 확정 터치에만 1콜.
                    # 심볼 미존재(WEMIX/KAIA 등)·태그 표본 <5 시 None (자연 스킵).
                    # SOL/SUI/APT/TAO/PEPE 등 Coin Metrics 미커버 알트 상당수 보완.
                    # 심볼 충돌 검증(2026-08-17): CoinGecko name 을 expected_name 으로
                    # 전달 → StockTwits symbol.title 과 정규화 후 완전 일치할 때만 채택.
                    # 실사고: KRW-SKY(=Sky/구 MKR) 조회가 SKY.X(=Skycoin, 별개 프로젝트)
                    # 로 넘어가 96% Bullish 오라벨. CG name 조회는 upbit_dex_mapping
                    # 파일 캐시 재사용(24h/7d TTL) → 실호출 최소.
                    if touched:
                        try:
                            from monitor import stocktwits, upbit_dex_mapping
                            _cg_name = upbit_dex_mapping.get_cg_name(
                                coin, timeout=cfg_get("http_timeout_sec"))
                            _st = stocktwits.fetch_sentiment_stats(
                                coin, expected_name=_cg_name,
                                timeout=cfg_get("http_timeout_sec"))
                            if _st:
                                _snap_stwits = _st.get("bullish_ratio")
                                # 표시 전용 표본 수 (2026-09-27 S2 D10)
                                _snap_stwits_n = ((_st.get("bullish") or 0)
                                                  + (_st.get("bearish") or 0)) or None
                        except Exception as e:  # noqa: BLE001
                            logger.warning("[체크] %s StockTwits 조회 실패(무시): %s",
                                           coin, e)
                    # F3 (2026-08-17): rep 표시 등급을 ADX/BB/DEX 반영해 재조정.
                    # 필터는 이미 위에서 통과했으므로 표시 등급만 갱신 — 관찰 기간
                    # 알림 발송 여부는 종전과 동일(필터 안정성 유지, 사용자 결정).
                    # 표시 등급 = 필터 등급 (2026-09-27 S2 D15): 발송 필터는 F3 **이전**
                    # 등급으로 통과 판정했는데 알림에는 F3 **이후** 등급이 찍혀 하한(C)
                    # 보다 낮은 D 가 표시된 적이 있다(604 BTC). F3 재조정 값은 rep["grade"]
                    # 에 그대로 남긴다 — 터치 스냅샷(touch_grade)·무음 판정의 종전 의미를
                    # 바꾸지 않기 위함. 렌더러는 display_grade 를 우선 쓴다.
                    # 롤백: settings.alert_display_filter_grade=False.
                    if cfg_get("alert_display_filter_grade"):
                        rep["display_grade"] = rep.get("grade")
                    _dex_bratio = (_snap_dex or {}).get("buy_ratio_24h")
                    _dex_liq = (_snap_dex or {}).get("liquidity_usd")
                    if (_snap_adx is not None or _snap_bbw_pctile is not None
                            or _snap_dex is not None or _snap_addr_pct is not None
                            or _snap_stwits is not None):
                        try:
                            _rg, _rs, _rr = regrade_current(
                                rep, current_usd,
                                adx14=_snap_adx,
                                bb_width_pctile=_snap_bbw_pctile,
                                dex_buy_ratio=_dex_bratio,
                                dex_liquidity_usd=_dex_liq,
                                active_addr_pctile=_snap_addr_pct,
                                stwits_bullish_ratio=_snap_stwits,
                            )
                            rep["grade"], rep["score"] = _rg, _rs
                        except Exception as e:  # noqa: BLE001
                            logger.warning("[체크] %s rep 재채점(F3/DEX/온체인/소셜) 실패(무시): %s",
                                           coin, e)
                    # 알림 항목 v3 (2026-09-27): 업비트 시장경보(회차 캐시, 추가 콜 0).
                    try:
                        _snap_upbit_warn = _upbit_warning_codes(ticker)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("[체크] %s 업비트 경보 조회 실패(무시): %s", coin, e)
                        _snap_upbit_warn = None
                    try:
                        _snap_alt_breadth = _alt_breadth()
                    except Exception:  # noqa: BLE001
                        _snap_alt_breadth = None
                    # 알림 양식 v4: 대표 글의 진입가에 처음 닿은 시각(아래 touched_at 과 같은 기준)
                    _touch_at = None
                    if touched and rep.get("entry_usd"):
                        _e = rep["entry_usd"] * usdt_krw
                        _touch_at = next((min(c[1], now) for c in candles or []
                                          if c[0] >= _arm_floor(rep) and c[3] <= _e), now)
                    try:
                        _top_news = news_rank.top_news(conn, now)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("[체크] 주요 뉴스 조회 실패(무시): %s", e)
                        _top_news = None
                    _items = {
                        "touch_at": _touch_at,
                        "ma200_above": _snap_ma200_above,
                        "top_news": _top_news,
                        "alt_breadth": _snap_alt_breadth,
                        "rvol_d20": (_snap_daily or {}).get("rvol_d20"),
                        "low30_pct": (_snap_daily or {}).get("low30_pct"),
                        "upbit_warning": _snap_upbit_warn,
                        "post_move_pct": _snap_post_move,
                        # 소셜 — 수집부(StockTwits)와 표시부(format_social) 분리: 소스를
                        # 바꾸면 이 dict 만 새 소스 값으로 채운다(2026-09-27 CTO).
                        "social": ({"bull_ratio": _snap_stwits, "n": _snap_stwits_n,
                                    "source": "stocktwits"}
                                   if _snap_stwits is not None else None),
                    }
                    text = telegram.render_alert(kind, coin, cluster, current, usdt_krw,
                                                 sentiment=_snap_sentiment, week52=week52,
                                                 kimchi_pct=_snap_kimchi,
                                                 kimchi_delta=_snap_kimchi_delta,
                                                 volume_rank=_snap_volume_rank,
                                                 rep=rep,
                                                 funding_rate=_snap_funding,
                                                 funding_regime_flip=_snap_funding_flip,
                                                 supply=_snap_supply,
                                                 position=_snap_position,
                                                 adx14=_snap_adx,
                                                 dex_stats=_snap_dex,
                                                 active_addr_pctile=_snap_addr_pct,
                                                 stwits_bullish_ratio=_snap_stwits,
                                                 stwits_n=_snap_stwits_n,
                                                 watcher_coin_sl=_watcher_coin_sl().get(coin),
                                                 items=_items)
                    # 무음/유음 분리 (2026-07-27 사장님 승인, 기획 카드 #6).
                    # 터치 본알림만 소리를 낸다 — 그게 "지금 매수를 판단하라"는 유일한
                    # 신호이기 때문. 예고(+1% 접근)는 아직 행동할 시점이 아니라 무음으로
                    # 보낸다. 알림 개수·필터·양식은 그대로이고 방해 강도만 낮추는 변경이라
                    # 관찰 데이터(daily_stats)에는 영향이 없다.
                    # 피드백 버튼 (2026-08-15 시험 운용): 터치 본알림에만 👍/👎 인라인
                    # 버튼 부착 — 버튼은 본문 밖이라 알림 양식(텍스트) 동결 원칙 유지.
                    # C등급 무음 푸시 (2026-08-15 Tier1): 터치 본알림도 대표 재채점
                    # 등급이 alert_sound_min_grade(B) 미만이면 무음 발송 — 내용·양식
                    # ·발송 여부 불변, 소리만 제거. 예고는 종전대로 무음 고정.
                    # #6 preview→touch 스레딩 (2026-08-17) — touch 본알림만 원 preview
                    # 알림의 message_id 를 조회해 답글로 붙인다. 예고 미발송·미저장이면
                    # None → 최상위 메시지로 발송(종전 동작 폴백). 조회 실패는 격리 —
                    # 스레드 못 걸어도 알림 자체는 나가야 한다(원장 우선).
                    _reply_to = None
                    if touched:
                        try:
                            _reply_to = db.get_preview_message_id(conn, ids)
                        except Exception as e:  # noqa: BLE001
                            logger.warning("[체크] %s preview msgid 조회 실패(무시): %s",
                                           coin, e)
                    # 2차 진입가 (2027-01-01): 같은 글의 1차 알림이 이미 나갔으면 전체 알림
                    # 대신 그 알림에 짧은 무음 답글만 붙인다. 1차 알림이 없었으면 보통 알림.
                    _e2_parent = None
                    if touched and cfg_get("second_entry_enabled"):
                        try:
                            _e2_parent = db.get_parent_touch_message_id(conn, ids)
                        except Exception as e:  # noqa: BLE001
                            logger.warning("[체크] %s 2차 진입가 조회 실패(무시): %s", coin, e)
                    if _e2_parent:
                        _sent_mid = telegram.send(
                            telegram.render_second_entry_reply(
                                coin, (rep.get("entry_usd") or 0) * usdt_krw,
                                prices.get(rep.get("ticker")), post_url=rep.get("post_url")),
                            urgency="low", reply_to_message_id=_e2_parent)
                    else:
                        _sent_mid = telegram.send(
                            text,
                            urgency=(_touch_sound_urgency(rep.get("grade"), cfg_get)
                                     if touched and not _tg_cmds.is_quiet_now(conn, now)
                                     else "low"),   # 무음 시간(/무음)엔 소리 없이
                            reply_to_message_id=_reply_to,
                        )
                    if _sent_mid:
                        _alert_sent = True
                        alert_ledger.append(db_path, coin, kind, ids, now)
                        try:
                            db.record_alert(conn, coin, kind, ids, day, now)
                        except Exception as e:  # noqa: BLE001
                            logger.warning("[체크] %s 알림 기록 실패(발송 완료, ledger 기록됨): %s",
                                           coin, e)
                        if kind == "preview" and _sent_mid > 0:
                            try:
                                db.set_preview_message_id(conn, ids, _sent_mid)
                            except Exception as e:  # noqa: BLE001
                                logger.warning("[체크] %s preview msgid 저장 실패(무시): %s",
                                               coin, e)
                        # 결과 반응용 message_id 저장 (2026-09-22 Q4) — 터치
                        # 본알림만. 클러스터 전 멤버에 같은 값(preview 전례).
                        # 저장 실패해도 알림은 나갔으므로 격리 — 반응만 생략된다.
                        if touched and _sent_mid > 0:
                            try:
                                db.set_touch_message_id(conn, ids, _sent_mid)
                            except Exception as e:  # noqa: BLE001
                                logger.warning("[체크] %s touch msgid 저장 실패(무시): %s",
                                               coin, e)
                        # 표시된 판정 2종 로깅 (2026-08-07 자가검증) — 터치 본알림만.
                        # 발송 성공 직후에 기록해 "표시된 것만 기록" 불변식 유지.
                        # ma200_above (08-08): 내부 축적 전용 — 알림 무노출.
                        if touched:
                            _sc_mcap = (_snap_sentiment or {}).get("stablecoin_mcap_b")
                            _unlock_pct = (_snap_unlock_warn or {}).get("pct")
                            _mtf_sc = (_snap_mtf or {}).get("score")
                            try:
                                db.record_touch_verdicts(conn, ids, _snap_supply,
                                                         _snap_position,
                                                         ma200_above=_snap_ma200_above,
                                                         cvd_ratio=_snap_cvd,
                                                         funding_rate=_snap_funding,
                                                         oi_pct=_oi_chg,
                                                         long_short_ratio=_snap_ls_ratio,
                                                         top_trader_ratio=_snap_top_trader,
                                                         taker_buy_sell_ratio=_snap_taker_ratio,
                                                         stablecoin_mcap_b=_sc_mcap,
                                                         mtf_score=_mtf_sc,
                                                         token_unlock_pct=_unlock_pct)
                            except Exception as e:  # noqa: BLE001 - 발송 후 mark_touched 보장
                                logger.warning("[체크] %s record_touch_verdicts 실패(무시): %s", ticker, e)
                        summary["touches" if touched else "previews"] += 1
                        # 터치 알림 성공 시 거래량 급증 감시 목록에 등록 (Feature 4).
                        # 감시 제외 밴드(2026-07-31): [대표 레벨 진입가 -10%, TP1
                        # (유효 TP 없으면 +10%)] 를 터치 시점 환율로 KRW 고정 저장
                        # — touch_price_krw 관례와 동일. 72h 창의 환율 드리프트
                        # (<1% 수준)는 밴드 폭(±10%+) 대비 무의미해 보정하지 않는다.
                        # 밴드 계산 실패가 발송 경로를 죽이면 안 되므로 방어적으로
                        # 감싸고, 실패 시 밴드 없이(NULL = 시간 만료만) 등록한다.
                        # 감시 경로는 long 전용(get_active_levels direction="long")
                        # 이라 숏 밴드 반전은 불필요.
                        if touched and cfg_get("volume_spike_enabled"):
                            band_low_krw = band_high_krw = None
                            _tp1_krw = _tp_count = _tps_krw = None
                            try:  # noqa: SIM105
                                _e_usd = rep.get("entry_usd") or 0
                                if _e_usd > 0:
                                    # 임시 변수로 계산 완료 후 원자적 대입 — 중간
                                    # 예외 시 low 만 남는 반쪽 밴드(상방 무경계)
                                    # 방지 (2026-07-31 감사 minor)
                                    _lo = _e_usd * 0.90 * usdt_krw
                                    _tps = _volume_band_tps(rep)
                                    # 상단 = 마지막 유효 TP (2026-07-31 2차 결정 —
                                    # 처음엔 TP1 이었으나 백테스트(에피소드 57건)에서
                                    # 25%가 TP1 상향 이탈로 1시간 내 조기종료, 짧은
                                    # TP1 + 긴 사다리 셋업의 TP2~N 구간이 사각지대.
                                    # 오염 방어선(entry×4)은 _volume_band_tps 담당)
                                    _hi = (_tps[-1] if _tps else _e_usd * 1.10) * usdt_krw
                                    band_low_krw, band_high_krw = _lo, _hi
                                    # 급증 알림 "다음 TP: 가격 (k/N단계)" 표시용
                                    # 스냅샷 (2026-07-31) — 유효 TP 없으면 NULL
                                    if _tps:
                                        _tp1_krw = _tps[0] * usdt_krw
                                        _tp_count = len(_tps)
                                        _tps_krw = json.dumps(
                                            [round(t * usdt_krw, 6) for t in _tps])
                            except Exception as e:  # noqa: BLE001 - 발송 경로 보호
                                band_low_krw = band_high_krw = None
                                _tp1_krw = _tp_count = _tps_krw = None
                                logger.warning("[체크] %s 감시 밴드 계산 실패(밴드 없이 등록): %s",
                                               ticker, e)
                            # 2026-08-08 사용자 결정: 급증 알림에도 출처 링크 —
                            # 이 감시를 등록시킨 클러스터의 원문 글들(중복 제거).
                            # json.dumps("[]")는 truthy 라 `or None` 으로는 빈
                            # 집합을 못 거르므로 집합 자체를 먼저 검사한다.
                            _watch_url_set = {
                                u for lv in cluster if (u := lv.get("post_url"))}
                            _watch_urls = (json.dumps(sorted(_watch_url_set))
                                          if _watch_url_set else None)
                            try:
                                db.add_volume_watch(
                                    conn, ticker, coin, now,
                                    band_low_krw=band_low_krw,
                                    band_high_krw=band_high_krw,
                                    tp1_krw=_tp1_krw, tp_count=_tp_count,
                                    tps_krw=_tps_krw, post_urls=_watch_urls,
                                    # B-1: 감시창 넘긴 미발송 행은 전면 리셋 —
                                    # 같은 회차 prune 이 새 감시를 지우는 race 봉쇄
                                    max_age_sec=cfg_get("volume_spike_watch_hours") * 3600)
                            except Exception as e:  # noqa: BLE001 - 발송 후 mark_touched 보장
                                logger.warning("[체크] %s add_volume_watch 실패(무시): %s", ticker, e)
                    else:
                        _send_failed = True
                        summary["suppressed"] += 1
                        obs["suppressed_send_fail"] += 1
                else:
                    if not preview_off:
                        summary["suppressed"] += 1

                # m-8 (2026-08-01): 억제된 터치에도 시장심리 스냅샷 기록.
                # send_ok=False 로 알림이 나가지 않은 터치도 터치 시점 심리를
                # DB 에 남긴다 — "억제된 신호의 시장환경"을 사후 분석하기 위한 데이터.
                # _sentiment()/_volume_ranks() 는 이번 회차 캐시라 추가 API 0콜.
                # 김프(binance)는 억제 터치당 최대 1콜 — 분석 가치가 비용보다 크다.
                if touched:
                    if _snap_sentiment is None:
                        _snap_sentiment = _sentiment()
                    if _snap_volume_rank is None:
                        _snap_volume_rank = _volume_ranks().get(ticker)
                    if _snap_alt_breadth is None:
                        try:
                            _snap_alt_breadth = _alt_breadth()
                        except Exception:  # noqa: BLE001
                            _snap_alt_breadth = None
                    # 업비트 경보도 회차 캐시라 억제 터치에 추가 콜 0 (v3 스냅샷).
                    if _snap_upbit_warn is None:
                        try:
                            _snap_upbit_warn = _upbit_warning_codes(ticker)
                        except Exception:  # noqa: BLE001
                            _snap_upbit_warn = None
                    if _snap_kimchi is None:
                        try:
                            _usd_g = binance.fetch_usdt_price(coin, cfg_get("http_timeout_sec"))
                            if _usd_g and _usd_g > 0 and usdt_krw:
                                _snap_kimchi = (current / _usd_g - usdt_krw) / usdt_krw * 100
                        except Exception as e:  # noqa: BLE001 - 기록 실패가 터치 경로를 죽이면 안 됨
                            logger.warning("[체크] %s 김프 스냅 실패(무시): %s", ticker, e)
                    # 억제 터치도 호가 스냅샷 기록 유지 (2026-08-14 — 종전 기록
                    # 경로가 send_ok 무관하게 조회하던 동작 보존, 김프 m-8 과 동일)
                    if _snap_obi is None and cfg_get("orderbook_pressure_enabled"):
                        try:
                            _snap_obi = upbit.fetch_orderbook_ratio(
                                ticker, cfg_get("http_timeout_sec"))
                        except Exception as e:  # noqa: BLE001 - 기록 실패 격리
                            logger.warning("[체크] %s 호가 기록 실패(무시): %s", ticker, e)
                    # 토큰 언락 경고 관찰집계 — send_ok 무관, 터치 기준.
                    # _unlock_data() 는 캐시라 억제 터치에 추가 API 0콜.
                    if _snap_unlock_warn is None:
                        try:
                            _unlocks = _unlock_data()
                            if _unlocks:
                                _snap_unlock_warn = _unlocks.get(coin.upper())
                        except Exception:  # noqa: BLE001
                            pass
                    if _snap_unlock_warn:
                        obs["token_unlock_warned"] = obs.get("token_unlock_warned", 0) + 1

                if touched:
                    # 자기 엔트리에 실제 도달한 레벨만 판정 대상 터치 (기준가 = 자기
                    # 엔트리, 지정가 체결 모델). 미도달 하단 레벨은 섀도 터치(재알림
                    # 방지만, 통계 제외) — 2026-07-24 감사 수정
                    touches = []
                    _touch_lvs = []   # touches 와 같은 순서의 레벨(건너뛴 형제 제외)
                    for lv in cluster:
                        e_krw = lv["entry_usd"] * usdt_krw if lv.get("entry_usd") else None
                        reached = e_krw is not None and _eff_low(lv) <= e_krw
                        # 미도달 형제의 섀도 소진은 **알림이 실제로 나갔을 때만**(12-01 리뷰): 섀도의
                        # 목적은 재알림 방지인데, 대표 터치가 억제돼 알림이 없었으면 막을 재알림도
                        # 없다 — 소진해 버리면 그 레벨은 자기 진입가에 닿아도 영영 평가되지 않는다.
                        if not reached and not _alert_sent                                 and cfg_get("shadow_only_when_alerted"):
                            continue
                        # 터치 앵커 = 실제 도달한 첫 캔들의 종료 시각 (2026-07-26 감사
                        # major2: 감지 시각 앵커면 터치 캔들의 터치 이전 고가가 다음
                        # 회차 판정에 섞이고, 소급 터치 구간이 영구 미판정이었다).
                        # 진행 중 캔들이면 종료가 now 이후일 수 있음 — 판정부가
                        # touched_at > now 인 행을 다음 회차로 미뤄 정합 유지.
                        t_anchor = now
                        if reached:
                            for c in candles or []:
                                # 하한은 _eff_low 와 **같은 축**이어야 한다
                                # (2026-09-27 ①: 무장 전 캔들이 앵커가 되면
                                #  touched_at 이 무장보다 앞서 기록된다)
                                if c[0] >= _arm_floor(lv) and c[3] <= e_krw:
                                    t_anchor = c[1]
                                    break
                        touches.append((lv["id"], e_krw if reached else None, t_anchor))
                        _touch_lvs.append(lv)
                    # 호가 매수/매도 압력 스냅샷 (카드 #19) — 2026-08-14 부터
                    # 위 발송 경로에서 이미 조회한 _snap_obi 를 재사용한다
                    # (수급 판정 보정 겸용 — 같은 회차 중복 콜 0).
                    ratio = _snap_obi
                    _sent = _snap_sentiment or {}
                    if _send_failed and cfg_get("touch_retry_on_send_fail"):
                        # 발송 실패(12-01 리뷰): 터치로 확정하면 그 알림은 영영 못 나간다. 상태를
                        # 그대로 두고 워터마크를 보류해 다음 회차가 같은 터치를 다시 잡아 재발송한다
                        # (보류 상한 scan_gap_hold_max_sec 이후에는 종전처럼 지나간다).
                        scan_gap["hit"] = True
                        logger.warning("[체크] %s 터치 알림 발송 실패 - 터치 확정 보류, 다음 회차 재시도", coin)
                        touches, _touch_lvs = [], []
                    db.mark_touched(conn, touches, now, usdt_krw=usdt_krw,
                                    bid_ask_ratio=ratio,
                                    fear_greed=_sent.get("fear_greed"),
                                    kimchi_pct=_snap_kimchi,
                                    btc_dominance=_sent.get("btc_dominance"),
                                    volume_rank=_snap_volume_rank)
                    # 터치 시점 스냅샷 (2026-08-15 Tier1) — 재채점 등급/점수(전
                    # 멤버 각자 값, 위 regrade_current in-place 갱신분)·관통 깊이·
                    # 종가 이탈·TP 동결. send_ok 게이트 **밖**이라 발송·억제 무관
                    # 모든 터치에 남는다(record_touch_verdicts 는 발송 성공건만 —
                    # 억제 터치의 등급 분포가 이 기록의 존재 이유). 기록 실패가
                    # 터치 경로(상태 전이 커밋)를 죽이면 안 되므로 격리.
                    #
                    # 관통/종가이탈은 **레벨별**(2026-08-16 리뷰 Fix2): 종전엔
                    # 클러스터 상단 트리거 하나로 계산해 전 멤버에 도장 — 하단
                    # 형제는 자기 엔트리 기준으론 종가 위인데 closed=1 로 오라벨
                    # +같은 캔들 표본이 멤버 수만큼 복제됐다. 각 레벨 자신의
                    # e_krw(touches 루프의 지정가 체결 모델과 동일 축) 기준으로
                    # 계산하고, 자기 엔트리 미도달(섀도) 멤버는 (None, None).
                    # 글나이 앵커도 각 레벨의 t_anchor(터치 캔들 종료 시각) —
                    # 회차 시각(now)이 아니라 audit_dump 의 touched_at 기준과
                    # 일치하고, 다운타임 소급 터치에서도 실제 터치 시각으로
                    # 계산된다(Fix3).
                    try:
                        # 레짐 도장 (2026-08-16 Tier2) — 회차 캐시 지연 로더.
                        # DVOL 은 이미 로드된 옵션 컨텍스트만 재사용 — 억제 터치
                        # 때문에 새 조회를 하지 않는다(추가 API 콜 0 원칙). 즉
                        # 억제 터치는 dvol/atr NULL, 레짐만 항상 값이 있다.
                        _dvol = (_mkt_ctx["options"].get("dvol")
                                 if _mkt_ctx["loaded"] and _mkt_ctx["options"]
                                 else None)
                        _snap_rows = []
                        for lv, (_lid, _price, _t_anchor) in zip(_touch_lvs, touches):
                            if _price is not None:
                                # 기준 시각은 _eff_low·앵커와 동일한 _arm_floor
                                # (2026-09-27 ①) — 무장 전 캔들의 관통 깊이를
                                # 기록하면 오염 표본 판별축(STALE_TOUCH_COND)이
                                # 자기 자신을 못 알아본다.
                                _pen_pct, _closed_below = _touch_quality(
                                    candles, _arm_floor(lv), _price, now)
                            else:  # 섀도 터치 — 자기 엔트리 미도달, 품질 무의미
                                _pen_pct, _closed_below = None, None
                            _snap_rows.append(
                                (_lid, lv.get("grade"), lv.get("score"),
                                 lv.get("tp_usd"), _post_age_hours(lv, _t_anchor),
                                 _pen_pct, _closed_below))
                        db.record_touch_snapshot(
                            conn, _snap_rows,
                            atr_pct=_snap_atr,
                            btc_regime=_btc_regime(),
                            dvol=_dvol,
                            # 산식 버전 도장 (Fix5) — 프로세스당 산식 하나라
                            # 클러스터 공통 kwarg. v4 수집분이 v5 산식으로 터치
                            # 재채점된 행을 구분 가능하게 한다 — 소급 조임 자체는
                            # 의도된 재채점 의미론(v4 롤아웃 때와 동일, 문서화됨).
                            grade_ver=cfg_get("grade_formula_ver"),
                            # #5 히트맵 원천 (2026-08-17 F3) — 발송 경로 fetch_position_data
                            # 공유, 억제 터치는 None(다른 touch_* 와 동일 관례).
                            adx14=_snap_adx,
                            bb_width_pctile=_snap_bbw_pctile,
                            # DEX Screener 스냅샷 (2026-08-17) — 발송 확정 터치만
                            # 값 있음(예고·억제 터치는 None). 매핑 없는 네이티브도 None.
                            dex_liquidity_usd=(_snap_dex or {}).get("liquidity_usd"),
                            dex_volume_24h_usd=(_snap_dex or {}).get("volume_24h_usd"),
                            dex_buy_ratio=(_snap_dex or {}).get("buy_ratio_24h"),
                            active_addr_pctile=_snap_addr_pct,
                            stwits_bullish_ratio=_snap_stwits,
                            # 알림 항목 v3 (2026-09-27) — 소급 불가, 표시 스위치 무관 기록
                            rvol_d20=(_snap_daily or {}).get("rvol_d20"),
                            low30_pct=(_snap_daily or {}).get("low30_pct"),
                            upbit_warning=(",".join(_snap_upbit_warn)
                                           if _snap_upbit_warn is not None else None),
                            post_move_pct=_snap_post_move,
                            alt_breadth=_snap_alt_breadth,
                            stwits_n=_snap_stwits_n)
                    except Exception as e:  # noqa: BLE001 - 기록 실패 격리
                        logger.warning("[체크] %s 터치 스냅샷 기록 실패(무시): %s",
                                       coin, e)
                else:
                    for lid in ids:
                        db.mark_previewed(conn, lid, now)

                # 발송·상태전이 즉시 확정 (2026-07-24 감사: 이후 크래시/타임아웃 시
                # 롤백돼 같은 알림이 재발송되던 문제 방지)
                conn.commit()
                # 참고 값(빗썸 차이·청산 건수)은 외부 조회라 **확정 뒤에** 기록한다 — 앞에 두면
                # 조회가 늦는 동안 발송 기록이 확정되지 않고 DB 도 잠긴다(2027-01-01 검토).
                if touched and _alert_sent:
                    _record_touch_extra(conn, ids, coin, current, cfg_get)
                    conn.commit()

        # ── 적중 판정 (ACCURACY_DB_PLAN 1단계 — 조용한 누적, 표시·필터 무관) ──
        summary["resolved"] = _judge_outcomes(
            conn, prices, usdt_krw, _get_range, now, cfg_get, obs=obs)

        # 터치 품질 소급 기록 (2026-08-16 리뷰 Fix1b) — _touch_quality 가 진행 중
        # 캔들을 거부해 NULL 로 남은 실시간 터치를 완성 캔들로 채운다. 판정
        # (_judge_outcomes) **뒤** — 판정 예산과 경합하지 않는 위치. 회차당
        # 최대 5행 × 1콜(대기 행이 있을 때만 발생 — 평시 0콜). 격리 필수.
        try:
            _backfill_touch_quality(
                conn, now, usdt_krw,
                lambda tkr, mins: upbit.fetch_range_since(
                    tkr, mins, cfg_get("http_timeout_sec")))
        except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
            logger.warning("[체크] 터치 품질 백필 실패(무시하고 진행): %s", e)

        # 1h 수급 재판정 소급 기록 (2026-08-16 F6) — touched_at 1~2h 사이 행에만.
        # 회차당 최대 5행 × 2콜(deriv+cvd) = +10콜 상한, 대기 행이 있을 때만 발생.
        try:
            _backfill_supply_1h(conn, now, cfg_get("http_timeout_sec"))
        except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
            logger.warning("[체크] 1h 수급 재판정 백필 실패(무시하고 진행): %s", e)

        # 관찰 집계 반영 + 보존기간 정리 (스프린트5 — 알림 발송 없음, 조용히 누적만)
        db.bump_daily_stats(conn, day, **obs)
        db.prune_daily_stats(conn, now)
        db.prune_alerts_log(conn)
        db.prune_news_digest_queue(conn, now)   # 2026-09-13 A안 뉴스 큐 보존(09-27 뉴스 v2: 7→9일, URL 재적재 차단 창 > 수집 창)


        # 적중 DB 해시체인 무결성 검증 (기획 카드 #3, 하루 1회) — 이 기능 자체의
        # 버그/예외가 2분 주기 핫패스를 죽이면 절대 안 되므로 통째로 격리한다
        # (_check_collect_silence/announcements 감시와 동일 원칙).
        try:
            if _check_outcome_chain(conn, now, day):
                summary["outcome_chain_alert"] = True
        except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
            logger.warning("[체크] 해시체인 검증 실패(무시하고 진행): %s", e)

        # 거래량 급증 감시 (Feature 4) — 터치 후 등록된 티커들을 2분마다 확인.
        # 이 기능의 예외가 핫패스를 죽이지 않도록 통째로 격리한다.
        # prices 전달(2026-07-31): 밴드 이탈 판정에 이 회차 현재가를 재사용해
        # 추가 API 콜 0 으로 감시 종료를 앞단에서 처리한다.
        if cfg_get("volume_spike_enabled"):
            try:
                _check_volume_spikes(conn, now, cfg_get, prices)
            except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
                logger.warning("[체크] 거래량 급증 감시 실패(무시하고 진행): %s", e)

        # OI 스냅샷 주기 적재 (2026-08-07 수급 판정) — 활성 레벨 코인만, 60분
        # 게이트. CoinGecko 맵 1콜(모듈 캐시 공유)로 일괄 적재 + 48h 프룬.
        # 실패해도 회차 생존 — 수급 줄은 펀딩 단독 폴백으로 계속 나간다.
        try:
            _snapshot_oi(conn, now, cfg_get, prices)
        except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
            logger.warning("[체크] OI 스냅샷 실패(무시하고 진행): %s", e)

        # 스캔 공백이 있으면 워터마크 보류 — 단 상한(기본 30분)을 넘겨 계속 실패하면 전진시킨다
        # (한 티커의 영구 실패가 소급 창을 무한히 키우지 않게).
        _hold_max = float(cfg_get("scan_gap_hold_max_sec") or 0)
        if scan_gap["hit"] and last and 0 <= now - last < _hold_max:
            logger.warning("[체크] 스캔 공백(캔들 조회 실패·예산 소진·발송 실패) - 워터마크 보류, "
                           "다음 회차가 같은 구간을 다시 봅니다 (보류 %.0f분째)", (now - last) / 60)
        else:
            _save_last_check(conn, now)

    logger.info("[체크] 완료: %s", summary)
    return summary



def _judge_outcomes(conn, prices, usdt_krw, get_range, now, cfg_get, obs=None) -> int:
    """터치됐지만 미종결인 레벨들의 hit/miss 판정 + 24h/72h 수익률 기록.

    확정 규칙(2026-07-23 질문카드 + 2026-07-24 감사 반영):
    - 캔들을 시간순으로 스캔하되 '터치 이후' 캔들만 본다 (터치 이전 가격이 섞여
      급락 관통 시 가짜 hit 이 나던 감사 1번 수정)
    - TP1 도달=hit / SL 도달=miss / '같은 캔들' 안에서 둘 다=체결내역 재검사
      (Bar Magnifier, 2026-07-26) → 순서가 복원되면 그대로, 복원 실패 시에만
      보수적 miss+ambiguous (여러 캔들에 걸친 순서 확정은 감사 2번 수정)
      · 재검사 실패는 관찰집계에서 두 갈래로 나눠 센다 — 체결내역을 보고도 못 가른
        ambiguous_unresolved / 아예 못 본 ambiguous_skipped (판정 동작은 동일)
    - TP 없으면 타임박스(창 만료 시 수익률 부호), SL 터치는 즉시 miss
    - 창 만료 강제 종결 시에도 judgment_mode 는 원래 모드 유지 (정보 보존)
    - 타임박스/수익률 기준가는 터치 시점 환율로 보정 (장기 창의 환율 드리프트 제거)
    - 시세 조회가 계속 불가한 티커(상폐 등)는 창+14일 후 판정불능 제외
    """
    # obs 미주입(테스트에서 단독 호출) 시에도 안전하게 — 집계만 버려진다
    obs = {} if obs is None else obs
    obs.setdefault("ambiguous_magnified", 0)
    obs.setdefault("ambiguous_unresolved", 0)
    obs.setdefault("ambiguous_skipped", 0)
    obs.setdefault("suppressed_tp_gate", 0)
    resolved = 0
    db_path = cfg_get("db_path")  # 다단계 TP 알림 로깅용 (alert_ledger)
    default_window_sec = cfg_get("outcome_window_hours") * 3600
    r_lo, r_hi = cfg_get("r_clip_low"), cfg_get("r_clip_high")
    # 동시터치 재검사 예산 — 회차당 상한. 시장 전체 급변으로 ambiguous 가 한꺼번에
    # 쏟아져도 2분 주기 핫패스가 늘어지지 않게 한다(초과분은 기존 보수적 처리).
    magnify_budget = {"left": cfg_get("bar_magnifier_max_per_cycle")
                      if cfg_get("bar_magnifier_enabled") else 0}

    # ── 24h/72h 수익률 — 종결 여부 무관 + 도과 6시간 허용오차 안에서만 기록
    #    (다운타임 뒤 70시간짜리 값이 '24h'로 오라벨되느니 NULL 이 낫다 — 감사 수정)
    for lv in db.get_ret_pending(conn, now):
        current = prices.get(lv["ticker"])
        base = lv.get("touch_price_krw")
        if not current or not base or not lv.get("touched_at"):
            continue
        t_rate = lv.get("touch_usdt_krw")
        base_eff = base * (usdt_krw / t_rate) if (t_rate and t_rate > 100 and usdt_krw) else base
        elapsed = now - lv["touched_at"]
        ret_pct = (current - base_eff) / base_eff * 100
        if lv.get("ret_4h") is None and 4 * 3600 <= elapsed <= 10 * 3600:
            db.record_ret(conn, lv["id"], "ret_4h", ret_pct)
        if lv.get("ret_12h") is None and 12 * 3600 <= elapsed <= 18 * 3600:
            db.record_ret(conn, lv["id"], "ret_12h", ret_pct)
        if lv.get("ret_24h") is None and 24 * 3600 <= elapsed <= 30 * 3600:
            db.record_ret(conn, lv["id"], "ret_24h", ret_pct)
        if lv.get("ret_72h") is None and 72 * 3600 <= elapsed <= 78 * 3600:
            db.record_ret(conn, lv["id"], "ret_72h", ret_pct)
    conn.commit()  # 수익률 기록 즉시 확정 — 이후 예외 시 롤백 방지(6h 허용창 재기록 불가)

    # 판정창 만료 임박 순 정렬 — DB 순서(id순) 그대로 돌면 캔들 예산 고갈 시 뒤쪽
    # 티커가 매 회차 반복적으로 밀릴 수 있다(2026-07-26 재감사 minor10). run_once의
    # 터치 탐지가 이미 근접순(_proximity)으로 완화한 것과 같은 취지 — 남은 시간이
    # 적은(곧 타임박스 만료될) 레벨을 먼저 판정해 예산 부족 시의 피해를 최소화한다.
    # 현재 규모(활성+미종결 ~25개)는 예산 내라 실영향은 없음(감사 기록).
    def _urgency(lv_):
        w = (lv_.get("judgment_window_hours") or 0) * 3600 or default_window_sec
        return w - (now - (lv_["touched_at"] or now))

    _tp_loop_levels = db.get_unresolved_touched(conn)
    _cluster_band_pct = cfg_get("cluster_band_pct")
    for lv in sorted(_tp_loop_levels, key=_urgency):
        if lv["touched_at"] > now:
            continue  # 터치 캔들이 아직 진행 중 — 완성 후(다음 회차) 판정
        # short 방향 판정 미지원 — TP/SL 판정 로직(c_high>=tp, c_low<=sl)과 r_multiple
        # 산식이 long 전용이라 short 레벨을 long 로직으로 돌리면 오판정이 난다.
        # 창 만료 시 expired_no_data 로 안전하게 종결(통계 오염 방지).
        if lv.get("direction") != "long":
            window_sec_s = (lv.get("judgment_window_hours") or 0) * 3600 or default_window_sec
            elapsed_s = now - lv["touched_at"]
            if elapsed_s >= window_sec_s:
                db.resolve_outcome(conn, lv["id"], "expired_no_data", 0.0,
                                   "timeboxed", now=now)
                resolved += 1
            continue
        window_sec = (lv.get("judgment_window_hours") or 0) * 3600 or default_window_sec
        elapsed = now - lv["touched_at"]
        ticker = lv["ticker"]
        current = prices.get(ticker)
        entry_krw = (lv.get("entry_usd") or 0) * (usdt_krw or 0)
        if not current or not usdt_krw or entry_krw <= 0:
            if elapsed > window_sec + 14 * 86400:
                db.resolve_outcome(conn, lv["id"], "expired_no_data", 0.0,
                                   "timeboxed", now=now)
                conn.execute("UPDATE levels SET status='expired', expired_at=? "
                             "WHERE id=?", (now, lv["id"]))
                logger.info("[적중판정] %s 시세 조회 불가 지속 - 판정불능 제외", ticker)
            continue

        base = lv.get("touch_price_krw") or entry_krw
        t_rate = lv.get("touch_usdt_krw")
        base_eff = base * (usdt_krw / t_rate) if (t_rate and t_rate > 100) else base

        # 오염 방어선(2026-07-26 감사 major1): 방향·크기 sanity 위반 tp/sl 은 '없음' 취급.
        # raw_text 없는 구세대 행은 reparse/업서트 자동치유가 닿지 않아(ALGO tp=1.0 사례)
        # 서수 오인 값이 판정까지 흘러올 수 있다 — extractor 크기 규칙(0.25x~4x)과 동일 기준.
        entry_usd = lv.get("entry_usd") or 0
        tp_usd = lv.get("tp_usd") or 0
        sl_usd = lv.get("sl_usd") or 0
        _s_lo = settings.get("sanity_lo_mult")
        _s_hi = settings.get("sanity_hi_mult")
        if lv.get("direction") == "long" and entry_usd > 0:
            if tp_usd and not (entry_usd < tp_usd <= entry_usd * _s_hi):
                tp_usd = 0
            if sl_usd and not (entry_usd * _s_lo <= sl_usd < entry_usd):
                sl_usd = 0
        tp_krw = tp_usd * usdt_krw
        sl_krw = sl_usd * usdt_krw

        # ── 다단계 TP 설정 (2026-07-29) ─────────────────────────────────────
        # tps_usd 배열에서 현재 감시 중인 TP 를 결정한다.
        # · is_multi_tp=True 이면 tp_krw 를 tps_valid[tp_alert_idx] 로 오버라이드.
        # · 단일 TP / tps_usd 없음 / 인덱스 초과: tp_usd 그대로(기존 동작 유지).
        _tp_alert_idx = lv.get("tp_alert_idx") or 0
        try:
            _tps_raw = json.loads(lv["tps_usd"]) if lv.get("tps_usd") else []
        except (ValueError, TypeError):
            _tps_raw = []
        # isinstance 가드 (2026-08-03 감사): _tps_raw 에 문자열이 섞여 있으면
        # `entry_usd < t` 비교가 TypeError 를 던져 판정 사이클 전체가 멎었다.
        # _volume_band_tps(1249) 와 같은 방어 패턴으로 통일.
        _tps_valid = (
            [t for t in _tps_raw
             if isinstance(t, (int, float))
             and entry_usd > 0 and entry_usd < t <= entry_usd * _s_hi]
            if lv.get("direction") == "long" else []
        )
        # _volume_band_tps 와 동일 union 보정: tp_usd 가 tps_usd 에 누락되는
        # 실데이터 케이스(ETH tp=2000/tps=[1975]) 에서 판정 단계가 건너뛰어지는
        # 문제를 막는다.
        _tp_usd_rep = lv.get("tp_usd")
        if (isinstance(_tp_usd_rep, (int, float))
                and entry_usd > 0
                and entry_usd < _tp_usd_rep <= entry_usd * _s_hi
                and _tp_usd_rep not in _tps_valid):
            _tps_valid.append(_tp_usd_rep)
            _tps_valid.sort()
        _is_multi_tp = len(_tps_valid) > 1
        if _is_multi_tp and _tp_alert_idx < len(_tps_valid):
            tp_krw = _tps_valid[_tp_alert_idx] * usdt_krw

        def _r(resolve_krw):
            if sl_krw <= 0 or entry_krw <= sl_krw:
                if sl_krw > 0 and entry_krw > 0 and entry_krw <= sl_krw:
                    logger.warning("[적중판정] %s entry(%.2f) ≤ SL(%.2f) 이상 데이터", ticker, entry_krw, sl_krw)
                return None
            return max(r_lo, min(r_hi, (resolve_krw - entry_krw) / (entry_krw - sl_krw)))

        # 캔들 시간순 스캔 (터치 이후 캔들만)
        outcome = None
        resolve_price = None
        ambiguous = False
        _running_mfe = 0.0
        _running_mae = 0.0
        candles = get_range(ticker, 40) or []
        for c in candles:
            # 5-튜플(종가 추가, 2026-08-15) 하위호환 — 정확 개수 언패킹 대신 위치
            # 인덱스만 사용한다(구 4-튜플 스텁·신 5-튜플 실물 모두 수용).
            c_start, c_end, c_high, c_low = c[0], c[1], c[2], c[3]
            # 진행 중 캔들(c_end>now)은 제외 — 터치 이전 가격이 남아 있을 수 있고
            # 15분봉 폴백에선 최대 15분치가 섞인다 (2026-07-26 감사 major2)
            if c_end <= lv["touched_at"] or c_end > now:
                continue
            # MFE/MAE 누적 (long 전용: high=유리, low=불리)
            if base_eff > 0:
                _h_pct = (c_high - base_eff) / base_eff * 100
                _l_pct = (c_low - base_eff) / base_eff * 100
                if _h_pct > _running_mfe:
                    _running_mfe = _h_pct
                if _l_pct < _running_mae:
                    _running_mae = _l_pct
            tp_hit = tp_krw > 0 and c_high >= tp_krw
            sl_hit = sl_krw > 0 and c_low <= sl_krw
            if tp_hit and sl_hit:
                # 같은 캔들 안에서 TP·SL 동시 — 체결내역으로 실제 순서를 복원해 본다.
                # 종결 '이전' 단계라 이미 확정된 판정을 뒤집는 게 아니다(안티게이밍
                # 불변 스냅샷 원칙과 무충돌 — 판정은 여전히 단 한 번만 쓰인다).
                scan_from = max(c_start, lv["touched_at"])
                # '체결내역을 실제로 봤는가' — 판별 실패(unresolved)와 시도조차 못 함
                # (skipped)을 가르는 기준(2026-07-26 감사 minor). 예전엔 한 칸에 합쳐
                # 세서 "판정을 못 가른 것"과 "우리가 안 본 것"이 구분되지 않아
                # 신뢰도 지표로 쓸 수 없었다. 판정 결과는 양쪽 다 예전 그대로
                # (보수적 miss+ambiguous) — 이번 변경은 분류뿐이다.
                attempted = (magnify_budget["left"] > 0
                             and _magnify_feasible(scan_from, c_end, cfg_get))
                refined = None
                if magnify_budget["left"] > 0:
                    # 예산 소모 시점은 기존과 동일하게 둔다(구간 길이 초과로 조회
                    # 없이 끝나는 경우까지 포함) — 판정 경로의 동작 변화 0 이 우선.
                    magnify_budget["left"] -= 1
                    refined = magnify_order(
                        ticker, scan_from, c_end, tp_krw, sl_krw, cfg_get)
                    logger.info("[적중판정] %s 동시터치 재검사 결과: %s",
                                ticker, refined or "판별불가(보수적 miss 유지)")
                if refined == "hit":
                    outcome, resolve_price = "hit", tp_krw
                    obs["ambiguous_magnified"] += 1
                elif refined == "miss":
                    outcome, resolve_price = "miss", sl_krw
                    obs["ambiguous_magnified"] += 1
                else:
                    outcome, resolve_price, ambiguous = "miss", sl_krw, True
                    # 조회 실패·부분커버·캔들 고저 불일치는 '봤지만 못 가름'
                    # (비용을 쓰고도 결론이 안 난 건)이라 unresolved 쪽이다.
                    obs["ambiguous_unresolved" if attempted
                        else "ambiguous_skipped"] += 1
            elif tp_hit:
                outcome, resolve_price = "hit", tp_krw
            elif sl_hit:
                outcome, resolve_price = "miss", sl_krw
            if outcome:
                break

        # ── MFE/MAE 누적 갱신 (2026-09-22 P1 수리) ────────────────────────
        # 종전엔 종결 시 1회만 기록했는데 스캔 캔들이 직전 회차 이후 ≈4~6분뿐이라
        # "종결이 일어난 그 회차의 몇 분"만 남았다(승리 건 98.3% mae=0, 패배 건
        # 97.5% mfe=0 — research_2026-09-17_db_analysis.md §1-3). 이제 **매 회차**
        # 이 회차 극값을 DB 에 단조로 이어 붙여 터치 이후 전 구간을 누적한다.
        # 추가 API 콜 0(위 루프가 이미 읽은 캔들 재사용). 미종결 행만 갱신하므로
        # 이번 회차에 종결되는 건은 아래 record_mfe_mae 가 확정값으로 마감한다.
        # 기록 실패가 판정을 막으면 안 되므로 격리.
        if _running_mfe > 0 or _running_mae < 0:
            try:
                db.update_mfe_mae_running(conn, lv["id"], _running_mfe, _running_mae)
            except Exception as e:  # noqa: BLE001 - 판정 경로 생존 최우선
                logger.warning("[적중판정] %s MFE/MAE 누적 실패(무시): %s", ticker, e)

        if not outcome:
            # 캔들 부재(예산/실패) 폴백: 현재가 스냅샷 (다음 회차가 보완)
            if tp_krw > 0 and current >= tp_krw:
                outcome, resolve_price = "hit", tp_krw
            elif sl_krw > 0 and current <= sl_krw:
                outcome, resolve_price = "miss", sl_krw

        # 미전송 TP 재시도: 이전 회차에서 TP 적중 확인 후 발송 실패 시,
        # 캔들 창(since_min) 이동으로 재탐지 불가능한 경우를 복원한다.
        # 이미 hit 판정이 나왔으면 중복일 뿐이고, SL("miss") 보다 시간적으로
        # 먼저 발생한 TP 를 우선하므로 outcome 을 오버라이드해도 안전하다.
        # 인덱스 일치 가드 (2026-08-03 감사): 다중 TP + 롤백 CAS 실패로 pending_tp_kind
        # 가 현재 idx 와 어긋난 상태에서 force-hit 하면 도달 안 한 TP 를 hit 로
        # 오판정한다. pending 이 현재 인덱스와 일치할 때만 force, 아니면 stale
        # pending 으로 보고 clear.
        _pending_tp = lv.get("pending_tp_kind")
        if _pending_tp:
            # pending 저장 형식은 set_pending_tp 호출부 모두 f"tp{_tp_alert_idx + 1}"
            # (중간·최종 TP·단일 TP 공통). idx 가 어긋나 있으면 stale 로 보고 clear —
            # 다중 TP + 롤백 CAS 실패로 pending 이 이전 idx 를 가리키는 채 남으면 다음
            # 회차가 그걸 그대로 force-hit 하여 도달 안 한 TP 를 잘못 종결시켰다.
            if _pending_tp != f"tp{_tp_alert_idx + 1}":
                db.clear_pending_tp(conn, lv["id"])
                conn.commit()
                _pending_tp = None
            elif tp_krw > 0:
                outcome, resolve_price = "hit", tp_krw
            else:
                db.clear_pending_tp(conn, lv["id"])
                conn.commit()
                _pending_tp = None

        mode = ("tp_sl" if (tp_krw > 0 and sl_krw > 0)
                else "tp_only" if tp_krw > 0 else "timeboxed")

        if outcome == "hit":
            # TP 단계 알림 게이트 (S9 통합감사 M-2, 2026-07-31 카드 확정):
            # 터치 본알림이 실제 발송된 신호만 TP 알림을 받는다. 예전엔 등급·B안
            # 필터로 본알림을 억제한 신호가 TP1~TP5 고음량 알림을 그대로 발송했다
            # (실측: S9 후 TP 알림 14건 중 10건이 본알림 무발송 신호 — BTC 157 등).
            # 적중 판정·상태 전진·종결은 게이트와 무관하게 전부 수행(통계 무손상).
            # 원장 폴백 (2026-08-01 재검토 R-1): alerts_log 는 커밋백 경합에서
            # 유실될 수 있어(원장 도입 사유 그 자체) NDJSON 원장을 OR 로 본다 —
            # 본알림을 받았는데 TP 알림만 무음이 되는 위음성 창 봉쇄.
            # 스윙 게이트 (2026-08-01 재검토 R-2): 승계 발송 시 record_alert ids
            # 에 B안 미달(초단타) 형제도 실리므로, TP 발송은 레벨 자신이 스윙
            # 필터를 통과할 때만 — "초단타 신호 무알림" 정책의 레벨 단위 일관화.
            _touch_sent = (db.touch_alert_sent(conn, lv["id"])
                           or alert_ledger.touch_exists(
                               db_path, lv["coin_symbol"], lv["id"])) \
                and _b_swing_pass(lv)
            if _is_multi_tp and _tp_alert_idx < len(_tps_valid) - 1:
                # 중간 TP 적중 — 다음 TP 로 진행, 아직 종결하지 않는다.
                # Q4 (2026-09-22): 첫/중간 목표 도달 👍 를 터치 본알림에 단다.
                # TP 알림 발송 게이트(_touch_sent·클러스터 중복·스위치 OFF)와
                # **무관하게** 시도한다 — 반응은 '발송'이 아니라 이미 보낸
                # 메시지의 속성이고, touch_message_id 가 없으면 어차피 조용히
                # 스킵된다. 같은 키 재호출은 우선순위 비교에서 no-op.
                _react(conn, lv, "tp_partial", cfg_get)
                _next_idx = _tp_alert_idx + 1
                _kind_inter = f"tp{_tp_alert_idx + 1}"
                _sib_dup = _tp_cluster_dup(
                    lv, _tp_loop_levels, _kind_inter, db_path,
                    _cluster_band_pct, now - _RESEND_BLOCK_SEC)
                # self-resend block (2026-08-03 감사): 최종 TP 브랜치(1207-)는
                # alert_ledger.recent_exists 로 이 방어를 하고 있는데, 중간 TP 는
                # advance_tp_alert_idx CAS 만 의존해 cross-runner 경합에서 중복이
                # 새어나갈 수 있었다. 원장이 최근 10분에 같은 알림을 기록했으면
                # CAS 만 전진시키고 알림은 생략(대칭).
                _self_recent = alert_ledger.recent_exists(
                    db_path, lv["coin_symbol"], _kind_inter, [lv["id"]],
                    now - _RESEND_BLOCK_SEC)
                if _sib_dup or not _touch_sent or _self_recent:
                    # 클러스터 내 중복·본알림 무발송·자기 최근 발송: 인덱스만 전진.
                    if db.advance_tp_alert_idx(conn, lv["id"], _tp_alert_idx, _next_idx):
                        conn.commit()
                    if _pending_tp:
                        db.clear_pending_tp(conn, lv["id"])
                        conn.commit()
                    _reason = ("클러스터 중복 차단" if _sib_dup
                               else "자기 최근 발송 차단(cross-runner)" if _self_recent
                               else "게이트 차단(본알림 무발송·초단타) - TP 알림 생략")
                    logger.info("[적중판정] %s %s %s (level_id=%d)",
                                lv["coin_symbol"], _kind_inter, _reason, lv["id"])
                    if not _touch_sent:
                        obs["suppressed_tp_gate"] += 1
                elif db.advance_tp_alert_idx(conn, lv["id"], _tp_alert_idx, _next_idx):
                    conn.commit()  # 전진 먼저 확정 (경합 차단 원칙)
                    _tp_day = _day_kst(now)
                    _nxt = (_tps_valid[_tp_alert_idx + 1] * usdt_krw
                            if (_tp_alert_idx + 1) < len(_tps_valid) else None)
                    text = telegram.render_tp_partial_alert(
                        lv["coin_symbol"], _tp_alert_idx + 1, len(_tps_valid),
                        resolve_price, entry_krw, post_url=lv.get("post_url"),
                        next_tp_krw=_nxt, breakeven=True)
                    # 유/무음은 본알림과 동일 정책 (2026-08-16 리뷰 Fix8): 원
                    # 레벨의 터치 시점 등급(touch_grade, 없으면 grade) 기준 —
                    # C등급 무음 신호의 후속 TP 만 고음량이던 비대칭 제거.
                    # 2026-09-13 A안: 스위치 OFF 면 send 만 생략(= 성공 취급).
                    _ok, _sent_flag = _tp_dispatch(text, _touch_sound_urgency(
                        lv.get("touch_grade") or lv.get("grade"), cfg_get), cfg_get,
                        reply_to=db.get_touch_message_id(conn, lv["id"]),
                        conn=conn, kind=_kind_inter, coin=lv["coin_symbol"])
                    if _ok:
                        db.record_alert(conn, lv["coin_symbol"],
                                        _kind_inter, [lv["id"]], _tp_day, now,
                                        sent=_sent_flag)
                        alert_ledger.append(db_path, lv["coin_symbol"],
                                            _kind_inter, [lv["id"]], now)
                        if _pending_tp:
                            db.clear_pending_tp(conn, lv["id"])
                        conn.commit()
                        logger.info("[적중판정] %s TP%d 적중 → TP%d 감시 계속",
                                    ticker, _tp_alert_idx + 1, _next_idx + 1)
                    else:
                        if db.advance_tp_alert_idx(conn, lv["id"], _next_idx, _tp_alert_idx):
                            conn.commit()
                            logger.warning("[적중판정] %s TP%d 발송 실패 → 인덱스 롤백",
                                           ticker, _tp_alert_idx + 1)
                        else:
                            logger.warning("[적중판정] %s TP%d 발송 실패, 롤백 CAS 실패(경합)",
                                           ticker, _tp_alert_idx + 1)
                        db.set_pending_tp(conn, lv["id"], _kind_inter)
                        conn.commit()
            else:
                # 최종 TP 또는 단일 TP 적중 — 종결
                _best = (_tp_alert_idx + 1) if _is_multi_tp else 1
                if _is_multi_tp:
                    # 최종 목표 달성 알림.
                    # 중간 TP 는 advance_tp_alert_idx CAS 가 중복 발송을 막지만,
                    # 최종 TP 는 advance 가 없으므로 alert_ledger 를 idempotency 가드로 쓴다:
                    # send 성공 후 크래시로 resolve_outcome 이 커밋되지 않아도 다음 회차에서
                    # ledger 가 재발송을 막고 resolve 만 재시도한다.
                    _kind = f"tp{_tp_alert_idx + 1}"
                    _sib_dup = _tp_cluster_dup(
                        lv, _tp_loop_levels, _kind, db_path,
                        _cluster_band_pct, now - _RESEND_BLOCK_SEC)
                    if _touch_sent and not _sib_dup and not alert_ledger.recent_exists(
                            db_path, lv["coin_symbol"], _kind, [lv["id"]],
                            now - _RESEND_BLOCK_SEC):
                        _tp_day = _day_kst(now)
                        _nxt2 = (_tps_valid[_tp_alert_idx + 1] * usdt_krw
                                 if (_tp_alert_idx + 1) < len(_tps_valid) else None)
                        text = telegram.render_tp_partial_alert(
                            lv["coin_symbol"], _tp_alert_idx + 1, len(_tps_valid),
                            resolve_price, entry_krw, post_url=lv.get("post_url"),
                            next_tp_krw=_nxt2)
                        # 유/무음 본알림 정책 승계 (Fix8) — 위 중간 TP 와 동일.
                        # 2026-09-13 A안: 스위치 OFF 면 send 만 생략(= 성공 취급).
                        _ok2, _sent_flag2 = _tp_dispatch(text, _touch_sound_urgency(
                            lv.get("touch_grade") or lv.get("grade"), cfg_get), cfg_get,
                            reply_to=db.get_touch_message_id(conn, lv["id"]),
                            conn=conn, kind=_kind, coin=lv["coin_symbol"])
                        if _ok2:
                            db.record_alert(conn, lv["coin_symbol"],
                                            _kind, [lv["id"]], _tp_day, now,
                                            sent=_sent_flag2)
                            alert_ledger.append(db_path, lv["coin_symbol"],
                                                _kind, [lv["id"]], now)
                            if _pending_tp:
                                db.clear_pending_tp(conn, lv["id"])
                            conn.commit()
                        else:
                            logger.warning("[적중판정] %s %s 발송 실패 → 종결 보류",
                                           ticker, _kind)
                            db.set_pending_tp(conn, lv["id"], _kind)
                            conn.commit()
                            continue
                    if _sib_dup:
                        logger.info("[적중판정] %s %s 클러스터 중복 차단(최종 TP)",
                                    lv["coin_symbol"], _kind)
                    if not _touch_sent:
                        obs["suppressed_tp_gate"] += 1
                elif _touch_sent and cfg_get("tp_reply_enabled"):
                    # 목표가 하나뿐인 글의 목표 도달 — 터치 알림에 무음 답글 (2027-01-01).
                    _followup_reply(conn, lv, "tp1", telegram.render_tp_partial_alert(
                        lv["coin_symbol"], 1, 1, resolve_price, entry_krw,
                        post_url=lv.get("post_url")), cfg_get)
                if _pending_tp:
                    db.clear_pending_tp(conn, lv["id"])
                db.resolve_outcome(conn, lv["id"], "hit", resolve_price, mode,
                                   r_multiple=_r(resolve_price), best_tp_hit=_best, now=now)
                db.record_mfe_mae(conn, lv["id"], _running_mfe, _running_mae)
                resolved += 1
                # Q4: 최종 목표 완주 🏆 — 우선순위 최상위라 👍 를 덮는다.
                _react(conn, lv, "hit", cfg_get)
        elif outcome == "miss":
            # best_tp_hit (2026-09-27 S1, 감사 B-E1): 중간 TP 에 도달했다가 손절·
            # 만료로 끝난 건도 도달한 최고 TP 단계를 남긴다. 종전엔 hit 경로만
            # 기록해 "best_tp_hit=2 = 2단 사다리 완주"로 뜻이 좁아져 TP2 급감처럼
            # 보였다. tp_alert_idx = 이미 도달한 TP 개수(다음 감시 TP 인덱스).
            # 해시 체인(_compute_outcome_hash)은 best_tp_hit 를 포함하지 않는다.
            db.resolve_outcome(conn, lv["id"], "miss", resolve_price, mode,
                               r_multiple=_r(resolve_price), ambiguous=ambiguous,
                               best_tp_hit=(_tp_alert_idx if _tp_alert_idx > 0 else None),
                               now=now)
            db.record_mfe_mae(conn, lv["id"], _running_mfe, _running_mae)
            resolved += 1
            _react(conn, lv, "fail", cfg_get)   # Q4: 실패 종결 👎
        elif elapsed >= window_sec:
            oc = "timeboxed_win" if current >= base_eff else "timeboxed_loss"
            db.resolve_outcome(conn, lv["id"], oc, current, mode,
                               r_multiple=_r(current),
                               best_tp_hit=(_tp_alert_idx if _tp_alert_idx > 0 else None),
                               now=now)
            db.record_mfe_mae(conn, lv["id"], _running_mfe, _running_mae)
            resolved += 1
            # Q4: 이익 상태 기간만료 👌 / 손실 상태 기간만료는 실패(👎)와 동급.
            _react(conn, lv, "timeboxed_win" if oc == "timeboxed_win" else "fail",
                   cfg_get)
        elif (cfg_get("stall_reply_enabled") and _tp_alert_idx == 0
              and 0 <= elapsed - window_sec * float(cfg_get("stall_reply_window_frac") or 0.5)
              < 6 * 3600):   # 막 절반을 넘긴 건만 — 배포 시점에 이미 지난 건을 몰아 보내지 않는다
            # 횡보 답글 (2027-01-01) — 판정 기간의 절반이 지나도록 1차 목표 미도달이면 1회.
            _followup_reply(conn, lv, "stall", telegram.render_stall_reply(
                lv["coin_symbol"], elapsed, current, entry_krw,
                post_url=lv.get("post_url")), cfg_get)

    # MFE/MAE 누적·종결분 확정 (2026-09-22 P1) — 루프 안에서 commit 하지 않은
    # UPDATE 를 여기서 한 번에 확정한다. 회차 후반 예외로 롤백되면 이 회차의
    # 극값(그 몇 분)이 영영 사라진다 — 캔들 창이 이동해 재조회가 불가능하다.
    conn.commit()

    if resolved:
        logger.info("[적중판정] %d건 종결", resolved)
    return resolved


def _volume_band_tps(rep: dict) -> list:
    """감시 밴드·급증 알림 표시용 유효 TP 목록 (USD, 엔트리 가까운 순) — 없으면 [].

    tps_usd JSON 과 tp_usd(대표 TP)의 **합집합**을 오름차순 정렬해 반환(A-1) —
    양쪽 다 _judge_outcomes 와 동일한 오염 방어선(entry < tp <= entry*4)을
    통과해야 한다. 이 sanity 없이는 ALGO tp=1.0 류 서수 오인 값이 band_high 로
    들어가 등록 즉시 밴드 이탈로 감시가 종료되는 오동작이 난다. TP1 <= entry
    (이상치)도 같은 필터가 걸러 +10% 폴백으로 떨어진다. 비수치 원소는 조용히
    스킵(2026-07-31 감사 minor)."""
    entry = rep.get("entry_usd") or 0
    if entry <= 0:
        return []
    try:
        raw = json.loads(rep["tps_usd"]) if rep.get("tps_usd") else []
    except (ValueError, TypeError):
        raw = []
    valid = [t for t in raw
             if isinstance(t, (int, float)) and entry < t <= entry * 4]
    # tp_usd 합집합 (2026-07-31 2인검토 A-1): extractor 계보상 tp_usd(대표 TP)가
    # tps_usd 목록에 빠지는 케이스가 실데이터에 존재(ETH tp=2000/tps=[1975]) —
    # 터치 알림(tp_usd 표시)과 급증 알림(다음 TP)이 서로 다른 값을 보여주는
    # 갈림을 막기 위해 대표 TP 를 목록에 흡수한다. 정렬 재보증(sort)은 "마지막
    # 원소 = 최고 TP" 불변식을 생산자 규약에서 독립시킨다.
    tp = rep.get("tp_usd") or 0
    if (isinstance(tp, (int, float)) and entry < tp <= entry * 4
            and tp not in valid):
        valid.append(tp)
    valid.sort()
    return valid


def _volume_band_tp1(rep: dict) -> Optional[float]:
    """유효 TP1 (USD) — 없으면 None (호출부가 +10% 폴백). 규칙은 _volume_band_tps."""
    tps = _volume_band_tps(rep)
    return tps[0] if tps else None


def _has_effective_tp(lv: dict) -> bool:
    """이 레벨에 **판정에 쓰이는 유효 TP** 가 있는가 (2026-09-22 D1/R1).

    판정부(_judge_outcomes)가 `mode = "tp_only" if tp_krw > 0 else "timeboxed"`
    로 쓰는 것과 같은 기준이어야 한다 — 그래서 값 자체가 아니라 **오염 방어선을
    통과한 유효 TP**(_volume_band_tps: entry < tp <= entry*4, tps_usd∪tp_usd)를
    본다. 그 단일 출처를 쓰면 판정이 'timeboxed' 로 떨어지는 집합과 정확히
    일치한다(ALGO tp=1.0 류 서수 오인 값은 판정에서도 '없음'이다).

    진입가가 없어 sanity 를 적용할 수 없는 행은 raw tp_usd>0 로 **보수적으로**
    판단한다 — 확신 없이 알림을 억제하지 않는다(억제는 정보 손실)."""
    entry = lv.get("entry_usd") or 0
    if entry <= 0:
        return (lv.get("tp_usd") or 0) > 0
    return bool(_volume_band_tps(lv))


def _b_swing_pass(lv: dict) -> bool:
    """판정 B안 스윙 필터 (2026-07-29 신설, 07-30 5%→2%, 2026-08-03 설정키 분리 후
    5% 복원 — 사용자 결정) — 마지막 유효 TP 가 진입가 대비
    settings.alert_min_last_tp_pct% 미만이면 False("최종 목표까지 5% 미만 =
    레버리지(선물)용 설계" — 스팟 스윙 알림 제외). 유효 TP 가 없으면 통과.
    등급 감점표 경계(grading.SWING_MIN_TP_PCT=2)와는 분리 — 배점표는 그 상수를
    첫 경계로 공유하므로(G1d 단조성) 필터 임계만 설정키로 조인다. 설정 누락 시
    종전 경계(2%)로 폴백 = 필터 무단 확대 방지. TP 목록은 _volume_band_tps
    단일 출처(m-3)."""
    entry = lv.get("entry_usd")
    if not isinstance(entry, (int, float)) or entry <= 0:
        return True
    tps = _volume_band_tps(lv)
    if not tps:
        return True
    last_pct = (tps[-1] - entry) / entry * 100
    min_pct = settings.get("alert_min_last_tp_pct")
    if min_pct is None:
        from collector.grading import SWING_MIN_TP_PCT
        min_pct = SWING_MIN_TP_PCT
    return not (0 < last_pct < min_pct)


_META_LAST_OI_SNAP = "last_oi_snapshot_at"
_OI_SNAP_INTERVAL_SEC = 3600.0  # 60분 — 24h 변화율 용도라 이보다 촘촘할 필요 없음


def _snapshot_oi(conn, now: float, cfg_get=None, prices: dict = None) -> None:
    """활성(watching/previewed/touched) 레벨 코인의 OI 를 oi_history 에 주기 적재.
    60분 게이트 — 2분 핫패스에서 회차당 호출되지만 실제 적재는 시간당 1회.

    OI 급증 알림 (2026-08-08 사용자 결정): 같은 시간당 사이클에서 직전
    스냅샷 대비 변화율을 계산해 임계 초과 시 별도 발송 — 터치와 무관한
    독립 이벤트. cfg_get/prices 미전달(구 호출부·테스트)이면 급증 검사만
    건너뛰고 적재는 그대로 수행(하위 호환)."""
    cfg_get = cfg_get or settings.get
    last = db.get_meta(conn, _META_LAST_OI_SNAP)
    if last is not None:
        try:
            if now - float(last) < _OI_SNAP_INTERVAL_SEC:
                return
        except (ValueError, TypeError):
            pass
    coins = [r["coin_symbol"] for r in conn.execute(
        "SELECT DISTINCT coin_symbol FROM levels "
        "WHERE status IN ('watching','previewed','touched')").fetchall()]
    if not coins:
        db.set_meta(conn, _META_LAST_OI_SNAP, str(now))
        conn.commit()
        return
    # 맵 자체 실패(None) 시 게이트를 갱신하지 않아 다음 회차(2분 뒤) 재시도 —
    # 시간당 1회 원칙보다 적재 연속성 우선. 미상장 코인만 있는 경우(rows 빈)는
    # 정상 처리로 보고 게이트를 갱신한다.
    cg_map = binance._coingecko_binance_funding_map(cfg_get("http_timeout_sec"))
    if cg_map is None:
        return
    spike_pct = cfg_get("oi_spike_pct") or 15.0
    # 절대 규모 하한 (2026-08-21 사용자 결정): 소형 OI 는 ±10%대 시간당 출렁임이
    # 일상 노이즈 — % 게이트만으론 VVV/POL($14~16M)류가 계속 발동해 이중 게이트.
    spike_min_oi = cfg_get("oi_spike_min_oi_usd") or 0
    cooldown_sec = (cfg_get("oi_spike_cooldown_hours") or 6.0) * 3600
    spike_on = cfg_get("oi_spike_enabled") and prices is not None
    rows = []
    for c in coins:
        oi = (cg_map.get(f"{c.upper()}USDT") or {}).get("oi")
        if not oi:
            continue
        rows.append((c, oi))
        if not spike_on:
            continue
        # 직전 스냅샷은 이번 회차 INSERT **전**에 조회해야 자기 자신과 비교하지
        # 않는다 (record_oi_snapshots 는 rows 를 이 루프 뒤 일괄 삽입).
        try:
            prev = db.get_prev_oi_snapshot(conn, c, now)
            if not prev:
                continue  # 첫 스냅샷 — 비교 기준 없음, 급증 판정 보류
            pct = (oi - prev) / prev * 100
            if abs(pct) < spike_pct:
                continue
            if oi < spike_min_oi:
                continue  # 소형 OI 노이즈 — 절대 규모 하한 미달
            last_alert = db.get_oi_spike_last_alert(conn, c)
            if last_alert is not None and now - last_alert < cooldown_sec:
                continue
            cur_krw = prices.get(f"KRW-{c}")
            _oi_urls = [r["post_url"] for r in conn.execute(
                "SELECT DISTINCT post_url FROM levels "
                "WHERE coin_symbol=? AND post_url IS NOT NULL AND status='watching'",
                (c,)).fetchall()]
            _chg24 = (upbit.fetch_change_rate(f"KRW-{c}", cfg_get("http_timeout_sec"))
                      if cur_krw else None)
            text = telegram.render_oi_spike_alert(c, prev, oi, pct, cur_krw,
                                                  post_urls=sorted(_oi_urls),
                                                  change_rate_24h=_chg24)
            if telegram.send(text, urgency="low"):
                db.record_oi_spike_alert(conn, c, now)
                # 즉시 커밋 (2026-08-08 재검토): 이 함수의 유일한 커밋은 루프
                # 끝(record_oi_snapshots 이후)이라, 발송 성공 뒤 다음 코인
                # 처리 중 또는 record_oi_snapshots/set_meta 에서 예외가 나면
                # 이미 보낸 알림의 쿨다운 기록이 롤백돼 다음 회차에 같은 급증을
                # 중복 발송할 수 있었다. 발송=기록의 사실 자체는 즉시 확정.
                conn.commit()
        except Exception as e:  # noqa: BLE001 - 급증 알림 실패가 스냅샷 적재를 막으면 안 됨
            logger.warning("[체크] %s OI 급증 판정 실패(무시): %s", c, e)
    if rows:
        db.record_oi_snapshots(conn, rows, now)
    db.set_meta(conn, _META_LAST_OI_SNAP, str(now))
    conn.commit()


def _check_volume_spikes(conn, now: float, cfg_get, prices=None) -> None:
    """감시 목록(volume_watch)에서 거래량 급증 티커 찾아 알림 발송.

    설계 원칙(Feature 4, 2026-07-29 / 판정 지표 교체 2026-07-31):
    - 조건: 최근 1시간 거래대금 > 직전 20시간(완결 60분봉) 평균 × volume_spike_multiplier
      **그리고** 최근 1시간 거래대금 >= volume_spike_min_krw_60m (저유동 새벽 위양성 가드).
      (구 기준 "24h 누적 > 7일 일평균 × 3" 은 급증을 반나절 늦게 반영해 교체 —
      근거는 config/settings.py 의 volume_spike_* 주석 참고)
    - 감시 제외 밴드(2026-07-31): 현재가가 [band_low_krw, band_high_krw] 를 벗어나면
      감시 즉시 종료(행 삭제) — 셋업을 떠난 가격대의 급증은 소음. 밴드 체크를
      거래량 API 콜보다 먼저 해 캔들 예산을 절약한다. prices 에 현재가가 없으면
      (해당 티커 레벨 전부 종결 등) 보수적으로 감시를 유지하고, 구세대 행
      (밴드 NULL)은 밴드 체크 미적용 — 시간 만료(watch_hours)만 따른다.
    - meta→commit→send 패턴 (price_check 전역 원칙 — 다른 경보와 동일)
    - 발송 실패해도 mark_volume_alerted 는 유지(중복 발송 방지 우선)
    - API 실패(네트워크, 상폐 등)는 조용히 넘김 — 핫패스 생존 최우선"""
    max_age_sec = cfg_get("volume_spike_watch_hours") * 3600
    multiplier = cfg_get("volume_spike_multiplier")
    min_krw_60m = cfg_get("volume_spike_min_krw_60m")
    timeout = cfg_get("http_timeout_sec")
    prices = prices or {}
    watched = db.get_volume_watch_active(conn, now, max_age_sec)
    for row in watched:
        ticker = row["ticker"]
        coin = row["coin_symbol"]
        # ① 밴드 이탈 판정 먼저 (API 콜 절약) — 이탈이면 감시 종료 후 다음 티커
        cur = prices.get(ticker)
        band_low = row.get("band_low_krw")
        band_high = row.get("band_high_krw")
        if cur is None and (band_low is not None or band_high is not None):
            # 밴드가 있는데 이번 회차 시세가 없으면 판정 자체를 유예 — 밴드가
            # 무력화된 채 급증 알림이 나가는 걸 막는다(2026-07-31 감사 minor).
            # 구세대 NULL 밴드 행은 여기 안 걸리고 종전대로 시간 만료만 따른다.
            continue
        if cur and ((band_low is not None and cur < band_low)
                    or (band_high is not None and cur > band_high)):
            db.remove_volume_watch(conn, ticker)
            conn.commit()
            logger.info("[거래량감시] %s 밴드 이탈(현재 %.0f원, 밴드 %s~%s) - 감시 종료",
                        ticker, cur,
                        f"{band_low:.0f}" if band_low is not None else "-",
                        f"{band_high:.0f}" if band_high is not None else "-")
            continue
        # ② RVOL 판정
        try:
            vol = upbit.fetch_rvol_1h(ticker, timeout)
        except Exception as e:  # noqa: BLE001 - 회차 생존 최우선
            logger.warning("[거래량감시] %s 조회 실패(무시): %s", ticker, e)
            continue
        if not vol or vol["avg_20h"] <= 0:
            continue
        if vol["last_60m"] < min_krw_60m:
            continue  # 절대금액 바닥 미달 — "평균이 작아서 난 배수" 위양성 차단
        ratio = vol["last_60m"] / vol["avg_20h"]
        if ratio < multiplier:
            continue
        current_bil = vol["last_60m"] / 1e8
        avg_bil = vol["avg_20h"] / 1e8
        # CAS 게이팅 (2026-08-03 감사): 동시 사이클 두 개가 같은 티커를 잡으면
        # 예전엔 둘 다 발송했다. mark_volume_alerted 가 alerted=0 조건으로 CAS 를
        # 걸어 False (=다른 사이클이 이미 표시) 면 발송 자체를 건너뛴다.
        if not db.mark_volume_alerted(conn, ticker, now):
            conn.commit()
            continue
        conn.commit()
        # 다음 TP 선정 (2026-07-31 2차): 알림 시점 현재가 바로 위의 TP 를 (k/N단계)
        # 로 표시 — 사다리 중간 급증에서 "다음 목표까지 얼마"를 바로 보여준다.
        # tps_krw 스냅샷이 없는 과도기 행은 TP1 정적 폴백. 현재가 미보유(레거시
        # NULL 밴드 행)면 첫 TP 기준. 전부 실패하면 행 생략 — 표시 실패가 발송을
        # 막으면 안 된다.
        _next_tp = _next_idx = _n_total = None
        _tps_raw = row.get("tps_krw")
        if _tps_raw:
            try:
                _tp_list = [t for t in json.loads(_tps_raw)
                            if isinstance(t, (int, float))]
                _n_total = len(_tp_list) or None
                _ref = cur if cur is not None else 0
                for _i, _t in enumerate(_tp_list):
                    if _t > _ref:
                        _next_tp, _next_idx = _t, _i + 1
                        break
            except (ValueError, TypeError):
                pass
        elif row.get("tp1_krw"):
            _next_tp, _next_idx = row["tp1_krw"], 1
            _n_total = row.get("tp_count") or 1
        _chg = upbit.fetch_change_rate(ticker, timeout)
        text = telegram.render_volume_spike_alert(coin, ratio, current_bil, avg_bil,
                                                  next_tp_krw=_next_tp,
                                                  tp_idx=_next_idx,
                                                  tp_count=_n_total,
                                                  post_urls=db.json_str_list(row.get("post_urls")),
                                                  cur_price_krw=cur,
                                                  change_rate_24h=_chg)
        # 거래량/OI 급증은 등급 무관 독립 알림 클래스 — 유음 고정은 의도(Fix8 검토).
        if telegram.send(text, urgency="high"):
            logger.info("[거래량급증] %s %.1fx 급증 알림 발송 (최근1h %.1f억, 20h평균 %.1f억)",
                        ticker, ratio, current_bil, avg_bil)
        else:
            logger.warning("[거래량급증] %s 알림 발송 실패 (DB 기록은 완료)", ticker)
    db.prune_volume_watch(conn, now, max_age_sec)
    conn.commit()
