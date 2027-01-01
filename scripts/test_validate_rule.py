# scripts/validate_rule.py (등급·판정 기준 검정 도구, 내부용) 테스트.
# 순수 함수는 합성 데이터 + 고정 시드로, 입구(main)는 임시 DB(cache/_test_*.db)로 본다.
# 네트워크·텔레그램 없음.
import contextlib
import io
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from scripts import validate_rule as vr
from storage import audit_dump, db

audit_dump.SUPPRESSED = True   # init_db 의 주간 감사 덤프 훅 차단(test_health_report 관례)

ok = True
n_checks = 0


def check(name, cond):
    global ok, n_checks
    n_checks += 1
    print(("✅" if cond else "❌"), name)
    ok = ok and bool(cond)


def synth(spec):
    """spec = [(달, 낮은 구간 (n, 성공), 높은 구간 (n, 성공))] → records.
    낮은 구간 값 = 1.0, 높은 구간 값 = 20.0 (cuts=[10] 으로 나눈다)."""
    recs = []
    for month, (n_lo, w_lo), (n_hi, w_hi) in spec:
        recs += [(1.0, i < w_lo, month) for i in range(n_lo)]
        recs += [(20.0, i < w_hi, month) for i in range(n_hi)]
    return recs


# ── A. 구간 나누기 ──────────────────────────────────────────────────────────
check("A1 경계값은 위 구간 — cuts=[5,15]: 4.99→0, 5→1, 14.99→1, 15→2",
      [vr.assign_bin(v, [5, 15]) for v in (4.99, 5, 14.99, 15, -3, 99)] == [0, 1, 1, 2, 0, 2])
check("A2 구간 이름", vr.bin_labels([5, 15]) == ["< 5", "5 ~ 15 미만", "≥ 15"]
      and vr.bin_labels([0.5]) == ["< 0.5", "≥ 0.5"])
check("A3 --cuts 파싱: 정렬·중복 제거", vr.parse_cuts("15, 5,5") == [5.0, 15.0])
try:
    vr.parse_cuts(" , ")
    _raised = False
except ValueError:
    _raised = True
check("A4 빈 --cuts 는 오류", _raised)
_vals = list(range(1, 91))                              # 1..90
_cuts = vr.quantile_cuts(_vals, 3)
_sizes = [sum(1 for v in _vals if vr.assign_bin(v, _cuts) == k) for k in range(3)]
check("A5 3분위: 경계 2개, 구간 크기 30·30·30", len(_cuts) == 2 and _sizes == [30, 30, 30])
check("A6 동점이 많으면 겹친 경계를 합친다(구간 수 감소)",
      vr.quantile_cuts([1] * 50 + [2] * 50, 4) == [2])
check("A7 값이 전부 같으면 경계 없음(빈 구간을 만들지 않는다)", vr.quantile_cuts([7] * 40, 3) == [])

# ── B. 부트스트랩 신뢰구간 ──────────────────────────────────────────────────
_o = [True] * 60 + [False] * 40                         # 60%
lo, hi = vr.bootstrap_ci(_o, 2000, random.Random(1))
check("B1 60%(n=100) 의 95% 구간이 관측값을 감싸고 폭이 이항 근사(±9.6%p)와 맞다",
      lo < 0.60 < hi and 0.47 <= lo <= 0.54 and 0.66 <= hi <= 0.73)
check("B2 같은 시드 → 같은 결과(재현성)",
      vr.bootstrap_ci(_o, 500, random.Random(7)) == vr.bootstrap_ci(_o, 500, random.Random(7)))
lo2, hi2 = vr.bootstrap_ci([True] * 600 + [False] * 400, 2000, random.Random(1))
check("B3 표본이 10배면 구간이 좁아진다", (hi2 - lo2) < (hi - lo) * 0.5)
check("B4 전부 성공이면 구간 = (1, 1), 표본 0 이면 (None, None)",
      vr.bootstrap_ci([True] * 20, 200, random.Random(1)) == (1.0, 1.0)
      and vr.bootstrap_ci([], 200, random.Random(1)) == (None, None))

# ── C. 순열 검정 ────────────────────────────────────────────────────────────
d, p = vr.permutation_pvalue([True] * 42 + [False] * 18, [True] * 18 + [False] * 42,
                             2000, random.Random(1))
check("C1 70% vs 30% (n=60씩): 차이 +40%p, p < 0.001", abs(d - 0.40) < 1e-9 and p < 0.001)
d, p = vr.permutation_pvalue([True] * 30 + [False] * 30, [True] * 30 + [False] * 30,
                             2000, random.Random(1))
