"""
설정/비밀정보 로더 — 모든 비밀값은 오직 환경변수에서만 읽는다.

보안 원칙 (공개 레포 전제):
- 이 파일에도, 다른 어떤 파일에도 실제 키를 하드코딩하지 않는다.
- 로컬 개발: python-dotenv 가 있으면 .env 를 읽는다(.env 는 .gitignore).
- 운영: GitHub Actions 가 Secrets 를 환경변수로 주입한다.
- 비밀값은 로그로 절대 출력하지 않는다. mask() 로 존재 여부만 확인한다.
"""

import os

# 운영 파라미터 (비밀 아님 — 공개돼도 무방, 자유롭게 조정)
SETTINGS = {
    # 유니버스 (2026-08-17 재설계): 이 값은 이제 '유니버스 크기'가 아니라 'CG
    # 시총 메타(rank/tier_icon/price_usd) 부여 커버리지'다. build_universe 는
    # Upbit KRW 전 종목(283개)을 유니버스에 편입하고, 이 값 안(top-N)에 매칭
    # 되는 코인만 rank 등 메타를 부여. 밖은 rank=None, tier_icon='·' 로 편입.
    # 즉 이 값을 올려도 유니버스는 안 커지고 tier 아이콘 커버만 확장.
    # 되돌리기(옛 top-N ∩ KRW 방식으로): collector/coingecko.build_universe 를
    # 이 커밋(97e6e6a9) 이전 로직으로 리버트 필요 — 이 값 변경만으론 안 됨.
    "universe_top_n": 300,               # CoinGecko 시총 상위 N (메타 커버리지)
    "universe_refresh_hours": 24,        # 시총 목록 갱신 주기

    # ── 유니버스 품질 필터 (2026-08-11) ─────────────────────────────────────
    "universe_exclude_new_listing_days": 90,      # 업비트 최초 감지 후 N일 미만 제외 (0=비활성화)
    "universe_exclude_non_binance": True,         # Binance USDT 미상장 제외
    "universe_exclude_upbit_warning": True,       # 업비트 투자경고(warning) 코인 제외
    "universe_rank_drop_threshold": 80,           # N일 최고순위 대비 현재 하락폭 초과 시 제외 (0=비활성화)
    "universe_rank_drop_min_history": 7,          # 순위 급락 판정에 필요한 최소 기록 일수
    "universe_min_volume_usd": 0,                 # 24h 거래대금(USD) 하한 (0=비활성화). CoinGecko total_volume 기준
    "universe_min_mcap_usd": 0,                   # 시총(USD) 절대 하한 (0=비활성화). 침체장 저시총 방어

    # 시총 등급 경계 (심볼 옆 아이콘)
    "mcap_tiers": [                      # (상한 순위, 아이콘, 라벨)
        (10, "💎", "초대형"),
        (50, "🥇", "대형"),
        (100, "🥈", "중형"),
        (200, "🥉", "소형"),
    ],

    # 수집
    # 2026-07-26 구조 개선: 수집은 별도 잡이 아니라 가격체크 회차(run_cycle.py)가
    # 흡수한다. 아래 값이 실제 주기 판정 기준이다(meta.last_collect_at 과 비교).
    "collect_interval_hours": 4,         # TradingView 수집 주기 (실효값)
    "collect_retry_minutes": 30,         # 수집 실패 후 재시도까지 백오프 (2분마다 재시도 방지)
    # 빠른 감시 (2027-01-01): 외부 크론은 4분 주기, 회차는 30초면 끝난다 — 남는 시간에
    # 현재가만 30초마다 확인해 진입가 도달 즉시 가격체크를 한 번 더 돌린다(터치→알림
    # 중앙값 3.3분 → 1분 안팎 목표). until 은 '스크립트 시작 후' 초 — 잡 준비 15초 +
    # 커밋 5초를 더해도 다음 디스패치(240초) 전에 잡이 끝나도록 180. 0 이면 기능 끔.
    "fast_watch_until_sec": 180,
    "fast_watch_interval_sec": 10,       # 2027-01-01 고도화: 30 → 10초(업비트 시세 1콜)
    "fast_watch_max_runs": 3,            # 한 잡에서 즉시 가격체크 최대 횟수
    # ── 2027-01-01 고도화(대표 "전체 개발") ─────────────────────────────────
    # 수집 중 감시: 수집 회차(약 10분) 동안에도 부모 프로세스가 현재가를 확인해 진입가에
    # 닿으면 가격체크를 즉시 돌린다. 종전엔 수집이 끝날 때까지 아무도 가격을 보지 않았다.
    "collect_watch_enabled": True,
    "collect_watch_max_runs": 4,         # 수집 1회 동안 즉시 가격체크 최대 횟수
    "collect_watch_busy_timeout_ms": 30000,  # 수집·가격체크가 동시에 쓸 때 DB 잠금 대기
    # 텔레그램 빠른 수집: 전체 수집(4시간) 사이에 텔레그램 채널만 이 간격으로 읽는다.
    # 12월 759건 재현: 게시 12분 뒤 수집이면 알림 16건, 4시간 뒤면 13건. 0 이면 끔.
    "tg_fast_collect_interval_min": 30,
    "tg_fast_collect_timeout_sec": 150,
    # 일봉 이상 글은 만료를 늦춘다 — 최근 90일 미터치 만료 110건 중 28건이 일봉 이상.
    "level_expiry_long_hours": 720,          # 30일 (0 이면 종전대로 전부 7일)
    "level_expiry_long_min_tf_hours": 24,
    # 목표 도달·횡보 소식을 터치 알림의 **무음 답글**로 붙인다(터치 알림이 나간 건만).
    "tp_reply_enabled": True,
    "stall_reply_enabled": True,
    "stall_reply_window_frac": 0.5,      # 판정 기간의 이 비율이 지나도록 1차 목표 미도달이면 1회
    # 작성자가 같은 코인의 조기 종료·취소 글을 올리면 그 채널의 대기 진입가를 만료.
    "telegram_cancel_enabled": True,
    "telegram_cancel_window_hours": 168,
    # 모닝 브리핑 추가 줄 (2027-01-01): 전날 강했던 원화 코인 · 업비트 신규 상장.
    # 진입가 글이 없는 코인은 봇이 전혀 보여 주지 못하던 공백을 메운다.
    "brief_movers_enabled": True,
    "brief_movers_top_n": 5,
    "brief_movers_min_value_krw": 5_000_000_000,   # 24시간 거래대금 50억 미만은 제외
    "brief_movers_exclude": ["USDT", "USDC", "DAI", "TUSD", "USD1", "USDE", "FDUSD", "PYUSD"],
    "brief_new_listing_hours": 36,
    # 묶음 범위를 코인의 당일 변동 폭에 맞춘다(기준 5% = 1배, 최대 3배).
    "cluster_band_dynamic": True,
    "cluster_band_ref_range": 0.05,
    "cluster_band_max_mult": 3.0,
    # 터치 알림 순간 빗썸 시세 차이·선물 청산 건수를 기록만 한다(알림·등급 미반영).
    "touch_extra_record_enabled": True,
    # 분할 진입 글의 2차 진입가도 감시(도달 시 첫 알림에 무음 답글).
    "second_entry_enabled": True,
    # 수집 자체 시간 예산 (2026-08-15 수리). 24시간 슬로우 페이싱(12~18s) 전환 후
    # 유니버스 완주에 ~20분이 걸려 **매 회차** run_cycle 의 12분 하드킬에 걸렸다 —
    # 하드킬은 subprocess 실패라 last_collect_at(성공 마킹)이 영원히 안 찍혀
    # "수집 단계 정지" 경고가 오탐으로 울렸고(08-14 20:20/08-15 00:05 실사고),
    # 더 심각하게는 루프 '뒤'의 뒷정리(레벨 만료·재파싱·삭제감지 이월분)가 아예
    # 실행되지 않았다. 이 예산 안에서 루프가 스스로 멈추고 순환 이월(offset)로
    # 다음 회차에 이어받는다 — 하드킬(720s)보다 넉넉히 짧게 잡아 TG 소스·뒷정리
    # (~1.5분 실측)까지 12분 안에 완주시킨다.
    "collect_tv_deadline_sec": 570,      # TV 수집 루프 자체 마감 (9.5분)
    "max_post_age_hours": 168,           # 7일 이내 글만 수집
    "tv_fetch_sleep_sec": 12.0,          # 심볼당 요청 최소 간격. 이력: 3.0(2026-07-26,
                                          # 61번째 403 실측) → 5.0 → 6~9s 지터(08-02).
                                          # 2026-08-14 24시간 슬로우 전환(사용자 확정):
                                          # git DB 스냅샷 47건 복원 분석 결과 주간
                                          # 페이싱(6~9s, 8건/분)은 **매 사이클** 시작
                                          # 7~8분(~60번째 요청)에 차단됐고(하루 5~6회,
                                          # 경보 상한 1회가 아침 차단만 보여줘 착시),
                                          # 심야 슬로우(12~18s, 4건/분)는 도입 후 단
                                          # 한 번도 차단되지 않았다 — 검증된 안전값을
                                          # 하루 종일 적용한다. 예산: 12분÷15s≈48심볼/
                                          # 회차, 미도달분은 순환(collect_universe_offset)
                                          # +중간 커밋(10심볼)이 이어받아 커버리지 무손실
                                          # (심볼당 방문 4.5→3.6회/일, 7일 창 대비 무해).
    "tv_fetch_sleep_max_sec": 18.0,      # 심볼당 요청 최대 간격 — uniform(min,max) 랜덤
                                          # 지터(고정 간격은 그 자체가 봇 패턴 — 관례:
                                          # Scrapy RANDOMIZE_DOWNLOAD_DELAY).
    "tv_night_sleep_sec": 12.0,           # KST 0~8시 새벽 최소 간격 — 24시간 슬로우
    "tv_night_sleep_max_sec": 18.0,       # 전환으로 주간과 동일값(분기 자체는 유지 —
                                          # 향후 주/야 차등이 다시 필요하면 값만 조정).
    "tv_empty_rest_sec": 30.0,           # 연속 0건 시 휴식
    # 수집 중간 커밋 주기 (2026-07-27 교차감사 M1) — 심볼 이 개수마다 conn.commit().
    # 왜 필요한가: 수집은 run_cycle.py 가 subprocess timeout(12분)으로 **하드킬**할 수
    # 있는데, 하드킬은 열린 트랜잭션을 통째로 롤백시킨다. 예전엔 회차 전체가 한
    # 트랜잭션이라 12분에 걸린 순간 그 회차 수집분 전량 + 순환 offset 까지 증발하고
    # 다음 회차가 같은 지점을 다시 돌았다(무한 제자리걸음).
    # 왜 10 인가: 페이싱 5.0초 기준 10심볼 ≈ 50~60초라 하드킬 시 최대 손실이 1분치
    # 작업(≈ 12분 예산의 8%)으로 유계된다. 커밋 자체는 fsync 1회(ms 단위)라 81심볼
    # 회차에 8~9회 늘어도 sleep 400초 옆에서는 측정 불가 수준. 1 로 낮춰도 안전하며
    # (손실 최소화) 값을 키울수록 하드킬 손실 구간이 그대로 커진다.
    "collect_commit_every_symbols": 1,   # 2027-01-01: 10 → 1 (수집 중 감시가 DB 잠금에 안 막히게)

    # 텔레그램 공개채널 소스 (2026-07-27 기획 카드 #14 — 두 번째 입력원)
    # TradingView 단일 의존이 구조적 위험이라(403 한 번에 회차 수집 0건) t.me/s/{채널}
    # 공개 미리보기 HTML 을 두 번째 경로로 붙였다. 상세는 collector/telegram_source.py.
    # ⚠️ 기본 OFF + 빈 화이트리스트가 이 기능의 안전장치다 — 아래 두 값을 건드리기
    # 전까지 코드가 배포돼도 요청 0건·동작 변화 0 이다. 채널 목록은 사장님 승인 사항.
    # 켜는 법: enabled 를 True 로, channels 에 채널명(@ 없이)을 넣는다.
    # 2026-07-27 첫 채널 활성화 (126개 실사 후 사장님 승인). BitmexSignalsFee 선정 근거:
    #   · ENTRY/TARGETS/STOP LOSS 전문을 무료 공개(유료 VIP 가림 없음) — 실물 확인
    #   · 업비트 KRW 상장 비중 71%(17건 중 12), 관측 표본 8건 중 롱 7건
    #   · 손실도 그대로 게시("KITE 🚫18.7% Loss") — 체리피킹 안 함
    #   · 어댑터 실측: 진입가 추출 8/8, 미상장(GRAM·CHILLGUY)은 정상 폐기
    #   · 발행 0.9건/일 → 신규 레벨 하루 0~1건 수준. 관찰기 baseline 간섭 최소
    # 늘릴 때는 반드시 '사후 게시(retro-post)' 검사를 통과시킬 것 — 신호 게시 후
    # 수 초~수십 초 만에 "TP1 hit"을 붙이는 사기 채널이 실사에서 3곳 나왔다.
    "telegram_source_enabled": True,
    # 2026-08-17 사용자 결정: 채널 2개 추가 (기존 1 → 3).
    # · cryptosignals0rg — 양방향(long/short), R/R 명시, 손실 정직, Upbit ~50%
    # · wolfoftrading — Upbit 겹침 ~80%(INJ/ETH/MANA/BTC), 밀도 낮음(주 1~2건)
    # 둘 다 retro-post 검증 PASS. 예상 증가: cryptosignals0rg 0.5~1/일 +
    # wolfoftrading 주 0~1건. 관찰 후 실측 채택 여부 재판단.
    # 2026-08-17 BitcoinBullets 추가 (사용자 승인, 총 4채널). 리서치 결과
    # SUSPECT 판정(SL HIT 게시 이력 미확인, 105K 구독·2018~ 운영, Entry/다단
    # TP/SL 포맷 완비, Upbit 겹침 ~60% LSK/UNI/XRP/ETH/ARB/SOL/AAVE/TRX/WLD).
    # 편입 후 2주 실측 (SL HIT 게시 여부·발송량·터치 도달률) 관찰 필요.
    # 2027-01-01 채널 3곳 추가 (대표 승인 "추가해", 총 7채널). 텔레그램 약 500곳을
    # t.me/s 로 직접 확인한 결과: 기존 4곳은 11-16~17 이후 가격 신호가 없고(같은 양식의
    # 다른 무료 채널 4곳도 같은 날 멈춤), 글로 된 롱 타점을 꾸준히 올리는 곳은 아래뿐.
    # · officialcryptoprotraders — 30일 매수 59건, 알트 스윙, 손절("SL GONE")도 게시
    # · CryptoSignals — 30일 11건 중 롱 7건, 4시간봉. 신호 직후 "Smashed TP1" 이 붙은
    #   2건이 있어 telegram_hype_window_sec 로 거른다
    # · altfinsofficial — 깔끔한 롱 타점 한 달 1~4건(주식·외환 글은 심볼 매칭에서 탈락)
    # 기존 4곳은 뉴스 입력원으로 남긴다.
    "telegram_source_channels": ["BitmexSignalsFee", "cryptosignals0rg",
                                  "wolfoftrading", "BitcoinBullets",
                                  "officialcryptoprotraders", "CryptoSignals",
                                  "altfinsofficial"],
    # 신호 글 뒤 이 시간 안에 같은 코인의 "목표 달성" 글이 붙으면 그 신호를 버린다(0=끔).
    "telegram_hype_window_sec": 1800,
    "telegram_source_sleep_sec": 5.0,    # 채널당 요청 간격. 비공식 경로라 TradingView
                                          # 페이싱(5.0)보다 느슨하게 가지 않는다.
    "telegram_source_max_posts": 40,     # 채널당 채택 상한(1페이지 20건 × 최대 2페이지)
    "telegram_source_min_span_hours": 12,  # 첫 페이지가 이 시간도 못 덮으면 이전 페이지 1장 추가(0=끔)

    # short 시그널 수집 배제 (2026-09-13 사용자 결정, Q3)
    # 근거: v5 이후 전 기간 실측 direction='short' 119건(전체 16.8%)이 수집·파싱·
    # 저장 비용을 다 치르면서 터치 0건·알림 0건·outcome 전량 NULL — 사용자가
    # 업비트 KRW 현물 스윙 트레이더라 애초에 공매도 불가(monitor/price_check.py 는
    # long 레벨만 감시). 진입가 오염 레벨(GMT·MOODENG·KNC·MASK, entry_usd=12.5)도
    # 전부 short 로 남아 쓰레기 데이터 저장소 역할까지 했다. False=신규 short 미저장
    # (기존 119건은 과거 데이터 불변 원칙에 따라 건드리지 않음, 자연 만료).
    "collect_short_enabled": False,

    # 추출기 의미 오해 수리 롤백 스위치 (2026-09-27 스프린트1, 감사 종합 P0-1·4·5).
    # 전부 True 가 수리 상태, False 로 두면 해당 규칙만 종전 동작으로 돌아간다.
    #  - extract_use_tv_direction: TradingView 작성자 방향 태그(long/short)를 텍스트
    #    판정보다 우선(숏 글→롱 저장 방지; short 는 collect_short_enabled 로 스킵).
    #  - extract_breakout_trigger_skip: 진입값 주변에 "buy stop"/"close above"/
    #    "bullish flip"/"reclaim" 류가 있으면 그 값을 진입가로 쓰지 않음(리테스트 예외).
    #  - extract_nonsetup_skip: 결과보고("From Our Entry", "TP hit")·"NOT signals"
    #    (면책문 제외)·본문 티커≠수집 코인 글을 수집하지 않음.
    # 재파싱 시 개선 파서가 '셋업 아님/숏'으로 판정한 활성 롱 레벨 만료 (2026-09-27 S1).
    # False 면 종전처럼 건너뛰기만 한다(오염 레벨이 감시에 남음).
    "reparse_expire_invalid": True,
    "extract_use_tv_direction": True,
    "extract_breakout_trigger_skip": True,
    "extract_nonsetup_skip": True,

    # 뉴스·시황 요약 알림 (2026-08-17 사용자 요청) — 저자 채널의 매매 시그널이
    # 아닌 코인별 시황·뉴스 게시글(extractor.parse_setup 실패 + 심볼 매칭 성공)
    # 을 원문 요약으로 별도 알림. kind='news', 무음 발송, 매매 알림 상한과 별개.
    "news_alert_enabled": True,
    # 2026-09-28 대표 요청("코인별 뉴스가 코인 수가 너무 적음 — 두 번째 메시지로 빼서 코인 안내
    # 수를 늘려"): 5 → 12. 실측 09-21~27 매일 정확히 5건에서 막혔고(달력일 기준이라 저녁 이후
    # 글은 다음 날로 밀려 48h 신선도에 걸림), 뉴스는 실시간 발송이 꺼져 브리핑 두 번째 메시지로만
    # 나가므로 알림량과 무관. 코인당 24h 쿨다운은 유지 → 12건 = 서로 다른 코인 12개까지.
    # 2026-10-09 대표 요청("코인별 뉴스를 함축해서 최대한 여러 코인을 소개"): 12 → 25 →
    # 같은 날 피드백("25개는 너무 많으니 건당 내용 보강을 통해 좀 줄여도 됨"): 25 → 15.
    # 항목은 압축 형식(news_compact_enabled) 4~5줄 — 요약 1~2줄 보강.
    "news_alert_max_global_per_day": 15,    # 하루 총 상한 (매매 알림과 별도 카운트)
    # 2026-09-13 A안: 3 → 2 (채널 편중 방지). 09-28: 전체 상한 12 에 맞춰 2 → 4 — 채널 4개 ×
    # 4 = 16 ≥ 12 라 한 채널이 블록을 도배하지는 못한다. 10-09: 전체 15 에 맞춰 4 → 5
    # (텔레그램 4 + RSS 3 = 7채널 × 5 = 35 ≥ 15, 한 채널 최대 5/15).
    "news_alert_max_per_channel_per_day": 5,# 채널당 하루 상한
    "news_alert_coin_cooldown_hours": 24,   # 코인당 재발송 최소 간격
    "news_alert_min_length": 60,            # 원문 60자 미만은 노이즈로 스킵
    "news_alert_summary_max_chars": 500,    # 요약 상한(자) — 2026-08-27 250→500 (원문
                                            # 더 담기). MyMemory 폴백 500자 제한 초과 금지

    "news_translate_enabled": True,          # 뉴스 요약 한글 번역 (Papago→MyMemory 폴백→원문)

    # 뉴스 실시간 발송 스위치 (2026-09-13 사용자 결정 "A안" — 알림량 감축).
    # preview_alert_enabled 와 같은 패턴: **발송만** 끄고 파이프라인은 전부 유지한다.
    # OFF 여도 상한·쿨다운·오탐 필터·요약·번역·record_alert(kind='news') 는 종전대로
    # 수행하고, 렌더 결과를 news_digest_queue 에 적재해 다음 날 아침 브리핑
    # "📰 어제의 뉴스" 블록으로 요약 전달한다. True 로 되돌리면 즉시 실시간 재개
    # (큐는 쌓이지 않고 종전처럼 바로 발송).
    "news_alert_send_enabled": False,

    # 뉴스 v2 (2026-09-27 사용자 결정 Q1~Q3 — plan_2026-09-27_뉴스분석_고도화 추천안 A).
    # 영문 원문에서 구조(사실형 12유형·차트 분기선·방향 콜)를 뽑아 브리핑 항목을
    # 머리줄 / 요약줄(🟢🔴⚪ 사실 · 💬 의견 · 🌐 시장) / 설명 2~3문장 / 가격 맥락줄로
    # 조립한다. False 면 종전 렌더(번역문 첫 문장). 원문(summary_en)이 없는 과거
    # 큐 행은 True 여도 종전 경로로 렌더된다.
    "news_structured_enabled": True,
    # 🌐 시장 항목 — 티커 없는 시장 전체 뉴스(연준·ETF 자금·규제·거래소 해킹)를
    # 기존 뉴스 블록(하루 5건) 안에 포함(Q2). 수집 경로는 news_brief
    # .maybe_send_unmatched_news(run_collect 의 심볼 미해석 분기에서 호출).
    "news_market_enabled": True,
    # 이름 매칭·🌐 시장 경로(티커 없는 글)의 게시 경과 상한(시간). 신설 경로라 배포 첫
    # 회차에 수집 창(7일) 안의 옛 글이 몰려 들어오는 것을 막는다. 0 이면 제한 없음.
    "news_unmatched_max_age_hours": 48,
    # 티커 경로(코인 뉴스)의 게시 경과 상한(시간) — 2026-09-27 대표 결정 "48시간 이내".
    # 수집 창(7일) 안의 며칠 지난 글이 브리핑에 실리던 문제(샘플: 게시 4일 전 1건뿐).
    # 수집 단계(적재 거부)와 브리핑 렌더 단계(큐 잔존분 제외) 양쪽에 적용. 0 이면 제한 없음.
    "news_max_age_hours": 48,
    # 항목 설명 문장 수 상한(최소 2). 사용자 요청 "내용별 문장을 좀 길게" (2026-09-27).
    "news_detail_sentences": 3,
    # 압축 항목 (2026-10-09 대표 요청 "시세와 관련된 최고 중요내용만 간결하게, 핵심 키워드 +
    # 그래서 오른다/내린다, 최대한 여러 코인") + 같은 날 피드백(시작줄 맞추고 하위만 들여쓰기,
    # 판단 보강 요약 1~2줄). 항목 = 4~5줄(각 32칸 이내), 머리줄 0열 · 하위 줄 2칸 들여쓰기:
    #   ① <b>SYM</b> 칩 핵심 키워드   ② → 상승/하락 재료 · 이유 (의견은 "채널:"/"기사:" 인용)
    #   ③ 판단 보강 요약 1~2줄(없으면 생략)   ④ 24h 등락 · 출처
    # False 면 종전 긴 형식(머리줄/요약줄/설명 2~3문장/맥락줄). news_structured_enabled 가 꺼져
    # 있으면(원문 구조 없음) 이 스위치와 무관하게 종전 번역문 경로다.
    "news_compact_enabled": True,
    # 뉴스 대상 코인 시총 순위 상한 (2026-10-09 대표 요청 "시총 200위 안쪽 애들만").
    # 순위 = universe_cache_path(CoinGecko 메타)의 rank. rank 없음(top-N 밖)·초과는 제외.
    # 수집(news_brief — 일일 상한을 먹지 않게)과 브리핑 렌더(큐 잔존분) 양쪽에 적용.
    # 🌐 시장 항목은 대상 아님. 캐시 파일이 없거나 캐시에 없는 심볼은 판정 불가 → 허용(fail-open).
    # 0 이면 제한 없음.
    "news_max_mcap_rank": 200,
    # 영문 뉴스 RSS 입력원 (2026-09-29 대표 승인 — 09-29 브리핑 뉴스 0건: 텔레그램 4채널 글이
    # 시그널·홍보·미상장 코인 위주라 조건 통과 0). 뉴스 전용(셋업 수집 아님), 가입·키 없는 공개
    # 피드. 하류는 텔레그램 뉴스와 같은 news_brief 게이트·상한(채널=피드 이름 단위).
    "rss_news_enabled": True,
    "rss_news_feeds": [
        # 2027-01-01: 사이트 피드가 429 로 막혀(CoinDesk 기사 0건) 같은 내용의 FeedBurner 주소로 교체
        ["CoinDesk", "https://feeds.feedburner.com/CoinDesk"],
        ["Cointelegraph", "https://cointelegraph.com/rss"],
        ["Decrypt", "https://decrypt.co/feed"],
    ],
    "rss_news_max_items": 30,     # 피드당 최신순 상한

    # ── 알림 양식 v4 (2027-01-01 대표 승인) ──────────────────────────────────
    # 작성자 2줄(팔로워·봇 기록), 현재가 줄에 터치 시각, 52주 5줄→1줄, 200일선·추세 줄,
    # 소셜·비트 점유율 줄 대신 시장 주요 뉴스 1줄. False 면 종전 양식 그대로.
    "alert_format_v4": True,
    # 시장 주요 뉴스: 여러 매체가 함께 다룬 사건 1건(collector/news_rank.py). 수집 회차마다 갱신.
    "news_rank_enabled": True,
    "news_rank_latest_start_sec": 660,  # 수집 시작 후 이 시각이 지나면 이번 회차는 생략
    "news_rank_window_hours": 24,    # 이 시간 안의 기사만 센다
    "news_rank_min_outlets": 3,      # 서로 다른 매체가 이보다 적으면 뉴스 줄 생략
    "news_rank_fresh_hours": 9,      # 저장값이 이보다 오래되면 생략(수집 4h 주기 × 2회 + 여유)
    # [매체, 언어, RSS]. 같은 회사의 한글판은 매체명을 같게 둬 두 번 세지 않는다.
    "news_rank_feeds": [
        ["CoinDesk", "en", "https://feeds.feedburner.com/CoinDesk"],
        ["Cointelegraph", "en", "https://cointelegraph.com/rss"],
        ["Cointelegraph", "ko", "https://kr.cointelegraph.com/rss"],
        ["Decrypt", "en", "https://decrypt.co/feed"],
        ["The Block", "en", "https://www.theblock.co/rss.xml"],
        ["CryptoSlate", "en", "https://cryptoslate.com/feed/"],
        ["Cryptonews", "en", "https://cryptonews.com/news/feed/"],
        ["BeInCrypto", "en", "https://beincrypto.com/feed/"],
        ["U.Today", "en", "https://u.today/rss"],
        ["CryptoPotato", "en", "https://cryptopotato.com/feed/"],
        ["AMBCrypto", "en", "https://ambcrypto.com/feed/"],
        ["Bitcoin.com", "en", "https://news.bitcoin.com/feed/"],
        ["The Defiant", "en", "https://thedefiant.io/api/feed"],
        ["CoinGape", "en", "https://coingape.com/feed/"],
        ["CryptoDaily", "en", "https://cryptodaily.co.uk/feed"],
        ["TokenPost", "ko", "https://www.tokenpost.kr/rss"],
        ["Blockmedia", "ko", "https://www.blockmedia.co.kr/feed"],
        ["Bloomingbit", "ko", "https://bloomingbit.io/rss.xml"],
        ["CoinReaders", "ko", "https://www.coinreaders.com/rss/rss_news.php"],
    ],

    # 알림 트리거
    "preview_band_pct": 1.0,             # entry 대비 이 % 이내 접근 시 예고
    # 접근 예고 알림 발송 스위치 (2026-07-31 사용자 결정 — 질문카드).
    # 예고를 보면 조기 진입 유혹이 생겨 **완전 제거**한다: 첫 알림 = 진입가 터치
    # 본알림. 발송(과 record_alert/원장 기록)만 끄고 상태 전이(mark_previewed)와
    # 관찰 집계(previews_total/preview_dwell)는 그대로 유지한다 — True 로 되돌리면
    # 즉시 재개되고 관찰 시계열도 끊기지 않는다.
    "preview_alert_enabled": False,
    # TP(목표 도달) 알림 발송 스위치 (2026-09-13 사용자 결정 "A안" — 알림량 감축).
    # preview_alert_enabled 와 동일 패턴: **발송만** 끈다. OFF 여도 tp_alert_idx
    # CAS 전진·resolve_outcome·record_mfe_mae·record_alert(kind='tpN')·
    # alert_ledger.append 는 전부 그대로 수행한다 — 적중 통계·중복 방어선 무손상.
    # 구현 주의: OFF 는 "발송 성공"과 동일하게 취급해야 pending_tp 재시도 루프에
    # 빠지지 않는다(monitor/price_check._tp_dispatch). 실제 발송 여부는
    # alerts_log.sent(0/1) 로 구분 기록된다.
    # 대체 전달: 다음 날 아침 브리핑 "🏁 어제 목표 도달" 블록.
    "tp_alert_send_enabled": False,
    "cluster_band_pct": 1.0,             # 같은 코인 내 이 % 이내 entry 는 한 클러스터로 병합
    "level_expiry_hours": 168,           # 미터치 레벨 만료 (7일)

    # ── 결과 이모지 반응 (2026-09-22 Q4 사용자 결정) ────────────────────
    # 이미 보낸 터치 본알림 메시지에 Telegram setMessageReaction 으로 사후 결과를
    # 붙인다 — **새 메시지 0건**, 알림 양식 불변, 기존 봇 토큰 그대로(추가 인증 없음).
    # 봇은 메시지당 반응 1개라 새 반응이 이전 것을 교체한다(👍 → 🏆).
    # ⚠️ ✅·❌ 는 Telegram 허용 이모지 목록(ReactionTypeEmoji)에 없어 쓸 수 없다 —
    # 허용 목록 안에서 의미가 통하는 4종을 골랐다.
    # tp_alert_send_enabled=False(현 운영값)와 **무관하게 동작**한다 — 반응은 '발송'이
    # 아니라 기존 메시지의 속성이다. 반응 실패는 전부 무해(판정·회차 불변).
    "result_reaction_enabled": True,
    # 실패(👎)만 따로 끄는 스위치 — 손절 표시가 거슬릴 수 있다는 사용자 취향 분리.
    # False 면 👎 만 생략하고 🏆/👍/👌 는 그대로 달린다.
    "result_reaction_fail_enabled": True,
    # 결과 키 → 이모지. 우선순위는 monitor/price_check._REACTION_PRIORITY
    # (hit 🏆 > tp_partial 👍 > timeboxed_win 👌 > fail 👎) — 클러스터 형제가 같은
    # message_id 를 공유하므로 더 좋은 결과가 나쁜 결과에 덮이지 않게 한다.
    "result_reaction_emoji": {
        "hit": "🏆",             # 최종 목표 완주(hit 종결)
        # 2026-09-22 사용자 선택: "오엑스(✅/❌)"를 원했으나 텔레그램 허용 목록에 없어
        # 가장 가까운 👍/👎 로 확정. 여기 값만 바꾸면 코드 수정 없이 교체된다.
        "tp_partial": "👍",      # 첫/중간 목표 도달, 사다리 진행 중
        "timeboxed_win": "👌",   # 이익 상태로 기간 만료
        "fail": "👎",            # miss · timeboxed_loss
    },

    # ── 시장환경 필터 (2026-08-14 고도화) ─────────────────────────────
    # 데이터 수집만 — 알림 메시지 양식 불변. 실패 시 무시(fail-safe).
    "macro_dxy_enabled": True,           # DXY 달러인덱스 (Yahoo Finance, 무료)
    "macro_fomc_cpi_enabled": True,      # FOMC/CPI 정적 캘린더 (API 0콜)
    "macro_dvol_enabled": True,          # Deribit DVOL 변동성지수 (무료)
    # 토큰 언락 경고 — 2026-09-13 폐기(B2). DeFiLlama 가 유료로 전환해
    # /unlocks/upcoming 은 404, /emissions 는 402 를 돌려준다. 한 달째
    # touch_token_unlock_pct 결측률 100% 라 회차마다 죽은 HTTP 호출만 나가고 있었다.
    # 무료 대체 소스가 없어 스위치를 내린다(컬럼·테이블은 과거 데이터 호환 위해 유지).
    # 무료 대체가 생기면 여기만 True 로 되돌리면 된다.
    "token_unlock_enabled": False,       # DeFiLlama 토큰 언락 경고 (2026-09-13 유료화로 비활성)
    # Hash Ribbons (2026-08-15) — mempool.space 무료 해시레이트, 채굴자 항복/회복
    # 감지. 수급 판정 내부 보정 전용(알림 무노출).
    "hash_ribbons_enabled": True,

    # ── 모닝 브리핑 (2026-08-15 사용자 확정: "모닝브리핑은 좋아") ──────────
    # 하루 1회, KST 아침 시간창에 시장환경 요약 1통. 엔트리 알림 양식과 무관한
    # 별도 메시지 종류 — 주간리포트와 같은 meta 주기 판정 패턴(외부 크론 불필요).
    "morning_brief_enabled": True,
    # 고변동 경제지표 발표 30분 전 개별 알림 (2026-10-09 대표 요청 — notify/macro_alert.py).
    # 대상: CPI·FOMC 금리결정·비농업 고용(암호화폐 발표 직후 변동성 최상위 3종). 소리 있는 발송.
    "macro_prealert_enabled": True,
    "macro_prealert_types": ["CPI", "FOMC", "NFP"],
    "macro_prealert_window_minutes": 35,   # 발표 전 이 분 이내 첫 회차가 1회 발송(회차 ~4분 간격)
    "morning_brief_kst_hour_from": 8,    # 이 시각(포함)부터 발송 창
    "morning_brief_kst_hour_to": 10,     # 이 시각(미만)까지 — 놓치면 그날 생략

    # 알림 필터
    # 2026-08-17 사용자 결정: C → D 완화. 근거: 최근 30일 실측 승률 D 45% >
    # C 36% (A 12% · S 9% 로 상위 등급 예측력이 오히려 낮음 — v5 산식 재점검
    # 대상). 억제된 D 18건/주 발송 → 하루 +2.5건 예상. Universe300 관찰 원칙과
    # 상충하지만 preview 완전 중단(07-31) 후 알림량 급감 대응.
    # 2026-09-13 사용자 결정 "A안": D → C 원복(상향). 근거(v5 이후 28일 실측,
    # research_2026-09-13_db_analysis.md): 최하위 D 터치 41건의 승률 22.7%,
    # **TP1 도달 0건** — 도달이 한 건도 없는 구간이라 노이즈만 잘려 나간다.
    # C 이상은 그대로 통과하므로 상위 등급 표본은 무손상. D→C 로 되돌리는 건
    # 이 한 줄 수정으로 즉시 가역.
    "alert_min_grade": "C",              # 이 등급 이상만 알림 (수집은 전부 저장)
    # 유음(소리) 최소 등급 (2026-08-15 Tier1): 이 등급 이상 터치만 소리, 미만은
    # 무음 발송(disable_notification — 메시지 내용·양식 완전 동일, 소리만 제거).
    # 근거(research_2026-08-15_alert_quality.md): 푸시 2~5건/주에 사용자 46% 이탈,
    # PagerDuty 경보 예산 15건/주.
    # 2026-09-13 사용자 결정 "A안": "B" → "C" 로 낮춰 **통과한 알림 전부 유음**.
    # 근거: 같은 날 alert_min_grade 를 D→C 로 올려 노이즈(D 41건, TP1 도달 0건)를
    # 잘라냈고, 남는 실시간 알림이 하루 3.5건 수준이라 경보 예산(15건/주) 안에
    # 충분히 들어온다. 종전엔 82.6% 가 무음이라 소리 나는 건 하루 1.2건뿐이었고,
    # 그 상태로 총량까지 줄이면 놓칠 위험이 오히려 커진다. 되돌리려면 "B".
    # (게이트가 "C" 라 실질적으로 "전건 유음"이며, 게이트를 D 로 되돌리면
    #  D 는 다시 무음이 된다 — 두 값의 관계가 정책의 전부다.)
    "alert_sound_min_grade": "C",
    # 2026-08-17 사용자 결정: 3 → 5 완화. 인기 알트 반복 터치 억제 45건/주
    # 완화 목적. 글로벌 상한(15)은 유지 — 코인당만 여유.
    # 2027-01-01 대표 결정("전체 개발" — 기획안 16번): 하루 상한 제거. 0 = 상한 없음.
    # 알림이 많으면 대표가 /제외 나 필터로 조인다(01-01 방침). 종전 5 / 15.
    "alert_max_per_coin_per_day": 0,     # 코인당 하루 알림 상한 (0=없음)
    "alert_max_global_per_day": 0,       # 전체 코인 합산 하루 알림 상한 (0=없음)
    "alert_min_timeframe_hours": 4.0,    # 이 타임프레임 미만 아이디어는 알림 제외
                                          # (스캘핑/단타 필터). NULL(미명시)은 통과.
    # 최종(마지막) TP 가 진입가 대비 이 % 미만이면 알림 제외 (2026-08-03 사용자 결정:
    # "최종 TP <5% = 레버리지(선물)용 설계, 스팟 스윙 대상 아님". 실측 근거: 2~5%
    # 구간 종결 29건 hit 10/miss 19(34%), 3~5%는 18%). 07-29 신설 당시 5%였다가
    # 07-30 에 2%로 완화했던 것을 설정키로 분리하며 5%로 복원. 등급 감점표 경계
    # (grading.SWING_MIN_TP_PCT=2, 배점표 구조 공유)와는 별개 — 감점은 그대로.
    # 경계는 프로젝트 관례대로 '이상 통과'(정확히 5.0% = 발송). 형제 승계(m-4) 유지.
    "alert_min_last_tp_pct": 5.0,

    # ── TP 없는 글 터치 알림 배제 (2026-09-22 D1/R1) ────────────────────
    # 실측 근거(plan_2026-09-22_최종버전_종합검토.md §2-1 D1): TP·SL 둘 다 파싱
    # 되지 않아 판정축이 judgment_mode='timeboxed' 로 떨어지는 글은 실현수익
    # 평균 -2.37% / PF 0.60(이상치 제외, n=78) — 세 모드 중 **유일한 음의
    # 기대값**이고 발송분 31건의 PF 는 0.13. 09-13 C 컷 상향이 이미 사실상
    # 차단(발송 31→1건)하고 있으나, 컷을 되돌리면 재발하므로 규칙으로 못박는다.
    # 따라서 알림량 영향은 ≈0 이고 v6 관찰과 겹치지 않는다(plan §3 순서 원칙).
    # 적용 범위: **터치 본알림만**(예고는 미적용). 터치 기록·판정·MFE 추적은
    # 그대로 — 데이터는 계속 쌓이고 알림만 억제된다. 되돌리기는 False 한 줄.
    "alert_exclude_no_tp": True,

    # 등급 산식 버전 (2026-08-01 S10 안3 — plan_S10_grade_recalibration.md)
    # grade_formula_ver: 신규 채점분에 levels.grade_ver 로 기록되는 태그. 과거 행은
    # NULL 유지(구 산식) — 소급 재라벨 금지(사용자 결정 D4). 캘리브레이션은 버전
    # 분리 집계(v3 기본, 구버전은 "구 산식(참고)" 병기).
    # v4 (2026-08-03, 사용자 질문카드): 팔로워 상단 강화(최대 25) + SL 보너스 +10→+3.
    # 리서치: izrua_company/planner/sprint08_SL없는시그널_등급설계_리서치.md
    # v5 (2026-08-15, 사용자 승인 Tier1 스프린트): TP 사다리 0~1단 감점 -3.
    # 실측 근거(research_2026-08-15_db_signal_analysis.md): 2단+ 48.2% vs
    # 0~1단 31.7% (+16.5%p, n=189, v4 표본에서도 재현) — 종결 189건 기준
    # 현재 채점 밖 신호 중 가장 두꺼운 판별력. 감점 폭 -3은 v4 SL 보너스(+3)와
    # 대칭 — 조이기 전용(경계 C=40 근처만 영향, 완화 없음).
    # v6 (2026-09-22, 사용자 결정 Q1·Q3): 수집→터치 지연 감점 -6 + 등급 경계
    # 재보정(A≥55/B≥47/C≥40, S 폐지). 근거: research_2026-09-17_db_analysis.md.
    "grade_formula_ver": "v6",
    # 작성자 실적 가점(안2) 롤백 스위치 — False 면 calculate_grade/regrade_current
    # 양쪽에서 실적 가점 0 고정(배점표 축소분(안1)은 유지 — 위험 없는 부분).
    # 배포 후 1주 알림량 ±10% 이탈 시 이 값만 False 로 되돌린다(§6-4).
    "grade_author_points_enabled": True,

    # ── 등급 경계 (2026-09-22 v6 Q3 — 표시 정상화) ─────────────────────
    # (등급, 최소 점수) 내림차순. 첫 매칭 적용, 어디에도 안 걸리면 'D'.
    # **목적은 예측력이 아니라 라벨 정상화**다 — 같은 판정축(tp_sl) 안에서
    # touch_score↔승패 상관 r=−0.028(사실상 0). v5 이후 S·A 발급 0건(최고 62점)
    # 이던 죽은 라벨을 되살리는 변경이며, C 컷이 40 그대로라 alert_min_grade='C'
    # 의 **실효 컷은 불변**(v5 이후 터치 245건 시뮬: A 50·B 63·C 33·D 99,
    # C 이상 통과 ≈4.0건/일 vs 현행 4.36).
    # 되돌리기: [["S", 85], ["A", 70], ["B", 55], ["C", 40]] (v5 경계 복원).
    "grade_thresholds": [["A", 55], ["B", 47], ["C", 40]],

    # ── 수집→터치 지연 감점 (2026-09-22 v6 Q1) ─────────────────────────
    # 근거(tp_sl 층 한정, research_2026-09-17_db_analysis.md §1-2): 지연 <30분
    # 승률 25.9%(n=81, Wilson LB80 20.2%) vs 24h+ 48.7%(n=39, LB80 38.7%) —
    # judgment_mode 층화를 통과한 유일한 신호(격차 +22.8%p, 단조, LB80 비겹침).
    # "글이 올라오자마자 닿는 진입가는 이미 지나간 자리".
    # **터치 재채점에서만** 실린다(수집 시점엔 지연값이 없어 None → 0점).
    # 롤백: grade_touch_delay_enabled=False 한 줄.
    "grade_touch_delay_enabled": True,
    "grade_touch_delay_min_minutes": 30,   # 이 분 미만이면 감점
    "grade_touch_delay_penalty": -6,       # 사다리 감점(-3)의 2배 — 근거 격차도 5배+

    # ── 거래대금 순위 감점 (2026-09-22 D2/R3 — 사용자 결정 "등급 감점 방식") ──
    # 근거(plan_2026-09-22_최종버전_종합검토.md §2-1 D2): 터치 시점 업비트 24h
    # 거래대금 순위 1-20위 군의 승률 49.3%·PF 1.32(n=146) vs 100위+ 61.9%·PF 1.90
    # (n=84). 공정 승률 35.7% vs 50.0%(LB80 42.9). tp_sl 층에서도 방향 유지.
    # "대형 코인의 지지선 글은 이미 모두가 보고 있는 자리"라는 해석.
    # **터치 재채점에서만** 실린다(수집 시점엔 순위가 없어 None → 0점) —
    # 지연 감점(v6 Q1)과 완전히 같은 배선. score_breakdown 키 "vol_rank".
    #
    # ⚠️ **2026-10-06 까지 False 고정.** v6 지연 감점 2주 관찰(~10-06)이 끝나기
    # 전에는 켜지 않는다 — 09-13 교훈 "알림량을 바꾸는 변경은 겹치지 않는다"
    # (plan §3 순서 원칙). 그 날짜 이후 True 한 줄로 활성화, 되돌리기도 한 줄.
    "grade_volume_rank_enabled": False,
    "grade_volume_rank_top_n": 20,         # 이 순위 **이하**(1~N)면 감점
    # -6: 종결 터치 표본(n=214, 운영 DB 2026-09-22) 시뮬 기준 추천값.
    # 후보 비교(1-20위 군 C 이상 통과율 감소 / 잘려나간 건의 승률):
    #   -3 → 6.2% / 0.0%   -4 → 8.3% / 0.0%   -6 → 14.6% / 14.3%
    #   -9 → 25.0% / 41.7%  -10 → 33.3% / 37.5%
    # 기획서 목표(25~35% 감소)는 -9~-10 이 충족하나 그 구간부터 **승률 40%대의
    # 정상 신호를 자르기 시작**한다(전체 통과군 승률도 -6 의 65.4% 가 최대).
    # 상세표는 izrua_company/note_2026-09-22_volrank_notp.md.
    "grade_volume_rank_penalty": -6,

    # 작성자 랭킹 (ACCURACY_DB_PLAN 2단계, 2026-07-26 카드 확정 — 표시·리포트용, 필터 미사용)
    "rank_half_life_days": 90,           # 최신성 가중 반감기 (w=0.5^(경과일/90))
    "rank_z": 1.28,                      # E_LB 80% 단측 신뢰하한 계수
    "rank_prior_m": 10,                  # 워쳐 prior 최대 강도 (m_eff=min(m, 워쳐표본))
    "rank_min_neff": 5,                  # 자체 승률 표시·랭킹 등재 게이트 (raw n≥5 대체)
    "rank_grade_neff": 30,               # 등급 부여 게이트 (3단계, 향후)

    # 주간 성적 리포트 (2026-07-26: 외부 크론 등록 없이 가격체크 회차가 흡수)
    # 2026-07-26 사용자 결정: **자동 발송은 끈다**(샘플을 보고 알림으로 받을 가치가
    # 없다고 판단). 단 데이터 축적·계산 절차는 전부 유지한다 — 적중 판정, ret_24h,
    # daily_stats, E_LB/수축승률/합의/베이스라인 계산 모두 그대로 쌓이고, 보고 싶을 때는
    # `python scripts/run_weekly_report.py` 로 즉시 볼 수 있다. 나중에 다시 받고 싶으면
    # 이 값만 True 로 되돌리면 된다(주기 판정 meta 는 그대로라 바로 재개됨).
    "weekly_report_auto_send": False,
    # 역신호 확정/해제 경보 발송 스위치 (2026-08-01 사용자 결정 — 향후 분석용
    # 저장만, 텔레그램 발송 안 함. 판정·meta 기록·show_status 표시는 계속 쌓이며
    # True 로 되돌리면 다음 스냅샷 회차부터 즉시 재개 — weekly_report_auto_send
    # 와 같은 패턴).
    "reverse_alert_send_enabled": False,
    # 작성자 주간 스냅샷(역신호 '2주 연속' 판정용 원천 데이터) — 리포트 발송과 무관하게
    # 계속 쌓인다. 저장 전용이라 알림·필터에 영향 없음(2026-07-26 사용자 결정).
    "author_snapshot_interval_hours": 168,
    "weekly_report_interval_hours": 168,   # 발송 주기 (7일)
    "weekly_report_retry_minutes": 60,     # 발송 실패 시 재시도 백오프
    "weekly_report_kst_hour_from": 9,      # 이 시각 이후에만 발송 (새벽 발송 방지)
    "weekly_report_kst_hour_to": 22,       # 이 시각 전까지만 발송

    # ── 주간 리포트 v2 (2026-09-22 R4 — 지표 나열형 → 의사결정형 개편) ──
    # 목표 길이 3,500자. 넘으면 _fit_weekly 가 구분선/줄 경계에서 자르고 한 줄로
    # 알린다(텔레그램 4096 분할 발송 전에 리포트 스스로 예산을 지킨다 — 두 통으로
    # 쪼개진 주간 리포트는 읽히지 않는다).
    "weekly_report_max_chars": 3500,
    # 요약·관찰 줄의 소표본 임계. 이 미만이면 화살표를 생략하고 "(n=…, 참고)" 로만
    # 표기한다(소표본에서 화살표는 노이즈를 방향으로 착각하게 만든다).
    "weekly_report_min_n": 10,
    # 관찰 줄 최대 개수 (TradeZella 주간 리뷰 프레임의 "관찰 3개").
    "weekly_report_observations": 3,
    # 작성자 랭킹 표시 상한 (수학·정렬은 불변, 표시만 상위 N).
    "weekly_report_top_authors": 5,
    # 관찰·집계 누적 창(일). 1주 창은 그룹당 n≥10 을 거의 못 넘어 4주 누적으로 본다.
    "weekly_report_pool_days": 28,
    # ④ 다음 판단 마일스톤 목표치 (plan_2026-09-22 §3 라운드2 S1·S2 트리거).
    "weekly_report_milestone_v6": 150,     # v6 지연감점 평가 — 종결 150건
    "weekly_report_milestone_mfe": 50,     # MFE/MAE e-ratio — 종결 50건

    # 초과 적중률 베이스라인 (2026-07-26 카드 B안: ret_24h 양수 비율 재사용, 비용 0)
    "baseline_min_n": 20,                  # pooled 표본이 이 미만이면 그 주 섹션 생략

    # 합의(confluence) — 표시 전용, E_LB/정렬 키 미반영 (Phase 1)
    "confluence_window_hours": 168,        # 클러스터 재구성 시 두 터치의 최대 시간 간격
                                           # (= level_expiry_hours, 동시 생존 가능 상한)
    "confluence_min_clusters": 2,          # 작성자 클러스터 수가 이 미만이면 표시 생략

    # 가격 sanity 배수 — extractor 파싱과 price_check 판정 양쪽에서 공유
    "sanity_lo_mult": 0.25,
    "sanity_hi_mult": 4.0,

    # 수집 단계 진입가 sanity **하단** 허용폭 (2026-09-14, 감사 F3).
    # 상단은 parse_setup(max_dev=0.60) 이 맡고, 이 값은 "진입가가 현재가보다 아래"
    # 방향만 본다. 위아래가 뜻하는 바가 달라서다 — 위는 '이미 지나간 자리/오파싱'
    # 이지만 아래는 **가격이 오른 뒤의 깊은 눌림목 대기**로 정상이다.
    # 대칭 ±60% 였다면 실측 NEAR(진입 1,360원 vs 현재 3,138원 = −56.7%, 감시 중인
    # 정상 레벨)가 커트에서 3.3%p 차이로 아슬아슬했다. 같은 날 감시 단계 방어선
    # (watch_entry_max_below_pct=0)도 하단은 검사하지 않기로 했는데 수집 단계만
    # 대칭이라 두 관문의 기준이 어긋나 있었다.
    # 0.90 = 현재가의 10% 미만이면 기각 — 그 아래는 눌림목이 아니라 자릿수
    # 오파싱(0.83 → 0.083)이다. 1.0 이상으로 두면 하단 검사를 사실상 끈다.
    "sanity_below_max_dev": 0.90,

    # 감시 단계 진입가 sanity (2026-09-13 B1) — 수집 때 현재가를 몰라 extractor
    # sanity 를 우회한 엉터리 진입가(레버리지 배수·퍼센트가 진입가로 저장된 건)를
    # 감시 회차에서 걸러내는 2차 방어선. 진입가(KRW 환산)가 현재가에서 아래 허용폭을
    # 넘게 벗어나면 그 레벨을 expired_reason='entry_insane' 으로 만료한다.
    #
    # ⚠️ 방향별로 기준이 다르다(비대칭) — 대칭 ±60% 는 정상 레벨을 함께 죽인다.
    # 부호 있는 이탈률 dev = (진입가KRW - 현재가) / 현재가 × 100 으로 분기한다.
    #   · dev > 0 (진입가가 현재가 **위**): 롱 대기인데 진입가가 이미 지나간 자리에
    #     있다는 뜻 — 오파싱 탐지축이다. 60% 유지(extractor parse_setup max_dev=0.60
    #     과 같은 폭이라 두 관문이 같은 기준을 쓴다).
    #   · dev < 0 (진입가가 현재가 **아래**): "가격이 올라 아직 안 닿은" 정상 대기
    #     상태이며 level_expiry_hours(7일) 만료로 자연 정리된다 → 기본 비활성(0).
    #
    # 근거(실측 2026-09-13, 업비트 실시간 시세 × 감시 중 30건): 하단 이탈은 '가격이
    # 올라 아직 안 닿은' 정상 대기 상태이며 7일 만료로 정리된다. 실측 정상 레벨 최대
    # 하단 이탈 56.7%(NEAR id=685, 진입 1,360원 vs 현재 3,138원 — 대칭 60% 커트
    # 바로 아래로 아슬아슬했다. 다음은 LINK 42.4%, ARB 41.1%) vs 오염 레벨 최소
    # 상단 이탈 2,552%(나머지는 8,400% / 31,381% / 158,778%) — 두 분포는 자릿수가
    # 달라 상단 60% 하나로 충분히 갈린다.
    # 각 값은 0 이하면 그 방향 검사를 끈다.
    # 2026-09-14 상향(60 → 300, 감사 F2): 60% 는 **정상 급락을 오파싱으로 오인**한다.
    # 이 방어선은 터치 판정 루프보다 앞에 있어서, 회차가 길게 끊긴 뒤(09-13 러너
    # 291분 정지 같은 상황) 가격이 진입가 아래로 크게 빠진 레벨은 '소급 터치'가
    # 아니라 'entry_insane 만료'가 된다 — 진입가 1,000원짜리가 500원으로 빠지면
    # dev=+100% 라 60% 커트에 걸리는데, 그건 잡아야 할 오파싱이 아니라 **놓치면
    # 안 되는 터치**다. 코인이 하루에 반토막 나는 건 드문 일이 아니다.
    # 실측 분포상 두 집단은 자릿수가 다르다: 정상 레벨 최대 상단 이탈 +12%(ONDO·UNI)
    # vs 오염 레벨 최소 +2,552%(MASK). 60~2,552% 는 표본 0의 미검증 구간이라
    # 커트를 그 사이 어디에 둬도 오염 탐지력은 같고, 낮을수록 정상 급락만 더 죽인다.
    # 300 이면 가격이 1/4 토막 나도 터치 판정이 우선이고 오염은 그대로 걸린다.
    "watch_entry_max_above_pct": 300.0,  # 진입가가 현재가보다 위 — 오파싱 탐지축
    "watch_entry_max_below_pct": 0.0,    # 진입가가 현재가보다 아래 — 기본 비활성

    # ── 무장(arming) 게이트 (2026-09-27 즉시터치 버그 수리 ①) ──────────────
    # 버그: 터치 판정이 "수집 이후 저가 ≤ 진입가" 하나뿐이라, **수집 시점에 이미
    # 현재가가 진입가 아래인 롱 레벨**이 2분 뒤 회차에서 곧바로 '터치'로 발송됐다.
    # 전형은 돌파 트리거 글이다 — "$1.42 BREAKOUT" 은 1.42 를 **위로** 뚫으면
    # 사라는 뜻인데, 현재가가 1.17 이면 판정부는 "저가 1.17 ≤ 1.42" 로 읽는다.
    # 실사례 SUI id=884: 진입 1,933원 vs 현재 1,590원(관통 17.5%)으로 발송.
    # 운영 DB 실측: 즉시터치(<10분) & 관통>10% 33건 · 발송 14건 · 종결 승률
    # 4.3%(1/23) vs 정상 터치(관통≤2%) 60.9%.
    # 수리: 롱 레벨은 현재가가 진입가 **위**에 있는 것을 한 번 확인(=무장)한
    # 뒤에만 터치·예고 판정 대상이 된다. 그러면 "위에서 내려와 닿았다"는 터치의
    # 원래 의미가 회복되고, 돌파 트리거 글은 실제로 돌파할 때까지 기다린다.
    # levels.armed / armed_at 컬럼에 상태가 남고, 판정 캔들 하한이
    # max(collected_at, armed_at) 이 되어 무장 전 저가로는 터치되지 않는다.
    # False 로 두면 전 레벨을 무장 취급 = 종전 동작(롤백 스위치 한 줄).
    "watch_arming_enabled": True,
    # 레거시 관용(%) — armed 가 아직 NULL(이 기능 배포 이전 수집분)인 레벨의
    # **첫 판정에만** 적용한다. 배포 첫 회차에 현재가가 진입가 바로 아래(예고
    # 밴드 안 등)인 정상 대기 레벨까지 armed=0 으로 잠그면, 그 레벨들은 가격이
    # 다시 진입가 위로 올라올 때까지 무알림이 된다 — 정상 대기를 벌주는 셈이다.
    # 그래서 NULL & current >= entry*(1 - 2%) 면 1 로 판정한다. 일단 0 으로
    # 기록된 뒤 0 → 1 로 올라갈 때는 관용 없이 current >= entry 를 요구한다
    # (관용을 계속 적용하면 진입가 2% 아래에서 '무장'해 버그가 축소 재발한다).
    "watch_arm_tolerance_pct": 2.0,
    # 레거시 기준선(epoch) — 2026-09-27 S1 수리(감사 P0-3 / A-T2). 위 관용이
    # 실제로는 **모든 신규 레벨**(INSERT 시 armed=NULL)에 적용돼, 진입가 0~2%
    # 아래에서 수집된 글이 즉시 터치됐다. 이제 collected_at 이 이 시각 **이전**인
    # 행만 관용 대상이다. 값 = 운영 DB 에서 무장이 처음 기록된 회차
    # (data 커밋 dbfe55dde, meta.last_cycle_at 1790473697.16
    #  = 2026-09-27 10:48:17 KST, bf84af80b 배포 직후 첫 회차). 런타임은
    # meta.arming_since 를 우선하고, 없으면 이 값을 meta 에 1회 기록해 쓴다.
    # 관용으로 무장한 경우(진입가 아래에서 무장)는 armed_at=now 가 된다.
    "watch_arming_since_ts": 1790473697.0,

    # ── 관통 깊이 게이트 (2026-09-27 즉시터치 버그 수리 ② 안전망) ──────────
    # 무장 게이트가 새더라도(수집 경로가 또 바뀌거나, 스위치가 꺼졌거나) 알림
    # 직전에 한 번 더 막는다. 터치 감지 시 현재가 기준 관통 깊이
    # pen = (진입가상단 - 현재가)/진입가상단 × 100 이 이 값을 넘으면 발송만
    # 억제한다(터치 기록·판정·MFE 는 그대로 — no_tp 게이트와 같은 관례).
    # 현재가 기준인 이유: touch_penetration_pct 는 완성 캔들만 인정해 실시간
    # 터치에서 대부분 NULL 이라 게이트로 쓸 수 없다.
    # 10.0 의 근거: 정상 터치 관통은 ≤2% 에 몰려 있고 오염 집단은 >10% 다
    # (실측 33건). 그 사이 구간은 표본이 얇아 커트 위치가 탐지력을 거의
    # 바꾸지 않으므로, 정상 급락 터치를 죽이지 않는 쪽(느슨한 10)을 택했다.
    # 0 이하면 게이트 OFF.
    "alert_touch_max_penetration_pct": 10.0,

    # ── 알림 표시 정합 (2026-09-27 S2, 감사 D/A 표시 레이어) ──
    # 대표 후보를 '자기 진입가에 도달한 멤버'로 한정(T9/D3). 섀도 멤버가 대표가
    # 되면 작성자·등급·목표가 아직 체결 안 된 셋업의 것이 된다. 등급 필터 입력이
    # 같이 바뀌므로(다중 멤버 클러스터만) 롤백 스위치를 둔다. False = 종전(전 멤버).
    "alert_rep_reached_only": True,
    # 표시 등급 = 발송 필터가 본 등급(D15). False = 종전(F3 재조정 후 등급 표시).
    "alert_display_filter_grade": True,
    # 김프 표시 가드(T7): |김프| 가 이 값(%)을 넘으면 김프 행 생략(심볼 충돌 방어).
    # 0 이하 = 가드 OFF.
    "kimchi_display_max_abs_pct": 15.0,

    # ── 알림 항목 v3 (2026-09-27 대표 최종 확정, 항목별 표시 스위치) ──
    # 표시만 가른다 — 데이터 수집·등급 산식·DB 스냅샷 기록은 스위치와 무관하게 유지.
    # 제외 5행(기본 OFF): 🔴 DEX 매도세 · 💧 DEX 저유동 · ⛓ 활성주소(상위/하위) ·
    # 📉 워쳐 SL률 · 🪙 알트장(코드 유지 — 대체 소스 교체 후 재활성 대비).
    "alert_show_dex_sell": False,
    "alert_show_dex_liq": False,
    "alert_show_active_addr": False,
    "alert_show_watcher_sl": False,
    "alert_show_altseason": False,
    # 🌍 비트 점유율은 유지(대표 확정 — 제외 아님, 판정 미부착).
    "alert_show_btc_dom": True,
    # 🌍 줄 끝 '· 알트 상승 55%'(업비트 BTC 제외 KRW 종목 중 24h 상승 비율, 판정 없음)
    "alert_show_alt_breadth": True,
    # 추가 4행(기본 ON, 추가 API 호출 0 — 일봉·4시간봉·market/all 응답 재사용):
    # 🔊 거래량 N배 · 판정 / 📏 30일 저점 ±N% · 판정 / ⚠️ 업비트 주의종목 · 매수 보류 /
    # ⏱ 글 이후 ±N% · 판정
    "alert_show_rvol_d20": True,
    "alert_show_low30": True,
    "alert_show_upbit_warning": True,
    # ⏱ 글 이후: 2026-09-27 v3b 대표 결정으로 표시 OFF(스냅샷은 계속 기록)
    "alert_show_post_move": False,
    # 업비트 투자유의(market_event.warning) 코인은 알림 발송 직전 차단(v3b 대표 확정 —
    # 상장폐지 직전 코인 추천 방지). 터치 기록·판정은 그대로, alerts_log 'touch_warning' sent=0.
    # 조회 실패 시 fail-open(수집 단계 universe_exclude_upbit_warning·공지 감시가 1차 방어).
    "alert_block_upbit_warning": True,
    # 52주 블록 한 줄 병합('📍 52주 위치 23% · 고가 -53%', 5줄→1줄) — 기본 OFF(대표 결정
    # 대기). 최악 조건(업비트 주의·글 이후 동시 표시)에서도 행 수 감소를 보장하는 옵션.
    "alert_week52_compact": False,
    # 판정 기준 (대표 확정, 백테스트 msgitems_R1): 표시 값(반올림) 기준으로 판정.
    # 거래량(전일÷20일): [lo, hi) 매수 우호 / < lo 관망 / ≥ hi 과열 주의
    "alert_rvol_favor_band": (1.0, 1.5),
    # 30일 저점 대비 %: [lo, hi) 매수 우호 / < lo 관망(이탈 포함) / ≥ hi 추격 주의
    "alert_low30_favor_band": (5.0, 15.0),
    # 글 이후 가격 이동 %: |x| ≤ ok 매수 가능 / x ≥ chase 추격 주의 / 그 외 관망.
    # 게시 시각이 이 일수보다 오래됐으면 줄 생략.
    "alert_post_move_ok_abs_pct": 5.0,
    "alert_post_move_chase_pct": 10.0,
    "alert_post_move_max_age_days": 7.0,
    # 시장심리(공포탐욕) < 이 값이면 매수 우호, 이상이면 관망(운영 DB: 65 미만 강함).
    "fng_favor_below": 65,
    # 김프 조건부 표시: |김프| 가 이 값(%) 이상일 때만 행 표시(판정 미부착 — 수준과
    # 7일 수익률 상관 −0.06). 0 = 항상 표시(종전). 15% 상한 가드(위)와 공존.
    "kimchi_display_min_abs_pct": 3.0,
    # 💬 소셜 경고(소스 중립 — 현재 StockTwits): 매수 비중 bull/(bull+bear) 이 이 값
    # 이하 + 태그 표본 social_warn_min_n 이상일 때만 '💬 소셜 매도 우세 · 주의'.
    # 0.5 = 문구('매도 우세' = 매수 ≤ 매도)가 사실이 되는 경계이자 운영 DB 147 터치
    # 분포의 하위 5.4%(중앙값 0.905). '매수 유리' 표시는 폐지.
    "social_warn_max_ratio": 0.5,
    "social_warn_min_n": 10,

    # 재발송 차단 창 (초) — 같은 코인·종류·레벨 조합의 경합 재발송 방어
    "resend_block_sec": 600.0,

    # 가격감시 견고화 (2026-12-01 전체 검수)
    # · 캔들을 못 본 티커가 있거나 터치 알림 발송이 실패한 회차는 스캔 워터마크를 보류한다(상한 초).
    # · 대표 터치가 억제돼 알림이 없었으면 미도달 형제 레벨을 섀도 소진하지 않는다.
    # · 터치 알림 발송 실패 시 터치 확정을 미루고 다음 회차에 재시도한다.
    "scan_gap_hold_max_sec": 1800.0,
    "shadow_only_when_alerted": True,
    "touch_retry_on_send_fail": True,

    # 텔레그램 발송 최소 간격 (초) — API 429 방어
    "telegram_send_min_interval_sec": 1.5,

    # TradingView 주기 전역 예산
    # 2026-12-01 20→30: 목록 본문 500자 잘림 보강(아래)이 같은 예산을 쓴다. 상세 1회 ≈ 2초라
    # 30회여도 9.5분 수집 예산의 ~10%(심볼 4개분). 강등 폭주 방어 상한 역할은 그대로.
    # 2027-01-01 30→50: 전체 글 피드(tv_feed_*)가 회차당 최대 20회를 먼저 쓴다.
    "tv_cycle_detail_budget": 50,
    # 목록 본문 잘림 보강 — TradingView 목록 description 이 500자에서 잘려 오면(11월 초~)
    # 롱/방향 미표시 새 글만 상세 페이지에서 전문을 받는다. 심볼당 상한(0=끔).
    "tv_list_desc_cap": 500,
    "tv_trunc_detail_per_symbol": 8,     # 12-01 6→8: BTC·ETH 처럼 하루 새 글이 많은 심볼 유실 완화
    "tv_detail_checked_keep_days": 9,    # 한 번 연 URL 기억 기간(수집 연령 7일 + 여유)
    "tv_cycle_profile_budget": 20,       # 01-01 10→20: 피드로 새 작성자가 늘고, 팔로워 하한 판정에 필요
    # ── TradingView 전체 글 피드 (2027-01-01 수집처 확대) ──────────────────────
    # /api/v1/ideas/?market=crypto&sort=recent — 암호화폐 글 전체를 최신순으로 준다
    # (페이지당 20건, 하루 약 220건 → 4시간에 약 37건이라 2페이지면 회차 사이 글을 덮는다).
    # 언어판(tr·ru)은 하루 10건 안팎이라 1페이지. [언어, 페이지수] 순서대로 조회.
    # 요청 수: 목록 4회 + 상세 최대 tv_feed_detail_budget 회. 0/빈 목록이면 끔.
    "tv_feed_enabled": True,
    "tv_feed_locales": [["en", 2], ["tr", 1], ["ru", 1]],
    "tv_feed_page_sleep_sec": 4.0,
    "tv_feed_detail_budget": 20,
    # 팔로워 하한 (2027-01-01 대표 결정). TradingView 작성자 팔로워가 이 값 미만이면
    # 수집·알림에서 제외. 팔로워를 모르면 통과. 0=끔.
    "collect_min_followers": 30,

    # 텔레그램 소스 차단 쿨다운 (초)
    "telegram_source_block_cooldown_sec": 1800.0,

    # 네트워크
    "http_timeout_sec": 10.0,

    # 롱숏 3종 OKX 폴백 (2026-09-27, 대표 승인 "OKX 롱숏 DB 축적") — 미국 러너에서
    # Binance /futures/data/* 가 451 이라 touch_long_short_ratio 등이 사실상 공란.
    # 값은 스냅샷 컬럼 적재 전용(알림 무노출). 터치 확정건에만 호출.
    "okx_ratio_fallback_enabled": True,
    "okx_ratio_timeout_sec": 5.0,        # http_timeout_sec 과 둘 중 작은 값
    # 업비트와 선물 거래소의 동명 다른 코인 — 2026-09-27 가격 대조(±10% 초과)로 확인
    # (EDGE: 업비트 Definitive ≠ Binance/OKX EDGE, META: 업비트 Metadium ≠ 선물 META).
    "derivatives_ratio_symbol_blocklist": ["EDGE", "META"],

    # 적중 DB (2026-07-23 확정: ACCURACY_DB_PLAN.md)
    "outcome_window_hours": 168,     # 터치 후 이 시간 내 미종결 시 타임박스 강제 종결
    "r_clip_low": -1.0,              # R-멀티플 윈저라이즈 하한
    "r_clip_high": 5.0,              # 상한

    # 동시터치 재검사 (Bar Magnifier, 2026-07-26) — 한 캔들 안에서 TP·SL 이 둘 다
    # 닿아 순서를 모를 때, 그 구간의 체결내역(trades)으로 실제 도달 순서를 복원한다.
    # 종결 '이전'에만 돌아 판정 자체를 정확하게 만든다(이미 쓴 판정을 뒤집지 않음 —
    # 불변 스냅샷/안티게이밍 원칙 유지). 판별 실패 시 기존대로 miss+ambiguous.
    "bar_magnifier_enabled": True,
    "bar_magnifier_max_span_sec": 900,   # 재검사할 캔들 길이 상한(15분봉 폴백까지 허용)
    "bar_magnifier_max_pages": 4,        # 구간당 체결 조회 페이지 상한(500건×4=2000건)
    "bar_magnifier_max_per_cycle": 5,    # 회차당 재검사 상한 — 2분 핫패스 보호

    # 수집 급감(조용한 고장) 감지 (2026-07-26: cron/Actions 초록불인데 신규수집
    # 0건이 3일 지속된 사고 재발 방지 - price_check 잡에서 collected_at 집계로 감시)
    "collect_silence_window_hours": 24,     # 이 시간 동안 신규 수집 0건이면 경고 후보
    "collect_silence_baseline_days": 7,     # 비교 기준(직전 N일) 평균 수집량
    "collect_silence_min_baseline_avg": 0.5,  # 직전 평균 일일 수집이 이 미만이면 원래 조용한
                                               # 기간으로 보고 오탐 처리(경고 생략)

    # 수집 단계 정지(meta.last_collect_at staleness) 감시 (2026-07-26 과제3 - 감사 minor)
    # collect_silence 와 신호가 다르다: 저건 '신규 행이 있는가'(결과물) 를 보므로 수집기가
    # 살아있어도 새 글이 없으면 위양성이 날 수 있고, 반대로 '수집 단계 자체가 안 도는'
    # 고장(meta 갱신 정지)은 못 잡는다. 07-23~26 rebase 오류로 수집이 조용히 전량 폐기된
    # 3일 장애가 계기 - 이 값이 있었으면 last_collect_at 정체로 더 빨리 잡혔을 것.
    # 수집 주기(4h)의 3배 - 실패 백오프(30분) 몇 번 겹쳐도 오탐 안 나게 여유를 둔다.
    "last_collect_stale_hours": 12,

    # 가격체크 회차 자체 정지(공백) 감시 (2026-07-27 기획 카드 #2 과제2)
    # collect_stale/collect_silence 는 '수집'을 보지만, 이건 2분 주기 회차(가격체크)
    # 자체가 멈춘 것을 잡는다 — 회차가 도는 동안엔 자기 정지를 스스로 감지할 수
    # 없으므로, 다음에 살아난 회차가 직전 last_check_at 과의 공백을 사후 재구성한다
    # (monitor/price_check.py `_check_price_check_gap`). 카드 #2 과제1(GH schedule
    # 백업, 30분 주기)이 있어 정상 상황에서도 공백이 최대 ~40~60분까지 벌어질 수 있다
    # (백업 자체 지연 포함) — 임계값을 그 위에 넉넉히 잡아 "백업만으로 정상 동작 중"을
    # 오탐하지 않고 "백업까지 죽은" 완전 정지만 잡는다.
    "price_check_gap_alert_minutes": 120,

    # 글 삭제 감지 (2026-07-26 ACCURACY_DB_PLAN 안티게이밍 - 백로그 구현)
    "deletion_check_daily_limit": 5,        # 하루 1회(수집 주기 중 1번)만 순환 확인,
                                             # 이 건수만큼만 - TradingView 부담/차단 위험 억제
    "deletion_recheck_after_days": 30,      # 한 번 "생존" 확인한 글도 이 기간 후 재확인
                                             # (뒤늦게 지워지는 글도 잡기 위함)

    # TradingView 차단 감지 즉시 알림 (2026-07-26 과제2 - 수집 급감 24h 경보보다 빠른 신호)
    "tv_block_alert_daily_limit": 1,        # 하루 최대 1회만 - 사용자는 알림 과다를 싫어함
    "tv_block_alert_meta_keep_days": 7,     # 날짜별 카운터(tv_block_alert_count_YYYY-MM-DD)
                                             # meta 키 보존기간 - 안 지우면 meta 테이블 무한증가
                                             # (2026-07-26 감사 minor, run_collect.py 가 정리)

    # 업비트 거래소 리스크 공지 즉시경보 (2026-07-26 기획 카드 #5)
    # 유의 종목 지정·거래지원 종료 공지를 감지해 추적 중인 코인이면 즉시 경보 +
    # 대기 레벨 만료. 상세는 monitor/announcements.py 참고.
    "announcement_alert_enabled": True,
    # 폴링 주기 — 2분 주기 회차마다 부르지 않는다(meta TTL). 비문서화 API 라
    # 예의상으로도, 무료 운영 원칙상으로도 하루 ~72콜 수준이 적당하다.
    "announcement_poll_interval_minutes": 20,
    "announcement_page_size": 30,        # 1페이지면 20분치 신규 공지를 충분히 덮는다
    # 리스크 키워드 — 제목에 이 중 하나라도 있으면 후보
    "announcement_risk_keywords": ["유의 종목", "유의종목", "거래지원 종료", "상장폐지"],
    # 제외어 — 후보 중 이 단어가 있으면 리스크가 아니다. "거래 유의 종목 지정 해제
    # 안내"(실측 제목)처럼 위험이 해소됐다는 공지가 키워드에 걸리기 때문. 이걸 빼면
    # 안전해진 코인의 레벨을 도리어 만료시킨다.
    "announcement_exclude_keywords": ["해제"],
    # 이보다 오래된 공지는 무시 — 기능을 처음 켜는 회차에 과거 공지 수천 건이
    # 한꺼번에 매칭돼 경보가 쏟아지는 것을 막는다. 다운타임(며칠)도 덮을 만큼 넉넉히.
    "announcement_max_age_hours": 72,
    # 발송 실패한 경보의 재시도 기한. 만료를 발송보다 먼저 하는 설계라, 텔레그램
    # 장애로 못 보낸 경보는 대기 큐(meta)에 남겨 회차마다 재시도한다 — 레벨이 이미
    # 만료돼 공지 재매칭으로는 되살릴 수 없기 때문(2026-07-26 리뷰 지적).
    # 기한이 지나면 폐기: 며칠 늦은 리스크 공지는 소음이라 무한 재시도가 더 해롭다.
    "announcement_pending_ttl_hours": 6,

    # 호가 매수/매도 압력 기록 (2026-07-26 기획 카드 #19 — 폴백안 채택)
    # 카드 #18(REST ticker 의 acc_bid_volume/acc_ask_volume 재활용)은 2026-07-26
    # 무인증 실측에서 **해당 필드가 REST /v1/ticker 응답에 존재하지 않음**을 확인해
    # 폐기했다(웹소켓 전용 필드). 대신 터치 확정 시에만 /v1/orderbook 1콜로 스냅샷.
    # **순수 로깅** — 알림 본문·필터·등급 어디에도 반영하지 않는다(관찰기 동결 준수).
    "orderbook_pressure_enabled": True,

    # 주간 감사 덤프 (2026-07-27 기획 카드 #4 — storage/audit_dump.py)
    # data/levels.db 는 바이너리라 git diff 가 안 된다. 주 1회 levels/daily_stats 를
    # data/audit/*.ndjson 텍스트로 떨궈 "등급/상태가 언제·왜 바뀌었나"를 사후에 읽을 수
    # 있게 한다. 알림·필터·등급 산식과 무관한 **기록 전용** 기능.
    "audit_dump_enabled": True,
    "audit_dump_interval_hours": 168,       # 주 1회 (주간 리포트/스냅샷과 같은 주기)
    "audit_dump_retry_minutes": 60,         # 실패 시 백오프 (2분 회차마다 재시도 방지)
    "audit_dump_keep_weeks": 8,             # 작업본에 남길 주차 수 — 레포 무한 증가 방지.
                                             # 지워도 그 파일이 실렸던 과거 커밋에는 영구히
                                             # 남으므로 아카이브 자체는 잃지 않는다.
    # 원문(levels.raw_text) 아카이브 여부. True 여야만 아래 DB 원문 정리가 돈다 —
    # 아카이브 안 된 원문을 지우는 경로는 만들지 않는다(복구 불가 손실 방지).
    "audit_dump_include_raw_text": True,
    # 종결(touched/expired) 후 이 기간이 지난 레벨의 raw_text 를 DB 에서 비운다.
    # 소비처(reparse_all)가 활성 행만 보므로 런타임엔 무해하고, DB 용량의 큰 몫을
    # 회수한다. 덤프 주기(7일)의 2배 — 한 주 덤프가 실패해도 다음 주가 담고 지나간다.
    "audit_raw_text_keep_days": 14,

    # 거래량 급증 2단계 알림 (Feature 4, 2026-07-29 / 2026-07-31 판정 지표 교체).
    # 진입가 터치 알림 발송 후 해당 티커를 감시 목록에 올리고, 이후 회차마다
    # **최근 1시간 거래대금 > 직전 20시간(완결 60분봉) 평균 × multiplier** 이면 별도 알림.
    # 2026-07-31 교체 근거: 기존 "24h 누적 > 7일 일평균 × 3" 은 업비트 시장경보
    # (거래량 급등 종목 안내) 준거였으나, 24h **누적**은 1시간짜리 급증을 반나절
    # 늦게(희석해서) 반영한다 — 터치 후 72h 안에 잡아야 하는 이 기능과 맞지 않음.
    # 새 지표는 RVOL 업계 관례(TradingView RVOL/altFINS 등: 현재봉 ÷ 최근 20봉 평균,
    # 2x=스파이크·4x+=극단)를 따르되 임계는 5.0 으로 보수적으로 상회 — 알림 과다를
    # 싫어하는 사용자 성향 + 저유동 코인의 시간당 변동성이 일봉보다 큰 점 반영.
    "volume_spike_enabled": True,
    # 2026-08-18 사용자 결정: 5.0 → 8.0 상향. 근거: 조용한 코인은 20h 평균 자체가
    # 너무 낮아 소폭 거래 증가만으로도 5x 돌파. 8x는 업계 RVOL 기준 "극단적 급증"
    # 수준으로, 진짜 펌핑·뉴스 주도 거래량만 포착.
    "volume_spike_multiplier": 8.0,       # 최근 1h > 20h 평균 × 이 배수 → 급증 판정
    # 최근 1시간 거래대금 절대 하한 (KRW). 저유동 코인은 새벽에 20h 평균이 수백만원
    # 수준까지 내려가 몇 건의 체결만으로 5x 를 넘는 위양성이 난다 — 절대금액 바닥을
    # 함께 요구해 "평균이 워낙 작아서 난 배수"를 걸러낸다 (2026-07-31, 지표 교체와 동시 도입).
    # 2026-08-01 5천만→2억 상향(사용자 확정): 첫날 실사례 ETHFI 02:04 가 최근 1h
    # 5,437만원(하한 9% 차 통과)·평균 790만원/h 로 발송됨 — 정확히 막으려던 새벽
    # 저유동 위양성. 진짜 펌핑은 중소형 알트도 시간당 수억은 터진다.
    # 2026-08-18 사용자 결정: 1억 → 5억 상향. 근거: 조용한 코인은 20h 평균이
    # 워낙 낮아 절대금액도 높여야 의미 있는 급증만 잡힘. 시간당 5억은 중소형
    # 알트에서도 뉴스·펌핑 수준의 거래대금.
    "volume_spike_min_krw_60m": 500_000_000,
    "volume_spike_watch_hours": 72,        # 터치 후 이 시간(3일) 동안만 감시, 초과 시 만료

    # OI(미결제약정) 급증 알림 (2026-08-08 사용자 결정) — 진입가 터치와 무관한
    # 별도 알림. oi_history 시간당 스냅샷(수급 판정용, 08-07 도입)을 그대로
    # 재사용 — 추가 API 콜 0. 1시간 전 대비 변화율이 임계 이상이면 발동, 코인당
    # 쿨다운 내 재발동 금지(같은 급증 구간에서 매시 반복 스팸 방지).
    "oi_spike_enabled": True,
    # 2026-08-17 완화(15→10) 후 2026-08-21 사용자 결정으로 재강화: 10% 단독은
    # 소형 OI($14~16M — VVV/POL/IMX/CYBER)의 일상 출렁임까지 잡아 2.5건/일
    # 발동(불장 아닌데 과다). 파생 관례상 소형 OI 는 절대 규모 필터가 정석 —
    # 15% + 현재 OI ≥ $30M 이중 게이트로 0.5건/일 수준(2일 백테스트),
    # AAVE($58M)급 메이저 유입만 통과. 쿨다운 6h 유지.
    "oi_spike_pct": 15.0,           # 1h 전 대비 |변화율| 이 이상이면 급증 판정
    "oi_spike_min_oi_usd": 30_000_000,  # 현재 OI 절대 하한 — 소형 노이즈 차단
    # 코인당 재발동 최소 간격. 감지 자체가 시간당 1회(_OI_SNAP_INTERVAL_SEC=
    # 3600초, price_check.py)라 이 값이 1.0 미만이면 사실상 "쿨다운 없음"과
    # 같다(다음 감지 시점 자체가 이미 1h 뒤라 쿨다운이 걸릴 일이 없음) —
    # 1.0 미만으로 낮춰도 위험하진 않지만 의미가 없다는 점만 알아둘 것.
    "oi_spike_cooldown_hours": 6.0,

    # 데드맨 스위치 — 회차 성공 시 외부 서비스(healthchecks.io 등)에 핑.
    # 텔레그램 단일 채널 장애 시에도 파이프라인 정지를 독립 감지할 수 있다.
    # 빈 문자열이면 비활성(핑 안 함).
    "deadman_ping_url": "",

    # ── 운영·검증 도구 (2027-01-01) ──────────────────────────────────────────
    # 감시견(.github/workflows/watchdog.yml → scripts/watchdog.py): 회차와 **다른
    # 워크플로**가 30분마다 마지막 회차 시각을 보고, 이 값(분)보다 오래됐으면 경보.
    # 회차 내부 공백 감시(price_check_gap_alert_minutes)는 "다음에 살아난 회차"가
    # 사후에 알리는 구조라 끝내 안 살아나면 침묵한다 — 그 구멍을 메운다.
    # 주 경로(cron-job.org 4분)가 죽고 GH schedule 백업(30분, 지연 잦음)만 남으면
    # 45분은 넘을 수 있다 — 그 경우의 경보는 "주 경로 고장"이라는 유효한 신호다.
    "watchdog_stale_min": 45,
    # 작성자 통계(워쳐 아티팩트) 연속 수신 실패가 이 횟수에 **도달한 회차에 한 번**
    # 로그·Actions 경고를 남긴다(수집 4h 주기 × 6 ≈ 하루). 텔레그램 발송 없음(내부 정보).
    "watcher_stats_fail_alert_streak": 6,
    # 기준 검정 도구(scripts/validate_rule.py) "반영 가능" 판정 기본 기준.
    "validate_rule_min_bin_n": 30,        # (a) 각 구간 최소 표본
    "validate_rule_min_diff_pp": 15.0,    # (b) 최상·최하 구간 도달률 차이(%p)
    "validate_rule_alpha": 0.05,          # (c) 순열 검정 유의수준
    "validate_rule_month_min_n": 5,       # (d) 월별 방향 판정에 쓰는 달의 구간별 최소 표본

    # 파일 경로 — data/ 는 레포에 커밋 백되는 영속 상태 (아티팩트 3일 만료 대체)
    "db_path": "data/levels.db",
    "universe_cache_path": "data/universe.json",
    "universe_first_seen_cache_path": "data/universe_first_seen.json",
    "universe_rank_history_cache_path": "data/universe_rank_history.json",

    # 텔레그램 명령 (2027-01-01, notify/commands.py) — 대표가 채팅방에 /대기 · /제외 코인 ·
    # /상태 · /무음 23-8 을 보내면 다음 회차가 읽어 답한다. TELEGRAM_CHAT_ID 채팅만 처리.
    # 아무도 명령을 보내지 않으면 알림 동작은 종전과 같다(회차당 getUpdates 1콜만 추가).
    "commands_enabled": True,
    "commands_max_per_cycle": 10,     # 한 회차에 답하는 명령 수 상한(나머지는 다음 회차)
    "commands_max_age_sec": 3600,     # 이보다 오래된 메시지는 답하지 않고 넘긴다
}


