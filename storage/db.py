"""
레벨 상태 DB (SQLite).

한 "레벨" = TradingView 아이디어 글 하나에서 뽑은 (코인 + 엔트리가) 조합.
상태 머신: watching → previewed(엔트리 ±밴드 접근) → touched(엔트리 하향 터치) / expired(7일 경과)

가격 비교의 기준 통화: entry/sl/tp 는 TradingView(USDT 페어) 기준이라 USD 스케일로 저장하고,
KRW 환산은 가격체크 시점의 실시간 USDT/KRW 로 그때그때 계산한다(환율 변동 반영).

값(비밀) 없음 — 이 DB 는 공개 아티팩트로 올라가도 되는 시세/공개글 데이터만 담는다.
"""

import hashlib
import json
import os
import logging
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger("alert.db")

_KST = timezone(timedelta(hours=9))

SCHEMA = """
CREATE TABLE IF NOT EXISTS levels (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_key        TEXT UNIQUE NOT NULL,   -- 중복 방지 해시
    coin_symbol       TEXT NOT NULL,          -- LINK
    ticker            TEXT NOT NULL,          -- KRW-LINK
    direction         TEXT NOT NULL,          -- long / short
    entry_usd         REAL,
    sl_usd            REAL,
    tp_usd            REAL,
    rr                REAL,                    -- 보상/위험비 (계산 가능 시)
    grade             TEXT,                    -- S/A/B/C/D
    score             REAL,
    author            TEXT,
    author_followers  INTEGER,
    author_hit_rate   REAL,                    -- 워쳐 DB 적중률 (0~1), 없으면 NULL
    author_hit_count  INTEGER,                 -- 표본 수
    author_whitelisted INTEGER DEFAULT 0,      -- 워쳐 화이트리스트 여부 (0/1)
    mcap_rank         INTEGER,                 -- 시총 순위 (수집 시점)
    mcap_tier_icon    TEXT,                    -- 💎🥇🥈🥉
    post_url          TEXT,
    post_age_minutes  REAL,                    -- 수집 시점의 글 나이
    status            TEXT NOT NULL DEFAULT 'watching',
    collected_at      REAL NOT NULL,
    previewed_at      REAL,
    touched_at        REAL,
    expired_at        REAL
);
CREATE INDEX IF NOT EXISTS idx_levels_status ON levels(status);
CREATE INDEX IF NOT EXISTS idx_levels_coin   ON levels(coin_symbol);
CREATE INDEX IF NOT EXISTS idx_levels_author ON levels(author);

-- 알림 발송 로그 (코인당 하루 상한 계산 + 중복 방지용)
-- sent (2026-09-13 A안): 실제 텔레그램 발송 여부. 1=발송됨(기존 행 전부),
-- 0=기록만(스위치 OFF 로 발송 생략 — tp_alert_send_enabled/news_alert_send_enabled).
-- 상한 카운트·중복 방어·게이트 판정은 종전대로 sent 를 보지 않는다(기록 = 사건
-- 발생). 발송량 실측만 이 컬럼으로 분리한다.
CREATE TABLE IF NOT EXISTS alerts_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    coin_symbol  TEXT NOT NULL,
    kind         TEXT NOT NULL,      -- preview / touch / tpN / news
    level_ids    TEXT,               -- 병합 시 여러 id (콤마구분)
    sent_at      REAL NOT NULL,
    day_kst      TEXT NOT NULL,      -- YYYY-MM-DD (KST) — 일일 카운트 키
    sent         INTEGER DEFAULT 1   -- 1=실제 발송, 0=기록만(발송 스위치 OFF)
);
CREATE INDEX IF NOT EXISTS idx_alerts_day ON alerts_log(coin_symbol, day_kst);

-- 잡 간 공유 상태 (예: 가격체크의 last_check_at) — 아티팩트로 DB 와 함께 이동
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- 거래량 급증 알림 감시 목록 (Feature 4, 2026-07-29).
-- 진입가 터치 알림 발송 후 자동 등록, 급증 판정(2026-07-31~: 최근 1h 거래대금 >
-- 직전 20h 완결 60분봉 평균 × multiplier) 시 별도 알림 발송.
-- band_*_krw (2026-07-31): 감시 제외 밴드 [진입가 -10%, 마지막 유효 TP(없으면
-- +10%)] — 터치 시점 환율로 KRW 고정. 현재가가 밴드를 이탈하면 감시를 즉시
-- 종료한다(급증이 나도 이미 셋업을 떠난 가격대라 무의미). 상단은 처음엔 TP1
-- 이었으나 2026-07-31 2차에서 마지막 TP 로 교체 — 백테스트(에피소드 57건)에서
-- 짧은 TP1 셋업의 25%가 1시간 내 조기종료돼 사다리 구간이 사각지대였다.
-- 구세대 행(NULL)은 밴드 체크를 적용하지 않고 시간 만료(watch_hours)만 따른다.
-- tp1_krw/tp_count (2026-07-31 사용자 요청): 급증 알림 TP 행 표시용 스냅샷.
-- tps_krw (2026-07-31 2차): 전체 유효 TP 목록(KRW, JSON 오름차순) — 알림 시점
-- 현재가 바로 위의 "다음 TP (k/N단계)"를 동적으로 고른다. tps_krw 가 있으면
-- tp1_krw/tp_count 는 과도기 행 폴백 표시용. 유효 TP 없는 셋업은 전부 NULL
-- = 알림에서 행 생략.
CREATE TABLE IF NOT EXISTS volume_watch (
    ticker       TEXT PRIMARY KEY,
    coin_symbol  TEXT NOT NULL,
    added_at     REAL NOT NULL,
    alerted      INTEGER DEFAULT 0,
    alerted_at   REAL,
    band_low_krw  REAL,
    band_high_krw REAL,
    tp1_krw      REAL,
    tp_count     INTEGER,
    tps_krw      TEXT,
    post_urls    TEXT  -- 2026-08-08: 급증 알림 출처 링크용, JSON 문자열 리스트
);

-- 관찰 집계 (스프린트5 "알림량 관찰기" — 조용히 누적만, 발송 없음).
-- 신규 수집 건수(levels.collected_at)와 발송 건수(alerts_log)는 이미 원본이 있어
-- 여기 중복 저장하지 않고 조회 시점에 집계한다(get_observation_report). 여기엔
-- 다른 곳엔 없는 값 — 필터 억제 전 '원(raw) 이벤트'와 억제 사유별 건수만 쌓는다.
-- 보존기간 60일(prune_daily_stats) — 하루 1행이라 자연히 가벼움.
-- 작성자 주간 지표 스냅샷 (2026-07-26 사용자 결정 — 역신호 태깅의 선행 인프라).
-- 역신호 판정 규칙은 "n_eff>=5 이면서 E_LB<0 이 2주 연속"인데, 지금은 매 시점의
-- 값만 계산할 수 있고 '지난주에 어땠는지'를 알 방법이 없어 연속 판정이 불가능했다.
-- 여기 주 1회 찍어두면 나중에 판정 로직만 얹으면 된다.
-- **저장 전용** — 이 테이블은 알림·필터·등급 어디에도 영향을 주지 않는다(관찰기 안전).
CREATE TABLE IF NOT EXISTS author_snapshots (
    week_kst   TEXT NOT NULL,        -- ISO 주차 (YYYY-Www, KST 기준)
    author     TEXT NOT NULL,
    e_lb       REAL,                 -- R 트랙 보수적 기대값 (표본 없으면 NULL)
    neff_r     REAL,                 -- R 트랙 유효표본 (게이트 판정용)
    p_hat      REAL,                 -- 베이지안 수축 승률
    neff_win   REAL,                 -- 승률축 유효표본
    wins       INTEGER,              -- 원시 승 (해석 보조)
    losses     INTEGER,
    taken_at   REAL NOT NULL,
    PRIMARY KEY (week_kst, author)
);
CREATE INDEX IF NOT EXISTS idx_snap_author ON author_snapshots(author, week_kst);

CREATE TABLE IF NOT EXISTS daily_stats (
    day_kst              TEXT PRIMARY KEY,          -- YYYY-MM-DD (KST)
    touches_total        INTEGER NOT NULL DEFAULT 0, -- 필터 무관 전체 터치 발생(클러스터 단위)
    previews_total       INTEGER NOT NULL DEFAULT 0, -- 필터 무관 전체 예고 발생
    suppressed_grade     INTEGER NOT NULL DEFAULT 0, -- 등급 미달로 억제
    suppressed_cap       INTEGER NOT NULL DEFAULT 0, -- 코인당 일일 상한으로 억제
    suppressed_dup       INTEGER NOT NULL DEFAULT 0, -- 재발송 차단 건수(2026-07-28~)
        -- ⚠️ 의미가 두 번 바뀐 컬럼이라 날짜로 갈라 읽어야 한다:
        --   ~2026-07-26: '밴드 체류 회차'를 억제로 잘못 세던 자리(MAJOR-1). 값 무의미.
        --   2026-07-26~27: 미사용(0 고정).
        --   2026-07-28~: 회차 경합에 의한 재발송을 alerts_log 로 막은 건수.
        -- 새 컬럼을 파지 않고 이 자리를 쓰는 이유 - 의미가 '중복 억제'로 정확히
        -- 일치하고 이미 휴면이라, 스키마 이관 없이 관측을 되살릴 수 있다.
    preview_dwell        INTEGER NOT NULL DEFAULT 0, -- 예고 밴드 체류 회차(억제 아님)
    suppressed_send_fail INTEGER NOT NULL DEFAULT 0, -- 필터는 통과했으나 텔레그램 발송 실패
    -- suppressed_grade 의 부분집합(중복 카운트 아님!) — 2026-07-26 목표거리 감점 도입
    -- 효과를 분리 측정하려는 사용자 결정. "등급 미달로 억제된 건" 중에서 "그 감점만
    -- 되돌리면 alert_min_grade 를 통과했을 건"만 별도 표시한다. suppressed_grade 는
    -- 이 값을 포함한 채로 그대로 유지(둘 다 봐야 "감점 때문에 억제 vs 원래도 미달"이
    -- 갈린다).
    suppressed_grade_tp_penalty_only INTEGER NOT NULL DEFAULT 0,
    -- 스윙 미달 TP 억제 (2026-07-29 B안) — last TP 기준 2% 미만 신호
    -- (07-30 5%→2% 조정, i-9 주석 정정). 목록은 _volume_band_tps 단일 출처(m-3),
    -- 형제 승계로 클러스터 전체가 미달일 때만 집계(m-4).
    suppressed_tp_too_close  INTEGER NOT NULL DEFAULT 0,
    -- 동시터치(같은 1분봉 TP·SL 동시 도달) 재검사 결과 — 판정 신뢰도 지표.
    -- magnified   : 체결내역으로 실제 순서를 복원해 hit/miss 확정
    -- unresolved  : 체결내역을 봤는데도 순서를 못 가려 보수적 miss+ambiguous 유지
    -- skipped     : 예산 소진·기능 OFF·구간 길이 초과로 체결내역을 아예 못 봄(2026-07-26
    --               감사 minor 분리). 결과는 unresolved 와 똑같은 보수적 miss+ambiguous
    --               지만 성격이 다르다 — unresolved 는 '데이터로도 못 가르는 한계',
    --               skipped 은 '설정만 바꾸면 줄어드는 운영 이슈'라 한 칸에 합쳐 세면
    --               신뢰도 지표로 쓸 수 없다.
    -- 셋의 합 = 그 날 발생한 동시터치 전체 건수. 모두 드물게만 증가한다.
    ambiguous_magnified   INTEGER NOT NULL DEFAULT 0,
    ambiguous_unresolved  INTEGER NOT NULL DEFAULT 0,
    ambiguous_skipped     INTEGER NOT NULL DEFAULT 0,
    -- TP 단계 알림이 본알림 무발송 게이트(M-2, 2026-08-01)로 차단된 건수.
    -- suppressed_* 와 달리 _judge_outcomes 에서 누적 (가격체크 루프 외부).
    suppressed_tp_gate   INTEGER NOT NULL DEFAULT 0,
    suppressed_timeframe INTEGER NOT NULL DEFAULT 0,
    -- 글로벌 일일 상한(alert_max_global_per_day)으로 차단된 건수 (2026-08-07~).
    -- suppressed_cap(코인당 상한)과 별개 — 코인별이 아니라 전체 합산 상한.
    suppressed_global_cap INTEGER NOT NULL DEFAULT 0,
    -- 토큰 언락 경고가 터치 알림에 표시된 건수 (2026-08-14~).
    -- 억제가 아니라 "경고 표시 건수" — 발송은 정상적으로 됨.
    token_unlock_warned  INTEGER NOT NULL DEFAULT 0,
    -- 감시 단계 진입가 sanity 로 만료된 레벨 수 (2026-09-13 B1~).
    -- 억제가 아니라 '끊어낸 행 수' — 값이 계속 0 이 아니면 수집 단계 sanity 폴백이
    -- 못 막고 새는 경로가 아직 있다는 뜻이라 운영 신호로 읽는다.
    expired_entry_insane INTEGER NOT NULL DEFAULT 0,
    updated_at           REAL
);

-- OI(미결제약정) 스냅샷 (2026-08-07 수급 판정) — CoinGecko(Binance) 현재값만
-- 제공되므로 24h 변화율은 자체 적재로 계산한다. 활성 레벨 코인만, 시간 게이트
-- (META_LAST_OI_SNAP)로 회차당이 아니라 주기 적재. 48h 넘은 행은 프룬.
CREATE TABLE IF NOT EXISTS oi_history (
    coin_symbol TEXT NOT NULL,
    oi_usd      REAL NOT NULL,
    ts          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oi_history ON oi_history (coin_symbol, ts);
-- 프룬 쿼리(DELETE WHERE ts < ?)는 coin_symbol 선행 복합 인덱스를 못 쓴다
-- (2026-08-08 재검토) — record_oi_snapshots 호출마다 전체 스캔이 되지 않게
-- ts 단독 인덱스를 별도로 둔다. 조회(get_oi_baseline)는 위 복합 인덱스 그대로 사용.
CREATE INDEX IF NOT EXISTS idx_oi_history_ts ON oi_history (ts);

-- OI 급증 알림 쿨다운 상태 (2026-08-08) — 코인당 마지막 발동 시각 1행.
-- volume_watch 처럼 이벤트별 등록이 아니라 코인당 상시 1행(재발동마다 UPDATE).
CREATE TABLE IF NOT EXISTS oi_spike_state (
    coin_symbol   TEXT PRIMARY KEY,
    last_alert_at REAL NOT NULL
);

-- 알림 반응 피드백 (2026-08-15 시험 운용) — 터치 본알림의 👍/👎 인라인 버튼
-- 콜백을 notify/feedback_poll.py 가 getUpdates 폴링으로 수거해 여기 쌓는다.
-- **내부 축적 전용** — 알림·필터·등급 어디에도 영향 없음. ref = callback_data 에
-- 실린 대표 레벨 id 참조. 같은 (ref, 유저) 재투표는 UPDATE(마지막 의견이 남는다).
-- 뉴스 브리핑 대기열 (2026-09-13 A안) — news_alert_send_enabled=False 일 때
-- 실시간 발송 대신 여기 쌓았다가 다음 날 아침 브리핑 "📰 어제의 뉴스" 블록으로
-- 요약 전달한다. 상한·쿨다운·필터·요약·번역은 전부 종전대로 수행한 '발송 직전'
-- 상태의 결과물이 들어온다(= 큐에 들어온 건 전부 종전이라면 발송됐을 건).
-- consumed: 브리핑에 실려 나간 행은 1. 7일 지난 행은 prune_news_digest_queue.
CREATE TABLE IF NOT EXISTS news_digest_queue (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol     TEXT NOT NULL,
    channel    TEXT NOT NULL,
    summary    TEXT,
    url        TEXT,
    created_at REAL NOT NULL,
    day_kst    TEXT NOT NULL,      -- YYYY-MM-DD (KST) — 브리핑 조회 키
    consumed   INTEGER DEFAULT 0,
    summary_en TEXT,               -- 2026-09-27 뉴스 v2: 번역 전 영문 원문(구조 추출용)
    posted_at  REAL                -- 2026-09-27 뉴스 v2: 채널 게시 시각(신선도 랭킹)
);
CREATE INDEX IF NOT EXISTS idx_news_queue_day
    ON news_digest_queue(day_kst, consumed);

-- 터치 알림에 붙인 무음 답글 기록 (2027-01-01) — 메시지당 종류별 1회만 보내기 위한 장부.
CREATE TABLE IF NOT EXISTS followup_log (
    message_id INTEGER NOT NULL,
    kind       TEXT NOT NULL,      -- tp1·tp2… | stall | entry2
    sent_at    REAL NOT NULL,
    PRIMARY KEY (message_id, kind)
);

CREATE TABLE IF NOT EXISTS alert_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT NOT NULL,            -- callback_data 의 레벨 id 참조
    vote TEXT NOT NULL,           -- 'up' | 'down'
    tg_user_id TEXT,              -- 누른 사람 (중복 방지 키)
    created_at REAL NOT NULL,
    UNIQUE(ref, tg_user_id)       -- 알림당 유저당 1표 — 재투표는 갱신
);
"""


def make_signal_key(coin_symbol: str, entry_usd, author: str, post_url: str,
                    source: str = "tradingview") -> str:
    """같은 글의 같은 엔트리를 한 레벨로 식별. 엔트리는 소수 6자리로 라운딩해
    부동소수 미세차로 중복 생성되는 걸 막는다.

    source (2026-07-27 카드 #14): 입력원이 둘 이상이 되면서 서로 다른 소스의 글이
    같은 키로 뭉개지지 않도록 접두사를 넣는다. 기본값 'tradingview' 는 **접두사를
    붙이지 않는다** — 이미 DB 에 쌓인 수천 건의 키가 그대로 유지돼야 하기 때문이다
    (접두사를 무조건 붙이면 기존 레벨 전부가 '신규'로 재삽입돼 중복 알림이 터진다)."""
    entry_str = f"{float(entry_usd):.6f}" if entry_usd is not None else "none"
    raw = f"{coin_symbol}|{entry_str}|{author or ''}|{post_url or ''}"
    if source and source != "tradingview":
        raw = f"{source}|{raw}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@contextmanager
