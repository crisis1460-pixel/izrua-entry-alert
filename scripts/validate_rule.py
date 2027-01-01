#!/usr/bin/env python3
"""등급·판정 기준 검정 도구 (2027-01-01, 내부 분석 전용 · 읽기 전용).

## 왜 필요한가
"30일 저점 대비 +5% 미만이면 결과가 나쁘다" 같은 주장은 표 한 장만 보면 그럴듯하지만,
표본이 작거나 특정 달에만 성립하는 우연일 수 있다. 기준을 등급·판정에 반영하기 전에
이 도구로 (1) 구간별 도달률과 신뢰구간, (2) 최상·최하 구간 차이의 순열 검정,
(3) 월별 분해(방향이 달마다 뒤집히는지)를 확인하고 "반영 가능 / 보류"를 받는다.

## 원칙
- **읽기 전용**: DB 는 mode=ro URI 로만 연다. 쓰기 경로 없음. 텔레그램 발송 없음.
- **표본은 analytics.rows.analysis_rows()** 로 받는다 — 종결(hit/miss/timeboxed_win/
  timeboxed_loss)·실터치·오염 터치 제외(storage.db.NOT_STALE)·삭제글 제외가 기본값이다.
- 컬럼명은 화이트리스트 검증: levels 스키마에 실제로 있는 **숫자 컬럼**만(SQL 주입 방지).
- 표준 라이브러리만(random·statistics). 난수는 --seed 로 고정할 수 있다.

## 판정 기준 (네 가지 모두 충족해야 "반영 가능")
  (a) 각 구간 n ≥ 30            (b) 최상·최하 구간 도달률 차이 ≥ 15%p
  (c) 순열 검정 p < 0.05         (d) 표본이 있는 달의 과반에서 방향이 전체와 일치
기본값은 config/settings.py 의 validate_rule_* — 명령줄로 덮어쓸 수 있다.

## 사용법
  python scripts/validate_rule.py --feature touch_low30_pct --cuts 5,15 --outcome win
  python scripts/validate_rule.py --feature score --quantiles 3 --outcome tp1 --seed 1
  python scripts/validate_rule.py --feature touch_adx14 --cuts 20 --since 2026-09-28 --mode tp_sl

outcome: tp1 = 1차 목표 도달(outcome='hit' OR best_tp_hit>=1) · win = outcome IN ('hit','timeboxed_win')
"""

import argparse
import bisect
import random
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001 - 리다이렉트 환경 등에서는 그대로 진행
    pass

from analytics import rows as arows  # noqa: E402

_KST = timezone(timedelta(hours=9))
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
_NUMERIC_TYPES = ("INTEGER", "REAL", "NUMERIC", "FLOAT", "DOUBLE")
OUTCOME_FIELDS = {"tp1": "reached_tp1", "win": "win"}
OUTCOME_LABELS = {"tp1": "1차 목표 도달률", "win": "승률"}


# ── 입력 검증 ────────────────────────────────────────────────────────────────
def numeric_columns(conn) -> list:
    """levels 의 숫자 컬럼명 목록 (PRAGMA table_info 의 선언 타입 기준)."""
    out = []
    for r in conn.execute("PRAGMA table_info(levels)").fetchall():
        name, decl = r[1], (r[2] or "").upper()
        if any(decl.startswith(t) for t in _NUMERIC_TYPES):
            out.append(name)
    return out


def validate_feature(conn, feature: str) -> str:
    """화이트리스트 검증 — 식별자 형식이고 levels 에 실제로 있는 숫자 컬럼이어야 한다."""
    if not isinstance(feature, str) or not _IDENT.match(feature):
        raise ValueError(f"컬럼명 형식 오류: {feature!r}")
    allowed = numeric_columns(conn)
    if feature not in allowed:
        raise ValueError(f"levels 에 없는(또는 숫자가 아닌) 컬럼: {feature!r}")
    return feature


def parse_cuts(text: str) -> list:
    """'5,15' → [5.0, 15.0] (오름차순·중복 제거). 비면 ValueError."""
    cuts = sorted({float(t) for t in str(text).split(",") if t.strip()})
    if not cuts:
        raise ValueError("--cuts 가 비었습니다")
    return cuts


# ── 순수 함수: 구간 나누기 ───────────────────────────────────────────────────
def assign_bin(value: float, cuts: list) -> int:
    """경계 목록(오름차순) 기준 구간 번호. 경계값은 위 구간에 속한다:
    cuts=[5,15] → v<5 → 0, 5<=v<15 → 1, v>=15 → 2."""
    return bisect.bisect_right(cuts, value)


def bin_labels(cuts: list) -> list:
    f = lambda v: f"{v:g}"  # noqa: E731
    if not cuts:
        return ["전체"]
    labels = [f"< {f(cuts[0])}"]
    labels += [f"{f(a)} ~ {f(b)} 미만" for a, b in zip(cuts, cuts[1:])]
    labels.append(f"≥ {f(cuts[-1])}")
    return labels


