# collector/grading 단위 테스트 — 2026-08-15 v5(TP 사다리 0~1단 감점 -3)
# 회귀 방어. 기대값은 전부 손계산.
#
# 2026-09-22 v6: 지연 감점(V6A) + 경계 재보정 A55/B47/C40·S 폐지(V6B) 추가.
# 배점 요약(v5): 팔로워(1~25: 100k+25/50k+22/10k+17/5k+12/1k+8/100+3/미만1)
#            + 가격근접도(0~20)
#            + 목표거리(-6 ~ +12, SL 유무 무관 전 신호 적용, 40%+ 무배점)
#            + 데이터완결성(2/8/20/23 — SL 보너스 v4 +10→+3)
#            + 작성자 실적 가점(0/+5/+10/+15)
#            + TP 사다리 감점(v5: 0~1단/미상 -3, 2단+ 0), 컷 S85/A70/B55/C40
#
# v5 상수 이동 주의: 기존 G5~G9/G12/G13 픽스처는 전부 tp_ladder_count 미전달
# (=사다리 미상 → -3)이라 기대 점수가 일괄 -3 이동했다. 각 체크에 'v5' 표기.
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from analytics.calibration import wilson_interval
from collector.grading import (AUTHOR_TRACK_MAX, AUTHOR_TRACK_MIN_N, AUTHOR_TRACK_TIERS,
                               AUTHOR_TRACK_Z, GRADE_ORDER, GRADE_THRESHOLDS_DEFAULT,
                               LADDER_MIN_STEPS, LADDER_PENALTY,
                               TOUCH_DELAY_MIN_MINUTES_DEFAULT, TOUCH_DELAY_PENALTY_DEFAULT,
                               TP_DISTANCE_BANDS, TP_REWARD_MAX,
                               VOLUME_RANK_PENALTY_DEFAULT, VOLUME_RANK_TOP_N_DEFAULT,
                               author_track_points, calculate_grade, grade_from_score,
                               meets_min_grade, regrade_current, score_breakdown,
                               tp_distance_points)
from config import settings
# 2027-01-01 고도화 스위치 — 이 파일의 기존 검증은 종전 동작이 전제다(새 동작은 test_upgrade.py).
# touch_extra_record·brief_movers 는 외부 조회라 테스트에서는 반드시 끈다.
settings.SETTINGS.update(tp_reply_enabled=False, stall_reply_enabled=False,
                         second_entry_enabled=False, touch_extra_record_enabled=False,
                         cluster_band_dynamic=False, brief_movers_enabled=False)
# 2026-09-27 CI 시한폭탄 수리: 무장 관용 기준시각(watch_arming_since_ts)의 운영 기본값
# (09-27 10:48 KST)을 그대로 두면, 별도 DB 를 쓰는 블록(SA/SB 등)의 "수집=지금−1h" 픽스처가
# 실행 시각에 따라 레거시↔신규로 뒤바뀐다(11:48 이후 실행 시 7건 실패, CI eb42c19b7).
# 테스트 전역에서는 먼 미래로 고정해 픽스처를 레거시로 취급하고, 신규 레벨 규칙은
# ARM7~ 이 meta.arming_since 를 직접 심어 검증한다.
settings.SETTINGS["watch_arming_since_ts"] = 9e12

ok = True
n_checks = 0


def check(name, cond):
    global ok, n_checks
    n_checks += 1
    print(("✅" if cond else "❌"), name)
    ok = ok and cond


def eq(a, b, tol=1e-9):
    return a is not None and abs(a - b) < tol


# 공통 픽스처: 팔로워 500(+3), 현재가=진입가(근접도 +20), entry+target(완결성 +20),
# 사다리 미전달(v5 -3) → SL 없는 글의 기본 40점 + 목표거리 배점
def s(tp_pct, followers=500, direction="long", sl=None, cur=100.0):
    entry = 100.0
    target = entry * (1 + tp_pct / 100) if direction == "long" else entry * (1 - tp_pct / 100)
    return calculate_grade(followers, direction, entry, sl, target, cur)


# ── G1: 배점표 자체의 정합성 ─────────────────────────────────────
check("G1 배점표 상한 단조 증가", [b[0] for b in TP_DISTANCE_BANDS]
      == sorted(b[0] for b in TP_DISTANCE_BANDS))
check("G1b 감점 구간(<5%)은 전부 음수, 이후는 전부 0 이상(v3: 40%+ 무배점 밴드 허용)",
      all(p < 0 for hi, p in TP_DISTANCE_BANDS if hi <= 5)
      and all(p >= 0 for hi, p in TP_DISTANCE_BANDS if hi > 5))
check("G1c 대체배점 상한 일치", max(p for _, p in TP_DISTANCE_BANDS) == TP_REWARD_MAX)
check("G1c-2 v3 보상 축소 정본 — 5~8/8~15 +12, 15~25 +8, 25~40 +4, 40%+ 0",
      TP_DISTANCE_BANDS[3:] == [(8, 12), (15, 12), (25, 8), (40, 4), (60, 0),
                                (float("inf"), 0)] and TP_REWARD_MAX == 12)

