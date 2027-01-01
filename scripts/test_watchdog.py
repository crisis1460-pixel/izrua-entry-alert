# 감시견(scripts/watchdog.py + .github/workflows/watchdog.yml) + 작성자 통계 수신 실패 기록
# (collector/watcher_stats.record_fetch_health) 테스트. 네트워크·실제 텔레그램 없음 —
# telegram.send 는 가짜로 바꿔 호출 여부만 본다.
import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from collector import watcher_stats
from config import settings
from notify import telegram
from scripts import watchdog as wd
from storage import audit_dump, db

audit_dump.SUPPRESSED = True   # init_db 의 주간 감사 덤프 훅 차단(test_health_report 관례)

ok = True
n_checks = 0


def check(name, cond):
    global ok, n_checks
    n_checks += 1
    print(("✅" if cond else "❌"), name)
    ok = ok and bool(cond)


ROOT = Path(__file__).resolve().parent.parent
os.makedirs(ROOT / "cache", exist_ok=True)
TEST_DB = str(ROOT / "cache" / "_test_watchdog.db")
for suffix in ("", "-wal", "-shm"):
    if os.path.exists(TEST_DB + suffix):
        os.remove(TEST_DB + suffix)
db.init_db(TEST_DB)
NOW = 1_798_800_000.0

# ── A. should_alert: 상태 없는 억제 ──────────────────────────────────────────
check("A1 임계 미만은 경보 없음", not wd.should_alert(44.9, 45) and not wd.should_alert(0, 45))
check("A2 첫 구간 [45,75) 은 경보", wd.should_alert(45, 45) and wd.should_alert(74.9, 45))
check("A3 첫 구간 뒤 ~ 6시간 전은 억제", not wd.should_alert(75, 45) and not wd.should_alert(200, 45)
      and not wd.should_alert(359.9, 45))
check("A4 6시간 배수 구간(폭 30분)만 재경보",
      wd.should_alert(360, 45) and wd.should_alert(389.9, 45) and not wd.should_alert(390, 45)
      and wd.should_alert(720, 45) and not wd.should_alert(750, 45) and wd.should_alert(1440 + 5, 45))
check("A5 age None 은 경보 없음", not wd.should_alert(None, 45))
check("A6 실행 주기를 바꾸면 구간 폭도 따라간다",
      wd.should_alert(59, 45, interval_min=15) and not wd.should_alert(60, 45, interval_min=15))

# 30분마다 도는 감시견이 어느 시점(위상)에 걸리든: 6시간 안에 정확히 1번, 24시간에 1+4번
_counts_6h, _counts_24h = set(), set()
for phase in range(0, 30):                       # 정지 후 첫 실행까지의 분
    ages = [phase + 30 * k for k in range(0, 49)]           # 0 ~ 24시간 29분
    _counts_6h.add(sum(wd.should_alert(a, 45) for a in ages if a < 360))
    _counts_24h.add(sum(wd.should_alert(a, 45) for a in ages if a < 1440 + 30))
check("A7 어느 위상이든 첫 6시간에 경보 정확히 1번", _counts_6h == {1})
check("A8 24시간 정지면 1번 + 6시간마다 4번 = 5번", _counts_24h == {5})

# ── B. 마지막 회차 시각 읽기 ────────────────────────────────────────────────
check("B1 하트비트 없는 새 DB → None", wd.read_meta_last_cycle(TEST_DB) is None)
with db.connect(TEST_DB) as c:
    db.set_meta(c, "last_check_at", str(NOW - 9000))
check("B2 last_cycle_at 없으면 last_check_at 폴백(회차 공백 경보와 같은 폴백)",
      wd.read_meta_last_cycle(TEST_DB) == NOW - 9000)
with db.connect(TEST_DB) as c:
    db.set_meta(c, "last_cycle_at", str(NOW - 600))
check("B3 두 키 중 최신", wd.read_meta_last_cycle(TEST_DB) == NOW - 600)
with db.connect(TEST_DB) as c:
    db.set_meta(c, "last_cycle_at", "깨진값")
