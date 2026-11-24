"""
cms_check_result.csv에서 OK인 공지 게시판을 sites 테이블에 등록

제외하는 게시판
  - 결과가 OK가 아닌 게시판 (BLOCKED, ERROR, NO_BOARD, NO_NOTICES)
  - 홈 화면(index.do), 갤러리·사진·자료실·서식·FAQ·Q&A·자유게시판 등 공지가 아닌 게시판
  - 주소 경로가 같은 게시판 (도메인만 다른 같은 게시판은 하나만 등록)

실행 (crawler.py와 같은 폴더)
  import register_cms, crawler
  register_cms.register_all()                         # 등록
  crawler.crawl_all(register_cms.site_ids("단과대학"))  # 분류별로 수집
"""

import csv
import re
from urllib.parse import urlparse

import crawler

RESULT_CSV = crawler.BASE_DIR / "cms_check_result.csv"

EXCLUDE = re.compile(
    r"(index|photo|gallery|data|reference|forms?|docs|archive|free|alumn|exhibition|test|faq|qna|promotion)",
    re.I,
)

LABELS = [  # 게시판 파일 이름 → 화면에 붙일 이름
    (r"scho", "장학"),
    (r"job|employ|recruit|career", "취업"),
    (r"grad", "대학원 공지"),
    (r"under|bachelor|undergrad", "학부 공지"),
    (r"event|contest|seminar", "행사"),
    (r"news", "소식"),
    (r"lecture|edu", "교육 공지"),
]


def board_label(stem):
    for pattern, label in LABELS:
        if re.search(pattern, stem, re.I):
            return label
    return "공지사항"


def make_site_id(path, used):
    parts = [p for p in path.strip("/").replace(".do", "").split("/") if p]
    base = re.sub(r"[^0-9a-zA-Z_]", "_", "_".join(parts)).lower()[:60] or "site"
    sid, n = base, 2
    while sid in used:
        sid, n = f"{base}_{n}", n + 1
    used.add(sid)
    return sid


def build_boards(result_csv=RESULT_CSV):
    with open(result_csv, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    boards, seen_paths, used_ids = [], set(), set()
    for r in rows:
        if r["result"] != "OK" or not r["notice_url"]:
            continue
        path = urlparse(r["notice_url"]).path
        stem = path.rsplit("/", 1)[-1].replace(".do", "")
        if EXCLUDE.search(stem) or path in seen_paths:
            continue
        seen_paths.add(path)
        boards.append({
            "site_id": make_site_id(path, used_ids),
            "name": f"{r['name']} {board_label(stem)}",
            "category": r["category"],
            "list_url": r["notice_url"].split("?")[0],
        })
    return boards


def register_all(result_csv=RESULT_CSV, db_path=None):
    boards = build_boards(result_csv)
    with crawler.get_conn(db_path) as conn:
        existing_paths = {urlparse(u).path for (u,) in conn.execute("SELECT list_url FROM sites")}
        existing_ids = {s for (s,) in conn.execute("SELECT site_id FROM sites")}
        new = [b for b in boards
               if urlparse(b["list_url"]).path not in existing_paths and b["site_id"] not in existing_ids]
        conn.executemany(
            """INSERT INTO sites (site_id, name, category, list_url, site_type, robots_checked)
               VALUES (?, ?, ?, ?, 'cms', ?) ON CONFLICT DO NOTHING""",
            [(b["site_id"], b["name"], b["category"], b["list_url"], True) for b in new],
        )
        total = conn.execute("SELECT COUNT(*) FROM sites").fetchone()[0]
        by_cat = conn.execute(
            "SELECT category, COUNT(*) FROM sites GROUP BY category ORDER BY COUNT(*) DESC"
        ).fetchall()
    print(f"OK 게시판 {len(boards)}개 중 {len(new)}개를 새로 등록했습니다. (전체 {total}개)")
    for cat, n in by_cat:
        print(f"  {cat}: {n}개")
    return new


def site_ids(*categories, db_path=None):
    """분류에 속한 사이트 ID 목록. crawler.crawl_all()에 넘겨 분류별로 수집할 때 사용"""
    marks = ",".join("?" * len(categories))
    with crawler.get_conn(db_path) as conn:
        return [s for (s,) in conn.execute(
            f"SELECT site_id FROM sites WHERE is_active AND category IN ({marks})", categories)]