# ── G1d~G1j: 배점표 부호-경계 불변식 (2026-07-26 감사 미조치 minor 조치) ────
# TP_DISTANCE_BANDS 는 감점과 대체배점을 한 표에 담은 '단일 배점표'라, 두 영역을
# 가르는 표식이 따로 없고 **점수의 부호**뿐이다(tp_distance_points 의
# `0.0 if (pts > 0 and has_rr) else pts` 게이팅). 그래서 아래 감점 역산이
# 배점표의 구조에 암묵적으로 의존한다:
#
#   monitor/price_check.py `_tp_distance_penalty` = -tp_distance_points(has_rr=True)
#   → run_once 가 `grade_from_score(score + tp_penalty)` 로 "감점만 없었다면
#     min_grade 를 통과했을 건"(suppressed_grade_tp_penalty_only)을 역산한다.
#
# 의존하는 성질: (1) 첫 매칭 루프라 상한이 강한 오름차순 (2) 마지막이 inf 라
# 전 구간을 덮음 (3) 감점(음수) 밴드에 0 이 없고 전부 앞쪽에 몰려 있어 음수→비음수
# 전환이 정확히 1회 = 감점/보상 영역이 배타적 (v3 부터 보상 영역에 0점 밴드
# (40%+ 무배점)가 존재한다 — 역산 게이팅은 `pts > 0` 기준이라 0 밴드는 자동으로
# '되돌릴 것 없음' 쪽) (4) 역산이 감점을 정확히 상쇄하고 비감점 구간엔 아무것도
# 되돌리지 않음. 나중에 누가 배점표만 고쳐도 역산이 조용히 깨지지 않도록
# 값이 아니라 '구조'를 검사한다. 실제 price_check 함수와의 값 교차검증은
# scripts/test_price_logic.py T32 담당(여기선 grading.py 만 import — 순수 유지).
_HI = [hi for hi, _ in TP_DISTANCE_BANDS]
_PTS = [p for _, p in TP_DISTANCE_BANDS]


def _pts_at(tp_pct, has_rr):
    return tp_distance_points("long", 100.0, 100.0 * (1 + tp_pct / 100.0), has_rr)


def _band_probe(i):
    """i번째 밴드에 확실히 걸리는 tp_pct — (직전 상한, 이 밴드 상한) 사이의 값."""
    lo = _HI[i - 1] if i else min(_HI[0] - 1.0, 0.0)
    return lo + 1.0 if _HI[i] == float("inf") else (lo + _HI[i]) / 2.0


def _penalty_at(tp_pct):
    """price_check._tp_distance_penalty 의 역산 규칙 그대로(부호만 뒤집기)."""
    return -_pts_at(tp_pct, True)


check("G1d 상한이 강한 오름차순(중복 상한이 있으면 뒤 밴드가 죽는다)",
      all(a < b for a, b in zip(_HI, _HI[1:])))
check("G1e 마지막 밴드만 inf — 위쪽 구멍 없이 전 구간을 덮는다",
      _HI[-1] == float("inf") and all(h != float("inf") for h in _HI[:-1]))
check("G1f 아래쪽 구멍 없음 — 역방향 목표(tp_pct<0)도 첫 밴드가 받아낸다",
      eq(_pts_at(-50.0, True), _PTS[0]) and eq(_pts_at(-50.0, False), _PTS[0]))
check("G1g 모든 밴드가 도달 가능(빈틈/겹침으로 죽은 밴드 없음)",
      all(eq(_pts_at(_band_probe(i), False), _PTS[i]) for i in range(len(_PTS))))
check("G1h 감점 밴드에 0 없음(음수만) — 부호가 감점 영역을 가르는 표식 유지",
      all(p < 0 for hi, p in TP_DISTANCE_BANDS if hi <= 5))
check("G1i 음수→비음수 전환 정확히 1회(감점 전부 앞 = 두 영역 배타적)",
      sum(1 for a, b in zip(_PTS, _PTS[1:]) if (a < 0) != (b < 0)) == 1
      and _PTS[0] < 0 and all(p >= 0 for p in _PTS[3:]))

# 역산 정확성 — 밴드마다 has_rr 양쪽으로 확인한다.
_inv_sign, _inv_exact, _inv_ghost = True, True, True
for _i in range(len(_PTS)):
    _probe = _band_probe(_i)
    _pen = _penalty_at(_probe)
    if _pen < 0:
        _inv_sign = False              # 되돌림이 점수를 깎으면 등급이 되레 내려간다
    for _has_rr in (True, False):
        _applied = _pts_at(_probe, _has_rr)
        if _applied < 0 and not eq(_applied + _pen, 0):
            _inv_exact = False         # 감점이 정확히 상쇄되지 않음
        if _applied >= 0 and not eq(_pen, 0):
            _inv_ghost = False         # 감점이 아닌데 되돌릴 게 있다고 나옴
check("G1j-1 역산 결과는 항상 0 이상(되돌림이 감점이 되면 안 됨)", _inv_sign)
check("G1j-2 감점 밴드는 역산으로 정확히 상쇄(score+penalty = 감점 이전 점수)", _inv_exact)
check("G1j-3 가점/무감점 밴드는 되돌릴 것이 없다(유령 되돌림 0)", _inv_ghost)

# ── G2: 목표거리 감점 (모든 글 공통, 기존 규칙 불변) ─────────────
# has_rr=True 경로 = 감점 구간만 반환, 보상 구간 0 (관찰 역산 전용, 등급 채점과 무관)
check("G2 초근접 TP 감점 -6", eq(tp_distance_points("long", 100.0, 101.5, True), -6))
check("G2b 2~3% -4", eq(tp_distance_points("long", 100.0, 102.5, True), -4))
check("G2c 3~5% -2", eq(tp_distance_points("long", 100.0, 104.0, True), -2))
check("G2d 5% 이상은 감점 0 (R:R 있는 글은 대체배점도 없음)",
      eq(tp_distance_points("long", 100.0, 105.0, True), 0)
      and eq(tp_distance_points("long", 100.0, 300.0, True), 0))
check("G2e 숏 대칭", eq(tp_distance_points("short", 100.0, 98.5, True), -6)
      and eq(tp_distance_points("short", 100.0, 90.0, True), 0))
check("G2f entry/target 없으면 0", eq(tp_distance_points("long", None, 105.0, True), 0)
      and eq(tp_distance_points("long", 100.0, None, True), 0)
      and eq(tp_distance_points("long", 0.0, 105.0, True), 0))

# ── G3: 대체배점(SL 없는 글) — 감점 구간과 배타적 ────────────────
check("G3 5% 미만은 대체배점 없이 감점만 (이중계산/상쇄 없음)",
      eq(tp_distance_points("long", 100.0, 101.5, False), -6)
      and eq(tp_distance_points("long", 100.0, 102.5, False), -4)
      and eq(tp_distance_points("long", 100.0, 104.0, False), -2))