check("B4 손상값은 무시하고 나머지 키 사용", wd.read_meta_last_cycle(TEST_DB) == NOW - 9000)
_none = str(ROOT / "cache" / "_test_watchdog_none.db")
check("B5 없는 DB → None, 파일을 새로 만들지 않음(mode=ro)",
      wd.read_meta_last_cycle(_none) is None and not os.path.exists(_none))
check("B6 meta·git 중 최신", wd.last_cycle_ts(NOW - 600, NOW - 300, NOW) == NOW - 300
      and wd.last_cycle_ts(NOW - 600, None, NOW) == NOW - 600)
check("B7 미래 시각은 버린다", wd.last_cycle_ts(NOW + 3600, NOW - 300, NOW) == NOW - 300)
check("B8 둘 다 없으면 None", wd.last_cycle_ts(None, None, NOW) is None)

# ── C. git 마지막 data 커밋 + 얕은 클론 경계 방어 ────────────────────────────
td = tempfile.mkdtemp()
try:
    origin = os.path.join(td, "origin")
    os.makedirs(os.path.join(origin, "data"))

    def _git(repo, *args, env_extra=None):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", **(env_extra or {}))
        return subprocess.run(["git", "-C", repo, "-c", "commit.gpgsign=false", *args],
                              capture_output=True, text=True, env=env)

    def _commit(repo, rel, text, ts):
        Path(repo, rel).write_text(text, encoding="utf-8")
        _git(repo, "add", "--", rel)
        d = f"{int(ts)} +0000"
        return _git(repo, "commit", "-q", "-m", f"c {rel}",
                    env_extra={"GIT_AUTHOR_DATE": d, "GIT_COMMITTER_DATE": d})

    _git(td, "init", "-q", origin)
    _commit(origin, "data/levels.db", "v1", NOW - 7200)        # data 커밋 (2시간 전)
    _commit(origin, "code.py", "a", NOW - 600)                 # 코드 커밋 2건 (최근)
    _commit(origin, "code.py", "b", NOW - 300)
    check("C1 전체 이력: data 를 건드린 마지막 커밋 시각(코드 커밋은 무시)",
          wd.git_last_data_commit(origin) == NOW - 7200)
    check("C2 git 저장소가 아니면 None", wd.git_last_data_commit(os.path.join(td, "nope")) is None)

    url = Path(origin).resolve().as_uri()
    sh1 = os.path.join(td, "shallow1")
    subprocess.run(["git", "clone", "-q", "--depth", "1", url, sh1], capture_output=True, text=True)
    check("C3 깊이 1 클론: HEAD(코드 커밋)가 data 커밋처럼 보이는 경계 → 신뢰하지 않고 None",
          os.path.isdir(sh1) and wd.git_last_data_commit(sh1) is None)
    _commit(origin, "data/levels.db", "v2", NOW - 120)
    _commit(origin, "code.py", "c", NOW - 60)
    sh2 = os.path.join(td, "shallow2")
    subprocess.run(["git", "clone", "-q", "--depth", "2", url, sh2], capture_output=True, text=True)
    check("C4 data 커밋이 바로 경계 커밋이면(그 앞이 잘려 확인 불가) None",
          os.path.isdir(sh2) and wd.git_last_data_commit(sh2) is None)
    sh3 = os.path.join(td, "shallow3")
    subprocess.run(["git", "clone", "-q", "--depth", "3", url, sh3], capture_output=True, text=True)
    check("C5 얕은 클론이라도 경계 안쪽의 data 커밋은 그대로 읽는다",
          os.path.isdir(sh3) and wd.git_last_data_commit(sh3) == NOW - 120)
finally:
    shutil.rmtree(td, ignore_errors=True)

# ── D. main: 판정·발송(가짜 send) ───────────────────────────────────────────
_sent = []
_real_send, _real_git = telegram.send, wd.git_last_data_commit
telegram.send = lambda text, *a, **k: (_sent.append(text) or 1)
wd.git_last_data_commit = lambda repo, rel_path="data/levels.db": None
settings.SETTINGS["watchdog_stale_min"] = 45