def connect(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    # 수집 중 감시(2027-01-01): 수집과 가격체크가 동시에 돌 때만 환경변수로 대기를 늘린다.
    try:
        _busy = max(1000, int(os.getenv("IZRUA_DB_BUSY_MS") or 5000))
    except ValueError:
        _busy = 5000
    conn.execute(f"PRAGMA busy_timeout={_busy}")
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


# 적중 DB 확장 컬럼 (2026-07-23 ACCURACY_DB_PLAN 확정) — 기존 DB 무중단 마이그레이션용
_OUTCOME_COLUMNS = {
    "outcome": "TEXT",            # hit | miss | timeboxed_win | timeboxed_loss
    "resolved_at": "REAL",
    "resolve_price_krw": "REAL",
    "best_tp_hit": "INTEGER",     # 도달한 최고 TP 차수 (v1은 1만 사용)
    "r_multiple": "REAL",         # (청산-진입)/(진입-SL), [-1,+5] 클리핑, SL 없으면 NULL
    "ambiguous": "INTEGER DEFAULT 0",   # 같은 구간 TP·SL 동시 터치(보수적 miss 처리됨)
    "judgment_mode": "TEXT",      # tp_sl | tp_only | timeboxed
    "ret_24h": "REAL",            # 터치 후 24h 수익률(%) — 최초 도과 시 1회 기록
    "ret_72h": "REAL",
    "touch_price_krw": "REAL",    # 터치 시점 기준가 (지정가 체결 모델: 그 레벨의 entry_krw)
    "touch_usdt_krw": "REAL",     # 터치 시점 USDT/KRW — 장기 판정창의 환율 드리프트 보정용
    # 판정 창(시간). 작성자 타임프레임 기반 — extractor.judgment_window_hours (2026-07-23 B안)
    "judgment_window_hours": "REAL",
    # 글 원문(제목+본문). 파서 개선 시 재수집 없이 재파싱해 오염값 자동 치유
    # (2026-07-23 SEI/SOL 서수오인 재발 후 추가 — reparse_all 참고)
    "raw_text": "TEXT",
    # 만료 사유 (2026-07-26 카드 #5). 기존 시간경과 만료는 NULL 로 남고, 거래소
    # 리스크 공지 등 외부 사유로 앞당겨 만료된 건만 값이 찬다 - 사후에 "왜 사라졌나"
    # 를 구분할 수 있어야 만료 통계가 오염되지 않는다.
    "expired_reason": "TEXT",
    # 터치 시점 호가 매수/매도 압력 = total_bid_size / total_ask_size (2026-07-26 카드 #19).
    # >1 이면 매수 잔량 우위. **순수 로깅 컬럼** - 알림·필터·등급 어디에도 쓰이지
    # 않는다. 나중에 outcome 과의 상관을 사후 분석하기 위한 원천 데이터.
    "touch_bid_ask_ratio": "REAL",
    # 터치 알림에 표시된 판정 2종 (2026-08-07 자가검증) — "라벨|근거" 형식
    # (예: "우호|숏 몰림", "주의|과열·일74·주66"). touch_bid_ask_ratio 와 동일한
    # **순수 로깅 컬럼** — 알림·필터·등급 무관, 주간 리포트의 판정별 실측
    # 수익률(ret_24h/72h) 검증에만 쓴다. 발송 성공 건에만 기록(표시=기록 일치).
    "touch_supply_verdict": "TEXT",
    "touch_position_verdict": "TEXT",
    # 터치 시점 200일선 상(1)/하(0) (2026-08-08 MA 확장) — 동일한 내부 전용
    # 로깅. 강세/약세 국면별 알림 실측 승률 검증용 원천 데이터.
    "touch_ma200_above": "INTEGER",
    # 터치 시점 CVD 비율 (2026-08-11) — 최근 4h Binance taker 매수-매도 불균형,
    # [-1, +1] 정규화. 동일한 내부 전용 로깅 — 알림·필터·등급 무관, 공격 매수/
    # 매도 우위 국면별 outcome 상관 사후 분석용 원천 데이터.
    "touch_cvd_ratio": "REAL",
    # 터치 시점 펀딩비(%) (2026-08-13) — 내부 전용 로깅. 수급 판정의 원천값을
    # 개별 저장해 "펀딩비 구간별 적중률" 사후 분석 가능.
    "touch_funding_rate": "REAL",
    # 터치 시점 OI 24h 변화율(%) (2026-08-13) — 내부 전용 로깅. OI 급증/감소
    # 시 터치 성과 차이를 사후 분석하기 위한 원천 데이터.
    "touch_oi_pct": "REAL",
    # 터치 시점 전체 계정 롱 비율 (2026-08-13) — Binance globalLongShortAccountRatio.
    # 0~1 (예: 0.64 = 64% 롱). 군중 포지션 쏠림 → 역행 시그널 사후 분석용.
    "touch_long_short_ratio": "REAL",
    # 터치 시점 상위 트레이더 롱 비율 (2026-08-13) — topLongShortPositionRatio.
    # 스마트 머니 vs 일반 계정 괴리 분석용.
    "touch_top_trader_ratio": "REAL",
    # 터치 시점 선물 테이커 매수/매도 비율 (2026-08-13) — takerlongshortRatio.
    # >1 매수 우위, <1 매도 우위. 스팟 CVD와 대비되는 선물 측 공격성.
    "touch_taker_buy_sell_ratio": "REAL",
    # 터치 시점 스테이블코인 총 시총(십억 달러) (2026-08-13) — DeFiLlama.
    # 시장 대기 자금 규모 추세 사후 분석용.
    "touch_stablecoin_mcap_b": "REAL",
    # 다구간 수익률 스냅샷 (2026-08-14) — 기존 24h/72h에 4h/12h 추가.
    # 초기 반응(4h)과 중기 추세(12h) 포착. 1h는 2분 폴링 대비 오차 과대로 제외.
    "ret_4h": "REAL",
    "ret_12h": "REAL",
    # 터치 시점 MTF 정렬 점수 (2026-08-14) — derive_mtf_alignment 결과.
    # -2(완전 약세)~+2(완전 강세). 내부 전용 로깅 — 멀티타임프레임 일치도별
    # outcome 상관 사후 분석용 원천 데이터.
    "touch_mtf_score": "INTEGER",
    # 터치 시점 토큰 언락 경고 비율(%) (2026-08-14) — DeFiLlama.
    # 7일 내 5%+ 유통량 언락 예정 시 해당 비율. 내부 전용 로깅 —
    # 대량 언락 시기의 알림 성과 사후 분석용 원천 데이터.
    "touch_token_unlock_pct": "REAL",
    # ── 터치 시점 기록 4종 (2026-08-15 Tier1 스프린트 — research_2026-08-15_
    # sharpening_synthesis.md). 전부 **기록 전용**(알림·필터·등급·판정 무관),
    # 발송·억제 무관 모든 실터치에 record_touch_snapshot 이 기록, 최초 기록
    # 우선(IS NULL 가드 — touch_mtf_score 관례).
    # 터치 시점 재채점 등급/점수 — 필터(min_grade)가 그 순간 실제로 본 값의 영구
    # 보존. grade/score 원본 컬럼은 이후 재수집·재채점으로 계속 변해서, "터치
    # 순간의 등급"은 여기에만 남는다(억제 사유 사후 분석의 원천).
    "touch_grade": "TEXT",
    "touch_score": "INTEGER",
    # 터치 품질 — 관통 깊이(%: (트리거-저가)/트리거×100, 클러스터 상단 엔트리
    # 기준)와 터치 캔들의 종가 이탈 여부(1=종가도 트리거 이하). 꼬리 스침 vs
    # 종가 안착 구분의 원천 데이터. 캔들 없이 현재가 단독으로 감지된 터치는
    # 둘 다 NULL, 구 4-튜플 캔들(종가 없음)이면 closed_below 만 NULL.
    "touch_penetration_pct": "REAL",
    "touch_closed_below": "INTEGER",
    # 터치 시점 TP 동결 (안티게이밍) — 각 레벨 자신의 tp_usd 를 터치 순간 스냅샷.
    # 사후 재파싱 값과 비교하면 작성자의 목표가 소급 수정(골대 이동)이 드러난다.
    "touch_tp_usd": "REAL",
    # touch_grade 를 찍은 산식 버전 (2026-08-16 리뷰 Fix5) — grade_ver(수집 시점
    # 버전)와 별개로, 터치 시점 재채점(regrade_current)이 어느 산식으로 돌았는지.
    # v4 로 수집된 행이 v5 배포 후 터치되면 touch_grade 는 v5 값이 되는데, 이
    # 도장 없이는 v4 터치 표본과 섞여 캘리브레이션 축이 오염된다. 소급 조임
    # 자체는 의도된 재채점 의미론(v4 롤아웃 때와 동일 — 사용자 결정 D4 는 저장
    # score 소급 금지이지 터치 재채점 금지가 아니다)이며, 이 컬럼은 그 구분자다.
    "touch_grade_ver": "TEXT",
    # ── 터치 시점 기록 4종 2차 (2026-08-16 Tier2 스프린트 — 동 리서치 문서
    # 항목 7·8·10). 전부 **기록 전용**, record_touch_snapshot 경유(발송·억제
    # 무관 모든 실터치), 최초 기록 우선(IS NULL 가드) — 위 Tier1 4종과 동일 관례.
    # ATR20%(일봉 Wilder, 마지막 종가 대비 %) — vol-스케일 병행 라벨
    # (MFE >= k×ATR20, k=1·2)의 분모. 코인별 TP 난이도 편차를 제거한 라벨을
    # 나중에 만들 원천 데이터. 발송 경로(fetch_position_data 일봉 공유)에서만
    # 값이 있고 억제 터치는 NULL(추가 API 콜 0 원칙).
    "touch_atr_pct": "REAL",
    # BTC 레짐 도장 "above"|"below" — BTC vs 200일선 + 3일 히스테리시스
    # (monitor/macro.get_btc_regime, 시간당 BTC 일봉 1콜 상한). 레짐별 표본
    # n≈100 도달 후 게이팅 검토용 — 지금은 도장만.
    "touch_btc_regime": "TEXT",
    # DVOL(Deribit 30일 내재변동성 지수) 레벨 — 고/저변동 국면별 성과 분리용.
    # 발송 경로에서 이미 로드된 옵션 컨텍스트만 재사용 — 억제 터치는 NULL.
    "touch_dvol": "REAL",
    # 시장 국면 스냅샷 (2026-08-17 F3, #5 히트맵 축) — 터치 시점 ADX(14)/BB
    # Width 백분위(20/120). fetch_position_data 일봉 공유 → 추가 API 콜 0.
    # 발송 경로만 값이 있고 억제 터치는 NULL(다른 touch_* 스냅과 동일 관례).
    # #5 등급×장세 히트맵의 원천 데이터. 표본 도달 전에는 리포트 섹션 자동 스킵.
    "touch_adx14": "REAL",
    "touch_bb_width_pctile": "REAL",
    # DEX Screener 스냅샷 (2026-08-17) — 알림 배지·등급 반영 축의 원천 데이터.
    # 매핑 없는 네이티브 코인(XRP/ADA/BTC 등)·저유동 알트는 NULL로 자연 처리.
    "touch_dex_liquidity_usd": "REAL",
    "touch_dex_volume_24h_usd": "REAL",
    "touch_dex_buy_ratio": "REAL",
    # Coin Metrics 활성주소 30d 백분위 (2026-08-17) — 무료 티어 커버 자산
    # (BTC/ETH/XRP 등 18종)만 값이 실림. 나머지는 NULL(자연 스킵).
    "touch_active_addr_pctile": "REAL",
    # StockTwits 소셜 심리 (2026-08-17) — bullish_ratio (0~1) 또는 NULL.
    # 태그된 표본 5건 미만·심볼 미존재 시 NULL(자연 스킵).
    "touch_stwits_bullish_ratio": "REAL",
    # 알림 항목 v3 스냅샷 (2026-09-27) — 소급 불가 데이터라 표시 시작과 같은 배포에서
    # 기록한다(10월 재측정용). 표시 스위치와 무관하게 항상 기록.
    # touch_rvol_d20: 전일 완성 일봉 거래대금 ÷ 직전 20일 평균(60분봉 RVOL 과 별개).
    # touch_low30_pct: 현재가의 직전 30 완성 일봉 최저가 대비 %.
    #   (둘 다 발송 경로 fetch_position_data 일봉 공유 — 억제 터치는 NULL, touch_atr_pct 관례)
    # touch_upbit_warning: 업비트 시장경보 코드 콤마 목록('WARNING,TRADING_VOLUME_SOARING'),
    #   '' = 조회 성공·경보 없음, NULL = 조회 실패/미조회. market/all 회차 캐시라 억제 터치도 값.
    # touch_post_move_pct: 대표 글 게시 시각 가격(직전 완성 4시간봉 종가 근사) 대비
    #   현재가 %. 게시 7일 초과·조회 실패는 NULL. 발송 경로만(억제 터치 NULL).
    # touch_stwits_n: StockTwits 태그 표본 수(bullish+bearish) — 소셜 경고 임계 재보정용.
    "touch_rvol_d20": "REAL",
    "touch_low30_pct": "REAL",
    "touch_upbit_warning": "TEXT",
    "touch_post_move_pct": "REAL",
    # touch_alt_breadth: 업비트 BTC 제외 KRW 종목 중 24h 상승(signed_change_rate>0) 비율 %.
    #   거래대금 순위와 같은 배치 ticker 응답(회차 캐시) — 억제 터치도 값.
    "touch_alt_breadth": "REAL",
    "touch_stwits_n": "INTEGER",
    # 글 발행→터치 경과 시간(h) 비정규화 = (터치시각-수집시각)/3600 +
    # 수집시점 글나이(post_age_minutes)/60. 신선도 창(168h→96-120h) 조이기
    # 근거 데이터(시들음 분석) — 레벨별 값(post_age_minutes 가 레벨마다 다름).
    "touch_post_age_hours": "REAL",
    # MFE/MAE — 터치 후 최대유리·최대불리 이동폭(%) (2026-08-14).
    # Freqtrade max_rate/min_rate 패턴. 판정 종결 시 1회 기록.
    # Edge Ratio(MFE/|MAE|), Capture Ratio(실현이익/MFE) 도출의 원천 데이터.
    "mfe_pct": "REAL",
    "mae_pct": "REAL",
    # MFE ÷ ATR20% 배수 (2026-08-16 변동성 스케일 라벨). 코인별 변동성 편차를
    # 제거한 이동폭 표준화 — "이 코인 ATR 몇 배 움직였나"로 코인 간 비교 가능.
    # touch_atr_pct 가 NULL(억제 터치)이면 이 값도 NULL. 판정 종결 시 record_mfe_mae
    # 내부에서 touch_atr_pct 조회 후 1회 계산·저장.
    "touch_mfe_atr_ratio": "REAL",
    # 글 삭제 감지 (2026-07-26 ACCURACY_DB_PLAN 안티게이밍 항목 구현).
    # 판정/통계는 그대로 유지하고 플래그만 추가 - "삭제 건수 자체가 신뢰도 신호".
    "deleted": "INTEGER DEFAULT 0",       # 1 = post_url 이 확인 시점에 404(삭제 확정)
    "deleted_checked_at": "REAL",         # 마지막 생존 확인 시각 (없으면 미확인)
    # 적중 판정 해시체인 (2026-07-27 기획 카드 #3 — 사후 행 변조·유실 자가 감지).
    # outcome_hash = SHA-256(outcome_prev_hash + 판정 정체성 필드 직렬화), 최초 행은
    # outcome_prev_hash = 고정 제네시스. 나중에 이 행의 outcome/resolved_at/r_multiple/
    # ambiguous 가 조금이라도 바뀌면 재계산 해시가 달라져 체인이 끊긴다(verify_outcome_chain).
    "outcome_prev_hash": "TEXT",
    "outcome_hash": "TEXT",
}

# 판정과 무관한 일반 확장 컬럼 — 같은 ALTER 마이그레이션 경로를 쓰되, _OUTCOME_COLUMNS
# (적중 판정 필드)와 성격이 달라 분리해 둔다.
_EXTRA_COLUMNS = {
    # 입력원 (2026-07-27 카드 #14). 'tradingview' | 'telegram'.
    # 왜 남기나: 소스가 둘이 되면 "어느 소스가 더 잘 맞나"가 곧 운영 판단(채널 유지/
    # 퇴출, 비중)의 근거가 된다. 사후에 소스별로 outcome/E_LB 를 가르려면 유입 시점에
    # 찍어두는 수밖에 없다(post_url 로 역추정하는 건 URL 형식이 바뀌면 깨진다).
    # **표시 전용 아님 — 분석 전용**: 알림 양식·필터·등급 어디에도 넣지 않는다.
    # 기존 행은 DEFAULT 로 자동 'tradingview' 가 되어 소급 분류가 정확하다.
    "source": "TEXT DEFAULT 'tradingview'",
    # 목표 사다리 단계 수 (2026-07-27 사용자 승인 A안). 예: "TARGETS: 0.059 - 0.0615
    # - … - 0.085" 이면 8. **표시 전용** — 알림에 "1/8단계"로 붙어 "위로 더 있다"를
    # 알린다. 판정(적중=TP1 도달)과 등급의 TP 거리 배점은 종전대로 첫 목표만 쓴다
    # (바꾸면 기존 34건 표본과 축이 어긋난다). 0/1 이면 꼬리표가 안 붙어 기존 알림과
    # 완전히 동일하다. 기존 행은 DEFAULT 0 이고 raw_text 가 있으면 재파싱이 채운다.
    "tp_ladder_count": "INTEGER DEFAULT 0",
    # 전체 TP 목표가 목록 JSON (2026-07-29 B안). 엔트리 기준 가까운 순으로 정렬된
    # Python list 를 json.dumps 한 TEXT. 빈 목록이면 "[]". 기존 행은 NULL 이다가
    # reparse_all 이 raw_text 로 소급 채운다.
    "tps_usd": "TEXT",
    # 다단계 TP 알림: 현재 감시 중인 TP 인덱스 (0-based, DEFAULT 0 = TP1).
    # TP1 적중 시 1로 전진, TP2 적중 시 2로 전진 … 마지막 TP 적중 시 종결.
    # 단일 TP 레벨은 항상 0 으로 유지되며 기존 판정 경로와 완전히 동일하게 동작한다.
    "tp_alert_idx": "INTEGER DEFAULT 0",
    # 터치 시점 시장 심리 스냅샷 — 표시에만 쓰고 버리던 값을 장기 사후분석용으로 보존.
    # 순수 로깅 컬럼: 알림·필터·등급·판정 어디에도 쓰이지 않는다.
    # 나중에 "F&G 낮을 때 신호 적중률이 더 높은가" 같은 조건부 분석의 원천 데이터.
    "touch_fear_greed": "REAL",       # alternative.me 공포탐욕지수 (0~100)
    "touch_kimchi_pct": "REAL",       # 김치프리미엄 (%)
    "touch_btc_dominance": "REAL",    # BTC 시총 점유율 (%)
    "touch_volume_rank": "INTEGER",   # 업비트 KRW 거래대금 순위
    # 등급 산식 버전 태그 (2026-08-01 S10 v3 — 사용자 결정 D4). 신규 채점 저장분만
    # settings.grade_formula_ver('v3')가 찍히고 **기존 행은 NULL 유지 = 구 산식**.
    # 소급 UPDATE 금지 — 과거 알림이 왜 나갔는지(당시 등급)의 원본 보존 원칙.
    # 캘리브레이션(show_status/run_weekly_report)이 이 값으로 신·구 표본을 분리 집계.
    "grade_ver": "TEXT",
    # TP 발송 실패 시 재시도 마커. 캔들 창 이동으로 다음 회차에서 재탐지 불가능할 때
    # 직전 판정을 복원한다. 발송 성공 또는 resolve 시 NULL 로 복원.
    "pending_tp_kind": "TEXT",
    # 원본 타임프레임(시간 단위). 스윙 필터용 — 4H 미만 아이디어를 알림에서 제외.
    # NULL = 미명시(필터 통과). judgment_window_hours 는 이 값에서 파생되지만 역산
    # 불가(동일 창에 여러 tf 가 매핑)라 원본을 따로 저장한다.
    "timeframe_hours": "REAL",
    # 채점 요소 분해 JSON (2026-08-13). {"follower": N, "proximity": N, "tp_dist": N,
    # "data": N, "author": N}. 사후 요소별 적중률 기여도 분석의 원천 — 총점에서는
    # 역산이 불가능하다(동일 총점에 여러 조합이 매핑). 수집·재수집 시 갱신.
    "score_breakdown": "TEXT",
    # ATR 기반 클러스터 밴드 섀도 (2026-08-16 F5). 현재 고정 1% 밴드 대신 ATR20%
    # × 0.5 를 쓸 경우의 값(%). 충분한 표본이 쌓이면 "ATR 스케일 밴드가 고정 1%
    # 보다 클러스터링을 잘 나누었나"를 사후 분석하기 위한 원천 데이터.
    # touch_atr_pct 가 NULL(억제 터치)이면 이 값도 NULL.
    "touch_atr_band_pct": "REAL",
    # 터치 후 1h 수급 재판정 결과 (2026-08-16 F6). "라벨|근거" 형식 — touch_supply_verdict
    # 와 동일 포맷. 1h 경과 시점 시장 환경이 터치 당시와 얼마나 달라지는지 추적.
    # 발송 건에 한정하지 않고 status='touched' 전 건에 기록(억제 터치 포함).
    "touch_supply_1h": "TEXT",
    # #6 스레딩 (2026-08-17) — preview 알림 발송 성공 시 텔레그램 message_id 저장.
    # touch 본알림이 이 값을 reply_to_message_id 로 사용해 예고→터치를 스레드로
    # 연결. NULL 이면 (a) preview 미발송(억제/구 행) 또는 (b) preview 발송 실패
    # → touch 는 최상위 메시지로 발송(종전 동작). Telegram message_id 는 int64
    # 범위지만 SQLite INTEGER 가 자동 확장하므로 별도 크기 제약 없음.
    "preview_message_id": "INTEGER",
    # 결과 이모지 반응 (2026-09-22 Q4) — 터치 **본알림** 발송 성공 시 텔레그램
    # message_id 저장. preview_message_id 와 완전히 같은 관례(클러스터 전 멤버에
    # 같은 값, 최초 기록 우선). 나중에 판정이 나면 이 메시지에 setMessageReaction
    # 으로 🏆/🔥/👌/💔 를 붙인다 — 새 알림 0건. NULL 이면 (a) 억제 터치 (b) 발송
    # 실패 (c) 이 기능 배포 이전의 과거 레벨 → 반응 없이 조용히 건너뜀.
    "touch_message_id": "INTEGER",
    # 분할 진입 글의 2차 진입가 (2027-01-01). 2 = "나머지 N%는 여기서" 의 두 번째 진입가.
    # NULL = 보통 레벨. 같은 글의 1차 레벨과는 post_url 로 이어진다.
    "entry_seq": "INTEGER",
    # 터치 알림 순간의 참고 값 (2027-01-01, 기록 전용 — 알림·등급에 아직 쓰지 않는다).
    "touch_bithumb_gap_pct": "REAL",     # (업비트−빗썸)/빗썸 ×100
    "touch_liq_long_1h": "INTEGER",      # 최근 1시간 롱 강제청산 체결 건수(OKX)
    "touch_liq_short_1h": "INTEGER",
    # 그 메시지에 **이미 달아 둔** 반응의 결과 키("hit"|"tp_partial"|
    # "timeboxed_win"|"fail"). 봇은 메시지당 반응 1개라 새 반응이 이전 것을
    # 교체하므로, 더 좋은 결과가 나쁜 결과에 덮이지 않게 우선순위 비교에 쓴다.
    # 같은 message_id 를 공유하는 클러스터 형제 전원에 동일 값이 찍힌다
    # (반응은 레벨이 아니라 **메시지**의 속성).
    "touch_reaction": "TEXT",
    # 무장(arming) 상태 (2026-09-27 즉시터치 버그 수리 ①).
    #   NULL = 미판정(이 기능 배포 이전 수집분 포함) — 첫 회차에 자동 판정된다.
    #   0    = 대기: 수집 시점에 이미 현재가가 진입가 **아래**인 롱 레벨.
    #          터치·예고 판정 대상에서 제외한다("$1.42 돌파" 글이 현재가 $1.17
    #          에서 2분 뒤 '즉시 터치'로 발송되던 버그 — SUI id=884 관통 17.5%).
    #   1    = 무장: 현재가가 진입가 위로 올라온 사실을 한 번 확인했다 → 이제
    #          내려와 닿으면 진짜 터치다.
    # 소급 UPDATE 없음 — 배포 첫 회차에 규칙대로 자동 판정되는 것이 백필이다.
    "armed": "INTEGER",
    # 무장 확정 시각(epoch). 터치 판정의 캔들 하한이 max(collected_at, armed_at)
    # 이 되어 **무장 전 캔들 저가로는 터치되지 않는다**. armed=0/NULL 이면 NULL.
    "armed_at": "REAL",
    # 즉시터치 오염 표본 플래그 (2026-09-27 리뷰 #5). touch_penetration_pct 가 NULL 이라
    # STALE_TOUCH_COND 를 통과하던 즉시터치 중, 업비트 1분봉으로 수집 시점 가격을 복원해
    # 관통 >10% 로 확인된 행(12건)을 1회성 백필로 표시한다. 1 = 오염.
    "touch_stale": "INTEGER",
}

# ── 오염 터치(즉시터치) 표본 배제 조건 (2026-09-27) ───────────────────────────
# 버그 정의: 터치 판정이 "수집 이후 저가 ≤ 진입가" 하나뿐이라, 수집 시점에 이미
# 현재가가 진입가 아래인 롱 레벨이 다음 회차에서 곧바로 '터치'로 기록됐다.
# 운영 DB 실측: 즉시터치(<10분) & 관통>10% 33건의 종결 승률 4.3%(1/23) vs
# 정상 터치(관통≤2%) 60.9% — 같은 표에 섞으면 승률·캘리브레이션·작성자 가점이
# 전부 아래로 끌려간다. **행은 소급 수정하지 않는다**(원천 보존 원칙) — 분석
# 조회에서만 배제한다. 즉시터치가 아닌 깊은 관통(뉴스 급락 등)은 정상 표본이므로
# 두 조건의 **AND** 여야 한다.
#
# COALESCE 가 필수다(설계안의 평문 비교에서 의도적으로 보강): SQL 3값 논리에서
# touch_penetration_pct 가 NULL 이면 `NULL > 10` = NULL → `NOT (NULL AND TRUE)`
# = NULL → **그 행이 조회에서 조용히 사라진다**. 관통 깊이는 억제 터치·백필
# 대기·구세대 행에서 흔히 NULL 이라, 보강 없이 붙이면 오염 33건을 빼려다
# 정상 표본 수백 건을 날린다. NULL 은 "오염 아님"(fail-open)으로 읽는다.
# 2026-09-27 리뷰 #5: 관통 NULL 즉시터치 중 복원으로 오염 확인된 행은 touch_stale=1
# (_backfill_touch_stale) — OR 로 함께 배제한다.
STALE_TOUCH_COND = ("(COALESCE(touch_stale, 0) = 1 OR "
                    "(COALESCE(touch_penetration_pct, 0) > 10 "
                    "AND (COALESCE(touched_at, 0) - COALESCE(collected_at, 0)) < 600))")
NOT_STALE = "NOT " + STALE_TOUCH_COND


def _migrate(conn) -> None:
    """기존 DB에 없는 컬럼만 ALTER 로 추가 (레포 커밋백 DB는 스키마가 과거일 수 있음).

    daily_stats 도 함께 본다 — CREATE TABLE IF NOT EXISTS 는 '테이블이 이미 있으면'
    새 컬럼을 붙여주지 않아서, 운영 DB에 테이블이 생긴 뒤 컬럼을 추가하면 조용히
    누락된다(2026-07-26 ambiguous_* 추가 때 발견). 카운터라 기본값 0 으로 채운다."""
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(levels)").fetchall()}
    added = []
    for col, decl in list(_OUTCOME_COLUMNS.items()) + list(_EXTRA_COLUMNS.items()):
        if col not in existing:
            conn.execute(f"ALTER TABLE levels ADD COLUMN {col} {decl}")
            added.append(col)
    if added:
        logger.info("[db] 마이그레이션: 컬럼 추가 %s", added)

    # 2026-08-21 고도화 A2: 2분 핫패스의 `status='touched' AND <col> IS NULL` 계열
    # 쿼리 4곳(get_unresolved_touched/get_touch_quality_pending/get_supply_1h_pending/
    # get_deletion_check_candidates)용 부분 인덱스. outcome 은 ALTER 추가 컬럼이라
    # SCHEMA 시점엔 없을 수 있어 여기(컬럼 보장 이후)서 생성한다. levels 는 영구
    # 보존 정책이라 행 수 단조 증가 — 조기 적용 유리. touched 행만 인덱싱.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_levels_touched_outcome "
                 "ON levels(status, outcome) WHERE status='touched'")

    ds_cols = {r["name"] for r in conn.execute("PRAGMA table_info(daily_stats)").fetchall()}
    if ds_cols:  # 테이블이 아직 없으면 SCHEMA 가 최신 정의로 만들어준다
        for col in _DAILY_STATS_COLS:
            if col not in ds_cols:
                conn.execute(
                    f"ALTER TABLE daily_stats ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        # 2026-07-28 수리: updated_at 은 INTEGER 카운터가 아니라 REAL(epoch) 이라 별도 처리.
        # _DAILY_STATS_COLS 에 포함하면 "DEFAULT 0 INTEGER" 이 붙어 타입이 틀린다.
        if "updated_at" not in ds_cols:
            conn.execute("ALTER TABLE daily_stats ADD COLUMN updated_at REAL")

    # volume_watch 감시 제외 밴드 (2026-07-31) — daily_stats 와 같은 이유로 기존
    # 테이블에는 ALTER 로만 붙는다. NULL 허용·DEFAULT 없음(SQLite ADD COLUMN 제약
    # + 구세대 행은 NULL = "밴드 없음, 시간 만료만"으로 하위호환).
    vw_cols = {r["name"] for r in conn.execute("PRAGMA table_info(volume_watch)").fetchall()}
    if vw_cols:  # 테이블이 아직 없으면 SCHEMA 가 최신 정의로 만들어준다
        for col in ("band_low_krw", "band_high_krw", "tp1_krw"):
            if col not in vw_cols:
                conn.execute(f"ALTER TABLE volume_watch ADD COLUMN {col} REAL")
        if "tp_count" not in vw_cols:
            conn.execute("ALTER TABLE volume_watch ADD COLUMN tp_count INTEGER")
        if "tps_krw" not in vw_cols:
            conn.execute("ALTER TABLE volume_watch ADD COLUMN tps_krw TEXT")
        if "post_urls" not in vw_cols:
            conn.execute("ALTER TABLE volume_watch ADD COLUMN post_urls TEXT")

    # alerts_log.sent (2026-09-13 A안) — daily_stats/volume_watch 와 같은 이유로
    # 기존 테이블엔 ALTER 로만 붙는다. 과거 행은 전부 '실제 발송'이었으므로
    # DEFAULT 1 (SQLite ADD COLUMN 은 상수 DEFAULT 를 기존 행에 그대로 채운다).
    al_cols = {r["name"] for r in conn.execute("PRAGMA table_info(alerts_log)").fetchall()}
    if al_cols and "sent" not in al_cols:
        conn.execute("ALTER TABLE alerts_log ADD COLUMN sent INTEGER DEFAULT 1")
        logger.info("[db] 마이그레이션: alerts_log.sent 추가")

    # news_digest_queue 원문·게시시각 (2026-09-27 뉴스 v2) — 같은 이유로 ALTER 로만
    # 붙는다. 과거 행은 NULL = "원문 없음" → 브리핑이 종전(번역문) 경로로 렌더한다.
    # URL 인덱스는 재적재 차단 조회(news_url_seen)용 — 매 수집 회차 뉴스 후보마다 1회.
    nq_cols = {r["name"] for r in conn.execute("PRAGMA table_info(news_digest_queue)").fetchall()}
    if nq_cols:
        if "summary_en" not in nq_cols:
            conn.execute("ALTER TABLE news_digest_queue ADD COLUMN summary_en TEXT")
            logger.info("[db] 마이그레이션: news_digest_queue.summary_en 추가")
        if "posted_at" not in nq_cols:
            conn.execute("ALTER TABLE news_digest_queue ADD COLUMN posted_at REAL")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_news_queue_url "
                     "ON news_digest_queue(url)")

    # 적중 판정 해시체인 소급 구축 (2026-07-27 카드 #3) — outcome_hash 컬럼이 방금
    # 생겼거나 과거 판정 행이 있으면(레포 커밋백 DB) 1회성으로 체인을 이어붙인다.
    # 이미 체인이 있는 행은 WHERE 절이 걸러내 매 init_db 호출마다 사실상 공짜(no-op).
    _backfill_outcome_chain(conn)
    _backfill_volume_watch_urls(conn)

    # grade_v3_since (2026-08-01 S10 §6-3 감사 추적): v3 산식 배포 이후 첫 회차가
    # 여기(모든 엔트리포인트가 지나는 init_db 마이그레이션)서 1회 기록한다 —
    # run_cycle 배선 추가 없이 '이 DB 에 v3 채점이 언제부터 섞였나'를 남기는 목적.
    # 이미 있으면 no-op (meta 조회 1건).
    if get_meta(conn, "grade_v3_since") is None:
        set_meta(conn, "grade_v3_since", str(time.time()))
    # grade_v5_since (2026-08-16 v5+Tier1/Tier2 배포): 동일 패턴으로 v5 시점 기록.
    # grade_ver='v5' 행이 이 DB 에 언제부터 섞였는지 단일 조회점 — 표본 분리 기준.
    if get_meta(conn, "grade_v5_since") is None:
        set_meta(conn, "grade_v5_since", str(time.time()))
    # grade_v6_since (2026-09-22 v6 — 지연 감점 + 경계 재보정): 동일 패턴.
    if get_meta(conn, "grade_v6_since") is None:
        set_meta(conn, "grade_v6_since", str(time.time()))
    # mfe_mae_fixed_since (2026-09-22 P1) — MFE/MAE 누적 갱신 수리 배포 시점.
    # 이 시각 **이전**에 터치된 행의 mfe_pct/mae_pct 는 "종결이 일어난 회차의
    # 몇 분"만 잰 무효값이다(승리 건 98.3% 가 mae=0, 패배 건 97.5% 가 mfe=0).
    # 과거는 소급 불가(캔들 재조회 비용)라 **분석 스크립트가 이 시각 이후 터치로
    # 표본을 한정**한다 — scripts/analyze_touch_quality.py 참고.
    if get_meta(conn, "mfe_mae_fixed_since") is None:
        set_meta(conn, "mfe_mae_fixed_since", str(time.time()))
    _backfill_best_tp_hit(conn)
    _backfill_touch_stale(conn)