check("G3b 5~8% +12 / 8~15% +12 (v3: 20→12)",
      eq(tp_distance_points("long", 100.0, 106.0, False), 12)
      and eq(tp_distance_points("long", 100.0, 110.0, False), 12))
check("G3c 15~25% +8 (v3: 25→8 — 원거리 보상 축소)",
      eq(tp_distance_points("long", 100.0, 120.0, False), 8))
check("G3d 숏 대칭", eq(tp_distance_points("short", 100.0, 80.0, False), 8))

# ── G4: 먼 목표 함정 회피 — v3 부터 40%+ 는 아예 무배점 ────────────
_far = [(30.0, 4), (50.0, 0), (56.8, 0), (185.7, 0)]
check("G4 25% 초과부터 배점이 계속 깎이고 40%+ 는 0 (v3)",
      all(eq(tp_distance_points("long", 100.0, 100.0 * (1 + p / 100), False), want)
          for p, want in _far))
check("G4b 실측 환상목표(SOL +56.8%, BCH +185.7%)는 무배점",
      tp_distance_points("long", 100.0, 156.8, False) == 0
      and tp_distance_points("long", 100.0, 285.7, False) == 0)
check("G4c 극단 목표(+1000%)도 무배점",
      tp_distance_points("long", 100.0, 1100.0, False) == 0)

# ── G5: SL 없는 글의 등급 — v4 부터 상위 팔로워/실적이면 A~S 도달 가능 ────
# (v4 사용자 결정: SL 존재는 형식일 뿐. 유명 작성자(콜드스타트)는 A,
#  검증 실적까지 있으면 S — SL 게이트 해제가 v4 의 설계 의도)
_g_max, _s_max, _rr_max = s(20.0, followers=200_000)   # 25 + 20 + 8 + 20 - 3(v5) = 70
check("G5 SL 없는 최상급 팔로워 글 — 실적 없이도 A (v4 의도, v5 사다리 -3 후 70=A 경계)",
      eq(_s_max, 70) and _g_max == "A" and _rr_max is None)
_g_mid, _s_mid, _ = s(10.0, followers=2_800)           # 8 + 20 + 12 + 20 - 3(v5) = 57
check("G5b SL 없는 평범한 팔로워 + 스윗스팟 목표 → v6 경계에서 A (57>=55, 점수 불변)",
      eq(_s_mid, 57) and _g_mid == "A")
_g_lo, _s_lo, _ = s(6.0, followers=500)                # 3 + 20 + 12 + 20 - 3(v5) = 52
check("G5c SL 없는 소형 작성자 + 6% 목표 — 점수 52 불변, v6 경계에서 B(47컷)",
      eq(_s_lo, 52) and _g_lo == "B")
# G5d/G5e: 배점표 상한 자체는 v6 에서도 불변(경계만 바뀌었다). v5 까지는 S(85)
# 도달 가능 여부를 봤지만 v6 에서 S 는 폐지됐으므로, 같은 산술을 **상한 정본**
# 으로 못 박는다 — 배점표를 건드리면 여기서 걸린다.
check("G5d SL 없는 글의 콜드스타트 상한 = 77 (실적 가점 없이 도달 가능한 최고점)",
      25 + 20 + 20 + TP_REWARD_MAX == 77)
check("G5e 실질 상한 — SL 없음 92 / SL 있음 95 (v4~v6 불변)",
      25 + 20 + 20 + TP_REWARD_MAX + AUTHOR_TRACK_MAX == 92
      and 25 + 20 + 23 + TP_REWARD_MAX + AUTHOR_TRACK_MAX == 95)

# ── G6: 초근접 TP 글은 여전히 걸러진다 (감점 취지 유지) ──────────
_g_close, _s_close, _ = s(1.5)     # 3 + 20 + 20 - 6 - 3(v5) = 34
check("G6 SL 없고 TP +1.5% → 여전히 D (알림 필터 min_grade=C 미달)",
      eq(_s_close, 34) and _g_close == "D")
check("G6b 감점 구간이 대체배점으로 상쇄되지 않는다 — 초근접이 항상 최하 "
      "(v3: 5~15% 동점 +12, 15~25% +8 이라 단조가 아니라 '감점 < 보상' 만 본다)",
      s(1.5)[1] < s(20.0)[1] and s(1.5)[1] < s(6.0)[1]
      and s(6.0)[1] == s(10.0)[1] and s(10.0)[1] > s(20.0)[1])
# v5: 종전 39/41 이 사다리 미상 -3 로 36/38 — 41점(C)이던 4.0% 픽스처가 38(D)로
# 강등되는 것이 바로 v5 의 설계 효과(0~1단 저성과 신호를 C 컷 아래로).
check("G6c 2.5%/4.0% — v5 사다리 -3 후 36/38, 둘 다 D", s(2.5)[1] == 36 and s(4.0)[1] == 38
      and s(2.5)[0] == "D" and s(4.0)[0] == "D")

# ── G7: SL 있는 글도 목표거리 배점 전면 적용(2026-07-29 R:R 제거) ──
# entry100/sl90/tp150 → rr=5(표시용, 점수無). tp_pct=50% → (60,0)밴드 → +0
# score = 3(팔로워) + 20(근접) + 0(TP) + 23(완결, v4 SL+3) - 3(v5 사다리) = 43 → C
_g_rr, _s_rr, _rr = calculate_grade(500, "long", 100.0, 90.0, 150.0, 100.0)
check("G7 SL 있어도 R:R 점수無, rr 표시용 유지(v5: 43/C)",
      eq(_s_rr, 43) and _g_rr == "C" and eq(_rr, 5.0))
