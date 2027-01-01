#!/usr/bin/env python3
"""
감시견 — 회차(price-check.yml)가 멈췄을 때 **다른 워크플로**에서 경보한다 (2027-01-01).

왜: 회차 내부의 공백 감시(monitor/price_check.py `_check_price_check_gap`)는 "다음에
살아난 회차"가 직전 공백을 사후에 알리는 구조다. 회차가 끝내 살아나지 않으면(워크플로
비활성화·문법 오류·시크릿 만료·매 회차 초반 크래시) 아무도 알리지 않는다. 이 스크립트는
watchdog.yml 이 30분마다 돌려, 저장소에 커밋된 상태만 보고 정지를 판정한다.

"마지막 회차" 기준 (둘 중 최신):
  1) meta.last_cycle_at — 회차 하트비트. 회차 공백 경보가 쓰는 바로 그 키다
     (price_check.py `_LAST_CYCLE_META`, 없으면 last_check_at 폴백 — 같은 폴백을 따른다).
  2) data/levels.db 를 건드린 마지막 커밋 시각(git log). 회차는 매번 하트비트를 써서
     DB 가 바뀌므로 회차마다 커밋이 생긴다(`data: cycle …Z [skip ci]`).
  둘은 "커밋 백까지 성공한 마지막 회차"를 서로 다른 경로로 가리킨다. 회차는 돌지만
  push 가 계속 실패하는 경우도 (저장소 기준으로는) 정지로 잡힌다 — 그 상태는 재발송을
  부르는 장애라 알리는 게 맞다.

원칙: **읽기 전용**(sqlite URI mode=ro, 저장소에 쓰지 않음). 상태를 남길 곳이 없으므로
반복 발송 억제는 경과 시간만으로 정한다(should_alert). 발송은 notify.telegram.send 재사용.

사용:
  python scripts/watchdog.py              # 판정 + 필요 시 발송
  python scripts/watchdog.py --dry-run    # 판정만(발송 안 함)
"""

import argparse
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

_KST = timezone(timedelta(hours=9))

# 회차 하트비트 키 — monitor/price_check.py 의 _LAST_CYCLE_META / last_check_at 폴백과 동일.
META_KEYS = ("last_cycle_at", "last_check_at")
# 정지가 이어질 때 다시 알리는 주기(분). 6시간마다 1회.
REPEAT_MIN = 360
# 시계 오차 허용(초) — 이보다 더 미래인 시각은 신뢰하지 않는다(회차 쪽 due 판정과 같은 원칙).
_FUTURE_TOLERANCE_SEC = 300.0


def should_alert(age_min: float, stale_min: float, interval_min: float = 30,
                 repeat_min: float = REPEAT_MIN) -> bool:
    """상태 없는 억제 — 이 실행에서 경보를 보낼지.

    감시견은 interval_min 마다 돌고, 정지 중에는 경과 시간(age_min)이 실행마다
    interval_min 씩 늘어난다. 폭이 interval_min 인 구간에는 실행이 정확히 한 번
    걸리므로, 아래 두 구간에서만 보내면 같은 장애로 매번 울리지 않는다:
      · 첫 경보: stale_min <= age < stale_min + interval_min
      · 재경보: age 가 repeat_min 의 배수를 막 넘긴 구간 [k*repeat, k*repeat + interval)
    ⚠️ GitHub schedule 은 지연·누락이 있어 간격이 정확히 30분이 아니다 — 드물게 한 구간을
    건너뛰거나(그 경보 누락, 다음 6시간 구간에서 다시 기회) 두 번 걸릴 수 있다.
    """
    if age_min is None or age_min < stale_min:
        return False
    if age_min < stale_min + interval_min:
        return True
    return age_min >= repeat_min and (age_min % repeat_min) < interval_min