# 리뷰 #5 복원 결과(업비트 1분봉으로 수집 시점 가격 복원, 관통 >10% 확인) —
# 종결 11건 중 hit 0. scratchpad rv1/rC 재현 스크립트 참고.
_TOUCH_STALE_IDS_V1 = (76, 77, 136, 140, 142, 145, 205, 220, 280, 344, 572, 656)


def _backfill_touch_stale(conn) -> int:
    """관통 NULL 즉시터치 오염 12건에 touch_stale=1 (2026-09-27 리뷰 #5, 1회성).
    판정값은 건드리지 않는 표시 플래그라 해시 체인 무영향. meta 가드로 DB 당 1회."""
    if get_meta(conn, "backfill_touch_stale_v1") is not None:
        return 0
    ph = ",".join("?" * len(_TOUCH_STALE_IDS_V1))
    cur = conn.execute(
        f"UPDATE levels SET touch_stale=1 WHERE id IN ({ph}) AND touched_at IS NOT NULL",
        _TOUCH_STALE_IDS_V1)
    n = cur.rowcount or 0
    set_meta(conn, "backfill_touch_stale_v1", json.dumps({"at": time.time(), "rows": n}))
    if n:
        logger.info("[마이그레이션] 즉시터치 오염 플래그 백필 %d건", n)
    return n


def _backfill_best_tp_hit(conn) -> int:
    """best_tp_hit 1회성 백필 (2026-09-27 S1, 감사 P2-13 / B-E1).

    miss·timeboxed_* 종결 경로가 best_tp_hit 를 넘기지 않아, 중간 TP 에 도달
    (tp_alert_idx>0)했다가 손절·만료로 끝난 행이 NULL 로 남았다(운영 DB 62건).
    이 행들을 도달한 최고 TP 단계(= tp_alert_idx)로 채운다.

    · 불변 스냅샷 원칙의 **문서화된 예외**다 — outcome·r_multiple·resolved_at 등
      판정값은 건드리지 않고 best_tp_hit 컬럼만 채운다.
    · 해시 체인 무영향: _compute_outcome_hash 의 입력은 (id, outcome, resolved_at,
      r_multiple, ambiguous) 뿐이라 best_tp_hit 를 채워도 체인이 깨지지 않는다.
      outcome_hash 재계산도 하지 않는다.
    · meta.backfill_best_tp_hit_v1 가드로 DB 당 1회만 돈다(이후 init_db 는
      meta 조회 1건). 이후 신규 종결은 price_check 가 직접 기록한다.
    반환 = 이번 호출에서 갱신한 행 수(가드로 건너뛰면 0)."""
    if get_meta(conn, "backfill_best_tp_hit_v1") is not None:
        return 0
    cur = conn.execute(
        "UPDATE levels SET best_tp_hit=tp_alert_idx "
        "WHERE outcome IN ('miss','timeboxed_win','timeboxed_loss') "
        "AND best_tp_hit IS NULL AND tp_alert_idx > 0")
    n = cur.rowcount or 0
    set_meta(conn, "backfill_best_tp_hit_v1", json.dumps({"at": time.time(), "rows": n}))
    if n:
        logger.info("[마이그레이션] best_tp_hit 백필 %d건 (miss/timeboxed 중간 TP 도달)", n)
    return n


def _maybe_audit_dump(conn, db_path: str) -> None:
    """주간 감사 덤프 훅 (2026-07-27 기획 카드 #4 — storage/audit_dump.py 참고).

    왜 여기인가: 덤프는 "DB 를 커밋백하는 그 잡"에서 돌아야 같은 커밋에 실리는데,
    그 회차 엔트리포인트(scripts/run_cycle.py, monitor/price_check.py)는 지금 다른
    세션이 잡고 있어 손댈 수 없다. 두 파일 모두 회차 시작 시 init_db 를 정확히
    한 번 부르므로(그리고 이 함수는 이미 _backfill_outcome_chain 같은 1회성
    유지보수를 품고 있으므로) 여기에 붙이면 배선 추가 없이 라이터 잡 안에서 돈다.
    실제 수행 여부는 audit_dump 쪽 주간 meta 게이트가 정한다 — 매 회차 비용은
    meta 조회 1건.

    감사 기능의 어떤 실패도 회차를 죽이면 안 된다 — 통째로 삼키고 경고만 남긴다."""
    try:
        from storage import audit_dump
        audit_dump.maybe_weekly_audit(conn, db_path)
    except Exception as e:  # noqa: BLE001 - 감사 실패가 회차를 죽이면 안 된다
        logger.warning("감사 덤프 훅 실패(무시하고 진행): %s: %s", type(e).__name__, e)


def init_db(db_path: str) -> None:
    with connect(db_path) as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        _maybe_audit_dump(conn, db_path)