# 과대목표 +185.7% → (inf,0)밴드 → +0. score = 3 + 20 + 0 + 23 - 3(v5) = 43 → C
_g_rr_far, _s_rr_far, _rr_far = calculate_grade(500, "long", 100.0, 90.0, 285.7, 100.0)
check("G7b 과대목표 SL 있음: tp_pct 185.7% → +0, score=43/C (v5)",
      eq(_s_rr_far, 43) and _g_rr_far == "C" and _rr_far > 5)
# 초근접 TP +1.5% → (2,-6)밴드 → -6. rr=1.5 표시용.
# score = 3 + 20 - 6 + 23 - 3(v5) = 37 → D (v5: 종전 40/C 경계가 컷 아래로)
_g_close, _s_rr_close, _rr_close = calculate_grade(500, "long", 100.0, 99.0, 101.5, 100.0)
check("G7c SL 있는 초근접 TP: 감점(-6) 유지, v5 사다리 -3 로 37/D",
      eq(_s_rr_close, 3 + 20 - 6 + 23 - 3) and _g_close == "D" and eq(_rr_close, 1.5))
# 역전된 SL(risk<=0)이면 rr 계산 불가 → R:R 제거 후에도 동일(tp_distance 정상 적용)
_, _s_bad_sl, _rr_bad = calculate_grade(500, "long", 100.0, 110.0, 120.0, 100.0)
check("G7d 잘못된 SL(리스크<=0)로 R:R 불가 시 TP 배점 정상 적용(v5: 51/C)",
      _rr_bad is None and eq(_s_bad_sl, 3 + 20 + 8 + 23 - 3))

# ── G8: 데이터완결성/근접도 배점 불변 ────────────────────────────
check("G8 목표만 있고 진입가 없음 → 완결성 8, 목표거리 배점 0 (v5 -3 포함)",
      eq(calculate_grade(500, "long", None, None, 110.0, 100.0)[1], 3 + 8 - 3))
check("G8b 아무 수치도 없음 → 완결성 2 (v5 -3 포함)",
      eq(calculate_grade(500, "long", None, None, None, 100.0)[1], 3 + 2 - 3))
check("G8c 가격근접도 구간 불변(-3% → +17, v5 -3 포함)",
      eq(calculate_grade(500, "long", 100.0, None, 110.0, 97.0)[1], 3 + 17 + 12 + 20 - 3))

# ── G9: regrade_current 가 새 배점을 그대로 태운다 ───────────────
_lv = dict(author_followers=2_800, direction="long", entry_usd=100.0, sl_usd=None,
           tp_usd=110.0)
# v5: _lv 에 tp_ladder_count 키 없음 = 사다리 미상 → -3 (37=D / 57=B)
check("G9 재채점 - 가격이 멀면 근접도 0점(37=D), 근접 시 +20(57 → v6 경계에서 A)",
      eq(regrade_current(_lv, 200.0)[1], 37) and regrade_current(_lv, 200.0)[0] == "D"
      and eq(regrade_current(_lv, 100.0)[1], 57) and regrade_current(_lv, 100.0)[0] == "A")
check("G9b 재채점 결과가 calculate_grade 와 동일",
      regrade_current(_lv, 100.0) == calculate_grade(2_800, "long", 100.0, None, 110.0, 100.0))
# 실적 가점 포함 재채점 동등성 (v3): level dict 의 author_closed_n/hits 키가
# calculate_grade 의 동명 인자로 그대로 전달된다
_lv_at = dict(_lv, author_closed_n=27, author_closed_hits=20)
check("G9c 재채점 동등성 — 실적 키 주입 시에도 calculate_grade(author 인자)와 동일",
      regrade_current(_lv_at, 100.0) == calculate_grade(
          2_800, "long", 100.0, None, 110.0, 100.0,
          author_closed_n=27, author_closed_hits=20)
      and eq(regrade_current(_lv_at, 100.0)[1], 57 + 15))  # v5: 60→57 (사다리 -3)

# ── G10: 등급 컷/필터 헬퍼 불변 ──────────────────────────────────
check("G10 컷 경계 (v6: A>=55 / B>=47 / C>=40 / D<40)",
      grade_from_score(55) == "A" and grade_from_score(54.9) == "B"
      and grade_from_score(47) == "B" and grade_from_score(46.9) == "C"
      and grade_from_score(40) == "C" and grade_from_score(39.9) == "D")
check("G10b meets_min_grade", meets_min_grade("B", "C") and meets_min_grade("C", "C")
      and not meets_min_grade("D", "C"))
# G10c (2026-08-07 재검토 W1 회귀): 미지 등급 문자열은 어느 쪽 인자든 False —
# 종전엔 ValueError 로 run_once 크래시. 억제(False)가 크래시보다 안전.
check("G10c 미지 등급은 False (ValueError 크래시 방지)",
      not meets_min_grade("X", "C") and not meets_min_grade("B", "X")
      and not meets_min_grade("", "C"))

# ── G11: 작성자 실적 가점 author_track_points (2026-08-01 v3 안2) ──────────
# 게이트: 종결 n>=5 + Wilson 80% 단측 하한(z=1.28) >= 0.55/0.40/0.25 → +15/+10/+5.
# n=5 손계산 하한: 5/5→0.753 / 4/5→0.514 / 3/5→0.331 / 2/5→0.180
check("G11 콜드스타트 — n<5 는 도달률 100% 여도 0점 (소표본 과대평가 차단)",
      author_track_points(4, 4) == 0 and author_track_points(1, 1) == 0
      and author_track_points(0, 0) == 0 and author_track_points(None, None) == 0)
check("G11b n=5 경계 — 5/5→+15(하한 0.75>=0.55), 4/5→+10(0.51>=0.40), "
      "3/5→+5(0.33>=0.25), 2/5→0(0.18<0.25)",
      author_track_points(5, 5) == 15 and author_track_points(5, 4) == 10
      and author_track_points(5, 3) == 5 and author_track_points(5, 2) == 0)
check("G11c 실측 사례 — CryptoAnalystSignal 20/27→+15, mastercrypto2020 4/14→0",
      author_track_points(27, 20) == 15 and author_track_points(14, 4) == 0)