def quantile_cuts(values: list, q: int) -> list:
    """값들을 q 등분하는 경계(최대 q-1 개). 동점이 많아 같은 경계가 겹치면 합친다
    (구간 수가 q 보다 줄 수 있다). 경계가 최솟값과 같으면 아래 구간이 비므로 그다음으로
    큰 값을 경계로 쓴다. 값이 전부 같으면 경계 없음."""
    if q < 2:
        raise ValueError("--quantiles 는 2 이상")
    vals = sorted(values)
    if not vals:
        return []
    cuts = []
    for k in range(1, q):
        c = vals[min(len(vals) - 1, (len(vals) * k) // q)]
        if c <= vals[0]:
            i = bisect.bisect_right(vals, c)
            if i >= len(vals):
                continue
            c = vals[i]
        if c not in cuts:
            cuts.append(c)
    return cuts


# ── 순수 함수: 부트스트랩 · 순열 검정 ────────────────────────────────────────
def rate(outcomes: list):
    return (sum(1 for o in outcomes if o) / len(outcomes)) if outcomes else None


def bootstrap_ci(outcomes: list, n_boot: int, rng: random.Random, alpha: float = 0.05):
    """도달률의 백분위 부트스트랩 (1-alpha) 신뢰구간 → (하한, 상한), 표본 없으면 (None, None).
    0/1 자료의 복원추출 평균은 성공 수만 다시 뽑으면 되므로 행을 복사하지 않는다."""
    n = len(outcomes)
    if n == 0:
        return (None, None)
    p = sum(1 for o in outcomes if o) / n
    rates = sorted(sum(1 for _ in range(n) if rng.random() < p) / n for _ in range(n_boot))
    lo = rates[int((alpha / 2) * (n_boot - 1))]
    hi = rates[int((1 - alpha / 2) * (n_boot - 1))]
    return (lo, hi)


def permutation_pvalue(a: list, b: list, n_perm: int, rng: random.Random):
    """두 집단 도달률 차이(rate(a) − rate(b))의 양측 순열 검정 → (차이, p값).
    두 집단의 라벨을 섞어 |차이| 가 관측값 이상으로 나오는 비율. (k+1)/(n+1) 보정이라
    p 는 0 이 되지 않는다. 한쪽이 비면 (None, None)."""
    if not a or not b:
        return (None, None)
    obs = rate(a) - rate(b)
    pooled = [1 if o else 0 for o in a] + [1 if o else 0 for o in b]
    na, nb, total = len(a), len(b), sum(1 for o in a if o) + sum(1 for o in b if o)
    hits = 0
    for _ in range(n_perm):
        rng.shuffle(pooled)
        sa = sum(pooled[:na])
        d = sa / na - (total - sa) / nb
        if abs(d) >= abs(obs) - 1e-12:
            hits += 1
    return (obs, (hits + 1) / (n_perm + 1))


# ── 순수 함수: 월별 분해 · 방향 일치 ─────────────────────────────────────────
def month_of(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), _KST).strftime("%Y-%m")


def monthly_table(records: list, cuts: list) -> dict:
    """records = [(값, 결과 bool, 'YYYY-MM')] → {달: [구간별 결과 목록, ...]} (달 오름차순)."""
    nb = len(cuts) + 1
    table = {}
    for v, o, m in records:
        table.setdefault(m, [[] for _ in range(nb)])[assign_bin(v, cuts)].append(bool(o))
    return {m: table[m] for m in sorted(table)}


def monthly_agreement(table: dict, overall_diff, min_n: int = 5) -> dict:
    """달마다 (최상 구간 − 최하 구간) 도달률 차이의 부호가 전체와 같은지.
    '표본이 있는 달' = 최상·최하 구간이 각각 min_n 건 이상인 달. 차이 0 인 달은 불일치로 센다.
    과반(일치 > 대상 달의 절반)이어야 ok. 대상 달이 없으면 ok=False."""
    per, agree, eligible = [], 0, 0
    sign = (overall_diff > 0) - (overall_diff < 0) if overall_diff is not None else 0
    for m, bins in table.items():
        lo, hi = bins[0], bins[-1]
        if len(lo) < min_n or len(hi) < min_n:
            per.append((m, None, None))
            continue
        d = rate(hi) - rate(lo)
        same = sign != 0 and ((d > 0) - (d < 0)) == sign
        eligible += 1
        agree += 1 if same else 0
        per.append((m, d, same))
    return {"per_month": per, "agree": agree, "eligible": eligible,
            "ok": eligible > 0 and agree * 2 > eligible}


# ── 분석 · 판정 ──────────────────────────────────────────────────────────────
def analyze(records: list, cuts: list, *, n_boot: int = 2000, seed=None,
            min_bin_n: int = 30, min_diff_pp: float = 15.0, alpha: float = 0.05,
            month_min_n: int = 5) -> dict:
    """records = [(값, 결과 bool, 'YYYY-MM')]. 난수 순서: 구간별 부트스트랩 → 순열 검정."""
    rng = random.Random(seed)
    nb = len(cuts) + 1
    groups = [[] for _ in range(nb)]
    for v, o, _m in records:
        groups[assign_bin(v, cuts)].append(bool(o))
    bins = []
    for label, g in zip(bin_labels(cuts), groups):
        lo, hi = bootstrap_ci(g, n_boot, rng)
        bins.append({"label": label, "n": len(g), "rate": rate(g), "ci": (lo, hi)})
    diff, p = (permutation_pvalue(groups[-1], groups[0], n_boot, rng) if nb >= 2
               else (None, None))
    table = monthly_table(records, cuts)
    months = monthly_agreement(table, diff, month_min_n)

    fails = []
    small = [b for b in bins if b["n"] < min_bin_n]
    if nb < 2:
        fails.append("구간이 하나뿐이라 비교 불가")
    if small:
        fails.append("(a) 표본 부족: " + ", ".join(f"{b['label']} n={b['n']}" for b in small)
                     + f" (기준 각 ≥ {min_bin_n})")
    if diff is None or abs(diff) * 100 < min_diff_pp:
        got = "계산 불가" if diff is None else f"{abs(diff) * 100:.1f}%p"
        fails.append(f"(b) 차이 미달: {got} (기준 ≥ {min_diff_pp:g}%p)")
    if p is None or p >= alpha:
        got = "계산 불가" if p is None else f"p={p:.4f}"
        fails.append(f"(c) 우연 가능성: {got} (기준 < {alpha:g})")
    if not months["ok"]:
        if months["eligible"] == 0:
            fails.append(f"(d) 월별 방향: 판정할 달이 없음(최상·최하 구간 각 ≥ {month_min_n}건인 달 0개)")
        else:
            fails.append(f"(d) 월별 방향: {months['eligible']}개 달 중 {months['agree']}개만 일치(과반 미달)")
    return {"cuts": cuts, "bins": bins, "diff": diff, "p": p, "table": table,
            "months": months, "fails": fails,
            "verdict": "보류" if fails else "반영 가능",
            "criteria": {"min_bin_n": min_bin_n, "min_diff_pp": min_diff_pp, "alpha": alpha,
                         "month_min_n": month_min_n, "n_boot": n_boot, "seed": seed}}


def _pct(v):
    return "–" if v is None else f"{v * 100:.1f}%"


def render(res: dict, *, feature: str, outcome: str, n_total: int, n_null: int,
           filters_line: str = "") -> str:
    c = res["criteria"]
    name = OUTCOME_LABELS[outcome]
    out = [f"## 🔬 기준 검정: `{feature}` → {name}", "",
           f"_내부용 · 읽기 전용 · 부트스트랩/순열 {c['n_boot']}회 · 시드 "
           f"{'미고정' if c['seed'] is None else c['seed']}_", ""]
    out += [f"| 구간 | n | {name} | 95% 신뢰구간 |", "|---|---|---|---|"]
    for b in res["bins"]:
        ci = "–" if b["ci"][0] is None else f"{_pct(b['ci'][0])} ~ {_pct(b['ci'][1])}"
        out.append(f"| {b['label']} | {b['n']} | {_pct(b['rate'])} | {ci} |")
    out.append("")
    if res["diff"] is None:
        out.append("**최상 − 최하 구간 차이**: 계산 불가(한쪽 구간 표본 0)")
    else:
        out.append(f"**최상 − 최하 구간 차이**: {res['diff'] * 100:+.1f}%p "
                   f"(`{res['bins'][-1]['label']}` − `{res['bins'][0]['label']}`) · "
                   f"순열 검정 p = {res['p']:.4f}")
    out += ["", "### 월별 분해", "",
            "| 달 | " + " | ".join(b["label"] for b in res["bins"]) + " | 최상−최하 | 방향 |",
            "|---|" + "---|" * (len(res["bins"]) + 2)]
    per = {m: (d, same) for m, d, same in res["months"]["per_month"]}
    for m, bins in res["table"].items():
        cells = [f"{_pct(rate(g))} ({len(g)})" if g else "– (0)" for g in bins]
        d, same = per.get(m, (None, None))
        d_s = "–" if d is None else f"{d * 100:+.1f}%p"
        s_s = "표본 부족" if same is None else ("일치" if same else "반대")
        out.append(f"| {m} | " + " | ".join(cells) + f" | {d_s} | {s_s} |")
    mo = res["months"]
    out += ["", f"월별 방향 일치: 판정 대상 {mo['eligible']}개 달 중 {mo['agree']}개 "
                f"(대상 = 최상·최하 구간 각 ≥ {c['month_min_n']}건인 달)", ""]
    out.append(f"표본: 대상 {n_total}건 중 `{feature}` 값 있는 {n_total - n_null}건 사용"
               f"(값 없음 {n_null}건 제외)")
    if filters_line:
        out.append(f"필터: {filters_line}")
    out.append("")
    if res["fails"]:
        out.append("**판정: 보류** — 미달 조건:")
        out += [f"- {f}" for f in res["fails"]]
    else:
        out.append(f"**판정: 반영 가능** — (a) 각 구간 n ≥ {c['min_bin_n']} · (b) 차이 ≥ "
                   f"{c['min_diff_pp']:g}%p · (c) p < {c['alpha']:g} · (d) 월별 과반 일치 모두 충족")
    out.append("")
    return "\n".join(out)


# ── 입구 ────────────────────────────────────────────────────────────────────
def open_ro(db_path: str) -> sqlite3.Connection:
    """읽기 전용 연결(scripts/health_report.open_ro 와 같은 방식)."""
    uri = "file:" + Path(db_path).resolve().as_posix() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def load_records(conn, feature: str, outcome: str, since=None, mode=None):
    """(records, 대상 행 수, 값 없음 수, 필터 요약 줄). feature 는 검증된 컬럼명이어야 한다."""
    feature = validate_feature(conn, feature)
    kw = dict(since=since, judgment_mode=mode)
    rows = arows.analysis_rows(conn, columns=[feature], **kw)
    field = OUTCOME_FIELDS[outcome]
    recs = [(float(r[feature]), bool(r[field]), month_of(r["touched_at"]))
            for r in rows if r[feature] is not None]
    return recs, len(rows), len(rows) - len(recs), arows.describe_filters(len(rows), **kw)


def main(argv=None) -> int:
    from config import settings
    ap = argparse.ArgumentParser(description="등급·판정 기준 검정 (내부용, 읽기 전용)")
    ap.add_argument("--db", default=None, help="DB 경로 (기본: settings db_path)")
    ap.add_argument("--feature", required=True, help="levels 의 숫자 컬럼명")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--cuts", default=None, help="구간 경계, 예: 5,15")
    g.add_argument("--quantiles", type=int, default=None, help="분위 구간 수, 예: 3")
    ap.add_argument("--since", default=None, help="터치 시각 하한 YYYY-MM-DD (KST)")
    ap.add_argument("--outcome", choices=sorted(OUTCOME_FIELDS), default="tp1")
    ap.add_argument("--mode", choices=arows.JUDGMENT_MODES, default=None,
                    help="judgment_mode 하나로 좁히기(기본: 전부 — 층이 섞인다)")
    ap.add_argument("--boot", type=int, default=2000, help="부트스트랩·순열 반복 횟수")
    ap.add_argument("--seed", type=int, default=None, help="난수 시드 고정")
    ap.add_argument("--min-n", type=int, default=settings.get("validate_rule_min_bin_n"))
    ap.add_argument("--min-diff", type=float, default=settings.get("validate_rule_min_diff_pp"),
                    help="최상·최하 구간 차이 임계(%%p)")
    ap.add_argument("--alpha", type=float, default=settings.get("validate_rule_alpha"))
    ap.add_argument("--month-min-n", type=int,
                    default=settings.get("validate_rule_month_min_n"))
    a = ap.parse_args(argv)

    db_path = a.db or settings.get("db_path")
    if not Path(db_path).exists():
        print(f"DB 없음: {db_path}", file=sys.stderr)
        return 2
    if a.boot < 1:
        print("--boot 는 1 이상", file=sys.stderr)
        return 2
    conn = open_ro(db_path)
    try:
        try:
            recs, n_total, n_null, filt = load_records(conn, a.feature, a.outcome,
                                                       since=a.since, mode=a.mode)
            cuts = (parse_cuts(a.cuts) if a.cuts is not None
                    else quantile_cuts([v for v, _, _ in recs], a.quantiles))
        except ValueError as e:
            print(f"입력 오류: {e}", file=sys.stderr)
            return 2
    finally:
        conn.close()

    res = analyze(recs, cuts, n_boot=a.boot, seed=a.seed, min_bin_n=a.min_n,
                  min_diff_pp=a.min_diff, alpha=a.alpha, month_min_n=a.month_min_n)
    md = render(res, feature=a.feature, outcome=a.outcome, n_total=n_total,
                n_null=n_null, filters_line=filt)
    if a.mode is None:
        md += ("_주의: judgment_mode(tp_sl·tp_only·timeboxed)가 섞여 있다 — tp_only 는 miss 가 "
               "구조적으로 없어 도달률이 다르다. `--mode` 로 층별 확인 권장._\n")
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