check("C2 차이 0 이면 p = 1", d == 0 and p == 1.0)
d, p = vr.permutation_pvalue([True] * 6 + [False] * 4, [True] * 4 + [False] * 6,
                             2000, random.Random(1))
check("C3 60% vs 40% 라도 n=10씩이면 유의하지 않다(p > 0.3)", abs(d - 0.2) < 1e-9 and p > 0.3)
check("C4 한쪽이 비면 (None, None)",
      vr.permutation_pvalue([], [True], 100, random.Random(1)) == (None, None))
check("C5 p 는 0 이 되지 않는다((k+1)/(n+1))",
      vr.permutation_pvalue([True] * 50, [False] * 50, 99, random.Random(1))[1] == 1 / 100)

# ── D. 월별 방향 일치 ───────────────────────────────────────────────────────
_tbl = vr.monthly_table(synth([("2026-10", (10, 2), (10, 8)),
                               ("2026-11", (10, 8), (10, 2)),
                               ("2026-12", (10, 3), (10, 7)),
                               ("2027-01", (2, 0), (10, 9))]), [10])
_m = vr.monthly_agreement(_tbl, +0.3, min_n=5)
check("D1 달 오름차순 + 달마다 [낮은 구간, 높은 구간]",
      list(_tbl) == ["2026-10", "2026-11", "2026-12", "2027-01"] and len(_tbl["2026-10"]) == 2)
check("D2 3개 달 판정(표본 부족한 달 제외), 2개 일치 → 과반",
      (_m["eligible"], _m["agree"], _m["ok"]) == (3, 2, True))
check("D3 표본 부족한 달은 방향 None", _m["per_month"][3] == ("2027-01", None, None))
_m = vr.monthly_agreement(_tbl, -0.3, min_n=5)
check("D4 전체 방향이 반대면 1/3 → 과반 미달", (_m["agree"], _m["ok"]) == (1, False))
_half = vr.monthly_table(synth([("2026-10", (10, 2), (10, 8)), ("2026-11", (10, 8), (10, 2))]), [10])
check("D5 정확히 절반은 과반이 아니다", not vr.monthly_agreement(_half, +0.1, min_n=5)["ok"])
check("D6 판정할 달이 없으면 미달", not vr.monthly_agreement(_tbl, +0.3, min_n=50)["ok"])
_flat = vr.monthly_table(synth([("2026-10", (10, 5), (10, 5))]), [10])
check("D7 달 안의 차이가 0 이면 불일치로 센다", vr.monthly_agreement(_flat, +0.3, min_n=5)["agree"] == 0)

# ── E. 종합 판정 (합성 데이터, 고정 시드) ───────────────────────────────────
# (1) 명확한 차이: 석 달 모두 낮은 구간 30% · 높은 구간 70% (구간당 n=60)
clear = synth([(m, (20, 6), (20, 14)) for m in ("2026-10", "2026-11", "2026-12")])
r = vr.analyze(clear, [10], n_boot=2000, seed=1)
check("E1 명확한 차이 → '반영 가능', 미달 조건 없음", r["verdict"] == "반영 가능" and not r["fails"])
check("E2 구간별 n·도달률·차이", [b["n"] for b in r["bins"]] == [60, 60]
      and abs(r["bins"][0]["rate"] - 0.30) < 1e-9 and abs(r["diff"] - 0.40) < 1e-9 and r["p"] < 0.05)
check("E3 신뢰구간이 서로 겹치지 않는다", r["bins"][0]["ci"][1] < r["bins"][1]["ci"][0])
check("E4 같은 시드 → 같은 p·구간", vr.analyze(clear, [10], n_boot=2000, seed=1)["p"] == r["p"]
      and vr.analyze(clear, [10], n_boot=2000, seed=1)["bins"] == r["bins"])

# (2) 차이 없음: 두 구간 모두 50%
flat = synth([(m, (20, 10), (20, 10)) for m in ("2026-10", "2026-11", "2026-12")])
r = vr.analyze(flat, [10], n_boot=2000, seed=1)
check("E5 차이 없음 → '보류' — (b)(c)(d) 미달, (a) 는 충족",
      r["verdict"] == "보류" and [f[:3] for f in r["fails"]] == ["(b)", "(c)", "(d)"])

# (3) 달마다 뒤집힘: 큰 달 하나가 전체를 끌고(10%→90%), 나머지 두 달은 반대(80%→20%)
flip = synth([("2026-10", (100, 10), (100, 90)),
              ("2026-11", (10, 8), (10, 2)),
              ("2026-12", (10, 8), (10, 2))])
r = vr.analyze(flip, [10], n_boot=2000, seed=1)
check("E6 전체로는 크고 유의한 차이(+56.7%p, p<0.05)인데",
      abs(r["diff"] - (94 - 26) / 120) < 1e-9 and r["p"] < 0.05)