def upsert_level(conn, level: dict) -> bool:
    """새 레벨이면 INSERT, 이미 있으면(같은 signal_key) 갱신 대상 필드만 UPDATE.
    반환: 신규 삽입이면 True."""
    key = level["signal_key"]
    row = conn.execute("SELECT id, status FROM levels WHERE signal_key = ?", (key,)).fetchone()
    if row is None:
        try:
            conn.execute(
                """INSERT INTO levels
                   (signal_key, coin_symbol, ticker, direction, entry_usd, sl_usd, tp_usd,
                    rr, grade, score, author, author_followers, author_hit_rate,
                    author_hit_count, author_whitelisted, mcap_rank, mcap_tier_icon,
                    post_url, post_age_minutes, status, collected_at, judgment_window_hours,
                    raw_text, source, tp_ladder_count, tps_usd, grade_ver, timeframe_hours,
                    score_breakdown, armed, armed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    key, level["coin_symbol"], level["ticker"], level["direction"],
                    level.get("entry_usd"), level.get("sl_usd"), level.get("tp_usd"),
                    level.get("rr"), level.get("grade"), level.get("score"),
                    level.get("author"), level.get("author_followers"),
                    level.get("author_hit_rate"), level.get("author_hit_count"),
                    (None if level.get("author_whitelisted") is None
                     else (1 if level.get("author_whitelisted") else 0)),
                    level.get("mcap_rank"), level.get("mcap_tier_icon"),
                    level.get("post_url"), level.get("post_age_minutes"),
                    "watching", level.get("collected_at", time.time()),
                    level.get("judgment_window_hours"), level.get("raw_text"),
                    # 소스 미지정이면 tradingview (기존 호출부 무수정 호환)
                    level.get("source") or "tradingview",
                    level.get("tp_ladder_count") or 0,   # 표시 전용(알림 "1/N단계")
                    level.get("tps_usd") or "[]",         # 전체 TP 목표가 목록 JSON
                    # 산식 버전 태그 (2026-08-01 v3). 미지정(None)=구 호출부/테스트 호환
                    level.get("grade_ver"),
                    level.get("timeframe_hours"),
                    level.get("score_breakdown"),
                    # 무장 상태 (2026-09-27 리뷰 #1) — 수집 시점 가격으로 판정해 INSERT 때
                    # 바로 기록(run_collect). 미지정(None)=가격 미상 → price_check 첫 판정.
                    level.get("armed"), level.get("armed_at"),
                ),
            )
            return True
        except sqlite3.IntegrityError:
            pass  # 두 collect 프로세스 중복 삽입 → UPDATE 경로로 계속
    # 기존 레벨: 시총순위/등급/작성자 통계 + SL/TP 를 최신값으로 갱신 (상태·시각은 보존).
    # sl/tp 갱신 이유(2026-07-23): 추출기 버그 수정이 배포돼도 이미 저장된 오염값
    # (예: 서수 오인 tp=1.0)이 그대로 알림에 노출되는 것을 막는다 — 매 수집마다
    # 재파싱 결과로 덮어써 파서 개선이 기존 레벨에도 전파되게 한다. entry 는
    # signal_key 정체성의 일부라 갱신하지 않는다.
    # 2026-07-24 감사 수정(불변 스냅샷): 갱신은 활성(watching/previewed) 레벨에만 —
    # 터치돼 판정 진행 중이거나 종결된 레벨의 SL/TP 가 재수집(작성자의 글 수정 포함)
    # 으로 사후 변경되면 '판정 기준 골대 이동'이라 안티게이밍 원칙 위반.
    conn.execute(
        """UPDATE levels SET
             grade=?, score=?, rr=?, score_breakdown=?, grade_ver=COALESCE(?, grade_ver),
             sl_usd=?, tp_usd=?,
             tp_ladder_count=COALESCE(?, tp_ladder_count),
             tps_usd=COALESCE(?, tps_usd),
             author_followers=COALESCE(?, author_followers),
             author_hit_rate=COALESCE(?, author_hit_rate),
             author_hit_count=COALESCE(?, author_hit_count),
             author_whitelisted=COALESCE(?,author_whitelisted), mcap_rank=?, mcap_tier_icon=?,
             judgment_window_hours=?, timeframe_hours=COALESCE(?, timeframe_hours),
             raw_text=COALESCE(?, raw_text)
           WHERE signal_key=? AND status IN ('watching','previewed')""",
        (
            level.get("grade"), level.get("score"), level.get("rr"),
            level.get("score_breakdown"),
            level.get("grade_ver"),
            level.get("sl_usd"), level.get("tp_usd"),
            # 2026-08-08 재검토: 다른 선택필드들과 같은 COALESCE 보호로 통일 —
            # 종전 `or 0` 은 키 부재(None)까지 0 으로 강제해 tps_usd 와 짝이
            # 맞는 필드인데도 재수집이 매번 단계 수를 0 으로 덮어쓸 수 있었다
            # (현재 유일 호출부는 항상 정수를 채워 보내 트리거는 안 됐음).
            # 실제 0 값(사다리 아님)은 그대로 바인딩되어 COALESCE 를 통과한다
            # — NULL 이 아니므로 "기존 값 보존" 경로를 타지 않는다.
            level.get("tp_ladder_count"),
            # None → COALESCE 가 기존 값을 보존 (backfill 값 보호).
            # "[]" → 명시적 클리어(유효 TP 없는 재수집 결과)라 그대로 덮어씀.
            level.get("tps_usd"),
            # 작성자 지표 3종은 COALESCE 로 보호 (2026-08-03 감사): fetch_author_followers
            # 가 프로필 예산 소진/네트워크 실패로 None 을 돌려주면 기존 팔로워 값이
            # NULL 로 덮어써져 v4 팔로워 배점(최대 25)이 사라지고 재채점 등급이
            # 흔들렸다. None → 기존 값 보존, 실측치 → 갱신.
            level.get("author_followers"), level.get("author_hit_rate"),
            level.get("author_hit_count"),
            # None(워쳐 통계 미로드 = 알 수 없음) → NULL 바인딩 → COALESCE 가 기존 값
            # 보존. False(통계 로드됨, 진짜 비화이트) → 0 으로 확정 덮어쓰기.
            # (2026-08-07 재검토: 종전 `1 if ... else 0` 은 NULL 이 나올 수 없어
            # COALESCE 가 죽은 코드였다 — 통계 로드 실패마다 1→0 덮어쓰던 원버그 잔존)
            (None if level.get("author_whitelisted") is None
             else (1 if level.get("author_whitelisted") else 0)),
            level.get("mcap_rank"), level.get("mcap_tier_icon"),
            level.get("judgment_window_hours"),
            # timeframe_hours 도 함께 갱신 (2026-08-03 R1 감사): 예전엔 UPDATE 절
            # 자체가 없어 파생 필드(judgment_window_hours)만 움직이고 소스 필드는
            # 얼어 있는 비대칭 상태. COALESCE 로 None(파싱 실패)는 기존 값 보존.
            level.get("timeframe_hours"),
            level.get("raw_text"), key,
        ),
    )
    return False


def reparse_all(conn) -> int:
    """raw_text 가 있는 활성 레벨(watching/previewed)을 현재 파서로 재파싱해
    sl/tp/rr/판정창을 갱신한다. 파서 개선이 기존 레벨 전체에 자동 전파 —
    재수집 목록에서 밀려난 오래된 오염 레벨(예: 서수오인 tp=1.0)도 치유된다.
    entry 는 signal_key 정체성이라 갱신하지 않는다. 반환: 값이 바뀐 레벨 수.

    2026-07-24 감사 수정: 방향/크기 sanity 와 rr 을 파서가 새로 뽑은 entry 가 아니라
    '저장된 entry' 기준으로 재검증·재계산한다 (파서 변경으로 entry 해석이 달라져도
    저장 레벨의 판정 기준과 어긋나지 않게). 판정창/rr 변경도 갱신 대상에 포함."""
    from collector.extractor import parse_setup, parse_timeframe_hours, judgment_window_hours

    changed = 0
    # long 전용 sanity 라서 long 레벨만 재검증한다 (2026-07-24 감사 #4: 숏 레벨에
    # long 규칙을 적용하면 유효한 숏 sl/tp 를 NULL 로 파괴). 이 봇은 long 만 알림하나
    # DB 무결성을 위해 방향 한정.
    rows = conn.execute(
        "SELECT id, entry_usd, sl_usd, tp_usd, rr, judgment_window_hours, raw_text, "
        "tp_ladder_count, tps_usd, timeframe_hours, source "
        "FROM levels WHERE status IN ('watching','previewed') AND raw_text IS NOT NULL "
        "AND direction='long'"
    ).fetchall()
    from config import settings as _s_rp
    _expire_invalid = _s_rp.get("reparse_expire_invalid")
    _invalid_ids = []
    for r in rows:
        entry = r["entry_usd"]
        setup = parse_setup(r["raw_text"], current_price=entry)
        # 2026-09-27 S1(감사 P0): 개선된 파서가 '셋업 아님'(서수·RR·타임프레임 숫자를
        # 진입가로 오인, 무효화선·돌파 트리거를 진입가로 오인, 결과보고 글)이나
        # '숏'으로 판정한 활성 롱 레벨은 종전엔 건너뛰기만 해서 **오염 레벨이 감시에
        # 계속 남았다**(배포 시점 6건: ATOM·NEAR 진입 1.0, SUI 863 진입=Invalidation,
        # SOL 882 돌파 트리거 등). 이제 만료시킨다(사유 reparse_invalid). 원문은
        # 결정적이라 같은 raw_text 는 매 회차 같은 결과 — 일시 오판 위험 없음.
        # 롤백: reparse_expire_invalid=False (종전처럼 건너뜀).
        # 리뷰 #2: TradingView 행은 수집 때 작성자 방향 태그(long)가 텍스트보다 우선해
        # 롱으로 저장됐다. 태그는 DB 에 없어 재파싱은 텍스트만 보므로 '숏'이 나올 수 있다 —
        # 그 행은 만료하지 않는다(태그 없는 TV 글은 수집 때 텍스트 숏이면 애초에 저장 안 됨).
        _is_short = bool(setup) and setup.get("direction") == "short"
        if _is_short and (r["source"] or "tradingview") == "tradingview":
            continue
        if entry and entry > 0 and (not setup or _is_short):
            if _expire_invalid:
                _invalid_ids.append(r["id"])
            continue
        if not setup or not entry or entry <= 0:
            continue
        new_sl, new_tp = setup.get("sl"), setup.get("tp")
        from config import settings as _settings
        _hi = _settings.get("sanity_hi_mult")
        _lo = _settings.get("sanity_lo_mult")
        if new_tp is not None and not (entry < new_tp <= entry * _hi):
            new_tp = None
        if new_sl is not None and not (entry * _lo <= new_sl < entry):
            new_sl = None
        rr = None
        if new_sl and new_tp and entry > new_sl:
            rr = round((new_tp - entry) / (entry - new_sl), 2)
        # 타임프레임도 재파싱: 2026-08-03 extractor 수정으로 '0h' → None 이 됐는데
        # reparse_all 이 이 컬럼을 안 갱신하면 8/3 이전 저장된 timeframe_hours=0 값이
        # alert_min_timeframe_hours(4) 필터에 계속 걸려 만료(168h)까지 억제됐다.
        new_tf = parse_timeframe_hours(r["raw_text"])
        win = judgment_window_hours(new_tf, entry, new_tp)
        # 사다리 단계 수 치유 (tp 폐기 시 0으로)
        new_lad = (setup.get("tp_ladder_count") or 0) if new_tp is not None else 0
        # 전체 TP 목록 치유 (tp 폐기 시 [])
        new_tps_usd = json.dumps(setup.get("tps_all") or []) if new_tp is not None else "[]"
        old_tps_usd = r["tps_usd"] or "[]"
        if (new_sl == r["sl_usd"] and new_tp == r["tp_usd"]
                and rr == r["rr"] and win == r["judgment_window_hours"]
                and new_lad == (r["tp_ladder_count"] or 0)
                and new_tps_usd == old_tps_usd
                and new_tf == r["timeframe_hours"]):
            continue
        # score/grade/score_breakdown 은 여기서 **의도적으로 재계산하지 않는다**
        # (2026-08-16 리뷰 Fix9 — 문서화만): ① 소급 재라벨 금지(사용자 결정 D4 —
        # 과거 알림이 왜 나갔는지의 원본 보존), ② 판단 시점 값은 터치 시점
        # regrade_current 가 항상 새로 계산하므로 저장 점수가 낡아도 알림·필터는
        # 오염되지 않는다. 한계: 저장 score 는 '수집 시점 산식·수집 시점 tp/sl'
        # 기준이라 이 UPDATE 로 tp/sl 이 바뀐 행은 저장 점수와 필드가 어긋날 수
        # 있다 — 사후 분석 시 grade_ver/touch_grade_ver 로 구분할 것.
        conn.execute(
            "UPDATE levels SET sl_usd=?, tp_usd=?, rr=?, judgment_window_hours=?, "
            "tp_ladder_count=?, tps_usd=?, timeframe_hours=? WHERE id=?",
            (new_sl, new_tp, rr, win, new_lad, new_tps_usd, new_tf, r["id"]),
        )
        changed += 1
    if _invalid_ids:
        n = expire_levels_by_ids(conn, _invalid_ids, "reparse_invalid")
        logger.info("[재파싱] 개선 파서가 셋업 아님/숏으로 판정한 활성 레벨 %d건 만료: ids=%s",
                    n, _invalid_ids)
        changed += n
    return changed


def get_active_levels(conn, direction: Optional[str] = "long") -> list:
    """감시 중(watching/previewed)인 레벨. 기본은 long 만 (하향 터치 알림 대상).

    나이 게이트를 여기 따로 두지 않는 이유: price_check.run_once 가 매 회차
    이 조회 직전에 expire_old 를 부르므로(2026-07-27 확인) 만료 대상은 이미
    status='expired' 로 빠져 있다. 같은 조건을 두 곳에 두면 규칙 출처가 갈린다."""
    q = "SELECT * FROM levels WHERE status IN ('watching','previewed')"
    params = ()
    if direction:
        q += " AND direction = ?"
        params = (direction,)
    return [dict(r) for r in conn.execute(q, params).fetchall()]


def set_armed(conn, rows, armed: int) -> int:
    """무장 상태 기록 (2026-09-27 ①). rows = [(level_id, armed_at|None), ...].

    armed_at 을 행마다 받는 이유: 호출부(price_check)가 **첫 판정**(armed IS NULL)
    과 **승격**(0 → 1)에 다른 시각을 쓴다. 첫 판정은 collected_at(수집 시점부터
    무장 조건을 만족했다고 본다 — 종전 터치 판정 축과 동일), 승격은 now(그전엔
    진입가 아래에 있었음이 기록으로 확정돼 있다). 자세한 근거는 그쪽 주석.

    활성(watching/previewed) 행만 갱신한다 — 이미 터치·만료된 행의 상태를 뒤늦게
    바꾸면 과거 판정의 근거가 흔들린다. armed=0 은 armed_at NULL 을 유지한다
    (대기 상태에는 '무장 시각'이 없다). 되돌림(1 → 0)은 호출부에서 하지 않는다:
    한 번 무장한 레벨은 만료까지 무장 상태로 남는 것이 설계다(가격이 다시 진입가
    위로 갔다 내려오는 것은 정상 터치이고, 재무장을 요구하면 정작 유효한 터치를
    놓친다)."""
    if not rows:
        return 0
    n = 0
    for lid, at in rows:
        cur = conn.execute(
            "UPDATE levels SET armed=?, armed_at=? WHERE id=? "
            "AND status IN ('watching','previewed')",
            (int(armed), float(at) if (armed and at) else None, lid),
        )
        n += cur.rowcount or 0
    return n


def mark_previewed(conn, level_id: int, now: Optional[float] = None) -> None:
    conn.execute(
        "UPDATE levels SET status='previewed', previewed_at=? WHERE id=? AND status='watching'",
        (now if now is not None else time.time(), level_id),
    )


def set_preview_message_id(conn, level_ids, message_id: int) -> None:
    """preview 알림 발송 성공 시 각 레벨의 preview_message_id 저장 (#6 스레딩, 2026-08-17).

    같은 클러스터의 모든 레벨에 같은 message_id 를 심어, 나중에 touch 시
    어느 레벨이 트리거되든 원 preview 에 답글로 붙일 수 있다.
    최초 기록 우선(IS NULL 가드) — 같은 클러스터가 재예고돼도 첫 message_id 유지."""
    if not level_ids or not message_id:
        return
    ph = ",".join("?" * len(level_ids))
    conn.execute(
        f"UPDATE levels SET preview_message_id=? "
        f"WHERE id IN ({ph}) AND preview_message_id IS NULL",
        (int(message_id), *level_ids),
    )


def get_preview_message_id(conn, level_ids) -> Optional[int]:
    """터치 시 예고 알림 message_id 조회 (#6 스레딩, 2026-08-17).

    클러스터 내 어떤 레벨이든 preview_message_id 가 있으면 그 값 반환 (같은
    클러스터는 위 set_ 에서 동일 값을 심어놨으므로 first-non-null 로 충분).
    없으면 None → touch 알림은 최상위 메시지로 발송(종전 동작 폴백)."""
    if not level_ids:
        return None
    ph = ",".join("?" * len(level_ids))
    row = conn.execute(
        f"SELECT preview_message_id FROM levels "
        f"WHERE id IN ({ph}) AND preview_message_id IS NOT NULL "
        f"ORDER BY id LIMIT 1",
        tuple(level_ids),
    ).fetchone()
    return int(row["preview_message_id"]) if row else None


def set_touch_message_id(conn, level_ids, message_id: int) -> None:
    """터치 본알림 발송 성공 시 각 레벨의 touch_message_id 저장 (Q4 결과 반응, 2026-09-22).

    set_preview_message_id 와 완전히 같은 관례 — 클러스터 전 멤버에 같은 값,
    최초 기록 우선(IS NULL 가드)으로 재발송·경합에도 첫 message_id 를 지킨다.
    나중에 판정이 나면 이 message_id 에 이모지 반응을 붙인다."""
    if not level_ids or not message_id or message_id <= 0:
        return
    ph = ",".join("?" * len(level_ids))
    conn.execute(
        f"UPDATE levels SET touch_message_id=? "
        f"WHERE id IN ({ph}) AND touch_message_id IS NULL",
        (int(message_id), *level_ids),
    )


def get_touch_message_id(conn, level_id: int) -> Optional[int]:
    """그 레벨의 터치 본알림 message_id. 없으면 None(억제·발송실패·구 행)."""
    row = conn.execute(
        "SELECT touch_message_id FROM levels WHERE id=?", (level_id,)).fetchone()
    if not row or row["touch_message_id"] is None:
        return None
    mid = int(row["touch_message_id"])
    return mid if mid > 0 else None


def record_touch_extra(conn, level_ids, bithumb_gap_pct, liq: Optional[dict]) -> None:
    """터치 알림 순간의 참고 값 기록(없는 값은 NULL 로 둔다)."""
    ids = [int(i) for i in (level_ids or [])]
    if not ids or (bithumb_gap_pct is None and not liq):
        return
    ph = ",".join("?" * len(ids))
    conn.execute(
        f"UPDATE levels SET touch_bithumb_gap_pct=?, touch_liq_long_1h=?, touch_liq_short_1h=? "
        f"WHERE id IN ({ph})",
        [bithumb_gap_pct, (liq or {}).get("long"), (liq or {}).get("short")] + ids)


def followup_claim(conn, message_id: int, kind: str, now: Optional[float] = None) -> bool:
    """이 메시지에 이 종류의 답글을 보낼 차례를 잡는다. 이미 잡혔으면 False.
    발송 전에 잡아 커밋하므로 회차가 겹쳐도 같은 답글이 두 번 나가지 않는다."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO followup_log (message_id, kind, sent_at) VALUES (?,?,?)",
        (int(message_id), kind, now if now is not None else time.time()))
    return cur.rowcount == 1


def followup_release(conn, message_id: int, kind: str) -> None:
    """발송 실패 시 잡았던 차례를 돌려놓는다(다음 회차 재시도)."""
    conn.execute("DELETE FROM followup_log WHERE message_id=? AND kind=?",
                 (int(message_id), kind))


def get_parent_touch_message_id(conn, level_ids) -> Optional[int]:
    """2차 진입가 레벨들의 '같은 글 1차 레벨'이 보낸 터치 본알림 message_id (2027-01-01).
    넘어온 레벨이 전부 2차(entry_seq=2)이고 1차 알림이 실제로 나갔을 때만 값을 준다."""
    ids = [int(i) for i in (level_ids or [])]
    if not ids:
        return None
    ph = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT entry_seq, post_url, coin_symbol FROM levels WHERE id IN ({ph})", ids).fetchall()
    if not rows or any((r["entry_seq"] or 0) != 2 or not r["post_url"] for r in rows):
        return None
    for r in rows:
        p = conn.execute(
            "SELECT touch_message_id FROM levels WHERE post_url=? AND coin_symbol=? "
            "AND COALESCE(entry_seq, 0) != 2 AND touch_message_id IS NOT NULL "
            "ORDER BY id LIMIT 1", (r["post_url"], r["coin_symbol"])).fetchone()
        if p and int(p["touch_message_id"]) > 0:
            return int(p["touch_message_id"])
    return None


def cancel_levels_by_author(conn, coin_symbol: str, author: str, before_ts: float,
                            since_ts: float = 0.0, now: Optional[float] = None) -> tuple:
    """작성자가 올린 조기 종료·취소 글 처리 (2027-01-01). 반환 (만료 건수, [message_id]).

    그 작성자·코인의 글 중 취소 글보다 **먼저 게시된** 것만 대상이다(게시 시각 =
    수집 시각 − 수집 당시 글 나이). 대기 레벨은 expired_reason='author_cancelled' 로
    만료하고, 이미 알림이 나가 판정 중인 레벨은 건드리지 않고 그 알림의 message_id 만
    돌려준다(답글용). 취소 뒤에 새로 올린 신호는 대상이 아니다."""
    now = now if now is not None else time.time()
    posted = "(collected_at - COALESCE(post_age_minutes, 0) * 60.0)"
    cond = (f"coin_symbol=? AND author=? AND {posted} < ? AND {posted} >= ?")
    args = (coin_symbol, author, before_ts, since_ts)
    mids = [int(r[0]) for r in conn.execute(
        f"SELECT DISTINCT touch_message_id FROM levels WHERE {cond} AND status='touched' "
        f"AND outcome IS NULL AND touch_message_id IS NOT NULL", args).fetchall() if r[0]]
    cur = conn.execute(
        f"UPDATE levels SET status='expired', expired_at=?, expired_reason='author_cancelled' "
        f"WHERE {cond} AND status IN ('watching','previewed')", (now,) + args)
    return cur.rowcount, mids


def get_touch_reactions(conn, message_id: int) -> list:
    """이 message_id 에 이미 달아 둔 반응 키 목록 (중복 제거, 없으면 []).

    반응은 레벨이 아니라 **메시지**의 속성이라(클러스터 형제가 message_id 를
    공유) 레벨 단위가 아닌 메시지 단위로 조회한다 — 형제 하나가 손절로 종결해도
    이미 달린 🏆 를 💔 로 덮지 않게 하는 우선순위 비교의 입력."""
    if not message_id:
        return []
    return [r["touch_reaction"] for r in conn.execute(
        "SELECT DISTINCT touch_reaction FROM levels "
        "WHERE touch_message_id=? AND touch_reaction IS NOT NULL",
        (int(message_id),)).fetchall()]


def set_touch_reaction(conn, message_id: int, reaction_key: str) -> None:
    """그 메시지를 가리키는 **전 레벨**에 현재 반응 키를 기록 (Q4, 2026-09-22).

    Telegram 봇은 메시지당 반응 1개라 새 반응이 이전 것을 교체한다 — DB 도 같은
    의미론으로 덮어쓴다(IS NULL 가드 없음). 형제 전원에 같은 값을 찍어야 어느
    형제가 다음 판정을 내든 동일한 우선순위 비교 결과가 나온다."""
    if not message_id or not reaction_key:
        return
    conn.execute(
        "UPDATE levels SET touch_reaction=? WHERE touch_message_id=?",
        (str(reaction_key), int(message_id)),
    )


def mark_touched(conn, touches: list, now: Optional[float] = None,
                 usdt_krw: Optional[float] = None,
                 bid_ask_ratio: Optional[float] = None,
                 fear_greed: Optional[float] = None,
                 kimchi_pct: Optional[float] = None,
                 btc_dominance: Optional[float] = None,
                 volume_rank: Optional[int] = None) -> None:
    """touches: [(level_id, touch_price_krw|None, touched_at|None), ...].

    2026-07-24 감사 수정: 클러스터 상단 터치 시 하단 레벨(자기 엔트리 미도달)까지
    같은 기준가로 판정되던 편향 제거 — price=None 인 레벨은 '섀도 터치'(재알림
    방지용 상태 전이만, touched_at 없음 → 판정·통계에서 제외)로 처리하고,
    도달 레벨은 자기 entry_krw(지정가 체결 모델)를 기준가로 저장한다.

    2026-07-26 감사 major2: touched_at 은 감지 시각이 아니라 '실제 도달한 첫 캔들의
    종료 시각'(호출부 계산, 진행 중 캔들이면 미래일 수 있음)을 앵커로 받는다 —
    감지 시각 앵커면 터치 캔들 전체가 다음 회차 판정 필터(c_end<=touched_at)를
    통과해 터치 이전 가격이 판정에 섞였다.

    bid_ask_ratio 는 터치 시점 호가 매수/매도 잔량비 스냅샷(2026-07-26 카드 #19).
    **기록 전용** — 알림·필터·판정 어디에도 쓰이지 않는다. 실제 도달 터치에만
    남긴다(섀도 터치는 그 레벨의 엔트리에 닿은 게 아니라 시점이 무의미)."""
    now = now if now is not None else time.time()
    for lid, price, t_anchor in touches:
        if price is None:
            conn.execute(
                "UPDATE levels SET status='touched' "
                "WHERE id=? AND status IN ('watching','previewed')", (lid,))
        else:
            conn.execute(
                "UPDATE levels SET status='touched', touched_at=?, touch_price_krw=?, "
                "touch_usdt_krw=?, touch_bid_ask_ratio=?, "
                "touch_fear_greed=?, touch_kimchi_pct=?, touch_btc_dominance=?, touch_volume_rank=? "
                "WHERE id=? AND status IN ('watching','previewed')",
                (t_anchor or now, price, usdt_krw, bid_ask_ratio,
                 fear_greed, kimchi_pct, btc_dominance, volume_rank, lid))


def record_touch_snapshot(conn, rows: list,
                          atr_pct: Optional[float] = None,
                          btc_regime: Optional[str] = None,
                          dvol: Optional[float] = None,
                          grade_ver: Optional[str] = None,
                          adx14: Optional[float] = None,
                          bb_width_pctile: Optional[float] = None,
                          dex_liquidity_usd: Optional[float] = None,
                          dex_volume_24h_usd: Optional[float] = None,
                          dex_buy_ratio: Optional[float] = None,
                          active_addr_pctile: Optional[float] = None,
                          stwits_bullish_ratio: Optional[float] = None,
                          rvol_d20: Optional[float] = None,
                          low30_pct: Optional[float] = None,
                          upbit_warning: Optional[str] = None,
                          post_move_pct: Optional[float] = None,
                          alt_breadth: Optional[float] = None,
                          stwits_n: Optional[int] = None) -> None:
    """터치 시점 스냅샷 일괄 기록 (2026-08-15 Tier1 + 08-16 Tier2) — **기록 전용**.

    알림 항목 v3(2026-09-27): rvol_d20·low30_pct·upbit_warning('' = 경보 없음,
    None = 미조회 → 기록 안 함)·post_move_pct·stwits_n — 클러스터 공통.

    rows: [(level_id, grade, score, tp_usd, post_age_hours,
            penetration_pct, closed_below), ...] — 각 레벨 **자신의** 터치 시점
    재채점 등급/점수(regrade_current 가 in-place 갱신해 둔 값)·자신의 TP 동결값·
    자신의 글나이(h — post_age_minutes 가 레벨마다 달라 레벨별 값)·자신의 관통/
    종가이탈(2026-08-16 리뷰 Fix2: 종전 클러스터 공통 kwarg 는 하단 형제를 상단
    트리거 기준으로 오라벨 + 표본 복제했다 — 이제 각 레벨 자신의 엔트리 기준
    레벨별 값이며, 자기 엔트리 미도달·진행 중 캔들 멤버는 (None, None)).
    atr_pct(코인 일봉)/btc_regime/dvol(시장 전역)/grade_ver(터치 재채점 산식
    버전 — 프로세스당 산식 하나, Fix5)는 클러스터 공통 — 전달된 전 행에 동일
    기록.

    record_touch_verdicts(발송 성공건만 — "표시된 것만 기록" 불변식)와 달리 이
    함수는 mark_touched 옆에서 불려 발송·억제 무관 **모든 실터치**에 남는다 —
    등급 필터가 억제한 터치의 등급 분포가 바로 이 데이터의 존재 이유다.
    전 컬럼 최초 기록 우선(IS NULL 가드) — 재발송·경합에도 첫 값 보존."""
    ids = []
    for lid, grade, score, tp_usd, post_age_hours, penetration_pct, closed_below in rows:
        ids.append(lid)
        if grade is not None:
            conn.execute(
                "UPDATE levels SET touch_grade=? WHERE id=? AND touch_grade IS NULL",
                (grade, lid))
        if score is not None:
            # 컬럼 선언이 INTEGER — 재채점 점수(float)는 반올림 저장(등급 경계
            # 판정은 이미 touch_grade 가 담당, 점수는 분포 분석용이라 1점 해상도면 충분)
            conn.execute(
                "UPDATE levels SET touch_score=? WHERE id=? AND touch_score IS NULL",
                (int(round(float(score))), lid))
        if tp_usd is not None:
            conn.execute(
                "UPDATE levels SET touch_tp_usd=? WHERE id=? AND touch_tp_usd IS NULL",
                (float(tp_usd), lid))
        if post_age_hours is not None:
            conn.execute(
                "UPDATE levels SET touch_post_age_hours=? "
                "WHERE id=? AND touch_post_age_hours IS NULL",
                (float(post_age_hours), lid))
        if penetration_pct is not None:
            conn.execute(
                "UPDATE levels SET touch_penetration_pct=? "
                "WHERE id=? AND touch_penetration_pct IS NULL",
                (float(penetration_pct), lid))
        if closed_below is not None:
            conn.execute(
                "UPDATE levels SET touch_closed_below=? "
                "WHERE id=? AND touch_closed_below IS NULL",
                (1 if closed_below else 0, lid))
    if not ids:
        return
    ph = ",".join("?" * len(ids))
    if grade_ver is not None:
        conn.execute(
            f"UPDATE levels SET touch_grade_ver=? "
            f"WHERE id IN ({ph}) AND touch_grade_ver IS NULL",
            (str(grade_ver), *ids))
    if atr_pct is not None:
        conn.execute(
            f"UPDATE levels SET touch_atr_pct=? "
            f"WHERE id IN ({ph}) AND touch_atr_pct IS NULL",
            (float(atr_pct), *ids))
        conn.execute(
            f"UPDATE levels SET touch_atr_band_pct=? "
            f"WHERE id IN ({ph}) AND touch_atr_band_pct IS NULL",
            (float(atr_pct) * 0.5, *ids))
    if btc_regime is not None:
        conn.execute(
            f"UPDATE levels SET touch_btc_regime=? "
            f"WHERE id IN ({ph}) AND touch_btc_regime IS NULL",
            (str(btc_regime), *ids))
    if dvol is not None:
        conn.execute(
            f"UPDATE levels SET touch_dvol=? "
            f"WHERE id IN ({ph}) AND touch_dvol IS NULL",
            (float(dvol), *ids))
    # #5 히트맵 원천 (2026-08-17 F3) — 클러스터 공통 시장 국면.
    if adx14 is not None:
        conn.execute(
            f"UPDATE levels SET touch_adx14=? "
            f"WHERE id IN ({ph}) AND touch_adx14 IS NULL",
            (float(adx14), *ids))
    if bb_width_pctile is not None:
        conn.execute(
            f"UPDATE levels SET touch_bb_width_pctile=? "
            f"WHERE id IN ({ph}) AND touch_bb_width_pctile IS NULL",
            (float(bb_width_pctile), *ids))
    # DEX Screener 스냅샷 (2026-08-17) — 클러스터 공통 (온체인 페어는 KRW 시장과
    # 무관하게 알트별 하나의 스냅샷). 매핑 없는 네이티브·저유동 알트는 None 전달.
    if dex_liquidity_usd is not None:
        conn.execute(
            f"UPDATE levels SET touch_dex_liquidity_usd=? "
            f"WHERE id IN ({ph}) AND touch_dex_liquidity_usd IS NULL",
            (float(dex_liquidity_usd), *ids))
    if dex_volume_24h_usd is not None:
        conn.execute(
            f"UPDATE levels SET touch_dex_volume_24h_usd=? "
            f"WHERE id IN ({ph}) AND touch_dex_volume_24h_usd IS NULL",
            (float(dex_volume_24h_usd), *ids))
    if dex_buy_ratio is not None:
        conn.execute(
            f"UPDATE levels SET touch_dex_buy_ratio=? "
            f"WHERE id IN ({ph}) AND touch_dex_buy_ratio IS NULL",
            (float(dex_buy_ratio), *ids))
    # Coin Metrics 활성주소 30d 백분위 (2026-08-17) — 클러스터 공통 (자산별 하나).
    if active_addr_pctile is not None:
        conn.execute(
            f"UPDATE levels SET touch_active_addr_pctile=? "
            f"WHERE id IN ({ph}) AND touch_active_addr_pctile IS NULL",
            (float(active_addr_pctile), *ids))
    # StockTwits 소셜 심리 (2026-08-17) — 클러스터 공통.
    if stwits_bullish_ratio is not None:
        conn.execute(
            f"UPDATE levels SET touch_stwits_bullish_ratio=? "
            f"WHERE id IN ({ph}) AND touch_stwits_bullish_ratio IS NULL",
            (float(stwits_bullish_ratio), *ids))
    # 알림 항목 v3 (2026-09-27) — 클러스터 공통, 최초 기록 우선.
    for _col, _val, _cast in (("touch_rvol_d20", rvol_d20, float),
                              ("touch_low30_pct", low30_pct, float),
                              ("touch_upbit_warning", upbit_warning, str),
                              ("touch_post_move_pct", post_move_pct, float),
                              ("touch_alt_breadth", alt_breadth, float),
                              ("touch_stwits_n", stwits_n, int)):
        if _val is not None:
            conn.execute(
                f"UPDATE levels SET {_col}=? "
                f"WHERE id IN ({ph}) AND {_col} IS NULL",
                (_cast(_val), *ids))


def get_regime_heatmap(conn, since_ts: Optional[float] = None) -> dict:
    """등급×장세 히트맵 집계 (2026-08-17 #5).

    since_ts: 이 시각 이후 종결된 표본만 (None 이면 전체).
    반환: {"cells": {(grade, regime): {"n": int, "hit": float, "mfe": float|None}}}
    - grade: touch_grade (터치 시점 재채점 등급, v5+)
    - regime:
        'trend'   → touch_adx14 >= 25
        'neutral' → 20 <= touch_adx14 < 25
        'range'   → touch_adx14 < 20
        'squeeze' → touch_bb_width_pctile <= 20 (별도 셀 — trend 와 겹칠 수 있으니 병립)
    - hit: 이 셀의 outcome IN ('hit','timeboxed_win')/총 종결 = TP1+ 도달률
    - mfe: 평균 mfe_pct (NULL 제외 후 산술평균, 표본 부족 시 None)

    표본 부족(각 셀 n<5) 처리는 렌더러에서 함. 여기선 원시 집계만 반환."""
    where = "WHERE status='touched' AND outcome IS NOT NULL AND touch_grade IS NOT NULL"
    params: tuple = ()
    if since_ts is not None:
        where += " AND resolved_at >= ?"
        params = (float(since_ts),)
    rows = conn.execute(
        f"SELECT touch_grade AS g, touch_adx14 AS adx, touch_bb_width_pctile AS bbp, "
        f"outcome, mfe_pct FROM levels {where}",
        params,
    ).fetchall()
    _WIN = {"hit", "timeboxed_win"}
    from collections import defaultdict
    agg = defaultdict(lambda: {"n": 0, "wins": 0, "mfe_sum": 0.0, "mfe_n": 0})
    for r in rows:
        g = r["g"]
        if g not in ("S", "A", "B", "C", "D"):
            continue
        adx = r["adx"]
        outcome = r["outcome"]
        mfe = r["mfe_pct"]
        regimes = []
        if adx is not None:
            if adx >= 25:
                regimes.append("trend")
            elif adx >= 20:
                regimes.append("neutral")
            else:
                regimes.append("range")
        bbp = r["bbp"]
        if bbp is not None and bbp <= 20:
            regimes.append("squeeze")
        for regime in regimes:
            key = (g, regime)
            agg[key]["n"] += 1
            if outcome in _WIN:
                agg[key]["wins"] += 1
            if mfe is not None:
                agg[key]["mfe_sum"] += float(mfe)
                agg[key]["mfe_n"] += 1
    cells = {}
    for key, a in agg.items():
        if a["n"] == 0:
            continue
        cells[key] = {
            "n": a["n"],
            "hit": a["wins"] / a["n"],
            "mfe": (a["mfe_sum"] / a["mfe_n"]) if a["mfe_n"] else None,
        }
    return {"cells": cells}


def get_touch_quality_pending(conn, t_lo: float, t_hi: float, limit: int = 5) -> list:
    """터치 품질(관통/종가이탈) 소급 기록 대기 행 (2026-08-16 리뷰 Fix1b).

    조건: touched 상태 + 두 품질 컬럼 모두 NULL + touched_at 이 [t_lo, t_hi]
    (호출부: now-6h ~ now-60s — 터치 캔들이 확실히 완성된 창). 둘 중 하나만
    NULL 인 행(구 4-튜플 시대 closed 만 결손 등)은 제외 — 반쪽 재계산은 최초
    기록과 계보가 섞인다. limit 로 회차당 캔들 콜 상한을 지킨다. 오래된 순 —
    창을 벗어나기 전에 먼저 처리."""
    return [dict(r) for r in conn.execute(
        "SELECT id, ticker, entry_usd, touched_at FROM levels "
        "WHERE status='touched' AND touch_penetration_pct IS NULL "
        "AND touch_closed_below IS NULL AND touched_at BETWEEN ? AND ? "
        "ORDER BY touched_at LIMIT ?",
        (t_lo, t_hi, int(limit))).fetchall()]


def set_touch_quality(conn, level_id: int,
                      penetration_pct: Optional[float],
                      closed_below: Optional[int]) -> None:
    """터치 품질 소급 기록 — record_touch_snapshot 과 동일한 IS NULL 가드(멱등).
    최초 기록 우선 원칙 그대로 — 경합·재실행이 첫 값을 덮지 못한다."""
    if penetration_pct is not None:
        conn.execute(
            "UPDATE levels SET touch_penetration_pct=? "
            "WHERE id=? AND touch_penetration_pct IS NULL",
            (float(penetration_pct), level_id))
    if closed_below is not None:
        conn.execute(
            "UPDATE levels SET touch_closed_below=? "
            "WHERE id=? AND touch_closed_below IS NULL",
            (1 if closed_below else 0, level_id))


# ── 적중 판정 (ACCURACY_DB_PLAN v1) ──────────────────────────────

def get_unresolved_touched(conn) -> list:
    """실제 도달 터치됐지만 아직 승패 미종결인 레벨 — 가격체크 잡이 매 회차 평가.
    (섀도 터치(touched_at NULL)는 재알림 방지 전용이라 판정 대상 아님)"""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM levels WHERE status='touched' AND outcome IS NULL "
        "AND touched_at IS NOT NULL"
    ).fetchall()]


def get_ret_pending(conn, now: Optional[float] = None) -> list:
    """24h/72h 수익률 기록 대상 — 종결 여부와 무관 (2026-07-24 감사 수정:
    조기 종결 건도 수익률은 계속 기록해야 데이터셋에 생존편향이 안 박힘).

    2026-07-26 감사 minor5: 기록 가능 시한(24h+6h / 72h+6h 허용오차)을 이미 넘긴
    행은 제외 — 구세대 결손 행이 매 회차 영구 선택되며 시세조회 티커 목록을
    좀비로 불리던 문제."""
    now = now if now is not None else time.time()
    return [dict(r) for r in conn.execute(
        "SELECT id, ticker, touched_at, touch_price_krw, touch_usdt_krw, entry_usd, "
        "ret_4h, ret_12h, ret_24h, ret_72h FROM levels WHERE touched_at IS NOT NULL "
        "AND ((ret_4h IS NULL AND touched_at >= ?) "
        "  OR (ret_12h IS NULL AND touched_at >= ?) "
        "  OR (ret_24h IS NULL AND touched_at >= ?) "
        "  OR (ret_72h IS NULL AND touched_at >= ?))",
        (now - 10 * 3600, now - 18 * 3600, now - 30 * 3600, now - 78 * 3600)
    ).fetchall()]


def get_author_outcome_rows(conn, author: Optional[str]) -> list:
    """작성자의 종결 표본 원천 행 — analytics.ranking 계산용 (작성자 통계는 저장하지
    않고 매번 집계, ACCURACY_DB_PLAN 원천 보존 원칙). 섀도 터치는 자동 제외.

    2026-09-27: 즉시터치 오염 표본(NOT_STALE)도 제외 — 무장 버그가 만든 승률
    4.3% 터치가 작성자 랭킹을 끌어내린다."""
    if not author:
        return []
    return [dict(r) for r in conn.execute(
        "SELECT outcome, r_multiple, touched_at, author_hit_rate, author_hit_count "
        "FROM levels WHERE author=? AND outcome IS NOT NULL AND touched_at IS NOT NULL "
        f"AND {NOT_STALE}",
        (author,)).fetchall()]


def author_closed_stats(conn, author: Optional[str]) -> tuple:
    """작성자의 (종결 표본 수 n, TP1 도달 hit 수) — 등급 v3 실적 가점의 원천
    (2026-08-01 S10 안2, collector.grading.author_track_points 입력).

    표본 정의는 캘리브레이션(analytics/calibration.py)과 같은 축 —
    분모 = outcome 확정 전체(타임박스 포함), 분자 = outcome='hit' 만
    (timeboxed_win 은 목표가를 실제로 찍은 게 아니라 분자에서 제외).
    작성자 없음/미상은 (0, 0) = 가점 0(중립). E_LB(ranking, R 트랙·최신성 가중)와는
    다른 축이다 — 등급 가점은 게이트 있는 고정 배점표라 단순 원시 비율을 쓴다.

    2026-09-27: 즉시터치 오염 표본(NOT_STALE) 제외 — 이 값은 **등급 가점의 입력**
    이라, 오염된 승률이 들어가면 그대로 알림 판정에 실린다."""
    if not author:
        return 0, 0
    row = conn.execute(
        "SELECT COUNT(*) AS n, "
        "SUM(CASE WHEN outcome='hit' THEN 1 ELSE 0 END) AS h "
        "FROM levels WHERE author=? AND outcome IN ('hit','miss','timeboxed_win','timeboxed_loss') "
        f"AND {NOT_STALE}",
        (author,)).fetchone()
    return row["n"] or 0, row["h"] or 0


def list_authors_with_outcomes(conn) -> list:
    """종결 표본(outcome 확정 + 실제 도달 터치)이 있는 작성자 목록 — 주간 리포트가
    analytics.ranking.rank_authors() 에 넘길 {author: rows} 를 만들 때 순회 대상 확보용.
    섀도 터치(touched_at NULL)는 get_author_outcome_rows 와 동일 기준으로 제외."""
    return [r["author"] for r in conn.execute(
        "SELECT DISTINCT author FROM levels "
        "WHERE author IS NOT NULL AND outcome IS NOT NULL AND touched_at IS NOT NULL"
    ).fetchall()]


