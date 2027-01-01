"""
업비트 공개(quotation) REST — 인증 불필요. 이 봇이 업비트 개인 API 키를 쓰지 않는 것은
보안 설계다(README) — 여기에 인증을 추가하지 말 것.

한도: 시세 REST 초당 10회(IP). 배치 ticker 는 1콜, 캔들은 마켓당 1콜이라
candle 호출만 페이싱(0.12s)한다.

2026-07-26 실측: 레이트리밋 그룹은 엔드포인트별로 분리돼 있다
(`Remaining-Req` 헤더: ticker=`group=ticker`, 캔들=`group=candles`,
체결내역=`group=crix-trades`, 각각 min=600; sec=10). 즉 아래 fetch_trades_window 는
캔들/시세 예산을 전혀 갉아먹지 않는다.
"""

import logging
import time
from datetime import datetime, timezone
from typing import Optional

import requests

logger = logging.getLogger("alert.upbit")

_BASE = "https://api.upbit.com/v1"
_CANDLE_PACE_SEC = 0.12  # 초당 ~8콜 (한도 10의 80%)


def bithumb_gap_pct(symbol: str, upbit_krw, timeout: float):
    """(업비트가 − 빗썸가)/빗썸가 ×100. 빗썸 미상장·조회 실패면 None (2027-01-01, 기록 전용)."""
    if not upbit_krw:
        return None
    r = requests.get(f"https://api.bithumb.com/public/ticker/{symbol}_KRW", timeout=timeout)
    if r.status_code != 200:
        return None
    j = r.json()
    if str(j.get("status")) != "0000":
        return None
    px = float((j.get("data") or {}).get("closing_price") or 0)
    return round((float(upbit_krw) - px) / px * 100, 3) if px > 0 else None


# 직전 fetch_prices 응답의 부산물 {market: 당일 변동폭 비율} (2027-01-01 변동 폭 묶음 범위).
# (고가−저가)/전일 종가. 같은 1콜 응답에서 얻으므로 추가 호출 0. 조회 실패·미조회면 빈 dict.
_last_day_ranges: dict = {}


def last_day_ranges() -> dict:
    return dict(_last_day_ranges)


def _keep_day_ranges(rows) -> None:
    global _last_day_ranges
    out = {}
    for t in rows or []:
        try:
            pc = float(t.get("prev_closing_price") or 0)
            if pc > 0:
                out[t["market"]] = (float(t["high_price"]) - float(t["low_price"])) / pc
        except (KeyError, TypeError, ValueError):
            continue
    _last_day_ranges = out


def fetch_prices(markets: list, timeout: float) -> dict:
    """여러 마켓 현재가를 1콜로. 반환 {market: price}.
    배치 400/404(상폐 종목 포함 시) 시 개별 재시도로 유효 마켓 구제."""
    if not markets:
        return {}
    try:
        resp = requests.get(
            f"{_BASE}/ticker", params={"markets": ",".join(markets)}, timeout=timeout
        )
        resp.raise_for_status()
        _rows = resp.json()
        _keep_day_ranges(_rows)
        return {t["market"]: float(t["trade_price"]) for t in _rows}
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 429:
            logger.warning("[upbit] 현재가 429 — 1초 대기 후 재시도")
            time.sleep(1.0)
            try:
                resp2 = requests.get(
                    f"{_BASE}/ticker", params={"markets": ",".join(markets)}, timeout=timeout)
                resp2.raise_for_status()
                return {t["market"]: float(t["trade_price"]) for t in resp2.json()}
            except Exception as e2:  # noqa: BLE001
                logger.warning("[upbit] 현재가 429 재시도 실패: %s", e2)
            return {}
        if e.response is not None and e.response.status_code in (400, 404):
            logger.warning(
                "[upbit] 현재가 배치 HTTP %s - 상폐 종목 의심, 개별 재시도(%d마켓)",
                e.response.status_code, len(markets))
            result = {}
            for mkt in markets:
                # 2026-08-01 검토 수정: 개별 재시도도 배치와 같은 ticker 레이트리밋
                # 그룹을 쓴다(모듈 docstring 참고) — 페이싱 없이 마켓 수만큼 연속
                # 호출하면(활성+미종결 수십 개) 10회/초 한도를 넘겨 429 를 유발할 수
                # 있었다. 다른 함수들과 동일하게 매 콜마다 페이싱한다.
                time.sleep(_CANDLE_PACE_SEC)
                try:
                    r = requests.get(
                        f"{_BASE}/ticker", params={"markets": mkt}, timeout=timeout)
                    if r.status_code == 200:
                        data = r.json()
                        if data:
                            result[mkt] = float(data[0]["trade_price"])
                    elif r.status_code in (400, 404):
                        logger.info("[upbit] %s 상폐/미지원 마켓 제외", mkt)
                    else:
                        logger.warning("[upbit] %s 개별 재조회 HTTP %s", mkt, r.status_code)
                except Exception as e:  # noqa: BLE001
                    logger.warning("[upbit] %s 개별 재조회 실패: %s", mkt, e)
            return result
        logger.warning("[upbit] 현재가 조회 실패: %s", e)
        return {}
    except Exception as e:  # noqa: BLE001
        logger.warning("[upbit] 현재가 조회 실패: %s", e)
        return {}