check("E7 달마다 뒤집힘 → '보류' — 미달은 (d) 하나",
      r["verdict"] == "보류" and len(r["fails"]) == 1 and r["fails"][0].startswith("(d)")
      and "3개 달 중 1개만" in r["fails"][0])

# (4) 표본 부족: 차이는 크지만 구간당 n=20
small = synth([("2026-10", (10, 2), (10, 8)), ("2026-11", (10, 2), (10, 8))])
r = vr.analyze(small, [10], n_boot=2000, seed=1)
check("E8 차이 60%p·p<0.05 라도 n<30 이면 '보류' — 미달은 (a) 하나",
      r["verdict"] == "보류" and len(r["fails"]) == 1 and r["fails"][0].startswith("(a)")
      and "n=20" in r["fails"][0])

# (5) 세 구간: 판정은 최상·최하 구간 차이, (a) 는 가운데 구간도 본다
three = [(1.0, i < 6, "2026-10") for i in range(30)] + [(7.0, i < 5, "2026-10") for i in range(10)] \
        + [(20.0, i < 24, "2026-10") for i in range(30)]
r = vr.analyze(three, [5, 15], n_boot=1000, seed=1)
check("E9 세 구간: 차이 = 최상(80%) − 최하(20%), 가운데 n=10 이 (a) 미달",
      abs(r["diff"] - 0.60) < 1e-9 and len(r["fails"]) == 1 and "5 ~ 15 미만 n=10" in r["fails"][0])
r = vr.analyze([(1.0, True, "2026-10")] * 40, [], n_boot=100, seed=1)
check("E10 구간이 하나뿐이면 '보류'(비교 불가)", r["verdict"] == "보류" and "비교 불가" in r["fails"][0])

md = vr.render(vr.analyze(flip, [10], n_boot=500, seed=1), feature="touch_low30_pct",
               outcome="win", n_total=250, n_null=10, filters_line="표본 n=250")
check("E11 렌더: 구간 표·순열 p·월별 분해(반대 표시)·판정 줄",
      "| < 10 | 120 | 21.7% |" in md and "순열 검정 p = " in md and "### 월별 분해" in md
      and "| 2026-11 | 80.0% (10) | 20.0% (10) | -60.0%p | 반대 |" in md
      and "**판정: 보류**" in md and "값 없음 10건 제외" in md)

# ── F. 입구(main) — 임시 DB ─────────────────────────────────────────────────
ROOT = Path(__file__).resolve().parent.parent
os.makedirs(ROOT / "cache", exist_ok=True)
TEST_DB = str(ROOT / "cache" / "_test_validate_rule.db")


def _rm():
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(TEST_DB + suffix):
            os.remove(TEST_DB + suffix)


_rm()
db.init_db(TEST_DB)
_KST = timezone(timedelta(hours=9))
_seq = [0]


def add(c, month, low30, outcome, **kw):
    _seq[0] += 1
    y, mo = (int(x) for x in month.split("-"))
    t = datetime(y, mo, 10, 12, 0, tzinfo=_KST).timestamp() + _seq[0]
    row = dict(signal_key=f"k{_seq[0]}", coin_symbol="BTC", ticker="KRW-BTC", direction="long",
               entry_usd=100.0, tp_usd=120.0, status="touched", collected_at=t - 86400,
               touched_at=t, touch_price_krw=1000.0, touch_low30_pct=low30, outcome=outcome,
               resolved_at=t + 3600, judgment_mode="tp_only", score=50.0)
    row.update(kw)
    c.execute(f"INSERT INTO levels ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
              tuple(row.values()))


with db.connect(TEST_DB) as c:
    for month in ("2026-10", "2026-11", "2026-12"):
        for i in range(20):                      # 낮은 구간(저점 +2%): 승 6/20
            add(c, month, 2.0, "hit" if i < 6 else "timeboxed_loss")
        for i in range(20):                      # 높은 구간(저점 +30%): 승 14/20
            add(c, month, 30.0, "timeboxed_win" if i < 14 else "miss")
    # timeboxed_loss 지만 TP1 은 찍은 건 — win 은 아니고 tp1 에는 포함
    for _ in range(5):
        add(c, "2026-12", 2.0, "timeboxed_loss", best_tp_hit=1)
    # 제외돼야 하는 행: 오염 터치 · 미종결 · 값 없음 · since 이전
    for _ in range(30):
        add(c, "2026-12", 2.0, "hit", touch_stale=1)
    for _ in range(30):
        add(c, "2026-12", 2.0, None, resolved_at=None)
    for _ in range(7):
        add(c, "2026-12", None, "hit")
    for _ in range(40):
        add(c, "2026-08", 2.0, "hit")