def week_kst(now: Optional[float] = None) -> str:
    """ISO 주차 문자열 (YYYY-Www, KST 기준) — 작성자 스냅샷의 주 단위 키."""
    d = datetime.fromtimestamp(now if now is not None else time.time(), tz=_KST)
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def save_author_snapshot(conn, week: str, author: str, met: dict,
                         now: Optional[float] = None) -> None:
    """작성자 주간 지표 1행 저장(같은 주 재실행이면 덮어씀 — 그 주 마지막 값이 남는다).

    met 는 analytics.ranking.author_metrics() 반환 dict. 저장 전용이며 어떤 판정에도
    쓰이지 않는다 — 역신호 '2주 연속' 판정 로직을 나중에 얹기 위한 원천 데이터."""
    conn.execute(
        """INSERT INTO author_snapshots
             (week_kst, author, e_lb, neff_r, p_hat, neff_win, wins, losses, taken_at)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(week_kst, author) DO UPDATE SET
             e_lb=excluded.e_lb, neff_r=excluded.neff_r, p_hat=excluded.p_hat,
             neff_win=excluded.neff_win, wins=excluded.wins, losses=excluded.losses,
             taken_at=excluded.taken_at""",
        (week, author, met.get("e_lb"), met.get("neff_r"), met.get("p_hat"),
         met.get("neff_win"), met.get("wins"), met.get("losses"),
         now if now is not None else time.time()),
    )


def get_author_snapshots(conn, author: Optional[str] = None, limit_weeks: int = 8) -> list:
    """최근 주차 스냅샷 조회 (author 지정 시 그 작성자만). 최신 주차부터 내림차순."""
    if author:
        rows = conn.execute(
            "SELECT * FROM author_snapshots WHERE author=? "
            "ORDER BY week_kst DESC LIMIT ?", (author, limit_weeks)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM author_snapshots ORDER BY week_kst DESC, author "
            "LIMIT ?", (limit_weeks * 50,)).fetchall()
    return [dict(r) for r in rows]


def get_author_last_n_snapshots(conn, author: str, n: int = 2) -> list:
    """최근 N 주차 스냅샷을 최신순으로 반환. 역신호 연속 판정용.

    기존 get_author_snapshots()(전체/다수 주차 조회용)와 구분되는 전용 함수 —
    "최근 2주만 빠르게"가 목적이다 (S9 기획 §4-1 A)."""
    rows = conn.execute(
        "SELECT * FROM author_snapshots WHERE author=? "
        "ORDER BY week_kst DESC LIMIT ?",
        (author, n)
    ).fetchall()
    return [dict(r) for r in rows]


# ── 역신호 확정 상태 (S9, 2026-08-01 사용자 결정 Q1=B안/Q2=해제 있음) ──────
# 확정 상태는 meta 에 저장한다: key = reverse_confirmed_{author}, value = 확정 주차
# (예: "2026-W31"). 해제 시 value 를 "" 로 비운다(빈 값 = 미확정) — meta 에 삭제
# API 가 없고, 키 잔존 자체가 "한 번 확정됐던 이력"의 흔적이라 감사에도 낫다.
# 판정·경보는 scripts/run_cycle.py 의 스냅샷 훅이 담당하고, 여기는 키 규약과
# 조회만 둔다(show_status 읽기 전용 표시와 라이터가 같은 규약을 쓰도록 단일 출처).

REVERSE_CONFIRM_META_PREFIX = "reverse_confirmed_"


def reverse_confirm_key(author: str) -> str:
    return f"{REVERSE_CONFIRM_META_PREFIX}{author}"


def get_reverse_confirmed_authors(conn) -> set:
    """현재 역신호 '확정' 상태인 작성자 집합 (해제된 빈 값은 제외)."""
    rows = conn.execute(
        "SELECT key, value FROM meta WHERE key LIKE ?",
        (REVERSE_CONFIRM_META_PREFIX + "%",)).fetchall()
    return {r["key"][len(REVERSE_CONFIRM_META_PREFIX):] for r in rows if r["value"]}


def list_snapshot_authors(conn) -> list:
    """스냅샷이 1주라도 있는 작성자 목록 — 역신호 판정 순회 대상."""
    return [r["author"] for r in conn.execute(
        "SELECT DISTINCT author FROM author_snapshots").fetchall()]


def get_ret24_values(conn) -> list:
    """터치 후 24h 수익률(%) 실측값 목록 — 주간 리포트의 초과 적중률 베이스라인용
    (analytics.clustering.baseline_positive_rate 가 양수 비율로 환산).

    표본 정의를 랭킹 쪽과 맞춘다: 실제 도달 터치(touched_at NOT NULL)만.
    종결 여부는 묻지 않는다 — ret_24h 는 조기 종결건에도 계속 기록되므로
    (get_ret_pending 주석 참고) 종결로 거르면 도리어 생존편향이 들어간다."""
    return [r["ret_24h"] for r in conn.execute(
        "SELECT ret_24h FROM levels WHERE touched_at IS NOT NULL AND ret_24h IS NOT NULL"
    ).fetchall()]


def get_closed_r_rows(conn) -> list:
    """R-멀티플 분포 분석용 원천 행 (2026-08-01 내부기능강화 리서치, analytics.distribution
    이 소비). r_multiple 이 NULL(SL 미기재 tp_only 표본)인 행은 그 지표 자체가 R 트랙
    표본만 다루므로 여기서부터 제외 — E_LB(ranking.py)와 동일한 축 원칙.

    2026-09-27: 즉시터치 오염 표본(NOT_STALE) 제외 — 진입가보다 한참 아래에서
    체결된 것으로 기록된 R 값은 실현 가능한 분포가 아니다."""
    return [dict(r) for r in conn.execute(
        "SELECT r_multiple, grade FROM levels WHERE r_multiple IS NOT NULL "
        f"AND outcome IS NOT NULL AND {NOT_STALE}"
    ).fetchall()]


def get_closed_holding_rows(conn) -> list:
    """보유기간(터치~종결 경과시간) 분석용 원천 행 (2026-08-01 내부기능강화 리서치,
    analytics.distribution 이 소비). 섀도 터치(touched_at NULL)는 애초에 종결
    판정 대상이 아니라 자동 제외된다(get_unresolved_touched 와 동일 표본 기준).

    2026-09-27: 즉시터치 오염 표본(NOT_STALE) 제외 — 즉시 터치 건은 보유기간
    분포의 좌측 꼬리를 인위적으로 늘린다."""
    return [dict(r) for r in conn.execute(
        "SELECT touched_at, resolved_at, outcome FROM levels "
        "WHERE touched_at IS NOT NULL AND resolved_at IS NOT NULL "
        f"AND outcome IS NOT NULL AND {NOT_STALE}"
    ).fetchall()]


def get_touched_levels_for_clusters(conn) -> list:
    """터치 이력 전체(실제 도달분) — 주간 리포트가 합의(confluence) 클러스터를
    재구성할 때 쓰는 원천 행. 섀도 터치(touched_at NULL)는 제외한다: 만료되면
    상태상 미터치 레벨과 구분이 불가능해져 리포트마다 집계가 흔들리기 때문
    (재현 가능한 기준을 우선). 필요한 컬럼만 얇게 조회."""
    return [dict(r) for r in conn.execute(
        "SELECT id, coin_symbol, entry_usd, author, touched_at FROM levels "
        "WHERE touched_at IS NOT NULL AND entry_usd IS NOT NULL AND author IS NOT NULL"
    ).fetchall()]


def get_author_raw_record(conn) -> dict:
    """작성자별 원시 승/패 (종결 표본, 최신성 가중 없음) — 초과 적중률 비교용.
    베이스라인(ret_24h 양수 비율)이 가중 없는 단순 비율이라 비교 대상도 원시값으로
    맞춘다(가중 승률과 섞으면 두 축이 어긋난다)."""
    rows = conn.execute(
        """SELECT author,
             SUM(CASE WHEN outcome IN ('hit','timeboxed_win') THEN 1 ELSE 0 END) AS w,
             SUM(CASE WHEN outcome IN ('miss','timeboxed_loss') THEN 1 ELSE 0 END) AS l
           FROM levels WHERE author IS NOT NULL AND outcome IS NOT NULL
             AND touched_at IS NOT NULL AND """ + NOT_STALE + " GROUP BY author"
    ).fetchall()
    return {r["author"]: {"wins": r["w"] or 0, "losses": r["l"] or 0} for r in rows}


## ── 주간 리포트 v2 조회 (2026-09-22 R4) ─────────────────────────────────
# 전부 **읽기 전용**이다 — 기존 함수 시그니처·스키마는 건드리지 않고 조회만 추가한다.
# 소비자는 analytics/weekly.py(순수 계산) → notify/telegram.render_weekly_report.

# 주간 리포트 v2 가 쓰는 levels 컬럼 묶음 — 한 벌로 고정해 창(window)마다 같은
# 모양의 행을 돌려준다(이번 주 / 지난주 / 최근 4주 누적이 전부 같은 계산부를 탄다).
_WEEKLY_ROW_COLS = (
    "id, author, direction, outcome, judgment_mode, collected_at, touched_at, "
    "resolved_at, touch_price_krw, resolve_price_krw, r_multiple, "
    "touch_volume_rank, touch_grade, grade_ver"
)


def get_resolved_rows_between(conn, start_ts: float, end_ts: float) -> list:
    """종결 시각(resolved_at)이 [start_ts, end_ts) 인 종결 터치 행 목록.

    표본 기준은 기존 통계(get_author_outcome_rows·fetch_calibration_rows)와 동일 —
    미종결(outcome NULL)·섀도 터치(touched_at NULL)는 표본이 아니다.
    resolved_at 전용 인덱스는 두지 않는다(levels 는 1천 행대이고, 이 조회는 주 1회
    리포트 경로에서만 돈다 — 2분 핫패스가 아니다).

    2026-09-27: 즉시터치 오염 표본(NOT_STALE) 제외 — 주간 리포트의 승률·PF·
    등급별 표가 이 조회 하나에서 나온다."""
    return [dict(r) for r in conn.execute(
        f"SELECT {_WEEKLY_ROW_COLS} FROM levels "
        "WHERE outcome IS NOT NULL AND touched_at IS NOT NULL "
        "AND resolved_at IS NOT NULL AND resolved_at >= ? AND resolved_at < ? "
        f"AND {NOT_STALE}",
        (float(start_ts), float(end_ts))
    ).fetchall()]


def count_touch_alerts_between(conn, start_ts: float, end_ts: float) -> int:
    """구간 내 **실제 발송된** 터치 알림 건수 (alerts_log, kind='touch' AND sent=1).

    sent 는 2026-09-13 A안으로 붙은 컬럼이라 구세대 DB 엔 없을 수 있다 —
    OperationalError 면 sent 조건 없이 재시도한다(그 시절 행은 전부 실발송)."""
    q = ("SELECT COUNT(*) AS n FROM alerts_log WHERE kind='touch' "
         "AND sent_at >= ? AND sent_at < ?")
    args = (float(start_ts), float(end_ts))
    try:
        row = conn.execute(q + " AND sent = 1", args).fetchone()
    except sqlite3.OperationalError:
        row = conn.execute(q, args).fetchone()
    return int(row["n"] or 0) if row else 0


def get_sent_touch_level_ids(conn) -> set:
    """실제 발송된 터치 알림(kind='touch' AND sent=1)에 실린 레벨 id 집합.

    2026-09-27 S2 (감사 W1): 주간 리포트 '종결 N건' 은 터치 전체(억제 터치 포함)가
    모집단이라 '알림 성적'으로 읽혔다. 종결 행 중 알림이 실제로 나간 것을 가려
    '종결 N건(알림분 M)' 으로 병기하는 데 쓴다. 클러스터 알림은 level_ids 에 멤버
    전부가 실리므로 섀도 멤버도 포함된다 — 다만 섀도는 touched_at NULL 이라 종결
    표본(get_resolved_rows_between)에 애초에 없다. sent 컬럼 부재(구세대)면 전 행."""
    q = "SELECT level_ids FROM alerts_log WHERE kind='touch'"
    try:
        rows = conn.execute(q + " AND sent = 1").fetchall()
    except sqlite3.OperationalError:
        rows = conn.execute(q).fetchall()
    out = set()
    for r in rows:
        for tok in str(r["level_ids"] or "").split(","):
            tok = tok.strip()
            if tok.isdigit():
                out.add(int(tok))
    return out


def count_resolved_touches_since(conn, since_ts: float) -> int:
    """마일스톤 카운트 — `touched_at >= since AND outcome IS NOT NULL` 의 단순 건수.

    "공정 종결"(tp_only 를 TP1 대칭 가상손절로 재판정한 표본)의 정의는 복잡해서
    리포트에 싣기 어렵다. 마일스톤은 **진행률만** 보여주는 자리이므로 여기서는
    의도적으로 단순 정의를 쓴다 — 리포트 문구에도 그대로 적는다."""
    if since_ts is None:
        return 0
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM levels "
        "WHERE touched_at IS NOT NULL AND touched_at >= ? AND outcome IS NOT NULL",
        (float(since_ts),)
    ).fetchone()
    return int(row["n"] or 0) if row else 0


def get_weekly_calibration_rows(conn, ver: str) -> list:
    """등급 캘리브레이션 표본 [(touch_grade 아닌 grade, outcome, ambiguous), ...] —
    grade_ver 가 지정 버전인 행만. scripts/show_status.fetch_calibration_rows 와 같은
    표본 기준이며, 주간 리포트가 show_status 를 import 하지 않아도 되게 db 쪽에 둔다
    (run_weekly_report 는 최신 버전 → 표본 0 이면 직전 버전 순으로 시도한다).

    2026-09-27: 즉시터치 오염 표본(NOT_STALE) 제외 — 오염 터치는 등급과 무관하게
    지는 표본이라 캘리브레이션 곡선을 등급 순서째로 평탄화한다."""
    return [tuple(r) for r in conn.execute(
        "SELECT grade, outcome, ambiguous FROM levels "
        "WHERE grade IS NOT NULL AND outcome IS NOT NULL AND touched_at IS NOT NULL "
        f"AND {NOT_STALE} AND grade_ver = ?", (ver,)
    ).fetchall()]


def get_calibration_span(conn, ver: str):
    """캘리브레이션 표본(get_weekly_calibration_rows 와 같은 조건)의 수집 시각 범위
    (min, max) epoch — 표본 0 이면 None (2026-09-27 S2 감사 W4: 주간 리포트 헤더에
    표본 기간을 명시해 '최근 28일' 섹션과 모집단이 다름을 드러낸다)."""
    row = conn.execute(
        "SELECT MIN(collected_at) AS a, MAX(collected_at) AS b FROM levels "
        "WHERE grade IS NOT NULL AND outcome IS NOT NULL AND touched_at IS NOT NULL "
        f"AND {NOT_STALE} AND grade_ver = ?", (ver,)
    ).fetchone()
    if not row or row["a"] is None:
        return None
    return (float(row["a"]), float(row["b"]))


## ── 적중 판정 해시체인 (2026-07-27 기획 카드 #3) ─────────────────────────
# 목적: levels 에 쌓이는 판정(hit/miss 등)은 작성자 랭킹(E_LB)의 근간이라 "단 한 번만
# 쓰인다"는 불변 스냅샷 원칙이 이미 있지만, DB 파일을 직접 열어 행을 고치거나 지우면
# 그 원칙을 우회할 수 있고 지금까지는 스스로 감지하는 장치가 없었다. 여기서는 판정이
# 확정되는 순간 그 값들을 체인으로 엮어 - 나중에 몰래 바뀌면 재계산 해시가 어긋나게
# 만든다(git 커밋 이력은 "언제 바뀌었나"는 보여주지만 "바뀐 그 자체"를 DB 스스로
# 감지하진 못했다 - 이 체인은 DB 파일 자체의 자기 검증 능력을 더한다).
#
# 체인 규칙: outcome_hash = SHA256(outcome_prev_hash + "|" + 직렬화(id, outcome,
# resolved_at, r_multiple, ambiguous)). 직렬화 필드는 딱 "판정의 정체성"만 —
# resolve_price_krw/judgment_mode 등 부가 정보는 제외한다(안 그러면 사소한 필드
# 변경까지 전부 체인 검증 실패로 잡혀 알림이 소음이 된다. 반대로 저 5개 필드가
# 하나라도 바뀌면 반드시 체인이 깨져야 한다 - 그게 곧 hit/miss 판정 자체다).
#
# tip 은 meta 테이블에 저장한다(연결 재시작·회차 사이에도 이어지도록) - 매 resolve_outcome
# 호출이 현재 tip 을 prev_hash 로 쓰고, 새 해시로 tip 을 갱신한다. 이 프로세스는
# 단일 스레드로 순차 실행되므로(run_once 는 동기 루프) tip 읽기→쓰기 사이 경합이 없다.
_OUTCOME_CHAIN_GENESIS = "izrua-outcome-chain-genesis-v1"  # 고정 제네시스 (최초 판정의 prev_hash)
_OUTCOME_CHAIN_TIP_META_KEY = "outcome_chain_tip"


def _outcome_chain_payload(level_id, outcome, resolved_at, r_multiple, ambiguous) -> str:
    """판정 정체성 필드만 직렬화 - 이 문자열이 바뀌면 반드시 해시도 바뀐다.
    float(resolved_at/r_multiple)는 repr() 로 고정한다 - str()은 일부 파이썬
    버전/로케일에서 표현이 달라질 수 있지만 repr() 은 재현 가능한 정규 표현이다."""
    parts = [
        str(int(level_id)),
        str(outcome),
        repr(float(resolved_at)),
        repr(float(r_multiple)) if r_multiple is not None else "None",
        "1" if ambiguous else "0",
    ]
    return "|".join(parts)


def _compute_outcome_hash(prev_hash: str, level_id, outcome, resolved_at,
                          r_multiple, ambiguous) -> str:
    payload = prev_hash + "|" + _outcome_chain_payload(
        level_id, outcome, resolved_at, r_multiple, ambiguous)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _get_chain_tip(conn) -> str:
    """체인 tip 조회. meta 가 유실됐으나 이미 체인이 쌓인 상태라면 실 tail 에서
    복원 (2026-08-03 감사): 예전엔 meta 유실 시 무조건 GENESIS 폴백이라, 다음
    resolve_outcome 이 새 GENESIS-based 링크를 만들어 체인이 즉시 fork 됐다
    (verify_outcome_chain broken_genesis).

    tail 의 정의(2026-08-03 R1 재감사): "outcome_hash 는 있지만 그 값을
    outcome_prev_hash 로 참조하는 다른 행이 하나도 없는 행". 예전 구현은
    ORDER BY resolved_at DESC, id DESC LIMIT 1 이었는데, 같은 회차에서 여러 건이
    resolve 되면 resolved_at 이 동일해 id 순서가 링크 실제 순서와 어긋날 수 있어
    (링크 순서는 _urgency 정렬) 잘못된 tail 을 골랐다.

    fork 상태(참조되지 않는 outcome_hash 가 여러 개)일 때는 여러 개 중 임의 하나가
    나와도 어차피 다음 verify_outcome_chain 이 broken 을 잡아낸다 — 이 함수의
    책임은 "meta 없이도 유일 tail 이 있으면 정확히 복원" 까지."""
    tip = get_meta(conn, _OUTCOME_CHAIN_TIP_META_KEY)
    if tip:
        return tip
    row = conn.execute(
        "SELECT l1.outcome_hash FROM levels l1 "
        "WHERE l1.outcome_hash IS NOT NULL "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM levels l2 "
        "  WHERE l2.outcome_prev_hash = l1.outcome_hash"
        ") LIMIT 1"
    ).fetchone()
    if row and row["outcome_hash"]:
        # 유실된 meta 를 복원해 다음 회차부터 자연스러운 조회로 복귀
        set_meta(conn, _OUTCOME_CHAIN_TIP_META_KEY, row["outcome_hash"])
        return row["outcome_hash"]
    return _OUTCOME_CHAIN_GENESIS


def _set_chain_tip(conn, chain_hash: str) -> None:
    set_meta(conn, _OUTCOME_CHAIN_TIP_META_KEY, chain_hash)


def _backfill_volume_watch_urls(conn) -> int:
    """post_urls 배선(c33fbcac) 이전에 등록된 volume_watch 행을 levels 에서 역추적해 채운다.
    매 init_db 호출 시 실행되나 UPDATE 대상이 0건이면 공짜(SELECT 1건)."""
    rows = conn.execute(
        "SELECT ticker, coin_symbol FROM volume_watch WHERE post_urls IS NULL"
    ).fetchall()
    if not rows:
        return 0
    filled = 0
    for r in rows:
        try:
            urls = conn.execute(
                "SELECT DISTINCT post_url FROM levels "
                "WHERE coin_symbol=? AND post_url IS NOT NULL AND direction='long'",
                (r["coin_symbol"],),
            ).fetchall()
            url_list = sorted(u["post_url"] for u in urls)
            if url_list:
                conn.execute(
                    "UPDATE volume_watch SET post_urls=? WHERE ticker=?",
                    (json.dumps(url_list), r["ticker"]))
                filled += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("[마이그레이션] volume_watch URL 소급 실패(%s): %s", r["ticker"], e)
    if filled:
        logger.info("[마이그레이션] volume_watch post_urls 소급 %d건", filled)
    return filled


def _backfill_outcome_chain(conn) -> int:
    """구세대 판정 행(outcome 은 있는데 outcome_hash 가 없는 - 이 컬럼이 생기기 전에
    이미 종결된 행) 에 1회성으로 소급 체인을 구축한다. 반환: 새로 엮은 행 수.

    순서는 (resolved_at, id) 오름차순으로 결정적으로 고정 - 실제 판정이 확정된
    시간순을 최대한 보존하면서, 동시각(같은 run_once 회차에서 여러 건 종결) 타이는
    id 로 확정한다 - 재실행해도 항상 같은 체인이 나와야 검증이 의미가 있다.
    이미 체인이 있는 행(outcome_hash NOT NULL)은 절대 건드리지 않는다(불변 원칙 —
    한 번 확정된 판정의 해시가 사후에 바뀌면 그 자체가 체인 목적에 반한다)."""
    rows = conn.execute(
        "SELECT id, outcome, resolved_at, r_multiple, ambiguous FROM levels "
        "WHERE outcome IS NOT NULL AND outcome_hash IS NULL "
        "ORDER BY resolved_at ASC, id ASC"
    ).fetchall()
    if not rows:
        return 0
    prev = _get_chain_tip(conn)
    linked = 0
    for r in rows:
        try:
            h = _compute_outcome_hash(prev, r["id"], r["outcome"], r["resolved_at"] or 0.0,
                                      r["r_multiple"], bool(r["ambiguous"]))
            conn.execute(
                "UPDATE levels SET outcome_prev_hash=?, outcome_hash=? WHERE id=?",
                (prev, h, r["id"]))
            prev = h
            linked += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("[마이그레이션] 체인 소급 실패(id=%s): %s", r["id"], e)
    _set_chain_tip(conn, prev)
    return linked


def verify_outcome_chain(conn) -> Optional[dict]:
    """전체 판정 해시체인을 재계산해 첫 불일치 지점을 찾는다. 정상이면 None.

    실제 저장된 prev_hash→hash 포인터를 그대로 링크드리스트처럼 따라가며 재검증한다
    (임의의 정렬 기준을 가정하지 않는다 - 같은 회차에 여러 건이 동시에 체인에
    엮여도 실제 호출 순서가 곧 체인 순서이므로 항상 올바르게 재구성된다).

    반환: None(정상) | {"level_id": int|None, "reason": str}
      - "hash_mismatch": 어떤 행의 판정 필드가 사후에 바뀜(변조)
      - "orphan_not_chained": 체인에 연결되지 않은 행이 있음(중간 행 유실/삭제로
        다음 행이 가리키는 prev_hash 를 가진 행이 사라짐)
      - "missing_hash": outcome 은 있는데 outcome_hash 가 없음(마이그레이션 누락/버그)
      - "broken_genesis": 제네시스에서 시작하는 행이 0개 또는 2개 이상(갈래/유실)
      - "chain_fork": 한 해시에서 다음 행이 2개 이상으로 갈라짐(불가능해야 정상)
    """
    rows = conn.execute(
        "SELECT id, outcome, resolved_at, r_multiple, ambiguous, "
        "outcome_prev_hash, outcome_hash FROM levels WHERE outcome_hash IS NOT NULL"
    ).fetchall()

    def _orphan_missing_hash():
        row = conn.execute(
            "SELECT id FROM levels WHERE outcome IS NOT NULL AND outcome_hash IS NULL "
            "ORDER BY id LIMIT 1").fetchone()
        return {"level_id": row["id"], "reason": "missing_hash"} if row else None

    if not rows:
        return _orphan_missing_hash()

    by_prev: dict = {}
    for r in rows:
        by_prev.setdefault(r["outcome_prev_hash"], []).append(r)

    heads = by_prev.get(_OUTCOME_CHAIN_GENESIS, [])
    if len(heads) != 1:
        return {"level_id": (heads[0]["id"] if heads else rows[0]["id"]),
                "reason": "broken_genesis"}

    visited = []
    cur = heads[0]
    while True:
        expected = _compute_outcome_hash(
            cur["outcome_prev_hash"], cur["id"], cur["outcome"],
            cur["resolved_at"] or 0.0, cur["r_multiple"], bool(cur["ambiguous"]))
        if expected != cur["outcome_hash"]:
            return {"level_id": cur["id"], "reason": "hash_mismatch"}
        visited.append(cur["id"])
        nxts = by_prev.get(cur["outcome_hash"], [])
        if len(nxts) > 1:
            return {"level_id": nxts[1]["id"], "reason": "chain_fork"}
        if not nxts:
            break
        cur = nxts[0]

    if len(visited) != len(rows):
        visited_set = set(visited)
        missing = next(r for r in rows if r["id"] not in visited_set)
        return {"level_id": missing["id"], "reason": "orphan_not_chained"}

    return _orphan_missing_hash()