# 배점표(tier)와 wilson_interval 재사용의 교차검증 — 넓은 (n,h) 그리드에서
# '하한 → 첫 매칭 tier' 규칙과 결과가 전부 일치해야 한다
_g11_ok = True
for _n in (5, 6, 8, 10, 14, 20, 27, 40):
    for _h in range(_n + 1):
        _lo, _ = wilson_interval(_h, _n, z=AUTHOR_TRACK_Z)
        _want = next((p for t, p in AUTHOR_TRACK_TIERS if _lo >= t), 0)
        if author_track_points(_n, _h) != _want:
            _g11_ok = False
check("G11d 게이트 규칙 = wilson_interval(z=1.28) 하한 + tier 표 (전 그리드 일치)",
      _g11_ok and AUTHOR_TRACK_MIN_N == 5 and abs(AUTHOR_TRACK_Z - 1.28) < 1e-9)
check("G11e 1건짜리 100% 가 27건짜리 74% 를 못 이긴다 (Wilson 하한의 존재 이유)",
      author_track_points(1, 1) < author_track_points(27, 20))

# ── G12: calculate_grade 하위호환 — author 인자 생략 = 기존 점수 그대로 ─────
_base = calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0)
check("G12 인자 생략(구 호출부) == n=0 전달 == 가점 0 (v5: 58→55)",
      _base == calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                               author_closed_n=0, author_closed_hits=0)
      and eq(_base[1], 3 + 20 + 12 + 23 - 3))
check("G12b 실적 인자 전달 시 가점 합산 (v5: +15 → 55+15=70/A)",
      eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                         author_closed_n=27, author_closed_hits=20)[1], 55 + 15))
check("G12c 콜드스타트 작성자(n=3)는 전달해도 기존 점수 그대로 (중립)",
      calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                      author_closed_n=3, author_closed_hits=3) == _base)

# ── G13: 롤백 스위치 grade_author_points_enabled=False → 가점 0 고정 ───────
settings.SETTINGS["grade_author_points_enabled"] = False
try:
    _off = calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                           author_closed_n=27, author_closed_hits=20)
    _off_re = regrade_current(dict(author_followers=500, direction="long",
                                   entry_usd=100.0, sl_usd=90.0, tp_usd=110.0,
                                   author_closed_n=27, author_closed_hits=20), 100.0)
finally:
    settings.SETTINGS["grade_author_points_enabled"] = True
check("G13 스위치 OFF — calculate_grade 경로 가점 0 (배점표 축소분은 유지)",
      _off == _base)
check("G13b 스위치 OFF — regrade_current 경로도 동일하게 가점 0",
      _off_re == _base)
check("G13c 스위치 ON 복원 후 가점 재적용 (런타임 토글 즉시 반영, v5: 70)",
      eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                         author_closed_n=27, author_closed_hits=20)[1], 70))

# ── G14: TP 사다리 감점 (2026-08-15 v5) ──────────────────────────
# 실증: izrua_company/research_2026-08-15_db_signal_analysis.md — 종결 n=189,
# 2단+ win% 48.2 vs 0~1단 31.7 (+16.5%p). 0/1/None(미상) 전부 -3, 2단+ 는 0.
check("G14 상수 정본 — LADDER_PENALTY=-3, LADDER_MIN_STEPS=2 (순수 감점, 가점 없음)",
      LADDER_PENALTY == -3 and LADDER_MIN_STEPS == 2 and LADDER_PENALTY < 0)


def _lad(k):
    return calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0, tp_ladder_count=k)[1]


check("G14b 0/1/None → -3 (셋 다 동일 — NULL 은 0~1 과 같은 저성과 버킷)",
      eq(_lad(0), 55) and eq(_lad(1), 55) and eq(_lad(None), 55)
      and _lad(0) == _lad(1) == _lad(None) == _base[1])
check("G14c 2/3/8단 → 감점 0 (v4 구성요소 합 그대로 58)",
      eq(_lad(2), 58) and eq(_lad(3), 58) and eq(_lad(8), 58)
      and all(eq(_lad(k) - _lad(1), 3) for k in (2, 3, 8)))
# C 컷(40) 경계 교차: v4 41점 픽스처(3+20-2+20, TP 4%) — 사다리 2단이면 41/C 유지,
# 0~1단이면 38/D 로 강등 = min_grade C 필터에서 억제되는 v5 설계 효과 그 자체.
check("G14d C 경계 교차 — 41점(2단+, C) vs 38점(0~1단, D 억제)",
      calculate_grade(500, "long", 100.0, None, 104.0, 100.0, tp_ladder_count=2)
      == ("C", 41.0, None)
      and calculate_grade(500, "long", 100.0, None, 104.0, 100.0, tp_ladder_count=1)
      == ("D", 38.0, None)
      and not meets_min_grade(
          calculate_grade(500, "long", 100.0, None, 104.0, 100.0,
                          tp_ladder_count=0)[0], "C"))
# score_breakdown 에 'ladder' 키로 분해 노출 — 캘리브레이션이 요소를 격리 가능해야 한다
_bd_p = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0, tp_ladder_count=1)
_bd_n = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0, tp_ladder_count=3)
check("G14e score_breakdown 'ladder' 키 — 감점 -3/0 격리 + sum(values)==총점",
      _bd_p["ladder"] == -3 and _bd_n["ladder"] == 0
      and eq(sum(_bd_p.values()), _lad(1)) and eq(sum(_bd_n.values()), _lad(3))
      and {k: v for k, v in _bd_p.items() if k != "ladder"}
      == {k: v for k, v in _bd_n.items() if k != "ladder"})
# regrade 경로 — level dict 의 tp_ladder_count 가 calculate_grade 동명 인자로 전달
_lv_lad = dict(author_followers=500, direction="long", entry_usd=100.0,
               sl_usd=90.0, tp_usd=110.0)