def fetch_change_rate(market: str, timeout: float) -> Optional[float]:
    """단일 마켓의 24h 등락률(signed_change_rate, 소수 예 -0.023 = -2.3%).
    거래량 급증 알림에서 스냅샷 시점 등락 컨텍스트 표기용(2026-08-19). 실패 시 None."""
    try:
        resp = requests.get(f"{_BASE}/ticker", params={"markets": market}, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        if data:
            return float(data[0].get("signed_change_rate", 0.0))
    except Exception as e:  # noqa: BLE001
        logger.warning("[upbit] %s 등락률 조회 실패(무시): %s", market, e)
    return None


# ── 업비트 시장경보 (2026-09-27 알림 항목 v3: ⚠️ 업비트 주의) ──────────────
# /v1/market/all?isDetails=true 실측(2026-09-27) 응답 필드:
#   market_event.warning  (bool)  — 투자유의 종목 지정
#   market_event.caution  (dict)  — 투자주의 종목 사유별 bool 5종(아래 순서 고정)
# 구 필드 market_warning("NONE"|"CAUTION")은 현재 응답에 없다(KRW 289마켓 전부
# 부재) — 되살아날 경우를 대비해 "CAUTION" 이면 유의로 함께 인정한다.
UPBIT_CAUTION_KEYS = (
    "PRICE_FLUCTUATIONS",               # 가격 급등락
    "TRADING_VOLUME_SOARING",           # 거래량 급등
    "DEPOSIT_AMOUNT_SOARING",           # 입금량 급등
    "GLOBAL_PRICE_DIFFERENCES",         # 글로벌 시세 차이
    "CONCENTRATION_OF_SMALL_ACCOUNTS",  # 소수 계정 거래 집중
)
UPBIT_WARNING_CODE = "WARNING"          # 투자유의 지정

# 직전 fetch_volume_ranks 호출이 함께 얻은 경보 목록 {market: [코드...]}.
# None = 이번 조회 실패/미조회(= "경고 없음"과 구분). 호출부는 fetch_volume_ranks
# 직후에 last_market_warnings() 로 읽는다 — 같은 1콜 응답의 부산물이라 추가 콜 0.
_last_warnings: Optional[dict] = None


def parse_market_warning(entry: dict) -> list:
    """market/all(isDetails=true) 한 항목 → 경보 코드 목록(없으면 []).
    순서: WARNING(유의) 먼저, 이어서 UPBIT_CAUTION_KEYS 순서의 참인 사유."""
    codes = []
    ev = (entry or {}).get("market_event") or {}
    if ev.get("warning") is True or (entry or {}).get("market_warning") == "CAUTION":
        codes.append(UPBIT_WARNING_CODE)
    caution = ev.get("caution") or {}
    for k in UPBIT_CAUTION_KEYS:
        if caution.get(k) is True:
            codes.append(k)
    return codes


# 알트 상승 비율(시장 폭, 2026-09-27 대표 확정) — 같은 배치 ticker 응답에서 BTC 를 뺀
# KRW 종목 중 signed_change_rate > 0 비율(%). 추가 콜 0. None = 조회 실패/미조회.
_last_alt_breadth: Optional[float] = None


def alt_breadth(tickers: list) -> Optional[float]:
    """배치 ticker 응답 → BTC 제외 KRW 종목 중 24h 등락률 > 0 비율(%). 표본 없으면 None."""
    rates = []
    for t in tickers or []:
        m = t.get("market") or ""
        if not m.startswith("KRW-") or m == "KRW-BTC":
            continue
        r = t.get("signed_change_rate")
        if r is None:
            continue
        rates.append(float(r))
    if not rates:
        return None
    return sum(1 for r in rates if r > 0) / len(rates) * 100.0


def last_alt_breadth() -> Optional[float]:
    """직전 fetch_volume_ranks 가 같은 응답에서 계산한 알트 상승 비율(%) 또는 None."""
    return _last_alt_breadth


def last_market_warnings() -> Optional[dict]:
    """직전 fetch_volume_ranks 가 얻은 {market: [경보코드]} (경보 없는 마켓은 키 없음).
    조회 실패·미조회면 None."""
    return _last_warnings


def fetch_volume_ranks(timeout: float) -> dict:
    """업비트 KRW 전 마켓의 24h 거래대금 순위. 반환 {market: rank(1부터)}. 실패 시 {}.
    알림 발송 시점에만 호출(2콜: 마켓목록 + 배치 ticker) — 조회 시점 기준 순위.

    2026-09-27: 마켓목록을 isDetails=true 로 받아 시장경보(유의·주의)를 같은 응답에서
    얻는다(추가 콜 0). 결과는 last_market_warnings() 로 노출 — 반환 형태는 불변."""
    global _last_warnings, _last_alt_breadth
    _last_warnings = None
    _last_alt_breadth = None
    try:
        resp = requests.get(f"{_BASE}/market/all", params={"isDetails": "true"}, timeout=timeout)
        resp.raise_for_status()
        _all = resp.json()
        markets = [m["market"] for m in _all if m["market"].startswith("KRW-")]
        try:
            _w = {}
            for m in _all:
                if m["market"].startswith("KRW-"):
                    codes = parse_market_warning(m)
                    if codes:
                        _w[m["market"]] = codes
            _last_warnings = _w
        except Exception as e:  # noqa: BLE001 - 경보는 부가 정보, 순위는 계속
            logger.warning("[upbit] 시장경보 파싱 실패(무시): %s", e)
        resp = requests.get(f"{_BASE}/ticker", params={"markets": ",".join(markets)}, timeout=timeout)
        resp.raise_for_status()
        _tk = resp.json()
        try:
            _last_alt_breadth = alt_breadth(_tk)
        except Exception as e:  # noqa: BLE001 - 부가 정보, 순위는 계속
            logger.warning("[upbit] 알트 상승 비율 계산 실패(무시): %s", e)
        vols = [(t["market"], float(t.get("acc_trade_price_24h") or 0)) for t in _tk]
        vols.sort(key=lambda x: x[1], reverse=True)
        return {market: i + 1 for i, (market, _) in enumerate(vols)}
    except Exception as e:  # noqa: BLE001
        logger.warning("[upbit] 거래량 순위 조회 실패: %s", e)
        return {}


_ORDERBOOK_PACE_SEC = 0.12  # 초당 ~8콜 (한도 10의 80%) — 실측 헤더상 별도 그룹


_RVOL_MIN_COMPLETED = 12  # 완결 60분봉이 이보다 적으면 평균 신뢰 불가(신규상장 가드)


def fetch_rvol_1h(market: str, timeout: float) -> Optional[dict]:
    """최근 1시간 거래대금 + 직전 20시간(완결 60분봉) 시간당 평균 거래대금 (KRW).
    반환: {'last_60m': float, 'avg_20h': float} | None.
    2콜: /v1/candles/minutes/1 + /v1/candles/minutes/60 — 거래량 급증 감시
    (Feature 4, 2026-07-31 RVOL 지표 교체) 전용.

    시간창·완결 판정은 인덱스가 아니라 candle_date_time_utc 기반이다:
    - 업비트는 무거래 분에 캔들을 만들지 않아 "1분봉 60개"가 60분을 보장하지 않는다
      (fetch_range_since 2026-07-26 재감사 #9 와 동일 함정) → now-3600 시간창 필터.
      무거래 분은 자연히 0 취급(합산에서 빠짐). count=61 = 60분 창 내 캔들 수의
      상한(분 경계 직후 61개 케이스 포함, B-3) — 추가 페이징 불필요.
    - 60분봉 분모 창은 [now-21h, now-1h] **종료 기준** — 진행 중 캔들은 물론,
      직전 완결봉 1개도 제외한다(start+3600 <= now-3600). 직전 완결봉은 분자
      (최근 60분 롤링)와 최대 59분 겹쳐, 정각 직후 판정 시 급증 거래량이 분모를
      끌어올려 ratio 를 스스로 희석했다(2026-07-31 감사 minor — 표준 RVOL 처럼
      분자·분모 구간을 분리). 평균은 "창 내 완결봉 평균"이다 — 무거래 시간
      (캔들 미생성)은 0 이 아니라 표본에서 제외돼 저유동 마켓에서 평균이 다소
      높게(=판정이 보수적으로) 나온다. 의도된 방향(위양성 억제 우선).
    - 시간창 하한(now-21h)은 저유동 마켓에서 count 가 아주 먼 과거까지 확대돼
      평균이 낡은 시장 국면으로 오염되는 것을 방지. 완결 12개 미만이면
      None(신규상장/저유동 가드 — 호출부가 조용히 skip).
    - 두 except 경로도 페이싱 슬립을 지킨다 — 감시 루프에서 API 장애 시 무페이싱
      연사로 스로틀을 연장시키지 않기 위함(fetch_range_since 관례와 동일)."""
    now_ts = datetime.now(timezone.utc).timestamp()

    try:
        resp = requests.get(
            f"{_BASE}/candles/minutes/1",
            # count=61 (2026-07-31 2인검토 B-3): now 가 분 경계 직후면 60분 창을
            # 통과하는 캔들이 61개가 될 수 있어, 60이면 최고령 1분이 절단됐다
            # (과소집계 = 보수 방향이지만 굳이 잃을 이유 없음). 여분 1개는
            # 시간창 필터가 걸러낸다.
            params={"market": market, "count": 61}, timeout=timeout)
        resp.raise_for_status()
        candles = resp.json()
        time.sleep(_CANDLE_PACE_SEC)
        last_60m = 0.0
        for c in candles:
            start = datetime.fromisoformat(c["candle_date_time_utc"]).replace(
                tzinfo=timezone.utc).timestamp()
            if start >= now_ts - 3600:
                last_60m += float(c.get("candle_acc_trade_price") or 0)
    except Exception as e:  # noqa: BLE001
        time.sleep(_CANDLE_PACE_SEC)
        logger.warning("[upbit] %s 최근 1시간 거래대금 조회 실패: %s", market, e)
        return None

    try:
        resp = requests.get(
            f"{_BASE}/candles/minutes/60",
            params={"market": market, "count": 22}, timeout=timeout)
        resp.raise_for_status()
        candles = resp.json()
        time.sleep(_CANDLE_PACE_SEC)
        completed = []
        for c in candles:
            start = datetime.fromisoformat(c["candle_date_time_utc"]).replace(
                tzinfo=timezone.utc).timestamp()
            # 종료가 1시간 이상 지난 완결봉만 — 직전 완결봉은 분자와 겹쳐 제외
            if start + 3600 <= now_ts - 3600 and start >= now_ts - 21 * 3600:
                completed.append(float(c.get("candle_acc_trade_price") or 0))
        if len(completed) < _RVOL_MIN_COMPLETED:
            return None
        avg_20h = sum(completed) / len(completed)
    except Exception as e:  # noqa: BLE001
        time.sleep(_CANDLE_PACE_SEC)
        logger.warning("[upbit] %s 20시간 60분봉 조회 실패: %s", market, e)
        return None

    return {"last_60m": last_60m, "avg_20h": avg_20h}


def fetch_orderbook_ratio(market: str, timeout: float) -> Optional[float]:
    """호가 매수/매도 잔량비 = total_bid_size / total_ask_size. 실패 시 None.

    왜 ticker 가 아니라 호가인가 (2026-07-26 실증): 기획 카드 #18 은 REST
    /v1/ticker 의 acc_bid_volume/acc_ask_volume 를 재활용해 **API 호출 0회 증가**로
    체결강도를 얻자는 안이었는데, 무인증 실측 결과 그 두 필드는 REST ticker 응답에
    아예 없다(웹소켓 ticker 전용). 확인된 응답 키는 acc_trade_price/volume(_24h) 계열
    뿐이라 매수·매도를 가를 방법이 없다 → 폴백 카드 #19 채택.

    비용: 터치 확정 시에만 1콜. 터치는 레벨당 생애 1회뿐이라 호출량이 극소하고,
    실측 `Remaining-Req` 헤더가 `group=orderbook; min=600; sec=9` 로 ticker/캔들과
    레이트리밋 그룹이 분리돼 있어 판정용 예산을 전혀 갉아먹지 않는다.

    2026-08-14 승격: 기록 + 수급 판정 보정 입력. 수치 자체는 여전히 알림
    본문·필터·등급에 노출하지 않고, derive_supply_verdict 의 라벨 이동에만
    관여한다(내부 기준선 원칙)."""
    try:
        resp = requests.get(
            f"{_BASE}/orderbook", params={"markets": market}, timeout=timeout
        )
        resp.raise_for_status()
        data = resp.json()
        time.sleep(_ORDERBOOK_PACE_SEC)
        if not data:
            return None
        book = data[0]
        bid = float(book.get("total_bid_size") or 0)
        ask = float(book.get("total_ask_size") or 0)
        if ask <= 0 or bid <= 0:
            return None     # 한쪽 잔량이 0 이면 비율이 무의미(또는 0 나눗셈)
        return bid / ask
    except Exception as e:  # noqa: BLE001 - 관찰 기록 실패가 터치 처리를 막으면 안 됨
        # 2026-08-08 재검토: 예외 경로도 페이싱 지킴(fetch_rvol_1h 관례와 통일) —
        # 터치 몰림 구간(API 장애와 겹치는 바로 그 상황)에서 무페이싱 연사로
        # 스로틀을 스스로 연장시키지 않기 위함.
        time.sleep(_ORDERBOOK_PACE_SEC)
        logger.warning("[upbit] %s 호가 조회 실패: %s", market, e)
        return None


def fetch_week52(market: str, timeout: float) -> Optional[tuple]:
    """52주 고가/저가 (KRW) — 주봉 52개의 최고 high / 최저 low. 실패 시 None.
    알림 발송 시에만 호출(회당 1콜)되므로 한도 부담 없음.

    반환 (고가, 저가, 주봉 개수) — 2026-09-27 S2 D6: 상장 1년 미만 코인은 주봉이
    52개보다 적은데 알림이 '52주'라 불렀다(TAO 28주 등). 개수를 함께 돌려 렌더러가
    52 미만이면 '상장후'로 표기한다. 렌더러는 2원소 튜플(구 호출부)도 받는다."""
    try:
        resp = requests.get(
            f"{_BASE}/candles/weeks",
            params={"market": market, "count": 52},
            timeout=timeout,
        )
        resp.raise_for_status()
        candles = resp.json()
        time.sleep(_CANDLE_PACE_SEC)
        if not candles:
            return None
        high = max(float(c["high_price"]) for c in candles)
        low = min(float(c["low_price"]) for c in candles)
        return (high, low, len(candles))
    except Exception as e:  # noqa: BLE001
        # 2026-08-08 재검토: 예외 경로도 페이싱(fetch_rvol_1h 관례 통일).
        time.sleep(_CANDLE_PACE_SEC)
        logger.warning("[upbit] %s 52주 조회 실패: %s", market, e)
        return None


# ── RSI 자리 판정 (2026-08-07 사용자 결정: 판정+숫자 한 줄) ────────────────
RSI_PERIOD = 14


def _wilder_rsi(closes: list, period: int = RSI_PERIOD) -> Optional[float]:
    """Wilder 평활 RSI — TradingView/업계 표준과 동일 방식.
    closes: 과거→최신 순 종가. 표본 < period+1 이면 None.
    단순이동평균(SMA) RSI 와 값이 갈리므로 방식 주석 고정: 첫 평균은 SMA,
    이후 avg = (prev*(period-1) + cur) / period (Wilder smoothing)."""
    if not closes or len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        if d >= 0:
            gains += d
        else:
            losses -= d
    avg_gain, avg_loss = gains / period, losses / period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        g = d if d > 0 else 0.0
        l = -d if d < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def _fetch_ohlc(market: str, unit: str, count: int, timeout: float) -> Optional[list]:
    """캔들 (고가, 저가, 종가, 거래대금, 시작epoch) 튜플 목록(과거→최신).
    unit: 'days'|'weeks'. 실패 시 None. 소비처는 인덱스로 접근할 것(언패킹 금지 —
    2026-09-27 튜플 끝 확장).

    (2026-08-16 Tier2) 종전 _fetch_closes 의 요청·페이싱 경로를 그대로 흡수한
    분리다 — ATR 은 OHLC 가 필요한데, 같은 1콜 응답에 종가(RSI/MA용)와 고저가가
    함께 들어 있으므로 일봉을 두 번 부르지 않고 여기서 한 번에 얻는다
    (_fetch_closes 는 아래에서 이 함수에 위임 — API 콜 수 종전과 동일)."""
    try:
        resp = requests.get(
            f"{_BASE}/candles/{unit}",
            params={"market": market, "count": count},
            timeout=timeout,
        )
        resp.raise_for_status()
        candles = resp.json()
        time.sleep(_CANDLE_PACE_SEC)
        if not candles:
            return None
        # 업비트 응답은 최신→과거 순 → 뒤집어 시간순으로.
        # 캔들별 가드 (2026-08-16 리뷰 Fix7): 종전엔 결측 캔들 하나가 컴프리헨션
        # 전체를 KeyError/TypeError 로 죽여 200개가 통째로 None — RSI/MA/ATR/레짐
        # 소비처 전부가 한 번에 실종됐다. 이제 필드 결손 캔들만 건너뛰고 나머지를
        # 살린다 — 소비처는 표본 부족 시 각자 None 으로 우아하게 강등(종전 설계).
        # 튜플 확장 (2026-09-27 알림 항목 v3): (고, 저, 종, 거래대금KRW, 캔들시작 epoch)
        # — **끝에만** 붙였다. 앞 3원소 인덱스(ATR·ADX·RSI·MA 소비처)는 불변.
        # [3] candle_acc_trade_price 결측이면 None, [4] candle_date_time_utc 파싱 실패면 None.
        out = []
        for c in reversed(candles):
            h, l, tp = c.get("high_price"), c.get("low_price"), c.get("trade_price")
            if h is None or l is None or tp is None:
                continue  # 결측 캔들 스킵 — 나머지는 유효
            _acc = c.get("candle_acc_trade_price")
            out.append((float(h), float(l), float(tp),
                        float(_acc) if _acc is not None else None,
                        _candle_start_ts(c.get("candle_date_time_utc"))))
        if len(out) < 2:
            return None  # 쓸만한 캔들 2개 미만 — 지표 계산 무의미(종전 None 동작)
        return out
    except Exception as e:  # noqa: BLE001
        # 2026-08-08 재검토: 예외 경로도 페이싱(fetch_rvol_1h 관례 통일) — RSI/MA
        # 4콜(일·주·4h·MA)이 이 함수를 공유해 실패 연쇄 시 무페이싱 연사 위험이
        # 특히 컸던 지점.
        time.sleep(_CANDLE_PACE_SEC)
        logger.warning("[upbit] %s %s 캔들 조회 실패: %s", market, unit, e)
        return None


def _candle_start_ts(s) -> Optional[float]:
    """업비트 candle_date_time_utc('2026-09-27T00:00:00') → epoch 초. 실패 시 None."""
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


# ── 일봉 기반 알림 항목 (2026-09-27 알림 항목 v3) ─────────────────────────
# 백테스트(msgitems_R1_backtest)와 같은 정의: **터치 시점 이전에 완성된 일봉만**
# 쓴다. 업비트 일봉은 UTC 00:00(=KST 09:00) 경계 — 캔들 시작+24h ≤ now 인 봉이
# 완성봉이다. 진행 중인 오늘 봉은 제외(현재 시각이 아니라 인자 now_ts 로 판정 —
# 테스트는 고정 픽스처로 경계 전·후·경계를 검증한다).
# 이름 주의: 60분봉 기반 fetch_rvol_1h(최근 1h ÷ 20h)와 다른 지표다 — rvol_d20.
_DAY_SEC = 86400
RVOL_D20_LOOKBACK = 20
LOW30_LOOKBACK = 30


def completed_daily(ohlc, now_ts: float) -> list:
    """일봉 목록 중 now_ts 시점에 **완성된** 봉만(과거→최신). 시작시각 없는 봉 제외."""
    if not ohlc or now_ts is None:
        return []
    out = []
    for c in ohlc:
        if len(c) < 5 or c[4] is None:
            continue
        if c[4] + _DAY_SEC <= now_ts:
            out.append(c)
    return out


def rvol_d20(ohlc, now_ts: float) -> Optional[float]:
    """전일 완성봉 거래대금 ÷ 그 직전 20개 완성봉 평균 거래대금. 표본 부족·0 이면 None."""
    done = completed_daily(ohlc, now_ts)
    if len(done) < RVOL_D20_LOOKBACK + 1:
        return None
    last = done[-1][3]
    prev = [c[3] for c in done[-(RVOL_D20_LOOKBACK + 1):-1]]
    if last is None or any(v is None for v in prev):
        return None
    avg = sum(prev) / len(prev)
    if avg <= 0:
        return None
    return last / avg


def low30_pct(ohlc, now_ts: float, price: float) -> Optional[float]:
    """현재가의 직전 30개 완성 일봉 최저가 대비 %. 표본 30 미만·가격 없음이면 None."""
    if not price or price <= 0:
        return None
    done = completed_daily(ohlc, now_ts)
    if len(done) < LOW30_LOOKBACK:
        return None
    low = min(c[1] for c in done[-LOW30_LOOKBACK:])
    if low <= 0:
        return None
    return (price / low - 1.0) * 100.0


def daily_items(ohlc, now_ts: float, price: float) -> dict:
    """알림·스냅샷용 일봉 항목 일괄 계산. 실패는 값별 None (예외 없음)."""
    try:
        rv = rvol_d20(ohlc, now_ts)
    except (TypeError, ValueError, IndexError, ZeroDivisionError):
        rv = None
    try:
        lp = low30_pct(ohlc, now_ts, price)
    except (TypeError, ValueError, IndexError, ZeroDivisionError):
        lp = None
    return {"rvol_d20": rv, "low30_pct": lp}


# ── 글 이후 가격 이동 (2026-09-27 알림 항목 v3) ──────────────────────────
# 게시 시각 가격 근사 = **게시 시각 직전에 끝난 4시간봉의 종가**(= 게시 시각이 속한
# 4시간봉의 시가). fetch_position_data 가 이미 받는 4시간봉 100개(≈16.7일)를 재사용
# 해 추가 API 호출 0. 오차는 최대 4시간 가격 변동(게시가 봉 후반일수록 큼).
_H4_SEC = 4 * 3600


def price_at_post(h4_ohlc, published_ts: float) -> Optional[float]:
    """게시 시각 직전 완성 4시간봉 종가. 커버리지 밖·표본 없음이면 None."""
    if not h4_ohlc or published_ts is None:
        return None
    base = None
    for c in h4_ohlc:
        if len(c) < 5 or c[4] is None:
            continue
        if c[4] + _H4_SEC <= published_ts:
            base = c
        else:
            break
    if base is None:
        return None
    # 캔들 공백(무거래)으로 한참 전 봉이 잡히면 근사가 무의미 — 1일 넘게 벌어지면 포기.
    if published_ts - (base[4] + _H4_SEC) > 86400:
        return None
    return base[2]


def post_move_pct(h4_ohlc, published_ts: float, now_ts: float, price: float,
                  max_age_days: float = 7.0) -> Optional[float]:
    """원글 게시 시각 가격 대비 현재가 %. 게시 max_age_days 초과·미래·조회 실패면 None."""
    try:
        if not price or price <= 0 or published_ts is None or now_ts is None:
            return None
        age = now_ts - published_ts
        if age < 0 or age > max_age_days * 86400:
            return None
        base = price_at_post(h4_ohlc, published_ts)
        if not base or base <= 0:
            return None
        return (price / base - 1.0) * 100.0
    except (TypeError, ValueError, IndexError, ZeroDivisionError):
        return None


def _fetch_closes(market: str, unit: str, count: int, timeout: float) -> Optional[list]:
    """캔들 종가(과거→최신). unit: 'days'|'weeks'. 실패 시 None.
    _fetch_ohlc 1콜에 위임 — 요청·페이싱·예외 경로의 출처를 하나로 유지."""
    ohlc = _fetch_ohlc(market, unit, count, timeout)
    return [c[2] for c in ohlc] if ohlc else None



def _sma(closes: list, period: int) -> Optional[float]:
    """단순이동평균 — 최근 period 개 종가 평균. 표본 부족 시 None."""
    if not closes or len(closes) < period:
        return None
    return sum(closes[-period:]) / period


ATR_PERIOD = 20


def atr20_pct(ohlc) -> Optional[float]:
    """Wilder ATR(20) — 마지막 종가 대비 % (2026-08-16 Tier2, **기록 전용**).

    ohlc: _fetch_ohlc 반환 형태((고,저,종) 튜플, 과거→최신).
    TR = max(고-저, |고-전일종가|, |저-전일종가|). 첫 ATR 은 처음 20개 TR 의
    단순평균, 이후 atr = (prev*(20-1) + tr) / 20 — _wilder_rsi 와 동일한
    Wilder 평활 방식(방식이 갈리면 값이 갈리므로 주석 고정).
    반환은 절대값이 아니라 마지막 종가 대비 %(코인 간 비교 가능한 단위) —
    나중에 vol-스케일 병행 라벨(MFE >= k×ATR20)의 분모로 쓸 원천 데이터.
    표본 < 21(TR 20개 확보 불능)이거나 마지막 종가 <= 0 이면 None (fail-safe)."""
    if not ohlc or len(ohlc) < ATR_PERIOD + 1:
        return None
    try:
        trs = []
        for i in range(1, len(ohlc)):
            h, l = ohlc[i][0], ohlc[i][1]
            pc = ohlc[i - 1][2]
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        atr = sum(trs[:ATR_PERIOD]) / ATR_PERIOD
        for tr in trs[ATR_PERIOD:]:
            atr = (atr * (ATR_PERIOD - 1) + tr) / ATR_PERIOD
        last_close = ohlc[-1][2]
        if not last_close or last_close <= 0:
            return None
        return atr / last_close * 100.0
    except (TypeError, ValueError, IndexError):  # 이형 페이로드 방어 — 기록 전용이라 None
        return None


def adx14(ohlc) -> Optional[float]:
    """Wilder ADX(14) — 방향성 강도. 25↑ 추세, 20↓ 횡보 통상 임계.

    ohlc: _fetch_ohlc 반환((고,저,종), 과거→최신). 표본 < 2×14+1(28)이면 None.
    +DM/-DM → TR → Wilder 평활 → DX → ADX(DX 의 Wilder 평활). 방식 통일(atr20_pct
    와 동일한 평활)."""
    period = 14
    if not ohlc or len(ohlc) < period * 2 + 1:
        return None
    try:
        plus_dm, minus_dm, trs = [], [], []
        for i in range(1, len(ohlc)):
            h, l = ohlc[i][0], ohlc[i][1]
            ph, pl, pc = ohlc[i - 1][0], ohlc[i - 1][1], ohlc[i - 1][2]
            up = h - ph
            dn = pl - l
            plus_dm.append(up if (up > dn and up > 0) else 0.0)
            minus_dm.append(dn if (dn > up and dn > 0) else 0.0)
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        # Wilder smoothing 초기값(첫 period 합) → 이후 (prev - prev/period + curr)
        atr = sum(trs[:period])
        pdm = sum(plus_dm[:period])
        mdm = sum(minus_dm[:period])
        dxs = []
        for i in range(period, len(trs)):
            atr = atr - atr / period + trs[i]
            pdm = pdm - pdm / period + plus_dm[i]
            mdm = mdm - mdm / period + minus_dm[i]
            if atr <= 0:
                continue
            pdi = 100.0 * pdm / atr
            mdi = 100.0 * mdm / atr
            denom = pdi + mdi
            if denom <= 0:
                continue
            dxs.append(100.0 * abs(pdi - mdi) / denom)
        if len(dxs) < period:
            return None
        adx = sum(dxs[:period]) / period
        for dx in dxs[period:]:
            adx = (adx * (period - 1) + dx) / period
        return adx
    except (TypeError, ValueError, IndexError, ZeroDivisionError):
        return None


def bb_width_pct(closes, period: int = 20, k: float = 2.0) -> Optional[float]:
    """볼린저밴드 폭 (%SMA20) — (상단-하단)/중심 × 100. 낮을수록 압축.

    통상 하위 20%면 압축 국면(변동성 폭발 전조)로 본다. 표본 < period 이면 None.
    표준편차는 모집단 σ (numpy 없이 순수 파이썬으로 stdev — 표본 σ 와 대동소이,
    지표 대소 비교엔 무관)."""
    if not closes or len(closes) < period:
        return None
    try:
        window = closes[-period:]
        mean = sum(window) / period
        variance = sum((x - mean) ** 2 for x in window) / period
        std = variance ** 0.5
        if mean <= 0:
            return None
        return (2 * k * std) / mean * 100.0
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def bb_width_percentile(closes, period: int = 20, lookback: int = 120) -> Optional[float]:
    """최근 lookback 기간 내 현재 BB Width 의 백분위(0~100). 낮을수록 압축.

    등급 가감점용 — "하위 20%" 판정을 절대값이 아닌 상대 순위로 하면 코인별
    변동성 편차를 무시할 수 있다. 표본 < period + lookback 이면 None."""
    if not closes or len(closes) < period + lookback:
        return None
    try:
        widths = []
        for end in range(period, len(closes) + 1):
            widths.append(bb_width_pct(closes[:end], period))
        widths = [w for w in widths if w is not None]
        if len(widths) < lookback:
            return None
        recent = widths[-lookback:]
        current = recent[-1]
        rank = sum(1 for w in recent if w <= current)
        return round(rank / len(recent) * 100.0, 1)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def fetch_position_data(market: str, timeout: float) -> dict:
    """자리 판정 입력 일괄 조회 — RSI(일/주/4h) + SMA(20/60/120/200).
    일봉 1콜을 RSI 와 MA 가 공유(2026-08-08 MA 확장 — 추가 API 콜 0).
    4h RSI(2026-08-08, 극단 경고 오버레이용)는 별도 콜 — 회당 3콜(일/주/4h),
    52주 조회와 동일하게 발송 확정건에만 부른다. 각 값은 실패/표본부족 시 None.

    atr20_pct(2026-08-16 Tier2): 일봉 1콜 응답을 OHLC 로 받아 RSI/MA(종가)와
    ATR(고저종)이 공유 — ATR 때문에 추가 API 콜을 만들지 않는다. **기록 전용**
    (터치 스냅샷 touch_atr_pct) — 알림·필터·등급·판정 어디에도 쓰지 않는다."""
    d_ohlc = _fetch_ohlc(market, "days", 200, timeout)
    d = [c[2] for c in d_ohlc] if d_ohlc else None
    w = _fetch_closes(market, "weeks", 200, timeout)
    # RSI(14) 최소 표본(15개) 확보용 여유(100개) — 업비트 4h(240분) 캔들 1콜 상한
    # 200 안에서 넉넉히, 일/주봉처럼 최대치를 쓸 필요는 없다(추세 아닌 순간 경고용).
    # 4시간봉은 OHLC 로 받아 '글 이후 가격 이동'(post_move_pct)이 재사용(2026-09-27, 콜 수 불변)
    h4_ohlc = _fetch_ohlc(market, "minutes/240", 100, timeout)
    h4 = [c[2] for c in h4_ohlc] if h4_ohlc else None
    return {
        # 일봉 원본(2026-09-27 알림 항목 v3) — 거래량 배율·30일 저점(daily_items)이
        # 같은 1콜 응답을 재사용한다(추가 콜 0).
        "d_ohlc": d_ohlc,
        "h4_ohlc": h4_ohlc,
        "rsi_d": _wilder_rsi(d) if d else None,
        "rsi_w": _wilder_rsi(w) if w else None,
        "rsi_4h": _wilder_rsi(h4) if h4 else None,
        "ma20": _sma(d, 20), "ma60": _sma(d, 60),
        "ma120": _sma(d, 120), "ma200": _sma(d, 200),
        "atr20_pct": atr20_pct(d_ohlc),
        # F3: 알림엔 ADX(추세장 배지)만, 등급엔 ADX+BB Width 둘 다 (2026-08-17)
        "adx14": adx14(d_ohlc),
        "bb_width_pct": bb_width_pct(d, 20) if d else None,
        "bb_width_pctile": bb_width_percentile(d, 20, 120) if d else None,
    }


# MA 지지 근접 밴드 (2026-08-08 기준값 검토): 상단 +3% — 크립토 변동성(알트
# 일변동 5%+)에 ±2% 는 좁다는 리서치 결론. 하단 -1% — 가격이 선 아래로 크게
# 빠진 상태는 '지지 테스트'가 아니라 이탈이므로 좁게 잡는다(지지 꼬리 허용치).
MA_SUPPORT_ABOVE_PCT = 3.0   # 가격이 MA 위로 +3% 이내
MA_SUPPORT_BELOW_PCT = 1.0   # 가격이 MA 아래로 -1% 이내
RSI_PULLBACK_MAX = 50        # 조정권 상한 (Cardwell 강세장 눌림목 40~50 관례)


def _nearest_support(price, mas: dict):
    """터치 가격에 근접(-1%~+3%)한 MA 중 가장 가까운 것 → (기간, ma값)|None.
    mas: {20: v, 60: v, 120: v} (None 값은 무시)."""
    if not price or price <= 0:
        return None
    best = None
    for period, ma in mas.items():
        if not ma or ma <= 0:
            continue
        diff_pct = (price - ma) / ma * 100
        if -MA_SUPPORT_BELOW_PCT <= diff_pct <= MA_SUPPORT_ABOVE_PCT:
            if best is None or abs(diff_pct) < abs(best[2]):
                best = (period, ma, diff_pct)
    return (best[0], best[1]) if best else None


def _base_position_verdict(rsi_d, rsi_w, price=None,
                           ma20=None, ma60=None, ma120=None) -> tuple:
    """derive_position_verdict 의 일/주봉+MA 기반 판정 본체.
    4h 오버레이 적용 전 값 — derive_position_verdict 를 통해서만 호출할 것."""
    # 배열 판정 — 3선 전부 있을 때만 (표본 부족 신규상장은 혼조 취급)
    aligned_up = aligned_down = False
    if ma20 and ma60 and ma120:
        aligned_up = ma20 > ma60 > ma120
        aligned_down = ma20 < ma60 < ma120
    support = _nearest_support(price, {20: ma20, 60: ma60, 120: ma120})

    # 어휘 개편 (2026-08-14 사용자 확정): 초보자 직관 어휘로 교체하고
    # 근거를 **2토큰 상한**으로 다이어트 — 종전 3토큰+4h(최장 44칼럼)가
    # _MAX_LINE_COLS(32) 를 넘어 프로덕션에서 잘려 나가던 버그의 근본 수정.
    # 교체표: 정배열→상승세, 역배열→하락세, 눌림목→조정중, 일NN→RSINN,
    # 주NN→주RSINN. 토큰 우선순위: 4h경고 > N일지지 > 추세 > RSI숫자.
    # 판정 라벨(최적~위험)은 불변 — 축적 통계(touch_position_verdict)의
    # 라벨 연속성 유지, 근거 텍스트만 교체.

    # 주봉 극단 최우선 (기존 규칙 유지, 위험/우호 배치만 5단계로)
    if rsi_w is not None:
        if rsi_w >= 70:
            return "위험", f"장기과열·주RSI{rsi_w:.0f}"
        if rsi_w <= 30 and rsi_d is not None and rsi_d <= RSI_PULLBACK_MAX:
            return "우호", f"장기바닥·주RSI{rsi_w:.0f}"
    if rsi_d is None:
        return None, None

    in_pullback = rsi_d <= RSI_PULLBACK_MAX     # 조정권 (바닥권 포함)
    rsi_tag = "바닥권" if rsi_d <= 30 else "조정중"
    # 2026-09-27 S2 D7: 과열권(일RSI≥70)이면 시간축을 명시한다 — 진입가 터치(눌림)
    # 알림에 "과열·RSI75" 가 붙으면 '지금 과열'로 읽히는데, 이 값은 직전 랠리를 담은
    # **일봉** RSI 다. 판정 로직·라벨은 불변. 70 미만은 종전 "RSI48" 유지 —
    # "120일지지·일RSI48" 이 32칼럼을 넘기 때문(과열권 토큰 조합은 최장 30칼럼).
    d_tok = f"일RSI{rsi_d:.0f}" if rsi_d >= 70 else f"RSI{rsi_d:.0f}"

    # 하락세(역배열) 강등 — 겉보기 조정/과열의 함정·위험 처리.
    # 과열 단어는 생략 — RSI 숫자와 '위험' 라벨이 이미 전달한다(2토큰 상한).
    if aligned_down:
        if rsi_d >= 70:
            return "위험", f"하락세·{d_tok}"
        if in_pullback:
            return "주의", f"하락세·{d_tok}"
        return "중립", f"하락세·{d_tok}"

    if rsi_d >= 70:
        return "주의", f"과열·{d_tok}"

    if in_pullback:
        sup_tok = f"{support[0]}일지지" if support else None
        if support and aligned_up:
            return "최적", f"{sup_tok}·상승세"   # RSI 생략 — 지지>추세>숫자
        if support:
            return "우호", f"{sup_tok}·{d_tok}"
        if aligned_up:
            return "우호", f"상승세·{d_tok}"
        if rsi_d <= 30:
            return "우호", f"바닥권·{d_tok}"    # 과매도 단독은 강한 신호
        return "중립", f"{rsi_tag}·{d_tok}"     # RSI 단독 조정 — 확인 부재
    if rsi_d < 60:
        if support:
            return "중립", f"{support[0]}일지지·{d_tok}"
        return "중립", d_tok
    # 상승세 = 이평 정배열 동반, 상승중 = RSI 상승권 단독
    return "중립", f"{'상승세' if aligned_up else '상승중'}·{d_tok}"


# 4h RSI 오버레이 (2026-08-08 사용자 결정: "극단값만 경고로 개입") — 일/주봉
# 조합 결과에 참고만 하고, 4h 극단(>=70/<=30)일 때만 개입한다. 과열(>=70)은
# 방금 단기 펌프가 났다는 뜻이라 우호성 판정을 한 단계 낮추는 경고로 작동
# (최적→우호→중립, 이미 중립 이하면 등급은 그대로 두고 태그만 병기).
# 급락(<=30)은 일/주봉 프레임의 '과매도=우호' 철학과 방향이 같아 등급은
# 건드리지 않고 정보 태그만 붙인다(경고가 아니라 참고).
_TIER_ORDER = ["최적", "우호", "중립", "주의", "위험"]
RSI_4H_HOT = 70
RSI_4H_COLD = 30


def derive_mtf_alignment(position_data: Optional[dict],
                         price: Optional[float] = None) -> Optional[dict]:
    """멀티타임프레임 정렬 점수 — 일봉 RSI + MA200 방향 일치도.

    position_data: fetch_position_data() 반환값.
    price: 현재가(KRW) — MA200 대비 위치 판정에 사용. None 이면 MA200 항목 생략.

    반환: {"score": int(-2..+2), "label": str} 또는 None.
    score: +2=완전 강세 정렬, -2=완전 약세 정렬, 0=혼조.
    label: "강세정렬"/"약세정렬"/"혼조"

    판정 기준 (각 +1 또는 -1):
    - 일봉 RSI > 50 → +1, < 50 → -1
    - 현재가 > MA200 → +1, < MA200 → -1
    """
    if not position_data:
        return None

    score = 0

    # 일봉 RSI
    rsi_d = position_data.get("rsi_d")
    if rsi_d is not None:
        score += 1 if rsi_d > 50 else -1

    # MA200 위/아래
    ma200 = position_data.get("ma200")
    if ma200 is not None and ma200 > 0 and price is not None and price > 0:
        score += 1 if price >= ma200 else -1

    if score >= 2:
        label = "강세정렬"
    elif score <= -2:
        label = "약세정렬"
    else:
        label = "혼조"

    return {"score": score, "label": label}


def derive_position_verdict(rsi_d, rsi_w, price=None,
                            ma20=None, ma60=None, ma120=None,
                            rsi_4h=None) -> tuple:
    """일/주봉 RSI + MA(지지 근접·배열) → 매수 관점 '자리' 5단계 판정
    (+ 선택적 4h RSI 극단 경고 오버레이).

    label ∈ '최적'/'우호'/'중립'/'주의'/'위험', reason 은 근거 토큰
    (모바일 한 줄 유지 — 4h 오버레이 미발동 시 최대 3개). 2026-08-08
    MA 확장 + 기준값 검토 반영:
      · 최적 = 3박자(지지 근접 + 정배열 + RSI 조정권<=50) — 컨플루언스 관례
      · 우호 = 2박자 또는 강한 단독 신호(바닥권<=30, 장기바닥)
      · RSI 단독 눌림목(30~50)은 중립 — Cardwell 정설(30~40 은 추세이탈 경고
        구간)에 따라 확인 신호 없는 눌림목을 우호로 올리지 않는다
      · 역배열(20<60<120)은 강등: 조정권이면 주의(함정), 과열이면 위험
      · 주봉 극단(>=70 위험 / <=30 장기바닥)은 종전대로 최우선
      · rsi_4h(선택, 2026-08-08): >=70 이면 단기과열 경고 — 우호성 판정
        (최적/우호) 을 한 단계 강등 + '4h과열' 태그. <=30 은 방향이 같은
        신호라 강등 없이 '4h급락' 태그만.
    MA 인자 미전달(구 호출부·데이터 부족)이면 RSI 단독 판정으로 폴백.
    입력 전부 None 이면 (None, None) — 호출부가 행을 생략한다."""
    label, reason = _base_position_verdict(rsi_d, rsi_w, price, ma20, ma60, ma120)
    if label is None or rsi_4h is None:
        return label, reason

    def _cap2(base: str, tag: str) -> str:
        # 2토큰 상한 (2026-08-14): 4h 경고가 최우선이라 기존 근거의 마지막
        # (최하위) 토큰을 밀어내고 붙는다 — 3토큰 초과분이 32칼럼을 넘겨
        # 잘리던 종전 문제 방지.
        toks = base.split("·") if base else []
        if len(toks) >= 2:
            toks = toks[:-1]
        return "·".join(toks + [tag]) if toks else tag

    if rsi_4h >= RSI_4H_HOT:
        if label in ("최적", "우호"):
            label = _TIER_ORDER[_TIER_ORDER.index(label) + 1]
        reason = _cap2(reason, "4h과열")
    elif rsi_4h <= RSI_4H_COLD:
        reason = _cap2(reason, "4h급락")
    return label, reason


_RANGE_MAX_PAGES = 3  # 안전판 — 정상 유동성 마켓은 1페이지(1콜)로 끝난다


_range_fail = {"market": None}


def pop_range_failed(market: str) -> bool:
    """직전 fetch_range_since(market) 가 **조회 실패**로 끝났는가(확인 후 지운다).
    None 반환은 '구간 내 거래 없음'일 수도 있어 호출부가 이 신호로만 실패를 가린다(2026-12-01)."""
    failed = _range_fail["market"] == market
    if failed:
        _range_fail["market"] = None
    return failed


def fetch_range_since(market: str, minutes: int, timeout: float) -> Optional[list]:
    """최근 minutes 분간의 분봉 목록 [(시작epoch, 종료epoch, high, low, close), ...] 시간 오름차순.

    close(2026-08-15 Tier1 스프린트): 종가(trade_price)를 5번째 원소로 **뒤에 붙였다**
    — 기존 소비처는 전부 c[0]~c[3] 위치 인덱스 접근이라 무수정 하위호환이고, 추가
    API 콜도 0 이다(응답에 이미 실려 오던 값을 버리지 않는 것뿐). 용도는 터치 품질
    기록(touch_closed_below — 꼬리 스침 vs 종가 안착 구분, 기록 전용). 응답에
    trade_price 가 없는 비정상 케이스는 None 으로 채워 파싱 자체는 죽지 않는다.
    새 소비처는 len(c) > 4 가드 후 c[4] 를 읽을 것(구 4-튜플 스텁 호환).

    2026-07-24 감사 수정: 예전엔 max(high)/min(low)로 뭉개서 반환했는데, 그러면
    ① 터치 이전 가격이 적중판정에 섞이고(가짜 hit) ② TP→SL 도달 순서를 알 수 있는
    경우까지 전부 '동시터치 miss'로 떨어졌다(승률 하향 편향). 캔들 목록을 그대로
    반환해 호출부가 시간순으로 판정하게 한다.

    2026-07-26 재감사 #9 근본 수정: 예전엔 "개수"(count) 기반 요청이라, 무거래 분에는
    캔들이 생성되지 않는 업비트 API 특성상 저유동성 마켓에서 count개가 의도한 minutes
    보다 훨씬 긴 과거까지 덮었다(실측: 추적 유니버스 81종 중 60종이 45분 요청에 1.5배
    이상 확대, SUN 31시간·SYRUP 24시간 등). 이제는 목표 시각(target_start = 요청 시각
    - minutes분) 이후 캔들만 남기는 시간창 필터를 건다.

    count = ceil(minutes/unit) 는 1분봉 하나가 최대 1분을 담당하므로 '목표 구간 안에
    존재할 수 있는 실제 캔들 개수의 이론적 상한'이다 — 즉 유동성이 얼마나 낮든, 목표
    구간 안의 캔들은 전부 이 count 안에 들어온다(더 오래된 캔들이 그 자리를 대신
    차지할 뿐). 그래서 정상적으로는 추가 페이지 없이 1콜 + 시간 필터만으로 끝난다.
    극단적으로 count 가 부족한 경우(이론상 거의 불가능하지만 방어적으로)에만
    scripts/repair_rejudge_20260726.py 의 fetch_candles() 와 같은 방식으로 'to' 를
    당겨가며 최대 _RANGE_MAX_PAGES 까지만 추가 조회한다.

    소급 창이 200분을 넘으면(봇 다운타임) 15분봉으로 폴백해 최대 50시간까지 커버."""
    unit = 1 if minutes <= 200 else 15
    count = max(1, min(200, (minutes + unit - 1) // unit))
    now_ts = datetime.now(timezone.utc).timestamp()
    target_start = now_ts - minutes * 60

    out: dict = {}
    to_param = None
    for _ in range(_RANGE_MAX_PAGES):
        params = {"market": market, "count": count}
        if to_param:
            params["to"] = to_param
        try:
            resp = requests.get(
                f"{_BASE}/candles/minutes/{unit}", params=params, timeout=timeout,
            )
            resp.raise_for_status()
            raw = resp.json()
        except Exception as e:  # noqa: BLE001
            logger.warning("[upbit] %s 분봉 조회 실패: %s", market, e)
            _range_fail["market"] = market   # '캔들 없음'(무거래)과 '조회 실패'를 호출부가 구분
            time.sleep(_CANDLE_PACE_SEC)
            break
        time.sleep(_CANDLE_PACE_SEC)
        if not raw:
            break

        oldest_start = None
        for c in raw:
            start = datetime.fromisoformat(c["candle_date_time_utc"]).replace(
                tzinfo=timezone.utc).timestamp()
            oldest_start = start if oldest_start is None else min(oldest_start, start)
            if start >= target_start:
                out[start] = (start, start + unit * 60,
                              float(c["high_price"]), float(c["low_price"]),
                              # 종가 — 5번째 원소로 추가(위 docstring). 결측 방어:
                              # 기록 전용 값이라 None 폴백이 옳다(파싱 생존 우선).
                              (float(c["trade_price"])
                               if c.get("trade_price") is not None else None))

        if oldest_start is None or oldest_start <= target_start:
            break  # 이번 페이지가 이미 목표 시각까지 닿았다 - 추가 페이지 불필요
        to_param = datetime.fromtimestamp(oldest_start, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")

    if not out:
        return None
    return sorted(out.values())


# ── 체결내역(trades) — 동시터치 재검사(Bar Magnifier) 전용 ─────────────────
# 업비트 공개 API의 최소 캔들 단위가 1분이라 "1분봉을 더 쪼갠 봉"은 존재하지 않는다.
# 대신 개별 체결 틱(/v1/trades/ticks)이 그 1분 안의 실제 시간순서를 담고 있어,
# 이것이 사실상의 최하위 타임프레임 역할을 한다.
#
# 2026-07-26 실측으로 확인한 제약:
#   - count 최대 500 (501 요청해도 500으로 절삭)
#   - 과거 조회는 `to`(HH:MM:SS, UTC) + `daysAgo`(1~7). daysAgo=8 은 400 에러 →
#     **조회 가능 과거는 최대 7일**. 우리 재검사는 터치 직후(수 분 내) 돌므로 무관.
#   - 페이지네이션은 `cursor`(직전 페이지 최고(最古) sequential_id)로 이어붙는다.
#     daysAgo 와 함께 넘기면 과거 구간에서도 정상 동작(실측 확인).
#     `to` 를 당겨가며 페이징하는 방식은 초 단위라 같은 초의 체결이 유실되므로 쓰지 않는다.
_TRADES_URL = _BASE + "/trades/ticks"
_TRADES_PAGE = 500          # API 상한
_TRADES_MAX_DAYS_AGO = 7    # API 상한 (실측: 8 은 400)
_TRADE_PACE_SEC = 0.12      # 초당 ~8콜 (한도 10의 80%) — 캔들과 별도 그룹


def fetch_trades_window(market: str, start_ts: float, end_ts: float,
                        timeout: float, max_pages: int = 4) -> Optional[list]:
    """[start_ts, end_ts) 구간의 개별 체결을 시간 오름차순 [(epoch, price), ...] 로.

    **구간 전체를 덮지 못하면 None** — 부분 데이터로 도달 '순서'를 단정하면
    보수적 판정보다 나쁜(틀린) 결론이 나올 수 있기 때문이다. 호출부는 None 을
    "판별 불가 → 기존 보수적 처리 유지"로 다뤄야 한다.

    같은 밀리초 timestamp 가 흔하므로 정렬 키에 sequential_id 를 병기한다
    (거래소가 부여하는 단조 증가 체결 일련번호 = 진짜 체결 순서)."""
    if end_ts <= start_ts:
        return None
    # `to` 는 해당 '초' 직전까지를 뜻하는 것으로 관측된다(경계초 유실 방지를 위해
    # 1초 더 넉넉히 요청하고, 실제 구간 필터는 아래 timestamp 비교로 건다).
    to_dt = datetime.fromtimestamp(end_ts + 1, tz=timezone.utc)
    days_ago = (datetime.now(timezone.utc).date() - to_dt.date()).days
    if days_ago < 0 or days_ago > _TRADES_MAX_DAYS_AGO:
        logger.info("[upbit] %s 체결내역 조회 범위 밖(%d일 전) - 재검사 불가", market, days_ago)
        return None

    base = {"market": market, "count": _TRADES_PAGE}
    if days_ago > 0:
        base["daysAgo"] = days_ago
    params = dict(base, to=to_dt.strftime("%H:%M:%S"))

    seen: dict = {}     # sequential_id → (ts, sid, price) — 페이지 경계 중복 제거
    covered = False
    for _ in range(max(1, max_pages)):
        try:
            resp = requests.get(_TRADES_URL, params=params, timeout=timeout)
            resp.raise_for_status()
            raw = resp.json()
        except Exception as e:  # noqa: BLE001
            logger.warning("[upbit] %s 체결내역 조회 실패: %s", market, e)
            time.sleep(_TRADE_PACE_SEC)
            return None
        time.sleep(_TRADE_PACE_SEC)
        if not raw:
            break

        oldest_ts = None
        for t in raw:
            ts = float(t["timestamp"]) / 1000.0
            oldest_ts = ts if oldest_ts is None else min(oldest_ts, ts)
            if start_ts <= ts < end_ts:
                sid = t["sequential_id"]
                seen[sid] = (ts, sid, float(t["trade_price"]))
        if oldest_ts is not None and oldest_ts <= start_ts:
            covered = True      # 구간 시작보다 더 과거까지 닿음 - 완전 커버
            break
        if len(raw) < _TRADES_PAGE:
            covered = True      # 더 오래된 체결이 없음(저유동성) - 있는 건 다 받음
            break
        params = dict(base, cursor=raw[-1]["sequential_id"])

    if not covered or not seen:
        return None
    return [(ts, price) for ts, _sid, price in sorted(seen.values())]