def run_main(age_min, *extra):
    with db.connect(TEST_DB) as c:
        db.set_meta(c, "last_cycle_at", str(NOW - age_min * 60))
        db.set_meta(c, "last_check_at", str(NOW - age_min * 60))
    del _sent[:]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = wd.main(["--db", TEST_DB, "--now", str(NOW), *extra])
    return rc, buf.getvalue()


try:
    rc, out = run_main(10)
    check("D1 10분 전 회차 → 정상, 발송 없음", rc == 0 and not _sent and "정상" in out)
    rc, out = run_main(50)
    check("D2 50분 전 → 경보 1건", rc == 0 and len(_sent) == 1)
    check("D3 문구: 몇 분 전 + 'GitHub Actions 확인 필요', 4줄 이내",
          "50분 전" in _sent[0] and "GitHub Actions 확인 필요" in _sent[0]
          and len(_sent[0].splitlines()) <= 4)
    rc, out = run_main(120)
    check("D4 120분 전(억제 구간) → 발송 없음, Actions 경고 줄은 남김",
          rc == 0 and not _sent and "::warning::" in out and "억제" in out)
    rc, out = run_main(365)
    check("D5 6시간 배수 구간 → 재경보, 시간 단위 표기", rc == 0 and len(_sent) == 1
          and "6.1시간 전" in _sent[0])
    rc, out = run_main(50, "--dry-run")
    check("D6 --dry-run 은 발송하지 않는다", rc == 0 and not _sent and "[dry-run]" in out)

    # git 쪽이 더 최신이면 그 시각을 쓴다(둘 중 최신)
    wd.git_last_data_commit = lambda repo, rel_path="data/levels.db": NOW - 5 * 60
    rc, out = run_main(50)
    check("D7 meta 50분·git 5분 → 최신(5분) 기준이라 정상", rc == 0 and not _sent)
    wd.git_last_data_commit = lambda repo, rel_path="data/levels.db": None

    # 판단 근거 없음 → 대표에게 오경보하지 않고 잡만 실패
    del _sent[:]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = wd.main(["--db", _none, "--now", str(NOW)])
    check("D8 DB·git 모두 없음 → exit 1 + ::error, 텔레그램 발송 없음",
          rc == 1 and not _sent and "::error::" in buf.getvalue())

    telegram.send = lambda text, *a, **k: None          # 발송 실패
    rc, out = run_main(50)
    check("D9 발송 실패 → exit 1 (잡 실패로 드러남)", rc == 1 and "::error::" in out)
finally:
    telegram.send, wd.git_last_data_commit = _real_send, _real_git

_mtime = os.path.getmtime(TEST_DB)
wd.read_meta_last_cycle(TEST_DB)
check("D10 읽기 전용 — 조회가 DB 파일을 바꾸지 않는다", os.path.getmtime(TEST_DB) == _mtime)

# ── E. 워크플로 파일 ────────────────────────────────────────────────────────
wf = (ROOT / ".github" / "workflows" / "watchdog.yml").read_text(encoding="utf-8")
pc = (ROOT / ".github" / "workflows" / "price-check.yml").read_text(encoding="utf-8")
_uses = lambda text: sorted(set(re.findall(r"uses:\s*(actions/(?:checkout|setup-python)@\S+)", text)))  # noqa: E731
check("E1 checkout/setup-python 버전 표기가 price-check.yml 과 같다", _uses(wf) == _uses(pc) and _uses(wf))
check("E2 권한은 contents: read 뿐", re.search(r"^permissions:\n  contents: read\n\n", wf, re.M) is not None)
check("E3 data/ 를 커밋·push 하지 않는다",
      "git add" not in wf and "git push" not in wf and "git commit" not in wf)
check("E4 회차와 다른 concurrency 그룹", re.search(r"^  group: watchdog$", wf, re.M) is not None
      and "db-writer" not in re.sub(r"#.*", "", wf))
check("E5 30분 주기 schedule + 수동 실행", 'cron: "7,37 * * * *"' in wf and "workflow_dispatch:" in wf)
check("E6 텔레그램 시크릿을 price-check.yml 과 같은 방식으로 넘긴다",
      all(line in wf and line in pc for line in (
          "TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}",
          "TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}")))