check("G14f regrade — 2단+ 무감점 / 0~1단·키부재 -3, calculate_grade 와 동일",
      eq(regrade_current(dict(_lv_lad, tp_ladder_count=3), 100.0)[1], 58)
      and eq(regrade_current(dict(_lv_lad, tp_ladder_count=1), 100.0)[1], 55)
      and eq(regrade_current(dict(_lv_lad, tp_ladder_count=0), 100.0)[1], 55)
      and eq(regrade_current(_lv_lad, 100.0)[1], 55)  # 키 부재(구 행) = 미상 -3
      and regrade_current(dict(_lv_lad, tp_ladder_count=2), 100.0)
      == calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0, tp_ladder_count=2))

# F3 (2026-08-17) — 시장 국면 가감점 (_regime_points 격리 검증)
_lv_r = dict(author_followers=500, direction="long", entry_usd=100.0,
             sl_usd=90.0, tp_usd=110.0, tp_ladder_count=3)
_base_r = calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0, tp_ladder_count=3)[1]
check("F3a ADX 임계 — ≥25 +3 / <20 -2 / 20~25 0 / None 0",
      eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                         tp_ladder_count=3, adx14=30)[1], _base_r + 3)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, adx14=15)[1], _base_r - 2)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, adx14=22)[1], _base_r)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, adx14=None)[1], _base_r))
check("F3b BB Width 백분위 — ≤20 압축 +2 / ≥80 팽창 -2 / 중간 0",
      eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                         tp_ladder_count=3, bb_width_pctile=15)[1], _base_r + 2)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, bb_width_pctile=85)[1], _base_r - 2)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, bb_width_pctile=50)[1], _base_r))
# 조합 + regrade + breakdown 키 격리
_bd_r = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0,
                        tp_ladder_count=3, adx14=30, bb_width_pctile=15)
check("F3c 조합·regrade·breakdown — ADX+BB 합산 +5, 'regime' 키 격리",
      _bd_r["regime"] == 5.0
      and eq(sum(_bd_r.values()), _base_r + 5)
      and eq(regrade_current(_lv_r, 100.0, adx14=30, bb_width_pctile=15)[1],
             _base_r + 5)
      and eq(regrade_current(_lv_r, 100.0)[1], _base_r))  # 미전달 = 0 (구 산식)

# DEX Screener 등급 반영 (2026-08-17) — _dex_points: buy_ratio ≥0.65 +2 /
# ≤0.35 -2 / liquidity <100k$ -3 (각 독립, 없으면 0)
check("DEX1 buy_ratio 매수 우위(+2) / 매도 우위(-2) / 중립(0)",
      eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                         tp_ladder_count=3, dex_buy_ratio=0.70)[1], _base_r + 2)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, dex_buy_ratio=0.30)[1], _base_r - 2)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, dex_buy_ratio=0.50)[1], _base_r))
check("DEX2 저유동성 <100k$ -3 / 100k$+ 0",
      eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                         tp_ladder_count=3, dex_liquidity_usd=50_000)[1], _base_r - 3)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, dex_liquidity_usd=500_000)[1], _base_r))
# 조합 + breakdown 'dex' 키 격리 + regrade 전파
_bd_dex = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0,
                          tp_ladder_count=3, dex_buy_ratio=0.70,
                          dex_liquidity_usd=50_000)
check("DEX3 조합·regrade·breakdown — buy_ratio +2 + 저유동 -3 = -1, 'dex' 키 격리",
      _bd_dex["dex"] == -1.0
      and eq(sum(_bd_dex.values()), _base_r - 1)
      and eq(regrade_current(_lv_r, 100.0, dex_buy_ratio=0.70,
                             dex_liquidity_usd=50_000)[1], _base_r - 1)
      and eq(regrade_current(_lv_r, 100.0)[1], _base_r))  # 미전달 = 0

# Coin Metrics 활성주소 백분위 등급 반영 (2026-08-17)
check("CM1 활성주소 백분위 극단 ±1 (≥80 +1 / ≤20 -1 / 중간 0)",
      eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                         tp_ladder_count=3, active_addr_pctile=85)[1], _base_r + 1)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, active_addr_pctile=15)[1], _base_r - 1)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, active_addr_pctile=50)[1], _base_r))
_bd_cm = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0,
                         tp_ladder_count=3, active_addr_pctile=85)
check("CM2 breakdown 'onchain_addr' 키 격리 + regrade 전파",
      _bd_cm["onchain_addr"] == 1.0
      and eq(sum(_bd_cm.values()), _base_r + 1)
      and eq(regrade_current(_lv_r, 100.0, active_addr_pctile=85)[1], _base_r + 1))

# StockTwits 소셜 심리 등급 반영 (2026-08-17)
check("ST1 소셜 bullish_ratio 극단 ±1 (≥0.75 +1 / ≤0.30 -1 / 중간 0)",
      eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                         tp_ladder_count=3, stwits_bullish_ratio=0.80)[1], _base_r + 1)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, stwits_bullish_ratio=0.20)[1], _base_r - 1)
      and eq(calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, stwits_bullish_ratio=0.50)[1], _base_r))
_bd_st = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0,
                         tp_ladder_count=3, stwits_bullish_ratio=0.80)
check("ST2 breakdown 'social' 키 격리 + regrade 전파",
      _bd_st["social"] == 1.0
      and eq(sum(_bd_st.values()), _base_r + 1)
      and eq(regrade_current(_lv_r, 100.0, stwits_bullish_ratio=0.80)[1], _base_r + 1))