def resolve_outcome(conn, level_id: int, outcome: str, resolve_price_krw: float,
                    judgment_mode: str, r_multiple: Optional[float] = None,
                    ambiguous: bool = False, best_tp_hit: Optional[int] = None,
                    now: Optional[float] = None) -> None:
    now_val = now if now is not None else time.time()
    # 체인 계산은 판정 로직/값 자체와 무관 - 이 함수가 실제로 새 판정을 쓸 때만
    # (WHERE outcome IS NULL 에 걸려 rowcount>0 일 때만) tip 을 전진시킨다. 이미
    # 종결된 행에 재호출되면(no-op) tip 도 건드리지 않는다.
    prev_hash = _get_chain_tip(conn)
    chain_hash = _compute_outcome_hash(prev_hash, level_id, outcome, now_val,
                                       r_multiple, ambiguous)
    cur = conn.execute(
        """UPDATE levels SET outcome=?, resolved_at=?, resolve_price_krw=?,
             judgment_mode=?, r_multiple=?, ambiguous=?, best_tp_hit=?,
             outcome_prev_hash=?, outcome_hash=?
           WHERE id=? AND outcome IS NULL""",
        (outcome, now_val, resolve_price_krw, judgment_mode,
         r_multiple, 1 if ambiguous else 0, best_tp_hit,
         prev_hash, chain_hash, level_id),
    )
    if cur.rowcount:
        _set_chain_tip(conn, chain_hash)


def advance_tp_alert_idx(conn, level_id: int, old_idx: int, new_idx: int) -> bool:
    """tp_alert_idx 를 old_idx → new_idx 로 원자적으로 전진시킨다.

    WHERE tp_alert_idx = old_idx 조건으로 경합 회차가 동시에 같은 TP 를 두 번
    알림 보내는 것을 방지한다. 반환 True = 전진 성공(이 회차가 알림 전송 권한을
    가짐), False = 이미 다른 회차가 전진시켰거나 레벨 상태 불일치."""
    cur = conn.execute(
        "UPDATE levels SET tp_alert_idx=? WHERE id=? AND tp_alert_idx=? AND outcome IS NULL",
        (new_idx, level_id, old_idx),
    )
    return cur.rowcount > 0


def set_pending_tp(conn, level_id: int, kind: str) -> None:
    conn.execute("UPDATE levels SET pending_tp_kind=? WHERE id=?", (kind, level_id))


def clear_pending_tp(conn, level_id: int) -> None:
    conn.execute("UPDATE levels SET pending_tp_kind=NULL WHERE id=?", (level_id,))


def get_author_self_stats(conn, author: str) -> dict:
    """자체 적중 DB 기준 작성자 성적.
    승 = hit + timeboxed_win, 패 = miss + timeboxed_loss. **단 R 트랙 표본만** —
    아래 주석 참고.
    터치율(선택편향 처방, ACCURACY_DB_PLAN): 도달터치 ÷ (도달터치 + 미터치만료).

    ⚠️ 승/패의 분자·분모는 `r_multiple IS NOT NULL` 인 종결 행으로 한정한다
    (2026-07-27 교차감사 B-m1 수리). 이유:
      · 같은 날 오전에 알림의 자체 승률 '표시 게이트'를 neff_win(판정 방식 무관 전체
        종결) → neff_r(R 트랙) 로 옮겼는데, 여기 wins/losses 는 여전히 전체 합산이라
        "게이트는 R 트랙인데 화면에 뜨는 숫자는 전체 표본"인 어긋남이 남아 있었다.
      · 지금은 혼합형(tp_only + tp_sl 을 섞어 쓰는) 작성자가 0명이라 게이트를 통과하는
        작성자의 전체 합산 = R 트랙 합산이어서 표시값이 같다. 혼합형이 한 명이라도
        생기는 순간 승률 줄이 '경고 판정과 다른 표본'을 보여주기 시작한다 — 화면 변화
        0으로 고칠 수 있는 창이 지금뿐이라 선반영한다(실측: 프로덕션 39명 전원
        표시값 불변, 변경은 tp_only 전용 2명의 미표시 내부값뿐).
      · 이제 승률 줄과 역신호(E_LB) 판정이 같은 표본을 본다 = 승률이 보이면 그 숫자는
        SL 까지 명시돼 R 로 채점된 건들만 센 것이다.
    touched/untouched(터치율 축)는 그대로 전체 표본이다 — 선택편향 처방이라 '알림이
    나간 뒤 실제로 닿았는가'를 재는 것이고, 판정 방식과 무관한 별개 축이다.
    touched_at IS NOT NULL 을 함께 거는 것은 get_author_outcome_rows(=E_LB 원천)의
    섀도 터치 제외와 표본을 글자 그대로 일치시키기 위함이다(현 데이터엔 해당 행 0건).

    tp_hits (2026-09-27 S2 D12·W3): 알림 🏅 "TP도달 N회" 배지 전용. **실제 TP 적중
    (outcome='hit')** 건수이고 R 트랙 제한이 없다. 종전 배지는 위 wins(=hit+만료·수익,
    R 트랙 한정)를 빌려 써서 TP 에 닿지 않은 만료·수익(POL 14회 전부)을 'TP도달'로
    셌고, SL 미기재 작성자의 실제 적중(89~93회)은 뺐다. 승률 줄(wins/losses)과는
    다른 질문('TP 에 몇 번 닿았나')이라 별도 키로 둔다.
    """
    if not author:
        return {"wins": 0, "losses": 0, "touched": 0, "untouched_expired": 0,
                "tp_hits": 0, "tp_closed": 0}
    row = conn.execute(
        """SELECT
             SUM(CASE WHEN outcome = 'hit' AND touched_at IS NOT NULL
                      THEN 1 ELSE 0 END) AS th,
             SUM(CASE WHEN outcome IN ('hit','miss','timeboxed_win','timeboxed_loss')
                       AND touched_at IS NOT NULL
                      THEN 1 ELSE 0 END) AS tc,
             SUM(CASE WHEN outcome IN ('hit','timeboxed_win')
                       AND r_multiple IS NOT NULL AND touched_at IS NOT NULL
                      THEN 1 ELSE 0 END) AS w,
             SUM(CASE WHEN outcome IN ('miss','timeboxed_loss')
                       AND r_multiple IS NOT NULL AND touched_at IS NOT NULL
                      THEN 1 ELSE 0 END) AS l,
             SUM(CASE WHEN touched_at IS NOT NULL THEN 1 ELSE 0 END) AS t,
             SUM(CASE WHEN status='expired' AND touched_at IS NULL
                       AND (expired_reason IS NULL OR expired_reason != 'shadow_touch')
                      THEN 1 ELSE 0 END) AS e
           FROM levels WHERE author=? AND """ + NOT_STALE,
        (author,),
    ).fetchone()
    return {"wins": row["w"] or 0, "losses": row["l"] or 0,
            "touched": row["t"] or 0, "untouched_expired": row["e"] or 0,
            # tp_closed (2026-09-28 대표 승인): 🏅 배지 분모 — tp_hits 와 같은 기준(실터치·
            # 비오염)의 종결 건수. "TP도달 94회" 만 보이면 SL 미기재 작성자의 만료 손실 46건이
            # 가려져 백전백승처럼 읽혔다 → "94/160회".
            "tp_hits": row["th"] or 0, "tp_closed": row["tc"] or 0}


def get_author_tp1_record(conn, author: Optional[str]) -> dict:
    """알림 '📒 봇 기록' 줄 (2027-01-01 대표 결정: 손절가가 없어도 성적에 넣고 건수로 표시).

    closed = 실제로 진입가에 닿은 뒤 결과가 확정된 글 수, reached = 그중 1차 목표에 닿은 수.
    손절·만료로 끝났어도 그 전에 1차 목표에 닿았으면(best_tp_hit) 도달로 센다.
    seen = 수집된 글 수(처음 보는 작성자인지 구분용)."""
    if not author:
        return {"closed": 0, "reached": 0, "seen": 0}
    r = conn.execute(
        """SELECT COUNT(*) AS seen,
             SUM(CASE WHEN touched_at IS NOT NULL AND """ + NOT_STALE + """
                       AND outcome IN ('hit','miss','timeboxed_win','timeboxed_loss')
                      THEN 1 ELSE 0 END) AS closed,
             SUM(CASE WHEN touched_at IS NOT NULL AND """ + NOT_STALE + """
                       AND outcome IN ('hit','miss','timeboxed_win','timeboxed_loss')
                       AND (outcome='hit' OR COALESCE(best_tp_hit,0) >= 1)
                      THEN 1 ELSE 0 END) AS reached
           FROM levels WHERE author=?""", (author,)).fetchone()
    return {"closed": r["closed"] or 0, "reached": r["reached"] or 0, "seen": r["seen"] or 0}


def get_author_avg_holding_days(conn, author: str) -> Optional[float]:
    """터치→종결 평균 보유 기간(일). 종결 표본 3건 미만이면 None."""
    if not author:
        return None
    row = conn.execute(
        """SELECT AVG(resolved_at - touched_at) / 86400.0 AS avg_days,
                  COUNT(*) AS n
           FROM levels
           WHERE author=? AND touched_at IS NOT NULL AND resolved_at IS NOT NULL""",
        (author,),
    ).fetchone()
    if not row or (row["n"] or 0) < 3:
        return None
    return row["avg_days"]


# ── 내부 통계 집계 (2026-08-11, 알림 미출력) ─────────────────────────────


def get_grade_stats(conn) -> dict:
    """등급별 적중률 집계. 반환: {grade: {wins, losses, total, hit_rate}}"""
    rows = conn.execute(
        """SELECT grade,
                  SUM(CASE WHEN outcome IN ('hit','timeboxed_win')  THEN 1 ELSE 0 END) AS wins,
                  SUM(CASE WHEN outcome IN ('miss','timeboxed_loss') THEN 1 ELSE 0 END) AS losses
             FROM levels
            WHERE outcome IS NOT NULL AND grade IS NOT NULL
            GROUP BY grade""",
    ).fetchall()
    result = {}
    for row in rows:
        w, l = row["wins"] or 0, row["losses"] or 0
        tot = w + l
        result[row["grade"]] = {
            "wins": w, "losses": l, "total": tot,
            "hit_rate": round(w / tot, 3) if tot else None,
        }
    return result


def get_score_bucket_stats(conn) -> dict:
    """점수 5점 구간별 적중률. 등급 경계 최적화 근거용."""
    rows = conn.execute(
        """SELECT CAST(score / 5 AS INTEGER) * 5 AS bucket,
                  SUM(CASE WHEN outcome IN ('hit','timeboxed_win')  THEN 1 ELSE 0 END) AS wins,
                  SUM(CASE WHEN outcome IN ('miss','timeboxed_loss') THEN 1 ELSE 0 END) AS losses
             FROM levels
            WHERE outcome IS NOT NULL AND score IS NOT NULL
            GROUP BY bucket
            ORDER BY bucket""",
    ).fetchall()
    result = {}
    for row in rows:
        w, l = row["wins"] or 0, row["losses"] or 0
        tot = w + l
        b = int(row["bucket"])
        result[f"{b}-{b+4}"] = {
            "wins": w, "losses": l, "total": tot,
            "hit_rate": round(w / tot, 3) if tot else None,
        }
    return result


def get_grade_ret_stats(conn) -> dict:
    """등급별 24h/72h 수익률 분포 (평균·중앙값·표준편차). 등급 실효성 검증용."""
    rows = conn.execute(
        """SELECT grade, ret_24h, ret_72h
             FROM levels
            WHERE grade IS NOT NULL
              AND (ret_24h IS NOT NULL OR ret_72h IS NOT NULL)"""
    ).fetchall()
    from collections import defaultdict
    import statistics
    by_grade: dict = defaultdict(lambda: {"ret_24h": [], "ret_72h": []})
    for r in rows:
        g = r["grade"]
        if r["ret_24h"] is not None:
            by_grade[g]["ret_24h"].append(r["ret_24h"])
        if r["ret_72h"] is not None:
            by_grade[g]["ret_72h"].append(r["ret_72h"])
    result = {}
    for g, data in by_grade.items():
        entry = {}
        for period in ("ret_24h", "ret_72h"):
            vals = data[period]
            if vals:
                entry[period] = {
                    "n": len(vals),
                    "mean": round(sum(vals) / len(vals), 3),
                    "median": round(statistics.median(vals), 3),
                    "stdev": round(statistics.stdev(vals), 3) if len(vals) >= 2 else None,
                }
            else:
                entry[period] = None
        result[g] = entry
    return result


_MIN_R_TRACK = 5  # Profit Factor / R-Expectancy 최소 R 트랙 표본 수


def get_author_advanced_stats(conn, author: str) -> dict:
    """Profit Factor / R-Expectancy / Consistency Score (내부 통계용, 알림 미출력).

    profit_factor  : 총수익R ÷ 총손실R  (>1.5 양호, None = 데이터 부족)
    r_expectancy   : (승률×평균수익R) − (패율×평균손실R)  (>0.3 양호)
    max_consec_loss: 최대 연속 손실 횟수
    monthly_consistency: 월별 승률 표준편차 (낮을수록 일관, 월 2개 이상부터 계산)
    r_track_n      : 계산 기반 표본 수
    """
    if not author:
        return {}
    rows = conn.execute(
        """SELECT outcome, r_multiple, resolved_at
             FROM levels
            WHERE author=? AND r_multiple IS NOT NULL AND touched_at IS NOT NULL
              AND outcome IN ('hit','timeboxed_win','miss','timeboxed_loss')
            ORDER BY resolved_at""",
        (author,),
    ).fetchall()
    n = len(rows)
    if n < _MIN_R_TRACK:
        return {"profit_factor": None, "r_expectancy": None,
                "max_consec_loss": None, "monthly_consistency": None, "r_track_n": n}

    wins_r = [r["r_multiple"] for r in rows if r["outcome"] in ("hit", "timeboxed_win")]
    loss_r = [abs(r["r_multiple"]) for r in rows if r["outcome"] in ("miss", "timeboxed_loss")]

    sum_w = sum(wins_r) if wins_r else 0.0
    sum_l = sum(loss_r) if loss_r else 0.0
    pf = round(sum_w / sum_l, 3) if sum_l > 0 else None

    win_rate = len(wins_r) / n
    loss_rate = len(loss_r) / n
    avg_wr = sum_w / len(wins_r) if wins_r else 0.0
    avg_lr = sum_l / len(loss_r) if loss_r else 0.0
    r_exp = round(win_rate * avg_wr - loss_rate * avg_lr, 3)

    max_cl = cur_cl = 0
    for r in rows:
        if r["outcome"] in ("miss", "timeboxed_loss"):
            cur_cl += 1
            if cur_cl > max_cl:
                max_cl = cur_cl
        else:
            cur_cl = 0

    from datetime import datetime, timezone as _tz
    monthly: dict = {}
    for r in rows:
        if r["resolved_at"]:
            dt = datetime.fromtimestamp(r["resolved_at"], tz=_tz.utc)
            key = f"{dt.year}-{dt.month:02d}"
            bucket = monthly.setdefault(key, [0, 0])
            if r["outcome"] in ("hit", "timeboxed_win"):
                bucket[0] += 1
            else:
                bucket[1] += 1

    monthly_cons = None
    if len(monthly) >= 2:
        rates = [w / (w + l) for w, l in monthly.values() if (w + l) > 0]
        if len(rates) >= 2:
            mean = sum(rates) / len(rates)
            monthly_cons = round((sum((x - mean) ** 2 for x in rates) / len(rates)) ** 0.5, 3)

    return {
        "profit_factor": pf,
        "r_expectancy": r_exp,
        "max_consec_loss": max_cl,
        "monthly_consistency": monthly_cons,
        "r_track_n": n,
    }


# ── 글 삭제 감지 (2026-07-26, ACCURACY_DB_PLAN 안티게이밍) ──────────────
# 비용 방어 원칙: 레벨 수십~수백 개를 매번 전수 확인하면 TradingView 부담·차단
# 위험이 커진다 - 호출부(scripts/run_collect.py)가 하루 상한(deletion_check_daily_limit)
# 을 두고 순환 확인한다. 대상은 '종결된' 레벨만(watching/previewed 는 아직 결론이
# 나지 않은 글이라 삭제 여부가 신뢰도 신호로서 의미가 약하고, 확인 비용도 아깝다).


def get_deletion_check_candidates(conn, limit: int, recheck_after_sec: float) -> list:
    """삭제 확인 대상 - 종결(touched/expired) + post_url 보유 + 아직 삭제 미확정
    + (미확인이거나 확인한 지 오래됨) 레벨. 미확인 우선, 그다음 오래전에 수집된
    순(오래된 글일수록 삭제 위험이 누적돼 있을 가능성이 높음).

    TradingView 글만 대상이다(12-01 리뷰): 텔레그램 글(t.me)은 삭제 여부를 판정할 수 없어
    확인 시각이 찍히지 않는데, 미확인 우선 정렬 탓에 그 5건이 매번 대기열 맨 앞을 차지해
    10-07 이후 삭제 확인이 통째로 멈춰 있었다."""
    return [dict(r) for r in conn.execute(
        """SELECT id, post_url, author FROM levels
           WHERE status IN ('touched','expired') AND post_url IS NOT NULL
             AND COALESCE(source, 'tradingview') = 'tradingview'
             AND (deleted IS NULL OR deleted = 0)
             AND (deleted_checked_at IS NULL OR deleted_checked_at < ?)
           ORDER BY (deleted_checked_at IS NOT NULL), collected_at ASC
           LIMIT ?""",
        (time.time() - recheck_after_sec, limit),
    ).fetchall()]


def mark_deletion_checked(conn, level_id: int, deleted: bool, now: Optional[float] = None) -> None:
    """확인 결과 반영. deleted=False 여도 deleted_checked_at 은 갱신해(생존 확인도
    '확인함'으로 기록) 다음 순번이 같은 글을 바로 다시 뽑지 않게 한다."""
    conn.execute(
        "UPDATE levels SET deleted=?, deleted_checked_at=? WHERE id=?",
        (1 if deleted else 0, now if now is not None else time.time(), level_id),
    )


def get_author_deletion_stats(conn, author: Optional[str]) -> dict:
    """작성자별 삭제 건수 - 나중에 신뢰도 지표로 쓰기 위한 조회 전용 함수
    (ACCURACY_DB_PLAN: '삭제 건수 자체를 신뢰도 신호로'). 분모는 '확인 시도한'
    글 수(checked) - 아직 한 번도 확인 안 된 글은 분모에서 제외해 표본을 왜곡하지
    않는다."""
    if not author:
        return {"checked": 0, "deleted": 0}
    row = conn.execute(
        """SELECT
             SUM(CASE WHEN deleted_checked_at IS NOT NULL THEN 1 ELSE 0 END) AS checked,
             SUM(CASE WHEN deleted = 1 THEN 1 ELSE 0 END) AS deleted
           FROM levels WHERE author=?""",
        (author,),
    ).fetchone()
    return {"checked": row["checked"] or 0, "deleted": row["deleted"] or 0}


def record_ret(conn, level_id: int, field: str, value: float) -> None:
    """터치 후 수익률 1회 기록 (이미 있으면 보존 — 최초 도과 시점 값 유지).

    화이트리스트 검증(2026-08-03 R2 감사): field 는 하드코딩된 컬럼명이라야 안전한
    f-string SQL 이다. 예전엔 assert 로 검증했으나 python -O 에서 assert 가
    스트립되어 방어가 사라진다 — 명시 raise 로 교체."""
    if field not in ("ret_4h", "ret_12h", "ret_24h", "ret_72h"):
        raise ValueError(f"record_ret: invalid field name {field!r}")
    conn.execute(
        f"UPDATE levels SET {field}=? WHERE id=? AND {field} IS NULL", (value, level_id)
    )


def update_mfe_mae_running(conn, level_id: int, mfe_pct: float, mae_pct: float) -> None:
    """미종결 터치 레벨의 MFE/MAE 누적 단조 갱신 (2026-09-22 P1 수리).

    ## 왜 필요한가 (버그 내용)
    종전엔 `record_mfe_mae` 가 **종결 시 1회만** 기록했는데, 판정 루프가 스캔하는
    캔들은 `upbit.fetch_range_since(ticker, since_min, …)` 즉 **직전 회차 이후
    ≈4~6분**뿐이다. 결국 "종결이 일어난 그 회차의 몇 분"만 남아, TP 종결이면
    그 몇 분간 상승만 있어 mae=0, SL/타임박스면 하락만 있어 mfe=0 이 됐다
    (실측: 승리 건 118/120 = 98.3% 가 mae=0, 패배 건 118/121 = 97.5% 가 mfe=0 —
    research_2026-09-17_db_analysis.md §1-3).

    수리: **매 회차** 그 회차 캔들의 극값을 DB 에 이어 붙인다. 더 큰 MFE /
    더 작은 MAE 일 때만 갱신되므로(MAX/MIN 단조) 터치 이후 전 구간이 자연히
    누적된다. 추가 API 콜 0 — 판정 루프가 이미 읽는 캔들을 재사용할 뿐이다.

    미종결(outcome IS NULL) 행만 갱신한다 — 종결 후의 가격 움직임이 판정 스냅샷을
    오염시키면 안 된다(안티게이밍 불변 스냅샷 원칙).

    과거 행은 소급하지 않는다. 유효 표본의 시작점은 meta.mfe_mae_fixed_since."""
    conn.execute(
        "UPDATE levels SET "
        "  mfe_pct = MAX(COALESCE(mfe_pct, 0.0), ?), "
        "  mae_pct = MIN(COALESCE(mae_pct, 0.0), ?) "
        "WHERE id=? AND outcome IS NULL",
        (float(mfe_pct), float(mae_pct), level_id),
    )


def record_mfe_mae(conn, level_id: int, mfe_pct: float, mae_pct: float) -> None:
    """종결 시 MFE/MAE 확정 — **누적값과 이번 회차 값의 극값**으로 마감.

    2026-09-22 P1 수리 전에는 `WHERE mfe_pct IS NULL` 가드로 "최초 1회만" 기록
    했는데, 이제 `update_mfe_mae_running` 이 미종결 구간 내내 값을 채워 두므로
    그 가드는 확정값을 영원히 막는다. 대신 단조 병합(MAX/MIN)으로 바꿨다 —
    누적분이 없으면(신규·구세대 NULL) COALESCE 가 이번 값만 남기므로 종전 동작과
    같고, 누적분이 있으면 더 극단인 쪽이 살아남는다. 재호출에도 값이 안 뒤집히는
    멱등 연산이라 "재기록 방지" 목적도 그대로 충족된다.

    touch_mfe_atr_ratio(F1)는 **확정 MFE**(= 병합 후 DB 값) 기준으로 계산한다 —
    인자로 받은 그 회차 MFE 가 아니다."""
    conn.execute(
        "UPDATE levels SET "
        "  mfe_pct = MAX(COALESCE(mfe_pct, 0.0), ?), "
        "  mae_pct = MIN(COALESCE(mae_pct, 0.0), ?) "
        "WHERE id=?",
        (float(mfe_pct), float(mae_pct), level_id),
    )
    row = conn.execute(
        "SELECT touch_atr_pct, mfe_pct FROM levels WHERE id=?", (level_id,)
    ).fetchone()
    if row and row["touch_atr_pct"] and row["touch_atr_pct"] > 0.01:
        final_mfe = row["mfe_pct"] if row["mfe_pct"] is not None else mfe_pct
        ratio = final_mfe / row["touch_atr_pct"]
        conn.execute(
            "UPDATE levels SET touch_mfe_atr_ratio=? "
            "WHERE id=? AND touch_mfe_atr_ratio IS NULL",
            (ratio, level_id),
        )


def get_mfe_mae_fixed_since(conn) -> Optional[float]:
    """MFE/MAE 누적 수리 배포 시각(epoch) — 이 시각 **이후 터치분**만 유효 표본.

    이전 터치의 mfe_pct/mae_pct 는 "종결 회차의 몇 분"만 잰 무효값이다
    (update_mfe_mae_running 문서 참고). 분석 스크립트가 이 값으로 표본을 자른다.
    meta 가 없는(구세대) DB 는 None → 호출부가 '전 구간 무효 가능성' 경고."""
    try:
        raw = get_meta(conn, "mfe_mae_fixed_since")
        return float(raw) if raw else None
    except (TypeError, ValueError):
        return None


def get_supply_1h_pending(conn, now: float, limit: int = 5) -> list:
    """1h 수급 재판정 대기 행 조회 — touched_at 기준 1~2h 사이, touch_supply_1h NULL.

    회차당 최대 limit 건만 반환(API 예산 보호). 오래된 터치 우선(먼저 처리해야
    2h 창을 넘기기 전에 기록할 수 있다)."""
    return [dict(r) for r in conn.execute(
        "SELECT id, coin_symbol, ticker FROM levels "
        "WHERE status='touched' AND touch_supply_1h IS NULL "
        "AND touched_at BETWEEN ? AND ? "
        "ORDER BY touched_at LIMIT ?",
        (now - 7200, now - 3600, int(limit))).fetchall()]


def record_supply_1h(conn, level_id: int, supply_str: str) -> None:
    """1h 수급 재판정 결과 기록 — 최초 1회만 (IS NULL 가드)."""
    conn.execute(
        "UPDATE levels SET touch_supply_1h=? WHERE id=? AND touch_supply_1h IS NULL",
        (supply_str, level_id),
    )


