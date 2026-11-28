"""
notice.db(SQLite)의 데이터를 Supabase(PostgreSQL)로 옮기는 스크립트

준비
  1. Supabase SQL Editor에서 schema_pg.sql을 먼저 실행 (테이블 만들기)
  2. pip install "psycopg[binary]"
  3. 같은 폴더에 .env 파일을 만들고 한 줄 입력 (따옴표 없이)
       DATABASE_URL=postgresql://postgres.xxxx:비밀번호@aws-...pooler.supabase.com:5432/postgres
     → Supabase 대시보드 상단의 [Connect] → "Session pooler" 주소를 복사해서
       [YOUR-PASSWORD] 부분을 프로젝트 DB 비밀번호로 바꿔 넣는다.

실행 (crawler.py와 같은 폴더)
  import migrate_to_supabase
  migrate_to_supabase.migrate()

여러 번 실행해도 안전하다. 이미 옮긴 행은 건너뛴다.
"""

import os
import sqlite3
from pathlib import Path

import psycopg

BASE_DIR = Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd()
SQLITE_PATH = BASE_DIR / "notice.db"
ENV_PATH = BASE_DIR / ".env"

# 학부생과 관련이 적어 '가끔 수집(priority=2)'으로 둘 분류
LOW_PRIORITY_CATEGORIES = {"대학원", "연구소", "연구실", "실험실"}


def load_database_url():
    url = os.environ.get("DATABASE_URL")
    if not url and ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DATABASE_URL="):
                url = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not url:
        raise RuntimeError(".env 파일에 DATABASE_URL이 없습니다. 파일 위쪽 설명을 참고하세요.")
    return url


def kst(ts):
    """SQLite의 '2026-11-18T16:11:48'(한국 시간) → '2026-11-18T16:11:48+09:00'"""
    if not ts:
        return None
    return ts if ("+" in ts[10:] or ts.endswith("Z")) else ts + "+09:00"


def migrate(sqlite_path=SQLITE_PATH, database_url=None):
    src = sqlite3.connect(sqlite_path)
    src.row_factory = sqlite3.Row
    rows = lambda sql: [dict(r) for r in src.execute(sql)]

    users = rows("SELECT * FROM users")
    sites = rows("SELECT * FROM sites")
    notices = rows("SELECT * FROM notices")
    attachments = rows("SELECT * FROM attachments")
    logs = rows("SELECT * FROM crawl_logs")
    user_sites = rows("SELECT * FROM user_sites")
    src.close()

    with psycopg.connect(database_url or load_database_url()) as pg, pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO users (user_id, created_at) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            [(u["user_id"], kst(u["created_at"])) for u in users],
        )
        cur.executemany(
            """INSERT INTO sites (site_id, name, category, list_url, site_type, is_active,
                                  robots_checked, priority, last_crawled_at, created_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
            [(s["site_id"], s["name"], s["category"], s["list_url"], s["site_type"],
              bool(s["is_active"]), bool(s["robots_checked"]),
              2 if s["category"] in LOW_PRIORITY_CATEGORIES else 1,
              kst(s["last_crawled_at"]), kst(s["created_at"])) for s in sites],
        )
        cur.executemany(
            """INSERT INTO notices (notice_id, site_id, article_no, title, body, url, posted_at,
                                    author, is_pinned, has_attachment, content_hash,
                                    collected_at, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
            [(n["notice_id"], n["site_id"], n["article_no"], n["title"], n["body"], n["url"],
              n["posted_at"], n["author"], bool(n["is_pinned"]), bool(n["has_attachment"]),
              n["content_hash"], kst(n["collected_at"]), kst(n["updated_at"])) for n in notices],
        )
        cur.executemany(
            """INSERT INTO attachments (attachment_id, notice_id, file_name, file_url)
               VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
            [(a["attachment_id"], a["notice_id"], a["file_name"], a["file_url"]) for a in attachments],
        )
        cur.executemany(
            """INSERT INTO crawl_logs (log_id, site_id, started_at, finished_at, status,
                                       new_count, updated_count, error_message)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
            [(l["log_id"], l["site_id"], kst(l["started_at"]), kst(l["finished_at"]), l["status"],
              l["new_count"], l["updated_count"], l["error_message"]) for l in logs],
        )
        cur.executemany(
            "INSERT INTO user_sites (user_id, site_id, selected_at) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            [(u["user_id"], u["site_id"], kst(u["selected_at"])) for u in user_sites],
        )

        # 번호를 직접 넣었으므로, 다음 자동 번호가 그 뒤부터 이어지도록 맞춘다
        for table, col in [("users", "user_id"), ("notices", "notice_id"),
                           ("attachments", "attachment_id"), ("crawl_logs", "log_id")]:
            cur.execute(
                f"SELECT setval(pg_get_serial_sequence('public.{table}', '{col}'), "
                f"COALESCE((SELECT MAX({col}) FROM public.{table}), 0) + 1, false)"
            )

        print("이전 결과 (SQLite → Supabase)")
        for table, n in [("users", len(users)), ("sites", len(sites)), ("notices", len(notices)),
                         ("attachments", len(attachments)), ("crawl_logs", len(logs)),
                         ("user_sites", len(user_sites))]:
            cur.execute(f"SELECT COUNT(*) FROM public.{table}")
            total = cur.fetchone()[0]
            mark = "OK" if total >= n else "확인 필요"
            print(f"  {table:<12} SQLite {n:>5}건 → Supabase {total:>5}건  {mark}")


if __name__ == "__main__":
    migrate()