def run_main(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = vr.main(["--db", TEST_DB, *args])
    return rc, out.getvalue(), err.getvalue()


rc, out, _ = run_main("--feature", "touch_low30_pct", "--cuts", "10", "--outcome", "win",
                      "--since", "2026-09-28", "--seed", "1")
check("F1 main exit 0 + 오염·미종결·since 이전 제외(낮은 구간 n=65, 승 18)",
      rc == 0 and "| < 10 | 65 | 27.7% |" in out and "| ≥ 10 | 60 | 70.0% |" in out)
check("F2 값 없는 행은 세어서 밝힌다", "대상 132건 중 `touch_low30_pct` 값 있는 125건 사용(값 없음 7건 제외)" in out)
check("F3 판정 '반영 가능' + 필터 요약 + 층 혼합 주의", "**판정: 반영 가능**" in out
      and "오염터치(NOT_STALE)" in out and "judgment_mode" in out)
rc, out2, _ = run_main("--feature", "touch_low30_pct", "--cuts", "10", "--outcome", "win",
                       "--since", "2026-09-28", "--seed", "1")
check("F4 같은 시드 → 출력 전체 동일", out2 == out)
rc, out, _ = run_main("--feature", "touch_low30_pct", "--cuts", "10", "--outcome", "tp1",
                      "--since", "2026-09-28", "--seed", "1")
check("F5 --outcome tp1: best_tp_hit>=1 인 timeboxed_loss 를 도달로 센다(hit 18 + 5 = 23/65)",
      rc == 0 and "| < 10 | 65 | 35.4% |" in out and "1차 목표 도달률" in out)
rc, out, _ = run_main("--feature", "touch_low30_pct", "--cuts", "10", "--outcome", "win", "--seed", "1")
check("F6 --since 없으면 8월 40건도 포함(낮은 구간 n=105)", rc == 0 and "| < 10 | 105 |" in out)
rc, out, _ = run_main("--feature", "touch_low30_pct", "--quantiles", "2", "--outcome", "win",
                      "--since", "2026-09-28", "--seed", "1")
check("F7 --quantiles 2: 중앙 경계로 둘로 나뉜다", rc == 0 and "| < 30 | 65 |" in out and "| ≥ 30 | 60 |" in out)
rc, out, _ = run_main("--feature", "touch_low30_pct", "--cuts", "10", "--mode", "tp_sl", "--seed", "1")
check("F8 --mode 로 좁히면 해당 층만(여기선 0건 → 보류)", rc == 0 and "**판정: 보류**" in out
      and "대상 0건" in out and "--mode` 로" not in out)

# 컬럼명 화이트리스트 — SQL 주입·없는 컬럼·문자 컬럼 거부
for label, feat in (("주입 시도", "score; DROP TABLE levels"), ("따옴표", "score\"--"),
                    ("없는 컬럼", "no_such_col"), ("문자 컬럼", "author"), ("대문자/식", "SCORE+1")):
    rc, out, err = run_main("--feature", feat, "--cuts", "10")
    check(f"F9 컬럼 검증: {label} → exit 2, 출력 없음", rc == 2 and not out and "입력 오류" in err)
with db.connect(TEST_DB) as c:
    check("F10 거부 뒤에도 테이블은 그대로", c.execute("SELECT COUNT(*) FROM levels").fetchone()[0] > 0)
    check("F11 숫자 컬럼 화이트리스트에 score·touch_low30_pct·author_followers 포함, author 제외",
          {"score", "touch_low30_pct", "author_followers"} <= set(vr.numeric_columns(c))
          and "author" not in vr.numeric_columns(c))
rc, out, err = run_main("--feature", "score", "--cuts", "a,b")
check("F12 숫자가 아닌 --cuts → exit 2", rc == 2 and "입력 오류" in err)
rc, out, err = vr.main(["--db", TEST_DB + ".none", "--feature", "score", "--cuts", "1"]), "", ""
check("F13 없는 DB → exit 2, 파일을 만들지 않는다", rc == 2 and not os.path.exists(TEST_DB + ".none"))
_ro = vr.open_ro(TEST_DB)
try:
    _ro.execute("INSERT INTO meta (key, value) VALUES ('x','y')")
    _wrote = True
except Exception:  # noqa: BLE001
    _wrote = False
finally:
    _ro.close()
check("F14 읽기 전용 연결은 쓰기 거부", not _wrote)

_rm()
print(f"\n{'전부 통과' if ok else '실패 있음'} ({n_checks}건)")
sys.exit(0 if ok else 1)