def expire_old(conn, max_age_sec: float, now: Optional[float] = None,
               long_age_sec: float = 0.0, long_min_tf_hours: float = 0.0) -> int:
    """수집 후 max_age_sec 지난 미터치 레벨을 expired 처리. 반환: 만료 건수.

    ⚠️ 기준은 '수집 시각'이다 — 게시 시각으로 바꾸지 말 것 (2026-07-27 실측 검증).
    HANDOFF 가 오래 "게시 7일 만료"로 적어와 한 번 게시 기준으로 바꿨다가 되돌렸다.
    근거:
      · 실제 터치 67건 중 9건(13.4%)이 게시 후 7일을 넘겨 터치됐고, 그 9건 전부
        수집 당시 이미 5.4~6.6일 된 글이었다. 즉 '오래 묵은 셋업'이 아니라
        우리가 늦게 주운 글이고, 수집 시점부터는 0.5~4.0일 만에 터치했다.
      · 늦은 터치가 성적이 나쁘지도 않다(게시 7일+ 승률 50%·평균 -0.21R vs
        0~3일 48%·-0.69R). 잘라낼 근거가 없다.
      · 게시 기준이면 수집이 늦어질수록 감시창이 깎여, 5~7일에 수집된 17.5% 는
        감시 시간이 하루도 안 남는다. 수집 지연(차단·순환)이 곧 기회 상실이 된다.
    수집 게이트(max_post_age_hours=168)가 있어 이 기준의 절대 상한은 자동으로
    게시 후 14일이다 — 실측 최장 터치가 10.5일이라 충분히 여유롭다."""
    now = now if now is not None else time.time()
    cutoff = now - max_age_sec
    # 2027-01-01: 글의 봉 단위가 long_min_tf_hours 이상(일봉·주봉)이면 long_age_sec 까지
    # 감시한다. 두 값이 0 이거나 봉 단위를 모르는 글은 종전(max_age_sec) 그대로.
    if long_age_sec and long_age_sec > max_age_sec and long_min_tf_hours:
        cur = conn.execute(
            "UPDATE levels SET status='expired', expired_at=? "
            "WHERE status IN ('watching','previewed') AND collected_at < ? "
            "AND (COALESCE(timeframe_hours, 0) < ? OR collected_at < ?)",
            (now, cutoff, long_min_tf_hours, now - long_age_sec),
        )
    else:
        cur = conn.execute(
            "UPDATE levels SET status='expired', expired_at=? "
            "WHERE status IN ('watching','previewed') AND collected_at < ?",
            (now, cutoff),
        )
    # 섀도 터치(재알림 방지용 전이만, 판정·통계 제외)도 수명이 다하면 만료 —
    # 안 하면 영구 잔류하며 stats() 의 touched 집계를 오염 (2026-07-26 감사 minor8).
    # expired_reason='shadow_touch' 를 기록해 untouched_expired(진짜 미터치)와 구분한다.
    cur2 = conn.execute(
        "UPDATE levels SET status='expired', expired_at=?, expired_reason='shadow_touch' "
        "WHERE status='touched' AND touched_at IS NULL AND collected_at < ?",
        (now, cutoff),
    )
    return cur.rowcount + cur2.rowcount


def expire_levels_for_coin(conn, coin_symbol: str, reason: str,
                           now: Optional[float] = None) -> int:
    """한 코인의 '알림 대기' 레벨을 사유와 함께 즉시 만료. 반환: 만료 건수.
    (2026-07-26 카드 #5 — 업비트 유의종목/거래지원 종료 공지 대응)

    대상은 watching/previewed 뿐이다. 미종결 touched 를 건드리지 않는 이유:
    ① 이미 알림이 나간 레벨이라 만료해도 '앞으로의 알림'을 막는 효과가 없고
    ② 판정 진행 중인 표본을 status 변경으로 판정 대상(get_unresolved_touched)에서
       빼버리면 승패가 조용히 유실돼 적중 DB 가 오염된다. 상장폐지로 시세 조회가
       끊긴 건은 _judge_outcomes 의 기존 '판정불능 제외' 경로가 이미 처리한다.
    outcome 이 이미 확정된 건도 당연히 손대지 않는다(불변 스냅샷 원칙)."""
    now = now if now is not None else time.time()
    cur = conn.execute(
        "UPDATE levels SET status='expired', expired_at=?, expired_reason=? "
        "WHERE coin_symbol=? AND status IN ('watching','previewed')",
        (now, reason, coin_symbol),
    )
    return cur.rowcount


def expire_levels_by_ids(conn, level_ids, reason: str,
                         now: Optional[float] = None) -> int:
    """지정한 '알림 대기' 레벨들을 사유와 함께 즉시 만료. 반환: 만료 건수.
    (2026-09-13 B1 — 감시 단계 진입가 sanity 방어선용)

    expire_levels_for_coin 과 같은 계약이다(대상은 watching/previewed 뿐, 미종결
    touched·종결 행은 절대 건드리지 않는다 — 그 함수 docstring 의 근거 그대로).
    다른 점은 선택 기준이 '코인'이 아니라 '행 id 목록'이라는 것뿐 — 같은 코인
    안에서도 엉터리 진입가 행만 골라 끊어내야 하기 때문이다.
    IN 절은 id 개수만큼 플레이스홀더를 만든다(한 회차 대상이 수십 건을 넘지 않음)."""
    ids = [int(i) for i in (level_ids or [])]
    if not ids:
        return 0
    now = now if now is not None else time.time()
    cur = conn.execute(
        "UPDATE levels SET status='expired', expired_at=?, expired_reason=? "
        f"WHERE id IN ({', '.join('?' for _ in ids)}) "
        "AND status IN ('watching','previewed')",
        (now, reason, *ids),
    )
    return cur.rowcount


def get_recent_bid_ask_ratios(conn, limit: int = 10) -> list:
    """최근 터치의 호가 매수/매도 잔량비 기록 (2026-07-26 카드 #19, 관찰 표시용).
    조회 전용 — 어떤 판정에도 쓰이지 않는다."""
    return [dict(r) for r in conn.execute(
        "SELECT coin_symbol, touched_at, touch_bid_ask_ratio, outcome FROM levels "
        "WHERE touch_bid_ask_ratio IS NOT NULL "
        "ORDER BY touched_at DESC LIMIT ?", (limit,)
    ).fetchall()]


def count_alerts_today(conn, coin_symbol: str, day_kst: str, kind: Optional[str] = None) -> int:
    q = "SELECT COUNT(*) AS n FROM alerts_log WHERE coin_symbol=? AND day_kst=?"
    params = [coin_symbol, day_kst]
    if kind:
        q += " AND kind=?"
        params.append(kind)
    return conn.execute(q, params).fetchone()["n"]


def count_all_alerts_today(conn, day_kst: str, kind: Optional[str] = None) -> int:
    """전체 코인 합산 하루 알림 건수 — 글로벌 일일 상한(alert_max_global_per_day) 판정용."""
    q = "SELECT COUNT(*) AS n FROM alerts_log WHERE day_kst=?"
    params: list = [day_kst]
    if kind:
        q += " AND kind=?"
        params.append(kind)
    return conn.execute(q, params).fetchone()["n"]


def recent_alert_exists(conn, coin_symbol: str, kind: str, level_ids: list,
                        since: float) -> bool:
    """같은 (코인, 종류, 레벨묶음) 알림이 since 이후에 이미 나갔는가 — 재발송 차단용.

    2026-07-28 실사고: 03:53·03:54 에 DOT·ENA 터치와 AAVE 예고가 각각 두 번 나갔다.
    회차 경합이 원인이다 — 뒤 회차가 앞 회차의 커밋 '이전' 상태로 체크아웃돼 상태
    전이(status='touched')를 못 본 채 같은 알림을 다시 보냈다. 같은 시각 TV 차단
    경보도 하루 1회 상한을 뚫고 두 번 나갔는데(카운터는 1로 남음), 그게 '앞 회차
    기록이 없는 DB를 읽었다'는 확정 증거다.

    levels.status 전이와 달리 alerts_log 는 append-only 라 경합 회차가 서로의 행을
    덮어쓰지 않는다 → 상태 전이보다 한 겹 더 단단한 방어선이다. level_ids 는
    record_alert 와 같은 방식(정렬 없이 그대로 콤마 결합)으로 맞춘다 — 같은
    클러스터면 호출부가 같은 순서로 넘긴다."""
    # 2026-07-28 수리: sorted() 로 순서 고정 — build_clusters 출력 순서 변화 시
    # 같은 클러스터가 다른 키를 만들어 재발송 차단이 조용히 무력화되는 것 방지.
    # alert_ledger._key 와 record_alert 세 곳 모두 동시 적용해야 계약이 유지된다.
    key = ",".join(str(i) for i in sorted(level_ids))
    row = conn.execute(
        "SELECT 1 FROM alerts_log WHERE coin_symbol=? AND kind=? AND level_ids=? "
        "AND sent_at >= ? LIMIT 1",
        (coin_symbol, kind, key, since),
    ).fetchone()
    return row is not None


def touch_alert_sent(conn, level_id: int) -> bool:
    """이 레벨이 포함된 터치 본알림이 실제 발송된 적 있는지 (S9 통합감사 M-2,
    2026-07-31 카드 확정). TP 단계 알림 게이트 전용 — 본알림이 억제(등급·B안)된
    신호는 목표 달성 알림도 내지 않는다. level_ids 가 콤마 CSV 라 경계를 포함해
    검색한다. 커밋백 실패로 alerts_log 가 유실된 회차는 이론상 위음성(알림 생략)
    가능 — 게이트 방향의 보수적 실패라 허용."""
    row = conn.execute(
        "SELECT 1 FROM alerts_log WHERE kind='touch' AND "
        "(','||level_ids||',') LIKE ? LIMIT 1",
        (f"%,{level_id},%",)).fetchone()
    return row is not None


def record_alert(conn, coin_symbol: str, kind: str, level_ids: list, day_kst: str,
                 now: Optional[float] = None, sent: int = 1) -> None:
    """알림 1건 기록. sent (2026-09-13 A안): 1=실제 텔레그램 발송, 0=기록만
    (tp_alert_send_enabled/news_alert_send_enabled OFF 로 발송을 생략한 경우).
    기본값 1 이라 기존 호출부는 무수정으로 종전 동작을 유지한다. 상한·중복·게이트
    판정은 sent 를 보지 않는다 — '사건이 일어났다'는 사실이 기록의 의미이기 때문."""
    conn.execute(
        "INSERT INTO alerts_log (coin_symbol, kind, level_ids, sent_at, day_kst, sent) "
        "VALUES (?,?,?,?,?,?)",
        (coin_symbol, kind, ",".join(str(i) for i in sorted(level_ids)),
         now if now is not None else time.time(), day_kst, 1 if sent else 0),
    )


# ── 뉴스 브리핑 대기열 (2026-09-13 A안) ──────────────────────────────


def queue_news_digest(conn, symbol: str, channel: str, summary: str,
                      url: str, day_kst: str, now: Optional[float] = None,
                      summary_en: Optional[str] = None,
                      posted_at: Optional[float] = None,
                      consumed: int = 0) -> None:
    """뉴스 1건을 아침 브리핑 대기열에 적재 (news_alert_send_enabled=False 경로).

    2026-09-27 뉴스 v2: summary_en(번역 전 영문 원문)·posted_at(채널 게시 시각)을 함께
    남긴다 — 브리핑이 원문에서 구조를 뽑고 게시 최신순으로 정렬한다.
    consumed=1 적재는 실시간 발송(news_alert_send_enabled=True) 경로가 **이미 보낸 글의
    URL 원장**으로 쓰는 용도다 — 브리핑 후보(consumed=0)에는 섞이지 않고, 재적재 차단
    (news_url_seen)만 이 행을 본다."""
    conn.execute(
        "INSERT INTO news_digest_queue (symbol, channel, summary, url, created_at, "
        "day_kst, consumed, summary_en, posted_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (symbol, channel, summary, url,
         now if now is not None else time.time(), day_kst, 1 if consumed else 0,
         summary_en, posted_at),
    )


def news_url_seen(conn, url: str, symbol: Optional[str] = None) -> bool:
    """같은 글이 이미 큐에 적재됐거나 소비(브리핑·실시간 발송)됐는가 (2026-09-27 S0).

    사고: 수집 창이 7일(max_post_age_hours=168)이라 채널 첫 페이지에 남은 옛 글이 매
    회차 뉴스 경로에 다시 들어오고, 이를 막던 건 코인 24h 쿨다운뿐이었다 — 09-21~27
    큐 34행 중 16행(47%)이 재적재였고 wolfoftrading/6440(ETH)은 6일 연속 실렸다.
    소비 여부와 무관하게 **한 번이라도 들어온 URL 은 다시 넣지 않는다.**
    symbol 을 주면 (URL, 심볼) 단위로 본다 — 운영에서 한 글은 한 심볼에만 매칭되므로
    URL 단독과 같고, 테스트 픽스처처럼 한 URL 을 여러 코인에 재사용하는 경우만 구분된다.
    빈 URL 은 판정 불가라 False(차단 안 함)."""
    if not url:
        return False
    if symbol:
        row = conn.execute("SELECT 1 FROM news_digest_queue WHERE url=? AND symbol=? LIMIT 1",
                           (url, symbol)).fetchone()
    else:
        row = conn.execute("SELECT 1 FROM news_digest_queue WHERE url=? LIMIT 1",
                           (url,)).fetchone()
    return row is not None


def get_news_digest(conn, limit: int = 5) -> list:
    """미소비 뉴스 큐 (오래된 순, 최대 limit 건). **날짜 조건 없음.**

    2026-09-14 수리: 종전엔 `day_kst='어제'` 로 걸렀는데, 뉴스는 실시간으로 들어와
    적재 시점의 날짜가 찍힌다 — 오늘 새벽 02:35 에 쌓인 뉴스는 day_kst='오늘' 이라
    오늘 아침 브리핑(어제 조회)에서 통째로 빠지고 **내일 아침에야** 나갔다(최대 31시간
    지연, 실측: 배포 다음 날 브리핑의 뉴스 0건). 소비 플래그(consumed)가 이미 중복을
    막으므로 날짜로 한 번 더 거를 이유가 없다 — "아직 안 보여준 것을 오래된 순으로"가
    이 큐의 유일한 정의다. 7일 지난 행은 prune_news_digest_queue 가 정리한다.

    오래된 순인 이유: 먼저 들어온 건이 '실시간이었다면 먼저 발송됐을 건'이라
    실시간 발송과 같은 순서를 재현한다."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM news_digest_queue WHERE consumed=0 "
        "ORDER BY created_at ASC, id ASC LIMIT ?", (limit,)).fetchall()]


def count_news_digest(conn) -> int:
    """미소비 뉴스 큐 총 건수 (limit 컷 '외 N건' 표기용). 날짜 조건 없음 —
    get_news_digest 와 같은 집합을 세야 '외 N건'이 맞는다."""
    return conn.execute(
        "SELECT COUNT(*) AS n FROM news_digest_queue WHERE consumed=0").fetchone()["n"]


def consume_news_digest(conn, ids: list) -> int:
    """브리핑에 실려 나간 큐 행을 소비 처리. 반환: 갱신 행 수."""
    if not ids:
        return 0
    qs = ",".join("?" for _ in ids)
    cur = conn.execute(
        f"UPDATE news_digest_queue SET consumed=1 WHERE id IN ({qs})",
        [int(i) for i in ids])
    return cur.rowcount


def prune_news_digest_queue(conn, now: Optional[float] = None,
                            keep_days: int = 9) -> int:
    """보존기간(기본 9일) 넘은 뉴스 큐 삭제 — DB 무한 증가 방지.
    (prune_daily_stats/prune_alerts_log 와 같은 '보존정책' 계열 함수)
    소비 여부와 무관하게 지운다 — 브리핑은 '어제' 것만 보므로 7일 지난 미소비
    행은 어차피 영원히 안 나간다(창을 놓친 날).

    2026-09-27 7 → 9일: 이 큐가 재적재 차단(news_url_seen)의 URL 원장도 겸한다.
    수집 창(max_post_age_hours=168, 7일)보다 짧거나 같으면, 적재 후 7일째에 행이
    지워진 순간 아직 수집 창 안에 있는 같은 글이 다시 들어올 수 있다(게시~적재
    지연만큼). 수집 창 + 여유 2일로 둔다."""
    now = now if now is not None else time.time()
    cur = conn.execute("DELETE FROM news_digest_queue WHERE created_at < ?",
                       (now - keep_days * 86400,))
    n = cur.rowcount
    if n:
        logger.info("[db] news_digest_queue %d건 정리(>%d일)", n, keep_days)
    return n


def get_tp_hits_since(conn, since: float) -> list:
    """`since`(epoch) **이후**의 TP 적중 기록(kind LIKE 'tp%')을 레벨별로 묶어 반환.

    아침 브리핑 "🏁 목표 도달" 블록 전용. alerts_log.level_ids 는 TP 알림
    경로에서 항상 단일 레벨 id 이므로(price_check 는 [lv["id"]] 로 기록) 그대로
    정수 변환해 levels 와 조인한다 — 변환 실패 행(뉴스처럼 채널명이 들어간 계약
    재사용 행)은 조용히 건너뛴다.

    2026-09-14 수리: 종전 시그니처는 `day_kst='어제'` 였다. 그런데 브리핑은 아침
    8~10시에 나가므로 **오늘 0~8시에 적중한 TP 는 day_kst 가 '오늘'** 이라 그날
    브리핑에서 빠지고 다음 날에야 실렸다(실측: 09-14 새벽 00:20~06:12 적중 4건이
    당일 브리핑에서 누락, 최대 32시간 지연). TP 실시간 발송을 끈 대가가 "다음 날
    아침 확인"인데 실제로는 "이틀 뒤"가 되던 셈이다. 직전 브리핑 발송 시각
    (meta.last_morning_brief_at) 이후로 창을 잡아 **누락도 중복도 없게** 한다.

    반환: [{coin, best_tp, tp_total, entry_usd, tps_usd, level_id}] — 같은 레벨이
    TP1·TP2 를 연달아 찍었으면 **최고 단계 1행**으로 접는다(사용자가 보고 싶은 건
    "어디까지 갔나"이지 단계별 이력이 아니다)."""
    rows = conn.execute(
        "SELECT level_ids, kind FROM alerts_log "
        "WHERE sent_at > ? AND kind LIKE 'tp%' ORDER BY sent_at ASC", (since,)
    ).fetchall()
    best: dict = {}
    for r in rows:
        try:
            lid = int(str(r["level_ids"]).strip())
        except (TypeError, ValueError):
            continue  # level_ids 계약 재사용 행(news 등) — TP 가 아님
        try:
            n = int(str(r["kind"])[2:])
        except (TypeError, ValueError):
            continue
        if n > best.get(lid, 0):
            best[lid] = n
    if not best:
        return []
    qs = ",".join("?" for _ in best)
    lv_rows = conn.execute(
        f"SELECT id, coin_symbol, entry_usd, tps_usd, tp_usd, tp_ladder_count "
        f"FROM levels WHERE id IN ({qs})", list(best.keys())).fetchall()
    out = []
    for lv in lv_rows:
        tps = []
        try:
            tps = [float(x) for x in json.loads(lv["tps_usd"] or "[]")]
        except (TypeError, ValueError):
            tps = []
        if not tps and lv["tp_usd"]:
            tps = [float(lv["tp_usd"])]
        out.append({
            "level_id": lv["id"],
            "coin": lv["coin_symbol"],
            "best_tp": best[lv["id"]],
            "tp_total": len(tps) or (lv["tp_ladder_count"] or 0),
            "entry_usd": lv["entry_usd"],
            "tps_usd": tps,
        })
    out.sort(key=lambda d: (-d["best_tp"], d["coin"]))
    return out


def record_feedback(conn, ref: str, vote: str, tg_user_id: Optional[str],
                    now: Optional[float] = None) -> None:
    """알림 반응 피드백 1건 기록 (2026-08-15 시험 운용). 같은 (ref, 유저)의
    재투표는 UPDATE — 사용자가 의견을 바꿀 수 있다(마지막 표가 남는다).
    내부 축적 전용 — 알림·필터·등급 어디에도 되먹임되지 않는다."""
    conn.execute(
        """INSERT INTO alert_feedback (ref, vote, tg_user_id, created_at)
           VALUES (?,?,?,?)
           ON CONFLICT(ref, tg_user_id) DO UPDATE SET
             vote=excluded.vote, created_at=excluded.created_at""",
        (ref, vote, tg_user_id, now if now is not None else time.time()),
    )


def get_meta(conn, key: str, default: Optional[str] = None) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def push_kimchi_history(conn, now: float, kimchi_pct: float,
                        window_hours: float = 6.0) -> Optional[float]:
    """김프 이력(meta JSON) 에 현재값 append 후 ~N시간 전 대비 델타(%p) 반환.

    2026-08-14 김프 급변 표기용. 추가 API 0콜 원칙 — 알림 발송 시점에만
    호출돼 이력이 쌓이므로, 비교 기준점은 [N-3h, N+2h] 창에서 N시간 전에
    가장 가까운 항목을 고른다(알림 간격이 성기면 창에 없음 → None → 화살표
    생략). 이력은 12시간 초과분을 잘라 meta 한 행으로 유지한다."""
    key = "kimchi_hist"
    try:
        hist = json.loads(get_meta(conn, key) or "[]")
    except (ValueError, TypeError):
        hist = []
    hist = [(ts, v) for ts, v in hist if now - ts <= 12 * 3600]
    target = now - window_hours * 3600
    lo, hi = target - 3 * 3600, target + 2 * 3600
    candidates = [(ts, v) for ts, v in hist if lo <= ts <= hi]
    delta = None
    if candidates:
        base_ts, base_v = min(candidates, key=lambda p: abs(p[0] - target))
        delta = kimchi_pct - base_v
    hist.append((now, kimchi_pct))
    set_meta(conn, key, json.dumps(hist))
    return delta


def meta_float(conn, key: str) -> float:
    """meta 값을 float 로 읽는다. 미존재/손상값은 0.0(run_cycle·audit_dump 공용
    주기 판정에서 "이력 없음"과 동일 취급하는 관례를 그대로 따른다)."""
    try:
        return float(get_meta(conn, key) or 0.0)
    except (TypeError, ValueError):
        return 0.0


# ── 터치 판정 로깅 + 자가검증 집계 (2026-08-07) ──────────────────────────
def record_touch_verdicts(conn, level_ids: list, supply, position,
                          ma200_above=None, cvd_ratio=None,
                          funding_rate=None, oi_pct=None,
                          long_short_ratio=None, top_trader_ratio=None,
                          taker_buy_sell_ratio=None,
                          stablecoin_mcap_b=None,
                          mtf_score=None,
                          token_unlock_pct=None) -> None:
    """터치 시점 내부 축적 데이터 일괄 기록. 모든 파라미터 None이면 해당 컬럼 미기록.
    최초 기록 우선(IS NULL 조건) — 재발송·경합에도 첫 표시값 보존."""
    if not level_ids:
        return
    ph = ",".join("?" * len(level_ids))
    for col, v in (("touch_supply_verdict", supply),
                   ("touch_position_verdict", position)):
        # 2026-08-08 재검토: 길이 검증 없이 v[1] 을 바로 읽으면 1원소
        # 튜플/리스트가 들어올 때 IndexError — send_ok 경로 예외는 그 회차의
        # 다른 미커밋 작업까지 통째로 롤백시킨다(위 자체성적 블록과 동일 위험군).
        # 계약 위반 입력은 이 로깅 전용 기능만 조용히 건너뛴다.
        if not v or len(v) < 2 or not v[0]:
            continue
        val = f"{v[0]}|{v[1] or ''}"
        conn.execute(
            f"UPDATE levels SET {col}=? WHERE id IN ({ph}) AND {col} IS NULL",
            (val, *level_ids),
        )
    if ma200_above is not None:
        conn.execute(
            f"UPDATE levels SET touch_ma200_above=? "
            f"WHERE id IN ({ph}) AND touch_ma200_above IS NULL",
            (1 if ma200_above else 0, *level_ids),
        )
    if cvd_ratio is not None:
        conn.execute(
            f"UPDATE levels SET touch_cvd_ratio=? "
            f"WHERE id IN ({ph}) AND touch_cvd_ratio IS NULL",
            (float(cvd_ratio), *level_ids),
        )
    if funding_rate is not None:
        conn.execute(
            f"UPDATE levels SET touch_funding_rate=? "
            f"WHERE id IN ({ph}) AND touch_funding_rate IS NULL",
            (float(funding_rate), *level_ids),
        )
    if oi_pct is not None:
        conn.execute(
            f"UPDATE levels SET touch_oi_pct=? "
            f"WHERE id IN ({ph}) AND touch_oi_pct IS NULL",
            (float(oi_pct), *level_ids),
        )
    for col, val in (("touch_long_short_ratio", long_short_ratio),
                     ("touch_top_trader_ratio", top_trader_ratio),
                     ("touch_taker_buy_sell_ratio", taker_buy_sell_ratio),
                     ("touch_stablecoin_mcap_b", stablecoin_mcap_b),
                     ("touch_token_unlock_pct", token_unlock_pct)):
        if val is not None:
            conn.execute(
                f"UPDATE levels SET {col}=? "
                f"WHERE id IN ({ph}) AND {col} IS NULL",
                (float(val), *level_ids),
            )
    if mtf_score is not None:
        conn.execute(
            f"UPDATE levels SET touch_mtf_score=? "
            f"WHERE id IN ({ph}) AND touch_mtf_score IS NULL",
            (int(mtf_score), *level_ids),
        )


def get_verdict_stats(conn) -> dict:
    """판정 라벨별 실측 수익률 집계 — 주간 리포트 '판정 검증' 섹션용.
    반환 {"supply": {라벨: {n, avg24, avg72}}, "position": {...}}.
    n 은 ret_24h 기록 완료 표본 수(24h 미도과 터치는 제외). 라벨은 저장값
    "라벨|근거" 의 앞부분."""
    out = {"supply": {}, "position": {}}
    for axis, col in (("supply", "touch_supply_verdict"),
                      ("position", "touch_position_verdict")):
        for r in conn.execute(
            f"""SELECT substr({col}, 1, instr({col}, '|') - 1) AS label,
                       COUNT(*) AS n, AVG(ret_24h) AS avg24, AVG(ret_72h) AS avg72
                FROM levels
                WHERE {col} IS NOT NULL AND ret_24h IS NOT NULL
                GROUP BY label""").fetchall():
            if r["label"]:
                out[axis][r["label"]] = {
                    "n": r["n"], "avg24": r["avg24"], "avg72": r["avg72"]}
    return out


# ── OI 스냅샷 (2026-08-07 수급 판정) ─────────────────────────────────────
OI_SNAP_RETENTION_SEC = 48 * 3600   # 24h 비교 + 여유
OI_BASELINE_WINDOW = (18 * 3600, 30 * 3600)  # '24h 전'으로 인정할 범위


def record_oi_snapshots(conn, rows: list, now: Optional[float] = None) -> None:
    """rows: [(coin_symbol, oi_usd), ...] 일괄 적재 + 보존기간 밖 프룬."""
    now = now if now is not None else time.time()
    conn.executemany(
        "INSERT INTO oi_history (coin_symbol, oi_usd, ts) VALUES (?,?,?)",
        [(sym, oi, now) for sym, oi in rows if oi is not None],
    )
    conn.execute("DELETE FROM oi_history WHERE ts < ?",
                 (now - OI_SNAP_RETENTION_SEC,))


def get_oi_baseline(conn, coin_symbol: str, now: Optional[float] = None):
    """~24h 전 OI (18~30h 창에서 24h 에 가장 가까운 스냅샷). 없으면 None —
    호출부는 OI 축 없이 펀딩 단독 판정으로 폴백한다."""
    now = now if now is not None else time.time()
    lo, hi = now - OI_BASELINE_WINDOW[1], now - OI_BASELINE_WINDOW[0]
    row = conn.execute(
        "SELECT oi_usd FROM oi_history WHERE coin_symbol=? AND ts BETWEEN ? AND ? "
        "ORDER BY ABS(ts - ?) LIMIT 1",
        (coin_symbol, lo, hi, now - 24 * 3600),
    ).fetchone()
    return row["oi_usd"] if row else None


def get_prev_oi_snapshot(conn, coin_symbol: str, before_ts: float):
    """OI 급증 판정용 — before_ts 이전 가장 최근 스냅샷(직전 시간당 값).
    없으면 None(첫 스냅샷·신규 감시 코인 — 급증 판정 보류)."""
    row = conn.execute(
        "SELECT oi_usd FROM oi_history WHERE coin_symbol=? AND ts < ? "
        "ORDER BY ts DESC LIMIT 1",
        (coin_symbol, before_ts),
    ).fetchone()
    return row["oi_usd"] if row else None


def get_oi_spike_last_alert(conn, coin_symbol: str):
    """이 코인의 마지막 OI 급증 알림 시각. 없으면 None."""
    row = conn.execute(
        "SELECT last_alert_at FROM oi_spike_state WHERE coin_symbol=?",
        (coin_symbol,),
    ).fetchone()
    return row["last_alert_at"] if row else None


def record_oi_spike_alert(conn, coin_symbol: str, now: float) -> None:
    conn.execute(
        "INSERT INTO oi_spike_state (coin_symbol, last_alert_at) VALUES (?,?) "
        "ON CONFLICT(coin_symbol) DO UPDATE SET last_alert_at=excluded.last_alert_at",
        (coin_symbol, now),
    )


def stats(conn) -> dict:
    """대시보드/아침요약/헬스체크용 요약."""
    def n(where):
        return conn.execute(f"SELECT COUNT(*) AS n FROM levels WHERE {where}").fetchone()["n"]
    return {
        "watching": n("status='watching'"),
        "previewed": n("status='previewed'"),
        "touched": n("status='touched'"),
        "expired": n("status='expired'"),
        "total": conn.execute("SELECT COUNT(*) AS n FROM levels").fetchone()["n"],
    }


# ── 관찰 집계 (스프린트5 알림량 관찰기, 2026-07-26) ──────────────────────
# "알림이 많다/적다"를 감이 아니라 숫자로 보기 위한 조용한 누적. 알림 발송과
# 무관하게 매 가격체크 회차(monitor.price_check.run_once)가 하루 1행을 갱신한다.

_DAILY_STATS_COLS = ("touches_total", "previews_total", "suppressed_grade",
                     "suppressed_cap", "suppressed_global_cap",
                     "suppressed_dup", "suppressed_send_fail",
                     "suppressed_grade_tp_penalty_only", "suppressed_tp_too_close",
                     "preview_dwell",
                     # 동시터치(같은 1분봉에 TP·SL 동시 도달) 재검사 결과.
                     # magnified = 체결내역으로 실제 순서를 복원해 확정한 건,
                     # unresolved = 체결내역을 보고도 판별 못 해 보수적 miss 로 남은 건,
                     # skipped = 예산/스위치/구간길이 때문에 체결내역을 못 본 건.
                     # magnified 비율이 곧 판정 신뢰도 지표이고, skipped 은 지표가
                     # 아니라 운영 신호다(예산·스위치를 손보면 줄어든다) — 그래서
                     # 분리한다(2026-07-26 감사 minor, Bar Magnifier 후속).
                     "ambiguous_magnified", "ambiguous_unresolved",
                     "ambiguous_skipped",
                     # TP 단계 알림이 본알림 무발송 게이트(M-2, 2026-08-01)로 차단된 건수.
                     "suppressed_tp_gate",
                     "suppressed_timeframe",
                     # 토큰 언락 경고 해당 터치 건수 (2026-08-14).
                     "token_unlock_warned",
                     # 감시 단계 진입가 sanity 만료 건수 (2026-09-13 B1).
                     "expired_entry_insane")


def bump_daily_stats(conn, day_kst: str, **deltas) -> None:
    """관찰 집계 증분 반영(회차당 1회 호출 권장 — 여러 클러스터분을 합산해서 넘긴다).
    deltas 키는 _DAILY_STATS_COLS 중 일부만 넘겨도 된다(나머지는 0 취급).
    전부 0이면 쓰기 자체를 생략한다(불필요한 커밋 소음 방지)."""
    vals = {c: int(deltas.get(c, 0)) for c in _DAILY_STATS_COLS}
    if not any(vals.values()):
        return
    conn.execute(
        f"""INSERT INTO daily_stats (day_kst, {', '.join(_DAILY_STATS_COLS)}, updated_at)
            VALUES (?, {', '.join('?' for _ in _DAILY_STATS_COLS)}, ?)
            ON CONFLICT(day_kst) DO UPDATE SET
              {', '.join(f'{c} = {c} + excluded.{c}' for c in _DAILY_STATS_COLS)},
              updated_at = excluded.updated_at""",
        (day_kst, *[vals[c] for c in _DAILY_STATS_COLS], time.time()),
    )


def prune_daily_stats(conn, now: Optional[float] = None, keep_days: int = 60) -> int:
    """보존기간(기본 60일) 넘은 관찰집계 삭제 — DB 무한 증가 방지. 반환: 삭제 행 수."""
    now = now if now is not None else time.time()
    cutoff_day = datetime.fromtimestamp(now - keep_days * 86400, tz=_KST).strftime("%Y-%m-%d")
    cur = conn.execute("DELETE FROM daily_stats WHERE day_kst < ?", (cutoff_day,))
    return cur.rowcount


def prune_raw_text(conn, now: Optional[float] = None, keep_days: int = 14) -> int:
    """종결(touched/expired) 레벨의 글 원문(raw_text)을 보존기간 후 비운다.
    반환: 비운 행 수. (prune_daily_stats 와 같은 '보존정책' 계열 함수)

    왜 비워도 되나: raw_text 의 유일한 소비처는 재파싱 자가치유(reparse_all)이고,
    그건 `status IN ('watching','previewed')` 인 활성 행만 본다. 업서트 경로의
    raw_text 갱신도 같은 조건이라(upsert_level) 종결 행의 원문은 런타임에서 다시
    읽힐 경로가 없다. 그런데 이 컬럼이 DB 용량의 절반 가까이를 차지하고, DB 는
    2분마다 레포에 바이너리로 통째 커밋되므로 그 무게가 매 커밋마다 반복된다.

    왜 종결 '전이 시점'이 아니라 주기 정리인가: 원문은 감사 덤프(ndjson)에 아카이브된
    뒤에만 지워야 한다(storage/audit_dump.py 참고 — 덤프 → 정리 순서가 안전장치다).
    전이 시점에 즉시 비우면 주 1회 덤프가 그 원문을 한 번도 못 본 채 영구 소실된다.
    보존기간(기본 14일)은 주간 덤프 주기(7일)의 2배 — 한 주 덤프가 실패해 백오프로
    밀려도 다음 주 덤프가 반드시 원문을 담고 지나간다.

    복원 불가 지점을 최소화하려고 조건을 좁게 잡는다:
      · status 가 종결(touched/expired)이고 (활성 행은 절대 건드리지 않는다)
      · 종결 시각(resolved_at > expired_at > touched_at > collected_at 순 폴백)이
        보존기간을 넘긴 행만. 섀도 터치(touched_at NULL)는 collected_at 로 떨어진다.
    """
    now = now if now is not None else time.time()
    cutoff = now - keep_days * 86400
    cur = conn.execute(
        "UPDATE levels SET raw_text=NULL "
        "WHERE raw_text IS NOT NULL AND status IN ('touched','expired') "
        "AND COALESCE(resolved_at, expired_at, touched_at, collected_at) < ?",
        (cutoff,),
    )
    return cur.rowcount


def prune_alerts_log(conn, keep_days: int = 30) -> int:
    """보존기간(기본 30일) 넘은 알림 발송 로그 삭제 — DB 무한 증가 방지.
    (prune_daily_stats/prune_raw_text 와 같은 '보존정책' 계열 함수)"""
    cutoff = time.time() - keep_days * 86400
    cur = conn.execute("DELETE FROM alerts_log WHERE sent_at < ?", (cutoff,))
    n = cur.rowcount
    if n:
        logger.info("[db] alerts_log %d건 정리(>%d일)", n, keep_days)
    return n


def get_daily_stats(conn, days: int = 30) -> list:
    """최근 N일 관찰집계 원본 행(날짜 내림차순). 화면 표시는 get_observation_report 권장."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM daily_stats ORDER BY day_kst DESC LIMIT ?", (days,)
    ).fetchall()]


