"""
A(데이터 관리) 기능 테스트 - 발표·보고서용 결과 기록

실행 (crawler.py와 같은 폴더, .env가 있으면 Supabase 기준으로 검사)
  python test_crawler.py

검사 항목
  T1 새 공지 감지     같은 게시판을 연속 두 번 수집하면 두 번째는 신규 0건
  T2 robots.txt 준수  백마광장·첨부파일 경로는 수집 거부, 일반 공지는 허용
  T3 오류 처리       실패하는 게시판이 섞여 있어도 나머지는 수집되고, 실패가 기록됨
  T4 데이터 품질      빈 본문·짧은 본문·미래 날짜·중복 저장·첨부 불일치·여러 게시판 중복 공지
  T5 수집 성능       가장 최근 전체 수집의 소요 시간·성공률 (crawl_logs 기준)
  T6 대상 제외       수집을 끈 게시판이 최근 전체 수집에 포함되지 않았는지

결과는 화면과 같은 폴더의 test_result.txt에 함께 기록된다.
T1·T3은 실제 학교 사이트에 접속하므로 1분 정도 걸린다.
"""

import io
import sys
from contextlib import redirect_stdout
from datetime import datetime, timedelta

import crawler

# T1·T3에 쓸 게시판 (정상 게시판 3개 + 목록 구조가 달라 실패하는 게시판 1개)
OK_SITES = ["gymn_notice", "pharm_community_notice", "cem_community_notice"]
FAIL_SITE = "asia_notice_notice"

RUN_GAP = timedelta(minutes=10)   # 수집 기록 사이가 이만큼 벌어지면 다른 실행으로 봄
MIN_FULL_RUN = 100                # 이 이상 게시판을 처리한 실행을 '전체 수집'으로 봄

results = []   # (번호, 이름, 통과 여부, 설명)
TEST_START = datetime.now(crawler.KST)   # 이 시각 이후 기록은 테스트(T1·T3)가 만든 것이므로 T5·T6에서 제외
lines = []     # test_result.txt에 쓸 내용


def say(text=""):
    print(text)
    lines.append(text)


def record(no, name, passed, detail):
    results.append((no, name, passed, detail))
    mark = "통과" if passed is True else ("확인 필요" if passed is None else "실패")
    say(f"  → [{mark}] {detail}")


def quiet(func, *args, **kwargs):
    """crawler의 진행 메시지를 숨기고 실행 (결과만 돌려받음)"""
    buf = io.StringIO()
    with redirect_stdout(buf):
        value = func(*args, **kwargs)
    return value, buf.getvalue()


def as_dt(value):
    if value is None or isinstance(value, datetime):
        return value
    dt = datetime.fromisoformat(str(value))
    return dt if dt.tzinfo else dt.replace(tzinfo=crawler.KST)