# ── V6A: 수집→터치 지연 감점 (2026-09-22 v6 Q1) ─────────────────────────
# 근거(tp_sl 층 한정, research_2026-09-17_db_analysis.md §1-2): 지연 <30분 승률
# 25.9%(n=81, LB80 20.2%) vs 24h+ 48.7%(n=39, LB80 38.7%). judgment_mode 층화를
# 통과한 유일한 신호. **터치 재채점에서만** 실린다(수집 시점엔 None → 0).
check("V6A 상수·설정 정본 — 컷 30분, 감점 -6(사다리 -3 의 2배), 스위치 ON",
      settings.get("grade_touch_delay_min_minutes") == 30
      and settings.get("grade_touch_delay_penalty") == -6
      and settings.get("grade_touch_delay_enabled") is True
      and TOUCH_DELAY_MIN_MINUTES_DEFAULT == 30 and TOUCH_DELAY_PENALTY_DEFAULT == -6)


def _dly(minutes):
    return calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                           tp_ladder_count=3, touch_delay_minutes=minutes)[1]


check("V6A-b None(수집 시점) → 감점 0 — 이 감점은 터치에서만 실린다",
      eq(_dly(None), _base_r))
check("V6A-c <30분 → -6 / >=30분 → 0 (경계 30 은 감점 없음)",
      eq(_dly(0), _base_r - 6) and eq(_dly(29.9), _base_r - 6)
      and eq(_dly(30), _base_r) and eq(_dly(1440), _base_r))
_bd_dly = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0,
                          tp_ladder_count=3, touch_delay_minutes=5)
_bd_dly0 = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0,
                           tp_ladder_count=3, touch_delay_minutes=5000)
check("V6A-d score_breakdown 'delay' 키 격리 + sum(values)==총점",
      _bd_dly["delay"] == -6.0 and _bd_dly0["delay"] == 0.0
      and eq(sum(_bd_dly.values()), _base_r - 6)
      and {k: v for k, v in _bd_dly.items() if k != "delay"}
      == {k: v for k, v in _bd_dly0.items() if k != "delay"})
# regrade 경로 — 명시 인자 / 레벨 dict 키 양쪽 다 실려야 한다(price_check 는
# 클러스터 전 멤버에 키를 심어 _rep·전 멤버 재채점·rep 재채점이 같은 값을 쓴다).
check("V6A-e regrade — 명시 인자와 레벨 dict 키 양쪽 경로 동일, 미전달은 0",
      eq(regrade_current(_lv_r, 100.0, touch_delay_minutes=5)[1], _base_r - 6)
      and eq(regrade_current(dict(_lv_r, touch_delay_minutes=5), 100.0)[1],
             _base_r - 6)
      and eq(regrade_current(_lv_r, 100.0)[1], _base_r)
      and regrade_current(dict(_lv_r, touch_delay_minutes=5), 100.0)
      == calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                         tp_ladder_count=3, touch_delay_minutes=5))
# 롤백 스위치
settings.SETTINGS["grade_touch_delay_enabled"] = False
try:
    _dly_off = _dly(5)
finally:
    settings.SETTINGS["grade_touch_delay_enabled"] = True
check("V6A-f 롤백 스위치 OFF — 지연 감점 0 고정, ON 복원 시 즉시 재적용",
      eq(_dly_off, _base_r) and eq(_dly(5), _base_r - 6))
check("V6A-g 순수 감점 — 어떤 지연값도 미전달(None)보다 점수를 올리지 못한다",
      all(_dly(m) <= _dly(None) for m in (0, 10, 29.9, 30, 100, 10_000)))

# ── V6B: 등급 경계 재보정 (2026-09-22 v6 Q3 — 표시 정상화) ────────────────
# ⚠️ 목적은 예측력이 아니다: 같은 판정축(tp_sl) 안에서 touch_score↔승패 상관은
# r=−0.028 로 사실상 0(전체 r=+0.226 은 judgment_mode 교란이 만든 착시).
# v5 이후 S·A 발급 0건(최고 62점)이던 죽은 라벨을 되살리는 변경이다.
check("V6B 산식 버전 태그 v6 + 경계 설정 정본 A55/B47/C40 (S 없음)",
      settings.get("grade_formula_ver") == "v6"
      and [list(x) for x in settings.get("grade_thresholds")]
      == [["A", 55], ["B", 47], ["C", 40]]
      and tuple(GRADE_THRESHOLDS_DEFAULT) == (("A", 55.0), ("B", 47.0), ("C", 40.0)))
check("V6B-b S 신규 발급 중단 — 어떤 점수도 'S' 를 만들지 못한다(만점 95 포함)",
      all(grade_from_score(x) != "S"
          for x in (95, 92, 85, 84.9, 70, 55, 47, 40, 0, -20, 1e6)))
check("V6B-c 과거 'S' 행 읽기 호환 — GRADE_ORDER 유지 + meets_min_grade 동작",
      "S" in GRADE_ORDER and GRADE_ORDER.index("S") < GRADE_ORDER.index("A")
      and meets_min_grade("S", "C") and meets_min_grade("S", "A")
      and meets_min_grade("S", "S") and not meets_min_grade("A", "S"))
check("V6B-d C 실효 컷 불변(40) — alert_min_grade='C' 통과 집합이 v5 와 동일",
      all(meets_min_grade(grade_from_score(x), "C") for x in (40, 47, 55, 62, 95))
      and not any(meets_min_grade(grade_from_score(x), "C")
                  for x in (39.9, 30, 0)))
# 경계는 설정으로 외부화 — v5 경계로 되돌리면 옛 라벨이 그대로 복원된다(되돌리기 카드)
settings.SETTINGS["grade_thresholds"] = [["S", 85], ["A", 70], ["B", 55], ["C", 40]]
try:
    _v5_labels = [grade_from_score(x) for x in (85, 70, 55, 40, 39.9)]
finally:
    settings.SETTINGS["grade_thresholds"] = [["A", 55], ["B", 47], ["C", 40]]
check("V6B-e 경계 외부화 — 설정 한 줄로 v5 경계(S85/A70/B55/C40) 복원",
      _v5_labels == ["S", "A", "B", "C", "D"]
      and [grade_from_score(x) for x in (55, 47, 40, 39.9)] == ["A", "B", "C", "D"])