def get_collected_counts_by_day(conn, days: int = 30) -> dict:
    """일자별(KST) 신규 수집 건수 — levels.collected_at 원본을 그대로 집계
    (별도 저장 없음, ACCURACY_DB_PLAN 원천 보존 원칙과 동일 취지)."""
    rows = conn.execute(
        "SELECT strftime('%Y-%m-%d', collected_at, 'unixepoch', '+9 hours') AS d, "
        "COUNT(*) AS n FROM levels GROUP BY d ORDER BY d DESC LIMIT ?", (days,)
    ).fetchall()
    return {r["d"]: r["n"] for r in rows}


def get_alerts_sent_by_day(conn, days: int = 30) -> dict:
    """일자별 **실제 발송** 알림 건수(sent=1, 전 kind 합계) — 기존 alerts_log 재활용,
    중복 집계 없음.

    2026-09-27 S2 (감사 P2-15): 종전엔 sent 조건이 없어 '기록만' 행(touch_no_tp·
    touch_deep·발송 OFF 된 tp/news, sent=0)까지 '발송'으로 셌다(159건). 기록 건수는
    get_alerts_recorded_by_day 로 분리했다. sent 컬럼이 없는 구세대 DB 는 그 시절
    행이 전부 실발송이므로 조건 없이 센다."""
    q = ("SELECT day_kst, COUNT(*) AS n FROM alerts_log {w}GROUP BY day_kst "
         "ORDER BY day_kst DESC LIMIT ?")
    try:
        rows = conn.execute(q.format(w="WHERE sent = 1 "), (days,)).fetchall()
    except sqlite3.OperationalError:
        rows = conn.execute(q.format(w=""), (days,)).fetchall()
    return {r["day_kst"]: r["n"] for r in rows}


def get_entry_alerts_sent_by_day(conn, days: int = 30) -> dict:
    """일자별 **진입 알림(터치·예고)** 실발송 건수 — 전환율 분자 전용 (2026-09-27 리뷰 F2).
    전 kind 발송(get_alerts_sent_by_day)은 뉴스·TP 알림까지 세어 '발송 ÷ (터치+예고)'
    전환율이 540% 같은 값이 됐다. 분모와 같은 사건 종류만 센다."""
    q = ("SELECT day_kst, COUNT(*) AS n FROM alerts_log "
         "WHERE kind IN ('touch','preview'){w} GROUP BY day_kst "
         "ORDER BY day_kst DESC LIMIT ?")
    try:
        rows = conn.execute(q.format(w=" AND sent = 1"), (days,)).fetchall()
    except sqlite3.OperationalError:
        rows = conn.execute(q.format(w=""), (days,)).fetchall()
    return {r["day_kst"]: r["n"] for r in rows}


def get_alerts_recorded_by_day(conn, days: int = 30) -> dict:
    """일자별 alerts_log **기록** 건수(발송 여부 무관) — 발송(sent=1)과 분리된
    칸(2026-09-27 S2 P2-15). 차이 = 기록만 하고 보내지 않은 억제·OFF 건."""
    rows = conn.execute(
        "SELECT day_kst, COUNT(*) AS n FROM alerts_log GROUP BY day_kst "
        "ORDER BY day_kst DESC LIMIT ?", (days,)
    ).fetchall()
    return {r["day_kst"]: r["n"] for r in rows}


def _json_list(raw) -> list:
    """JSON 문자열 → 숫자 리스트. 파싱 실패·None → 빈 리스트."""
    if not raw:
        return []
    try:
        return [x for x in json.loads(raw) if isinstance(x, (int, float))]
    except (ValueError, TypeError):
        return []


def json_str_list(raw) -> list:
    """JSON 문자열 → 문자열 리스트 (post_urls 등). 파싱 실패·None → 빈 리스트.
    2026-08-08 출처 링크 병합용 — _json_list 와 원소 타입만 다르다."""
    if not raw:
        return []
    try:
        return [x for x in json.loads(raw) if isinstance(x, str)]
    except (ValueError, TypeError):
        return []


def add_volume_watch(conn, ticker: str, coin_symbol: str, now: float,
                     band_low_krw: Optional[float] = None,
                     band_high_krw: Optional[float] = None,
                     tp1_krw: Optional[float] = None,
                     tp_count: Optional[int] = None,
                     tps_krw: Optional[str] = None,
                     post_urls: Optional[str] = None,
                     max_age_sec: Optional[float] = None) -> None:
    """터치 알림 발송 후 거래량 급증 감시 목록에 추가.

    이미 감시 중(alerted=0)이면 건드리지 않는다 — 기존 감시 타이머를 재설정하지 않아야
    "72h 내 한 번"이라는 창이 유지된다. 이미 발송된(alerted=1) 행이면 리셋한다 —
    같은 ticker 라도 새 터치는 새 감시 대상이다. 없으면 INSERT.

    band_*_krw (2026-07-31): 감시 제외 밴드 [진입가 -10%, TP1(없으면 +10%)],
    터치 시점 환율 KRW 고정. 활성 감시(alerted=0) 중 재터치는 타이머(added_at)는
    유지하되 **밴드는 합집합으로 확장**한다(low=min, high=max, NULL=무경계 우선) —
    2026-07-31 감사 major: 밴드를 첫 터치 것으로 고정하면 아래쪽 클러스터 재터치
    직후 현재가가 옛 밴드 밖이라 같은 회차의 밴드 이탈 판정이 방금 유효해진 감시를
    통째로 삭제했다(무성 커버리지 소실). 합집합이면 두 셋업 가격대를 모두 커버한다.

    tp1_krw/tp_count/tps_krw(2026-07-31→08-01 i-12): 급증 알림 표시용 스냅샷.
    활성 재터치는 밴드 합집합과 일관되게 TP 목록도 합집합 병합한다 — 확장된
    밴드에서 "다음 TP" 표시가 옛 셋업만 참조하는 불일치를 제거.

    max_age_sec(2026-07-31 2인검토 B-1): alerted=0 이지만 이미 감시창(72h)을 넘긴
    (아직 prune 전인) 행이 "활성" 분기로 빠지면 타이머가 안 갱신돼, 같은 회차
    말미의 prune 이 방금 재터치로 유효해진 감시를 삭제한다(무성 소실 잔존 변종,
    경합창 ~1회차). 창을 넘긴 행은 alerted=1 과 동일하게 전면 리셋한다.

    post_urls(2026-08-08 사용자 결정, JSON 문자열 리스트): 급증 알림에도 본알림과
    같은 출처 링크를 붙이기 위한 스냅샷. tps_krw 와 동일하게 활성 재터치는
    합집합 병합(여러 글이 같은 밴드에 겹치면 전부 보존)."""
    row = conn.execute(
        "SELECT alerted, added_at, band_low_krw, band_high_krw, tp1_krw, tp_count, "
        "tps_krw, post_urls "
        "FROM volume_watch WHERE ticker=?", (ticker,)).fetchone()
    stale = (row is not None and max_age_sec is not None
             and now - row["added_at"] > max_age_sec)
    if row is None:
        conn.execute(
            """INSERT INTO volume_watch (ticker, coin_symbol, added_at,
                                         band_low_krw, band_high_krw, tp1_krw,
                                         tp_count, tps_krw, post_urls)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (ticker, coin_symbol, now, band_low_krw, band_high_krw, tp1_krw,
             tp_count, tps_krw, post_urls))
    elif row["alerted"] or stale:
        # 발송 완료 후(또는 감시창을 넘긴 행에) 새 터치 — 새 감시로 전면 리셋
        # (타이머·밴드·TP·출처 모두)
        conn.execute(
            """UPDATE volume_watch SET coin_symbol=?, added_at=?, alerted=0,
                   alerted_at=NULL, band_low_krw=?, band_high_krw=?,
                   tp1_krw=?, tp_count=?, tps_krw=?, post_urls=?
               WHERE ticker=?""",
            (coin_symbol, now, band_low_krw, band_high_krw, tp1_krw, tp_count,
             tps_krw, post_urls, ticker))
    else:
        # 활성 감시 중 재터치 — 타이머 유지("72h 내 한 번" 창 보존), 밴드+TP+출처 합집합
        lo = (None if row["band_low_krw"] is None or band_low_krw is None
              else min(row["band_low_krw"], band_low_krw))
        hi = (None if row["band_high_krw"] is None or band_high_krw is None
              else max(row["band_high_krw"], band_high_krw))
        old_tps = _json_list(row["tps_krw"])
        new_tps = _json_list(tps_krw)
        if not old_tps and new_tps and row["tp1_krw"] is not None:
            old_tps = [row["tp1_krw"]]
        merged = sorted(set(old_tps + new_tps)) if (old_tps or new_tps) else []
        if merged:
            m_tps_krw = json.dumps(merged)
            m_tp1 = merged[0]
            m_count = len(merged)
        else:
            m_tps_krw = tps_krw if row["tps_krw"] is None else row["tps_krw"]
            m_tp1 = tp1_krw if row["tp1_krw"] is None else row["tp1_krw"]
            m_count = tp_count if row["tp_count"] is None else row["tp_count"]
        merged_urls = sorted(set(json_str_list(row["post_urls"])
                                 + json_str_list(post_urls)))
        m_urls = json.dumps(merged_urls) if merged_urls else row["post_urls"]
        conn.execute(
            """UPDATE volume_watch SET coin_symbol=?, band_low_krw=?, band_high_krw=?,
                   tp1_krw=?, tp_count=?, tps_krw=?, post_urls=?
               WHERE ticker=?""",
            (coin_symbol, lo, hi, m_tp1, m_count, m_tps_krw, m_urls, ticker))


def get_volume_watch_active(conn, now: float, max_age_sec: float) -> list:
    """미발송(alerted=0) 항목 중 max_age_sec 이내에 등록된 것만 반환."""
    cutoff = now - max_age_sec
    return [dict(r) for r in conn.execute(
        "SELECT ticker, coin_symbol, added_at, band_low_krw, band_high_krw, "
        "post_urls, "
        "tp1_krw, tp_count, tps_krw "
        "FROM volume_watch WHERE alerted=0 AND added_at >= ?", (cutoff,)
    ).fetchall()]


def remove_volume_watch(conn, ticker: str) -> None:
    """감시 즉시 종료 (2026-07-31 — 밴드 이탈 시 호출). 시간 만료(prune)와 별개."""
    conn.execute("DELETE FROM volume_watch WHERE ticker=?", (ticker,))


def mark_volume_alerted(conn, ticker: str, now: float) -> bool:
    """거래량 급증 알림 발송 완료 표시. 반환: CAS 성공 여부(True=이번 호출이
    실제로 표식을 세움, False=다른 회차가 이미 세워둠).

    CAS(2026-08-03 감사): 예전엔 조건 없는 UPDATE 라 동시 사이클 두 개가 모두
    active 를 읽고(get_volume_watch_active 는 alerted=0 필터) 각자 send + mark 하면
    같은 코인이 두 번 알림 나갔다. `AND alerted=0` 을 걸고 rowcount 로 게이팅해
    승자만 발송하도록 호출부가 판단할 수 있게 한다."""
    cur = conn.execute(
        "UPDATE volume_watch SET alerted=1, alerted_at=? "
        "WHERE ticker=? AND alerted=0",
        (now, ticker),
    )
    return cur.rowcount > 0


def prune_volume_watch(conn, now: float, max_age_sec: float) -> None:
    """만료(추가 후 max_age_sec 초과)된 항목 제거."""
    cutoff = now - max_age_sec
    conn.execute("DELETE FROM volume_watch WHERE added_at < ?", (cutoff,))


def get_observation_report(conn, days: int = 30) -> list:
    """관찰기 판단용 통합 뷰 — 일자별 [수집/터치/예고/발송/억제사유] 한 줄 요약.
    이번 스프린트는 '쌓기'까지가 범위라 아직 어디서도 호출하지 않지만, 다음
    스프린트의 주간 리포트 노출을 위해 조회 함수만 미리 준비해 둔다."""
    collected = get_collected_counts_by_day(conn, days)
    sent = get_alerts_sent_by_day(conn, days)
    recorded = get_alerts_recorded_by_day(conn, days)
    entry_sent = get_entry_alerts_sent_by_day(conn, days)
    stats_rows = get_daily_stats(conn, days)
    by_day = {r["day_kst"]: r for r in stats_rows}
    all_days = sorted(set(collected) | set(sent) | set(recorded) | set(by_day),
                      reverse=True)[:days]
    out = []
    for d in all_days:
        s = by_day.get(d, {})
        out.append({
            "day_kst": d,
            "collected": collected.get(d, 0),
            "touches_total": s.get("touches_total", 0),
            "previews_total": s.get("previews_total", 0),
            "alerts_sent": sent.get(d, 0),
            # 발송·기록 분리 (2026-09-27 S2 P2-15) — 기록 = sent 무관 alerts_log 행
            "alerts_recorded": recorded.get(d, 0),
            "entry_alerts_sent": entry_sent.get(d, 0),
            "suppressed_grade": s.get("suppressed_grade", 0),
            "suppressed_cap": s.get("suppressed_cap", 0),
            "suppressed_dup": s.get("suppressed_dup", 0),
            "suppressed_send_fail": s.get("suppressed_send_fail", 0),
            # suppressed_grade 의 부분집합(합산 대상 아님) - TP 거리 감점 효과 분리용
            "suppressed_grade_tp_penalty_only": s.get("suppressed_grade_tp_penalty_only", 0),
            # B안(2026-07-29) 마지막 TP 2% 미달 억제 카운터 (07-30 5%→2%)
            "suppressed_tp_too_close":          s.get("suppressed_tp_too_close", 0),
            # MAJOR-1(2026-07-26): 예고 체류 회차·Bar Magnifier 집계
            "preview_dwell":                    s.get("preview_dwell", 0),
            "ambiguous_magnified":              s.get("ambiguous_magnified", 0),
            "ambiguous_unresolved":             s.get("ambiguous_unresolved", 0),
            "ambiguous_skipped":                s.get("ambiguous_skipped", 0),
            # M-2(2026-08-01): TP 단계 알림이 본알림 게이트로 차단된 건수 — 리뷰 발견
            # (2026-08-01): 컬럼은 저장되는데 이 리포트에 빠져 있어 관찰 불가였다.
            "suppressed_tp_gate":                s.get("suppressed_tp_gate", 0),
            "suppressed_timeframe":              s.get("suppressed_timeframe", 0),
            # 글로벌 일일 상한 억제 — suppressed_cap(코인당)과 별개 (2026-08-16 Fix)
            "suppressed_global_cap":             s.get("suppressed_global_cap", 0),
            # 토큰 언락 경고 표시 건수 (억제 아님) (2026-08-16 Fix)
            "token_unlock_warned":               s.get("token_unlock_warned", 0),
            # 감시 단계 진입가 sanity 만료 건수 (억제 아님) (2026-09-13 B1)
            "expired_entry_insane":              s.get("expired_entry_insane", 0),
        })
    return out