def read_meta_last_cycle(db_path: str) -> Optional[float]:
    """levels.db(읽기 전용)의 회차 하트비트 — META_KEYS 중 최신. 없거나 못 읽으면 None."""
    p = Path(db_path)
    if not p.exists():
        return None
    uri = "file:" + p.resolve().as_posix() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return None
    try:
        vals = []
        for key in META_KEYS:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            try:
                v = float(row[0]) if row and row[0] else 0.0
            except (TypeError, ValueError):
                v = 0.0
            if v > 0:
                vals.append(v)
        return max(vals) if vals else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def git_last_data_commit(repo: str, rel_path: str = "data/levels.db") -> Optional[float]:
    """rel_path 를 건드린 마지막 커밋 시각(epoch). git 이 없거나 알 수 없으면 None.

    얕은 클론 주의: 얕은 경계 커밋은 부모가 잘려 '모든 파일을 추가한 커밋'으로 보인다.
    그 커밋이 답으로 나오면 실제 마지막 data 커밋은 더 과거일 수 있으므로(코드 push 가
    정지를 가려 버린다) 신뢰하지 않고 None 을 돌려준다."""
    try:
        out = subprocess.run(
            ["git", "-C", repo, "log", "-1", "--format=%H %ct", "--", rel_path],
            capture_output=True, text=True, timeout=30)
        if out.returncode != 0 or not out.stdout.strip():
            return None
        sha, ts = out.stdout.split()[:2]
        gd = subprocess.run(["git", "-C", repo, "rev-parse", "--git-dir"],
                            capture_output=True, text=True, timeout=30)
        if gd.returncode == 0:
            git_dir = Path(gd.stdout.strip())
            if not git_dir.is_absolute():
                git_dir = Path(repo) / git_dir
            shallow = git_dir / "shallow"
            if shallow.exists() and sha in shallow.read_text(encoding="utf-8").split():
                return None
        return float(ts)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def last_cycle_ts(meta_ts: Optional[float], git_ts: Optional[float],
                  now: float) -> Optional[float]:
    """두 기준 중 최신. 미래 시각(시계 역행·수동 편집)은 버린다. 둘 다 없으면 None."""
    cands = [t for t in (meta_ts, git_ts)
             if t is not None and 0 < t <= now + _FUTURE_TOLERANCE_SEC]
    return max(cands) if cands else None


def _fmt_age(age_min: float) -> str:
    if age_min < 120:
        return f"{age_min:.0f}분"
    return f"{age_min / 60:.1f}시간"


def render_alert(age_min: float, last_ts: float) -> str:
    from notify import layout
    when = datetime.fromtimestamp(last_ts, _KST).strftime("%m-%d %H:%M")
    return layout.hang("<b>[감시견] 알림봇 회차 정지</b>\n"
            f"  마지막 회차: {_fmt_age(age_min)} 전\n"
            f"  마지막 시각: {when}\n"
            "  GitHub Actions 확인 필요")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="감시견 — 회차 정지 경보 (읽기 전용)")
    ap.add_argument("--db", default=None, help="DB 경로 (기본: settings db_path)")
    ap.add_argument("--repo", default=str(ROOT), help="git 저장소 경로")
    ap.add_argument("--now", type=float, default=None, help="기준 시각 epoch (테스트용)")
    ap.add_argument("--interval-min", type=float, default=30.0,
                    help="이 스크립트의 실행 주기(분) — watchdog.yml cron 과 일치시킬 것")
    ap.add_argument("--dry-run", action="store_true", help="판정만 하고 발송하지 않음")
    a = ap.parse_args(argv)

    from config import settings
    db_path = a.db or settings.get("db_path")
    stale_min = float(settings.get("watchdog_stale_min"))
    now = a.now if a.now is not None else time.time()

    meta_ts = read_meta_last_cycle(db_path)
    git_ts = git_last_data_commit(a.repo)
    last = last_cycle_ts(meta_ts, git_ts, now)

    def _show(t):
        return "없음" if t is None else datetime.fromtimestamp(t, _KST).strftime("%m-%d %H:%M:%S KST")
    print(f"하트비트(meta): {_show(meta_ts)} · 마지막 data 커밋: {_show(git_ts)}")

    if last is None:
        # 판단 근거가 없다 — 정지로 단정하지 않고(대표에게 오경보 금지) 잡만 실패시킨다.
        print("::error::감시견: 마지막 회차 시각을 알 수 없음(DB·git 모두 실패)")
        return 1

    age_min = max(0.0, (now - last) / 60.0)
    print(f"마지막 회차 {age_min:.1f}분 전 (임계 {stale_min:.0f}분)")
    if age_min < stale_min:
        print("정상")
        return 0

    print(f"::warning::감시견: 회차 정지 {age_min:.0f}분 (임계 {stale_min:.0f}분)")
    if not should_alert(age_min, stale_min, a.interval_min):
        print("경보 억제 구간 — 같은 장애로 이미 알렸음(다음 알림은 6시간 배수 시점)")
        return 0
    text = render_alert(age_min, last)
    if a.dry_run:
        print("[dry-run] 발송 생략:\n" + text)
        return 0
    from notify import telegram
    if telegram.send(text):
        print("경보 발송 완료")
        return 0
    print("::error::감시견: 경보 발송 실패(토큰 미설정 또는 텔레그램 오류)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