check("E7 얕은 경계 방어를 위해 이력을 1보다 깊게 가져온다",
      (re.search(r"fetch-depth:\s*(\d+)", wf) or [None, "1"])[1] not in ("1",))

# ── F. 작성자 통계 수신 실패 기록 ───────────────────────────────────────────
_saved_tok = os.environ.get("WATCHER_GITHUB_TOKEN")
settings.SETTINGS["watcher_stats_fail_alert_streak"] = 3


def health(authors, now):
    buf = io.StringIO()
    with db.connect(TEST_DB) as c, contextlib.redirect_stdout(buf):
        r = watcher_stats.record_fetch_health(c, authors, now=now)
    return r, buf.getvalue()


def meta(key):
    with db.connect(TEST_DB) as c:
        return db.get_meta(c, key)


try:
    os.environ.pop("WATCHER_GITHUB_TOKEN", None)
    r, out = health({}, NOW)
    check("F1 토큰 미설정 → 'disabled', 실패로 세지 않고 meta 도 안 만든다",
          r["status"] == "disabled" and meta("watcher_stats_fail_streak") is None and not out)

    os.environ["WATCHER_GITHUB_TOKEN"] = "test-token-not-real"
    r, out = health({"kim": {"followers": 10}}, NOW)
    check("F2 성공 → 연속 실패 0 + 마지막 성공 시각 기록",
          r["status"] == "ok" and meta("watcher_stats_fail_streak") == "0"
          and float(meta("watcher_stats_last_ok_at")) == NOW)
    r1, o1 = health({}, NOW + 4 * 3600)
    r2, o2 = health({}, NOW + 8 * 3600)
    check("F3 빈 결과 → 연속 실패 1, 2 — 임계 전에는 경고 없음",
          (r1["streak"], r2["streak"]) == (1, 2) and not r1["alerted"] and not r2["alerted"]
          and "::warning::" not in o1 + o2)
    r3, o3 = health({}, NOW + 12 * 3600)
    check("F4 임계(3) 도달 회차에 경고 1번 — Actions 경고 줄 + 마지막 성공 경과",
          r3["streak"] == 3 and r3["alerted"] and o3.count("::warning::") == 1
          and "3회 연속" in o3 and "12시간 전" in o3)
    r4, o4 = health({}, NOW + 16 * 3600)
    check("F5 임계를 넘긴 뒤에는 횟수만 늘고 다시 경고하지 않는다",
          r4["streak"] == 4 and not r4["alerted"] and "::warning::" not in o4)
    check("F6 실패해도 마지막 성공 시각은 그대로", float(meta("watcher_stats_last_ok_at")) == NOW)
    r, out = health({"kim": {}}, NOW + 20 * 3600)
    check("F7 복구 → 0 으로 되돌림, 성공 시각 갱신",
          meta("watcher_stats_fail_streak") == "0"
          and float(meta("watcher_stats_last_ok_at")) == NOW + 20 * 3600)
    for k in range(3):
        r, out = health({}, NOW + (24 + 4 * k) * 3600)
    check("F8 복구 뒤 새 장애는 다시 임계에서 경고", r["alerted"] and "::warning::" in out)
    with db.connect(TEST_DB) as c:
        db.set_meta(c, "watcher_stats_fail_streak", "깨진값")
    r, out = health({}, NOW + 40 * 3600)
    check("F9 손상된 횟수 값은 1 부터 다시 센다", r["streak"] == 1)
finally:
    if _saved_tok is None:
        os.environ.pop("WATCHER_GITHUB_TOKEN", None)
    else:
        os.environ["WATCHER_GITHUB_TOKEN"] = _saved_tok

_rc = (ROOT / "scripts" / "run_collect.py").read_text(encoding="utf-8")
check("F10 run_collect 가 수집 회차마다 기록을 호출한다",
      "watcher_stats.record_fetch_health(conn, author_stats)" in _rc)

for suffix in ("", "-wal", "-shm"):
    if os.path.exists(TEST_DB + suffix):
        os.remove(TEST_DB + suffix)

print(f"\n{'전부 통과' if ok else '실패 있음'} ({n_checks}건)")
sys.exit(0 if ok else 1)