# ── 수집처 목록 파일 (2027-01-01) ─────────────────────────────────────────────
# config/sources.json 에 적힌 목록이 위 기본값보다 우선한다. 채널·피드를 넣고 뺄 때
# 코드를 고치지 않고 이 파일만 바꾸면 된다(새 채널 추가는 대표 승인 후에만).
# 파일이 없거나 깨졌으면 위 기본값 그대로 — 설정 실수로 수집이 멈추지 않게 한다.
_SOURCE_KEYS = ("telegram_source_channels", "news_rank_feeds")


def _load_sources_file() -> None:
    import json as _json
    from pathlib import Path as _Path
    p = _Path(__file__).resolve().parent / "sources.json"
    try:
        data = _json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    for k in _SOURCE_KEYS:
        v = data.get(k)
        if isinstance(v, list) and v:
            SETTINGS[k] = v


_load_sources_file()


def get(key: str):
    return SETTINGS[key]


# ── 비밀정보 (환경변수 전용) ────────────────────────────────────

def _load_dotenv_if_present() -> None:
    """로컬에서 .env 가 있으면 읽는다. python-dotenv 미설치/파일 없음은 조용히 무시
    (운영 환경에서는 Actions 가 환경변수를 직접 주입하므로 .env 가 없는 게 정상)."""
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass


_load_dotenv_if_present()


def secret(name: str, required: bool = False) -> str:
    """환경변수에서 비밀값을 읽는다. required=True 인데 없으면 즉시 실패한다
    (값 자체는 예외 메시지에도 절대 넣지 않는다)."""
    val = os.getenv(name, "").strip()
    if required and not val:
        raise RuntimeError(
            f"필수 비밀값 '{name}' 가 설정되지 않았습니다. "
            f"로컬은 .env, 운영은 GitHub Actions Secrets 에 등록하세요. "
            f"(.env.example 참고)"
        )
    return val


def mask(val: str) -> str:
    """로그용 마스킹 — 존재 여부와 길이만 노출, 실제 값은 숨긴다."""
    if not val:
        return "(없음)"
    if len(val) <= 6:
        return "*" * len(val)
    return f"{val[:3]}…{val[-2:]} (len={len(val)})"