# 설정 손상 시 fail-safe — 채점이 크래시하면 회차 전체가 죽는다
settings.SETTINGS["grade_thresholds"] = "망가진값"
try:
    _broken = grade_from_score(60)
finally:
    settings.SETTINGS["grade_thresholds"] = [["A", 55], ["B", 47], ["C", 40]]
check("V6B-f 경계 설정 손상 시 크래시 없이 기본값 폴백", _broken == "A")

# ── VR: 거래대금 순위 감점 (2026-09-22 D2/R3 — 플래그 OFF 배포) ────────────
# 근거(plan_2026-09-22_최종버전_종합검토.md §2-1 D2): 1-20위 군 승률 49.3%
# ·PF 1.32(n=146) vs 100위+ 61.9%·PF 1.90(n=84). 지연 감점과 같은 배선 —
# 수집 시점엔 None(0점), 터치 재채점에서만. **2026-10-06 까지 스위치 OFF**.


def _vr(rank):
    return calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                           tp_ladder_count=3, touch_volume_rank=rank)[1]


check("VR1 설정 정본 — 스위치 OFF(2026-10-06 이후 True) · top_n 20 · 감점 -6",
      settings.get("grade_volume_rank_enabled") is False
      and settings.get("grade_volume_rank_top_n") == 20
      and settings.get("grade_volume_rank_penalty") == -6
      and VOLUME_RANK_TOP_N_DEFAULT == 20 and VOLUME_RANK_PENALTY_DEFAULT == -6)
# 플래그 OFF = 기존 동작 완전 불변(이번 배포의 핵심 계약)
check("VR2 플래그 OFF — 어떤 순위도 0점, 총점·등급이 종전과 한 톨도 안 움직인다",
      all(eq(_vr(r), _base_r) for r in (None, 1, 20, 21, 100, 999)))
_bd_vr_off = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, touch_volume_rank=1)
check("VR3 breakdown 에 'vol_rank' 키가 생기되 OFF 면 값 0 + sum==총점 유지",
      _bd_vr_off["vol_rank"] == 0.0 and eq(sum(_bd_vr_off.values()), _base_r))

settings.SETTINGS["grade_volume_rank_enabled"] = True
try:
    _vr_none, _vr_1, _vr_19 = _vr(None), _vr(1), _vr(19)
    _vr_20, _vr_21, _vr_300 = _vr(20), _vr(21), _vr(300)
    _bd_vr = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0,
                             tp_ladder_count=3, touch_volume_rank=5)
    _bd_vr0 = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0,
                              tp_ladder_count=3, touch_volume_rank=500)
    # 지연(-6)과 중첩 — 두 감점은 독립 키라 단순 합산돼야 한다(-12)
    settings.SETTINGS["grade_touch_delay_enabled"] = True
    _both = calculate_grade(500, "long", 100.0, 90.0, 110.0, 100.0,
                            tp_ladder_count=3, touch_delay_minutes=5,
                            touch_volume_rank=5)[1]
    _bd_both = score_breakdown(500, "long", 100.0, 90.0, 110.0, 100.0,
                               tp_ladder_count=3, touch_delay_minutes=5,
                               touch_volume_rank=5)
    # regrade 2경로 (명시 인자 / 레벨 dict 키) — price_check 는 dict 키로 심는다
    _rg_kw = regrade_current(_lv_r, 100.0, touch_volume_rank=5)[1]
    _rg_dict = regrade_current(dict(_lv_r, touch_volume_rank=5), 100.0)[1]
    _rg_none = regrade_current(_lv_r, 100.0)[1]
    # 순수 감점 — 어떤 순위도 미전달(None)보다 점수를 올리지 못한다
    _vr_monotone = all(_vr(r) <= _vr(None) for r in (1, 5, 20, 21, 100, 10_000))
finally:
    settings.SETTINGS["grade_volume_rank_enabled"] = False
    settings.SETTINGS["grade_touch_delay_enabled"] = True

check("VR4 ON · top_n(20) 이내면 -6, 밖이면 0 — 경계 20 은 **감점 포함**(이하)",
      eq(_vr_1, _base_r - 6) and eq(_vr_19, _base_r - 6)
      and eq(_vr_20, _base_r - 6)
      and eq(_vr_21, _base_r) and eq(_vr_300, _base_r))
check("VR5 ON 이어도 None(수집 시점·예고)은 0 — 터치 재채점에서만 실린다",
      eq(_vr_none, _base_r))
check("VR6 breakdown 'vol_rank' 키 격리 + sum(values)==총점 (다른 키 불변)",
      _bd_vr["vol_rank"] == -6.0 and _bd_vr0["vol_rank"] == 0.0
      and eq(sum(_bd_vr.values()), _base_r - 6)
      and {k: v for k, v in _bd_vr.items() if k != "vol_rank"}
      == {k: v for k, v in _bd_vr0.items() if k != "vol_rank"})
check("VR7 지연 감점(-6)과 중첩되면 단순 합산 -12 (두 키 독립)",
      eq(_both, _base_r - 12)
      and _bd_both["delay"] == -6.0 and _bd_both["vol_rank"] == -6.0
      and eq(sum(_bd_both.values()), _base_r - 12))
check("VR8 regrade — 명시 인자·레벨 dict 키 양쪽 경로 동일, 미전달은 0",
      eq(_rg_kw, _base_r - 6) and eq(_rg_dict, _base_r - 6)
      and eq(_rg_none, _base_r))
check("VR9 순수 감점 — 어떤 순위도 미전달(None)보다 점수를 올리지 못한다",
      _vr_monotone)
# 롤백은 스위치 한 줄 — OFF 복귀 즉시 종전 점수
check("VR10 롤백 스위치 — OFF 복귀 시 즉시 감점 0 (되돌리기 한 줄)",
      eq(_vr(1), _base_r))

print()
print(f"{'전체 통과' if ok else '실패 있음'} ({n_checks}개 체크)")
sys.exit(0 if ok else 1)