def one(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()[0]


# ──────────────────────────────────────────────
def t1_t3_crawl():
    say("\n[T1] 새 공지 감지 (같은 게시판 연속 두 번 수집)")
    say("[T3] 오류 처리 (실패하는 게시판을 섞어서 수집)")
    targets = [FAIL_SITE] + OK_SITES
    first, _ = quiet(crawler.crawl_all, targets)
    second, _ = quiet(crawler.crawl_all, targets)

    by_id = lambda rs: {r["site_id"]: r for r in rs}
    f, s = by_id(first), by_id(second)
    ok_first = [x for x in OK_SITES if f.get(x, {}).get("status") == "success"]
    ok_second = [x for x in OK_SITES if s.get(x, {}).get("status") == "success"]
    new1 = sum(f[x]["new_count"] for x in ok_first)
    new2 = sum(s[x]["new_count"] for x in ok_second)

    say(f"  1회차: 정상 게시판 {len(ok_first)}/{len(OK_SITES)}개 성공, 신규 {new1}건")
    say(f"  2회차: 정상 게시판 {len(ok_second)}/{len(OK_SITES)}개 성공, 신규 {new2}건")
    if not ok_second:
        record("T1", "새 공지 감지", None, "학교 사이트 접속 실패로 판단 불가 (국내 네트워크에서 다시 실행)")
    else:
        record("T1", "새 공지 감지", new2 == 0,
               "두 번째 수집에서 신규 0건 → 이미 저장한 공지를 다시 저장하지 않음" if new2 == 0
               else f"두 번째 수집에서 신규 {new2}건 (그 사이 새 공지가 올라왔을 수 있음, 다시 실행해 확인)")

    fail = f.get(FAIL_SITE, {})
    with crawler.get_conn() as conn:
        logged = one(conn, "SELECT COUNT(*) FROM crawl_logs WHERE site_id = ? AND status = 'fail' "
                           "AND error_message IS NOT NULL", (FAIL_SITE,))
    passed = fail.get("status") == "fail" and len(ok_first) == len(OK_SITES) and logged > 0
    if not ok_first:
        passed = None   # 학교 사이트 접속 자체가 안 되는 환경
    record("T3", "오류 처리", passed,
           f"'{FAIL_SITE}' 실패({(fail.get('error_message') or '')[:40]}…)에도 "
           f"나머지 {len(ok_first)}/{len(OK_SITES)}개 수집 성공, 실패 기록 {logged}건 저장")


def t2_robots():
    say("\n[T2] robots.txt 준수")
    cases = [
        ("백마광장 공지", "https://plus.cnu.ac.kr/_prog/_board/?code=sub07_0701&site_dvs_cd=kr&menu_dvs_cd=0701", False),
        ("첨부파일 경로", "https://gymn.cnu.ac.kr/_attach/file/sample.pdf", False),
        ("학과 공지 목록", "https://gymn.cnu.ac.kr/gymn/commu/notice.do", True),
        ("학과 공지 상세", "https://gymn.cnu.ac.kr/gymn/commu/notice.do?mode=view&articleNo=143", True),
    ]
    all_ok = True
    for name, url, expected in cases:
        try:
            allowed = crawler.robots_allowed(url)
        except Exception as e:
            say(f"  {name}: 확인 실패 ({type(e).__name__})")
            all_ok = None if all_ok else all_ok
            continue
        ok = allowed == expected
        all_ok = all_ok and ok
        say(f"  {name}: {'허용' if allowed else '거부'} (기대: {'허용' if expected else '거부'}) {'OK' if ok else 'X'}")
    record("T2", "robots.txt 준수", all_ok,
           "금지 경로(백마광장·첨부파일)는 거부, 공지 목록·상세는 허용" if all_ok
           else "일부 결과가 기대와 다름 (위 표 확인)")


def t4_quality(conn, pg):
    say("\n[T4] 데이터 품질 (수집 중인 게시판의 공지 기준)")
    act = "site_id IN (SELECT site_id FROM sites WHERE is_active)"
    today = "current_date" if pg else "date('now', '+9 hours')"
    total = one(conn, f"SELECT COUNT(*) FROM notices WHERE {act}")
    empty = one(conn, f"SELECT COUNT(*) FROM notices WHERE {act} AND (body IS NULL OR body = '')")
    short = one(conn, f"SELECT COUNT(*) FROM notices WHERE {act} AND length(body) BETWEEN 1 AND 19")
    future = one(conn, f"SELECT COUNT(*) FROM notices WHERE {act} AND posted_at > {today}")
    dup = one(conn, "SELECT COUNT(*) FROM (SELECT site_id, article_no FROM notices "
                    "GROUP BY site_id, article_no HAVING COUNT(*) > 1) t")
    att_bad = one(conn, f"SELECT COUNT(*) FROM notices n WHERE {act} AND n.has_attachment "
                        "AND NOT EXISTS (SELECT 1 FROM attachments a WHERE a.notice_id = n.notice_id)")
    same_title = one(conn, f"SELECT COUNT(*) FROM (SELECT title FROM notices WHERE {act} "
                           "GROUP BY title HAVING COUNT(DISTINCT site_id) > 1) t")
    same_title_rows = one(conn, f"SELECT COALESCE(SUM(c), 0) FROM (SELECT COUNT(*) AS c FROM notices WHERE {act} "
                                "GROUP BY title HAVING COUNT(DISTINCT site_id) > 1) t")
    pct = lambda n: f"{n / total * 100:.1f}%" if total else "-"

    say(f"  공지 수                         {total:>6}건")
    say(f"  본문이 빈 공지                   {empty:>6}건 ({pct(empty)})")
    say(f"  본문 20자 미만 (이미지 공지 등)   {short:>6}건 ({pct(short)})")
    say(f"  게시일이 미래인 공지              {future:>6}건")
    say(f"  같은 공지 중복 저장               {dup:>6}건")
    say(f"  첨부 표시와 실제 첨부 불일치       {att_bad:>6}건")
    say(f"  여러 게시판에 같은 제목으로 올라온 공지  {same_title}종류 ({same_title_rows}건)")
    passed = dup == 0 and future == 0 and att_bad == 0
    record("T4", "데이터 품질", passed,
           f"중복 저장 {dup}건·미래 날짜 {future}건·첨부 불일치 {att_bad}건, "
           f"빈 본문 {pct(empty)}, 여러 게시판 동일 제목 {same_title}종류(B와 중복 묶기 협의 필요)")


def latest_full_run(conn):
    """가장 최근 '전체 수집' 한 번의 기록.
    전체 수집은 게시판을 site_id 가나다(알파벳)순으로 한 번씩 처리하므로,
    순서가 뒤로 돌아가거나 시간 간격이 크게 벌어지는 곳을 실행의 경계로 본다.
    (테스트·수동 수집처럼 몇 개만 돌린 기록은 짧은 조각이 되어 자연히 제외됨)"""
    rows = [r for r in conn.execute(
        "SELECT site_id, status, started_at, finished_at FROM crawl_logs ORDER BY started_at DESC LIMIT 3000"
    ).fetchall() if as_dt(r["started_at"]) < TEST_START]
    rows.reverse()   # 오래된 것부터
    # DB가 정렬하는 순서 그대로의 순위 (crawl_all이 ORDER BY site_id로 처리하므로)
    rank = {sid: i for i, (sid,) in enumerate(
        conn.execute("SELECT site_id FROM sites ORDER BY site_id").fetchall())}
    runs, cur = [], []
    for r in rows:
        if cur and (rank.get(r["site_id"], -1) <= rank.get(cur[-1]["site_id"], -1)
                    or as_dt(r["started_at"]) - as_dt(cur[-1]["started_at"]) > RUN_GAP):
            runs.append(cur)
            cur = []
        cur.append(r)
    if cur:
        runs.append(cur)
    for run in reversed(runs):   # 최신 실행부터
        if len(run) >= MIN_FULL_RUN:
            return run
    return None


def t5_t6_run(conn):
    say("\n[T5] 수집 성능 (가장 최근 전체 수집)")
    run = latest_full_run(conn)
    active = {r[0] for r in conn.execute("SELECT site_id FROM sites WHERE is_active").fetchall()}
    inactive = one(conn, "SELECT COUNT(*) FROM sites WHERE NOT is_active")
    if not run:
        record("T5", "수집 성능", None, "전체 수집 기록이 없음 → run_crawler.bat을 한 번 실행한 뒤 다시 검사")
        record("T6", "대상 제외", None, "전체 수집 기록이 없어 판단 불가")
        return
    start = min(as_dt(r["started_at"]) for r in run)
    end = max(as_dt(r["finished_at"] or r["started_at"]) for r in run)
    sites = {r["site_id"] for r in run}
    ok = len({r["site_id"] for r in run if r["status"] == "success"})
    minutes = (end - start).total_seconds() / 60
    say(f"  실행 시각  {start.astimezone(crawler.KST):%Y-%m-%d %H:%M} ~ {end.astimezone(crawler.KST):%H:%M}")
    say(f"  처리 게시판 {len(sites)}개, 성공 {ok}개 ({ok / len(sites) * 100:.1f}%), 소요 {minutes:.1f}분 "
        f"(게시판당 평균 {minutes * 60 / len(sites):.1f}초)")
    record("T5", "수집 성능", ok / len(sites) >= 0.95,
           f"{len(sites)}개 중 {ok}개 성공({ok / len(sites) * 100:.1f}%), {minutes:.1f}분 소요")

    say("\n[T6] 대상 제외 (수집을 끈 게시판)")
    leaked = sites - active
    say(f"  수집 중 게시판 {len(active)}개 / 수집 끈 게시판 {inactive}개")
    say(f"  최근 전체 수집에 포함된 '끈 게시판' {len(leaked)}개")
    record("T6", "대상 제외", not leaked,
           f"끈 게시판 {inactive}개는 수집되지 않음" if not leaked
           else f"끈 게시판 {len(leaked)}개가 수집됨 (축소 SQL 실행 전 기록일 수 있음): {sorted(leaked)[:3]}")


def summary_numbers(conn):
    say("\n[발표용 수치]")
    q = lambda sql: one(conn, sql)
    act = "site_id IN (SELECT site_id FROM sites WHERE is_active)"
    say(f"  등록 게시판 {q('SELECT COUNT(*) FROM sites')}개 → 수집 대상 {q('SELECT COUNT(*) FROM sites WHERE is_active')}개")
    say(f"  누적 공지 {q('SELECT COUNT(*) FROM notices')}건 (수집 대상 게시판 {q(f'SELECT COUNT(*) FROM notices WHERE {act}')}건)")
    say(f"  첨부파일 링크 {q('SELECT COUNT(*) FROM attachments')}건, 수집 기록 {q('SELECT COUNT(*) FROM crawl_logs')}건")
    say("  분류별 수집 대상 게시판:")
    for cat, n in conn.execute("SELECT category, COUNT(*) FROM sites WHERE is_active "
                               "GROUP BY category ORDER BY COUNT(*) DESC").fetchall():
        say(f"    {cat}: {n}개")


def main():
    say(f"A(데이터 관리) 기능 테스트 - {datetime.now(crawler.KST):%Y-%m-%d %H:%M}")
    with crawler.get_conn() as conn:
        say(f"검사 대상 DB: {conn.where}")

    t1_t3_crawl()
    t2_robots()
    with crawler.get_conn() as conn:
        pg = conn.kind == "postgres"
        t4_quality(conn, pg)
        t5_t6_run(conn)
        summary_numbers(conn)

    say("\n" + "=" * 60)
    say("결과 요약")
    for no, name, passed, detail in sorted(results):
        mark = "통과" if passed is True else ("확인 필요" if passed is None else "실패")
        say(f"  {no} {name:<12} {mark}")
    passed = sum(1 for r in results if r[2] is True)
    say(f"  → {len(results)}개 중 {passed}개 통과")

    (crawler.BASE_DIR / "test_result.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n결과를 test_result.txt에 저장했습니다.")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
