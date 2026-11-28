"""
충남대 공지 크롤러 (A 담당: 크롤링 및 데이터 관리)

하는 일
  1. sites 테이블에 등록된 사이트의 공지 목록 첫 페이지를 읽는다.
  2. DB에 없는 공지(articleNo)만 상세 페이지에 들어가 본문·첨부를 수집한다.
  3. notices / attachments 테이블에 저장하고, crawl_logs에 결과를 남긴다.
  4. recheck_existing=True로 실행하면 이미 있는 공지도 다시 읽어 수정 여부를 확인한다.
     (요청이 많아지므로 하루 한 번 정도만 권장)

필요한 것
  pip install requests beautifulsoup4 "psycopg[binary]"
  저장 위치 (자동 선택)
    - 같은 폴더의 .env에 DATABASE_URL이 있으면 → Supabase(PostgreSQL)에 저장
    - 없으면 → notice.db(SQLite)에 저장 (schema.sql 필요)

실행
  python crawler.py            # 등록된 사이트 전체 수집
  python crawler.py gymn_notice  # 특정 사이트만
  python crawler.py --recheck    # 기존 공지 수정 여부까지 확인
  python crawler.py --priority 1 # '자주 수집' 사이트만
Jupyter에서는
  import crawler
  crawler.init_db()
  crawler.crawl_all()
"""

import hashlib
import json
import re
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import robotparser
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ──────────────────────────────────────────────
# 설정
# ──────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd()
DB_PATH = BASE_DIR / "notice.db"
SCHEMA_PATH = BASE_DIR / "schema.sql"
ENV_PATH = BASE_DIR / ".env"

USER_AGENT = "CNU-Notice-Bot/0.1 (student project)"
REQUEST_DELAY = 1.0      # 요청 사이 간격(초) - 서버 부담 줄이기
TIMEOUT = 10             # 요청 제한 시간(초)
KST = timezone(timedelta(hours=9))

# 상세 페이지에서 찾을 위치 (앞에서부터 차례로 시도)
# 실제 HTML을 확인한 뒤 맞는 class 이름을 맨 앞에 추가하면 더 정확해진다.
TITLE_SELECTORS = [".b-title-box .b-title", ".b-title-box", ".view-title", ".board-view-title"]
BODY_SELECTORS = [".b-content-box .fr-view", ".b-content-box", ".view-con", ".board-view-content", ".bbs_content"]
INFO_SELECTORS = [".b-etc-box", ".b-title-box", ".view-info", ".board-view-info"]

# 2026.11.05 / 2026-11-05 / 26.11.05 / 2025. 12. 22. 형태를 모두 인식
DATE_RE = re.compile(r"(?<!\d)(\d{4}|\d{2})\s*[.\-/]\s*(\d{1,2})\s*[.\-/]\s*(\d{1,2})(?!\d)")
BLOCK_TAGS = ["p", "div", "li", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol"]


# ──────────────────────────────────────────────
# 공통 도구
# ──────────────────────────────────────────────
def now_kst() -> str:
    """한국 시간 + 시간대 표시 (예: 2026-11-23T10:00:00+09:00)"""
    return datetime.now(KST).isoformat(timespec="seconds")


def today_kst() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")


def normalize_date(text: str):
    """'2026.11.05', '2026-11-5' → '2026-11-05'. 못 찾으면 None"""
    if not text:
        return None
    m = DATE_RE.search(text)
    if not m:
        return None
    y, mo, d = (int(x) for x in m.groups())
    if y < 100:
        y += 2000
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def html_to_text(el) -> str:
    """HTML 요소 → 읽기 좋은 텍스트.
    <br>과 문단·표 행에서만 줄을 바꾸고, 같은 줄 안의 글자는 이어 붙인다."""
    if el is None:
        return ""
    el = BeautifulSoup(str(el), "html.parser")  # 원본을 건드리지 않도록 복사
    for br in el.find_all("br"):
        br.replace_with("\n")
    # 표 칸 안의 문단·줄바꿈은 공백으로 펴서 한 칸 = 한 덩어리가 되게 한다
    for cell in el.find_all(["td", "th"]):
        for br in cell.find_all("br"):
            br.replace_with(" ")
        for tag in cell.find_all(BLOCK_TAGS):
            tag.append(" ")
        cell_text = re.sub(r"\s+", " ", cell.get_text("").replace("\xa0", " ")).strip()
        cell.clear()
        cell.append(cell_text + " | ")
    for tag in el.find_all(BLOCK_TAGS):
        tag.append("\n")
    text = el.get_text("").replace("\xa0", " ")
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"[ \t]+", " ", line).strip()
        line = re.sub(r"(\s*\|)+\s*$", "", line)  # 줄 끝의 빈 칸 구분선 제거
        if line:
            lines.append(line)
    return "\n".join(lines)


def clean_title(title: str) -> str:
    """앞의 [공지] 표시와 공백 제거"""
    title = re.sub(r"^\s*\[+\s*공지\s*\]+\s*", "", title or "")
    return re.sub(r"\s+", " ", title).strip()


def content_hash(title: str, body: str) -> str:
    return hashlib.sha256(f"{title}\n{body}".encode("utf-8")).hexdigest()


def article_no_from_href(href: str):
    m = re.search(r"articleNo=(\d+)", href or "")
    return m.group(1) if m else None


def make_view_url(list_url: str, article_no: str) -> str:
    """원문 링크를 articleNo만 남긴 형태로 통일"""
    base = list_url.split("?")[0]
    return f"{base}?mode=view&articleNo={article_no}"


# ──────────────────────────────────────────────
# 요청 (robots.txt 확인 + 간격 유지)
# ──────────────────────────────────────────────
_session = requests.Session()
_session.headers.update({"User-Agent": USER_AGENT})
_robots_cache = {}
_last_request_at = 0.0


def robots_allowed(url: str) -> bool:
    parts = urlparse(url)
    root = f"{parts.scheme}://{parts.netloc}"
    if root not in _robots_cache:
        # requests로 읽어서 제한 시간(TIMEOUT)을 건다. (기본 robotparser는 시간 제한이 없어 오래 멈출 수 있음)
        res = _session.get(root + "/robots.txt", timeout=TIMEOUT)   # 접속 실패 시 예외 → 이 사이트는 이번에 건너뜀
        rp = robotparser.RobotFileParser()
        if res.status_code == 200:
            rp.parse(res.text.splitlines())
        elif res.status_code in (401, 403):
            rp.disallow_all = True      # robots.txt 접근 거부 → 수집 금지로 처리
        else:
            rp.allow_all = True         # robots.txt 없음(404 등) → 허용
        _robots_cache[root] = rp
    return _robots_cache[root].can_fetch(USER_AGENT, url)


class LoginRequired(Exception):
    """로그인해야 볼 수 있는 글 (학교 사이트가 로그인 화면으로 보냄)"""


def fetch(url: str) -> str:
    global _last_request_at
    if not robots_allowed(url):
        raise PermissionError(f"robots.txt에서 금지된 주소입니다: {url}")
    wait = REQUEST_DELAY - (time.time() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    res = _session.get(url, timeout=TIMEOUT)
    _last_request_at = time.time()
    if "/login" in urlparse(res.url).path:
        raise LoginRequired(url)
    res.raise_for_status()
    if not res.encoding or res.encoding.lower() == "iso-8859-1":
        res.encoding = res.apparent_encoding
    return res.text


# ──────────────────────────────────────────────
# HTML 분석 (CMS형 사이트)
# ──────────────────────────────────────────────
def parse_list(html: str, list_url: str):
    """목록 페이지 → [{article_no, title, url, is_pinned, posted_at}]"""
    soup = BeautifulSoup(html, "html.parser")
    items = {}
    for a in soup.select('a[href*="mode=view"]'):
        no = article_no_from_href(a.get("href"))
        if not no:
            continue
        raw_title = a.get_text(" ", strip=True)
        row = a.find_parent("tr") or a.find_parent("li") or a.parent
        row_text = row.get_text(" ", strip=True) if row else ""
        date_cell = row.select_one('[class*="date"]') if row else None
        row_class = " ".join(row.get("class", [])) if row else ""

        is_pinned = bool(
            re.match(r"^\s*\[+\s*공지\s*\]+", raw_title)
            or re.search(r"notice|top|fix", row_class, re.I)
        )
        item = {
            "article_no": no,
            "title": clean_title(raw_title),
            "url": make_view_url(list_url, no),
            "is_pinned": is_pinned,
            "posted_at": normalize_date(date_cell.get_text(" ", strip=True) if date_cell
                                        else row_text.replace(raw_title, "")),
        }
        # 고정 공지가 일반 목록에도 나오면 하나로 합치고 고정 표시는 유지
        if no in items:
            items[no]["is_pinned"] = items[no]["is_pinned"] or is_pinned
            items[no]["posted_at"] = items[no]["posted_at"] or item["posted_at"]
        else:
            items[no] = item
    return list(items.values())


def _pick(soup, selectors):
    for sel in selectors:
        el = soup.select_one(sel)
        if el and el.get_text(strip=True):
            return el
    return None


def parse_detail(html: str, page_url: str):
    """상세 페이지 → {title, body, posted_at, author, attachments, body_found}"""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    title_el = _pick(soup, TITLE_SELECTORS)
    info_el = _pick(soup, INFO_SELECTORS)
    body_el = _pick(soup, BODY_SELECTORS)
    body_found = body_el is not None

    if body_el is None:
        # 대비책: 링크가 아닌 글자가 가장 많은 div
        best, best_score = None, 0
        for div in soup.find_all("div"):
            text_len = len(div.get_text(strip=True))
            link_len = sum(len(a.get_text(strip=True)) for a in div.find_all("a"))
            score = text_len - 3 * link_len
            if score > best_score:
                best, best_score = div, score
        body_el = best

    # 첨부파일: 이름과 링크만 (다운로드하지 않음)
    attachments, seen = [], set()
    for a in soup.select('a[href*="download"], a[href*="attach"]'):
        name = a.get_text(" ", strip=True)
        href = urljoin(page_url, a.get("href"))
        if name and href not in seen:
            seen.add(href)
            attachments.append({"file_name": name, "file_url": href})

    info_text = info_el.get_text(" ", strip=True) if info_el else ""
    date_el = soup.select_one('[class*="date"]')
    author = None
    m = re.search(r"작성자\s*[:：]?\s*([^\s|]+)", info_text)
    if m:
        author = m.group(1)

    return {
        "title": clean_title(title_el.get_text(" ", strip=True)) if title_el else None,
        "body": html_to_text(body_el),
        # 페이지 전체에서 날짜를 찾으면 엉뚱한 날짜(오늘 날짜 등)가 잡히므로 정보 영역에서만 찾는다
        "posted_at": normalize_date(info_text)
                     or normalize_date(date_el.get_text(" ", strip=True) if date_el else ""),
        "author": author,
        "attachments": attachments,
        "body_found": body_found,
    }


# ──────────────────────────────────────────────
# DB
# ──────────────────────────────────────────────
def database_url():
    """환경변수나 .env의 DATABASE_URL (없으면 None → SQLite 사용)"""
    url = os.environ.get("DATABASE_URL")
    if not url and ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DATABASE_URL="):
                url = line.split("=", 1)[1].strip().strip('"').strip("'")
    if url and not url.startswith("postgres"):
        url = None   # .env.example의 안내 문구 등은 무시
    return url or None


class Row(tuple):
    """r[0]처럼 번호로도, r["title"]처럼 이름으로도 꺼낼 수 있는 행 (PostgreSQL용)"""
    def __new__(cls, values, names):
        obj = super().__new__(cls, values)
        obj._names = names
        return obj

    def __getitem__(self, key):
        if isinstance(key, str):
            return tuple.__getitem__(self, self._names.index(key))
        return tuple.__getitem__(self, key)

    def keys(self):
        return list(self._names)


class DB:
    """SQLite와 PostgreSQL(Supabase)을 같은 방식으로 쓰기 위한 얇은 연결 도구.
    SQL은 SQLite 방식의 ? 자리표시자로 쓰면, PostgreSQL일 때 %s로 바꿔 실행한다."""

    def __init__(self, db_path=None):
        url = None if db_path else database_url()
        self._url = url
        if url:
            import psycopg
            self.kind = "postgres"
            self.where = "Supabase(PostgreSQL)"
            self.raw = psycopg.connect(url, row_factory=self._row_factory)
        else:
            self.kind = "sqlite"
            self.where = str(db_path or DB_PATH)
            self.raw = sqlite3.connect(db_path or DB_PATH)
            self.raw.row_factory = sqlite3.Row
            self.raw.execute("PRAGMA foreign_keys = ON;")

    @staticmethod
    def _row_factory(cursor):
        names = [c.name for c in cursor.description] if cursor.description else []
        return lambda values: Row(values, names)

    def _sql(self, sql):
        return sql.replace("%", "%%").replace("?", "%s") if self.kind == "postgres" else sql

    def execute(self, sql, params=()):
        return self.raw.execute(self._sql(sql), params)

    def executemany(self, sql, seq):
        seq = list(seq)
        if not seq:
            return None
        if self.kind == "postgres":
            with self.raw.cursor() as cur:
                cur.executemany(self._sql(sql), seq)
            return None
        return self.raw.executemany(sql, seq)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        try:
            self.raw.rollback()
        except Exception:
            pass   # 연결이 끊긴 상태면 되돌릴 것도 없음

    def close(self):
        try:
            self.raw.close()
        except Exception:
            pass

    @property
    def lost(self) -> bool:
        """Supabase 연결이 끊겼는지 (와이파이 끊김·절전 후 등)"""
        return self.kind == "postgres" and (self.raw.closed or self.raw.broken)

    def reconnect(self, tries=3, wait=10) -> bool:
        """끊긴 Supabase 연결을 다시 맺는다. 성공하면 True"""
        import psycopg
        self.close()
        for i in range(tries):
            try:
                self.raw = psycopg.connect(self._url, row_factory=self._row_factory)
                print("  (DB 연결이 끊겨 다시 연결했습니다)")
                return True
            except psycopg.OperationalError:
                if i < tries - 1:
                    time.sleep(wait)
        return False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None and not self.lost:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


def get_conn(db_path=None) -> DB:
    return DB(db_path)


def init_db(db_path=None, schema_path=None):
    """DB 준비 + 기본 사용자(user_id=1). 여러 번 실행해도 안전.
    Supabase는 schema_pg.sql로 테이블을 미리 만들어 두었으므로 연결만 확인한다."""
    with get_conn(db_path) as conn:
        if conn.kind == "sqlite":
            conn.raw.executescript(Path(schema_path or SCHEMA_PATH).read_text(encoding="utf-8"))
        conn.execute("INSERT INTO users (user_id) VALUES (1) ON CONFLICT DO NOTHING")
        n = conn.execute("SELECT COUNT(*) FROM sites").fetchone()[0]
        active = conn.execute("SELECT COUNT(*) FROM sites WHERE is_active").fetchone()[0]
        print(f"DB 준비 완료: {conn.where} (등록된 사이트 {n}개 중 수집 대상 {active}개)")


def save_new_notice(conn, site_id, item, detail):
    title = detail["title"] or item["title"]
    body = detail["body"]
    posted_at = item["posted_at"] or detail["posted_at"]
    if not posted_at:
        print(f"  [주의] 게시일을 못 찾아 오늘 날짜로 저장: {item['url']}")
        posted_at = today_kst()
    now = now_kst()
    notice_id = conn.execute(
        """INSERT INTO notices (site_id, article_no, title, body, url, posted_at, author,
                                is_pinned, has_attachment, content_hash, collected_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           RETURNING notice_id""",
        (site_id, item["article_no"], title, body, item["url"], posted_at, detail["author"],
         bool(item["is_pinned"]), bool(detail["attachments"]),
         content_hash(title, body), now, now),
    ).fetchone()[0]
    conn.executemany(
        "INSERT INTO attachments (notice_id, file_name, file_url) VALUES (?, ?, ?)",
        [(notice_id, f["file_name"], f["file_url"]) for f in detail["attachments"]],
    )
    return notice_id


def update_notice_if_changed(conn, row, item, detail) -> bool:
    title = detail["title"] or item["title"]
    body = detail["body"]
    new_hash = content_hash(title, body)
    if new_hash == row["content_hash"]:
        if bool(row["is_pinned"]) != item["is_pinned"]:
            conn.execute("UPDATE notices SET is_pinned = ? WHERE notice_id = ?",
                         (bool(item["is_pinned"]), row["notice_id"]))
        return False
    conn.execute(
        """UPDATE notices SET title = ?, body = ?, is_pinned = ?, has_attachment = ?,
                              content_hash = ?, updated_at = ?
           WHERE notice_id = ?""",
        (title, body, bool(item["is_pinned"]), bool(detail["attachments"]),
         new_hash, now_kst(), row["notice_id"]),
    )
    conn.execute("DELETE FROM attachments WHERE notice_id = ?", (row["notice_id"],))
    conn.executemany(
        "INSERT INTO attachments (notice_id, file_name, file_url) VALUES (?, ?, ?)",
        [(row["notice_id"], f["file_name"], f["file_url"]) for f in detail["attachments"]],
    )
    return True


# ──────────────────────────────────────────────
# 수집
# ──────────────────────────────────────────────
def crawl_site(conn, site, recheck_existing=False):
    """사이트 하나 수집. recheck_existing=True면 기존 공지도 모두 다시 확인"""
    if site["site_type"] != "cms":
        raise NotImplementedError(f"site_type '{site['site_type']}' 크롤러는 아직 없습니다.")

    new_count = updated_count = 0
    items = parse_list(fetch(site["list_url"]), site["list_url"])
    if not items:
        raise ValueError("목록에서 공지를 찾지 못했습니다. HTML 구조를 확인하세요.")

    # 이 게시판에 이미 저장된 공지를 한 번에 불러온다.
    # (공지마다 DB에 따로 물어보면, 해외 서버(GitHub)에서는 왕복 시간이 쌓여 매우 느려짐)
    existing = {
        r["article_no"]: r for r in conn.execute(
            "SELECT notice_id, article_no, title, content_hash, is_pinned FROM notices "
            "WHERE site_id = ? AND article_no IN (" + ",".join("?" * len(items)) + ")",
            (site["site_id"], *[it["article_no"] for it in items]),
        ).fetchall()
    }

    for item in items:
        row = existing.get(item["article_no"])

        if row is None:
            try:
                detail = parse_detail(fetch(item["url"]), item["url"])
            except LoginRequired:
                print(f"  [건너뜀] 로그인이 필요한 글: {item['article_no']} {item['title'][:40]}")
                continue
            if not detail["body_found"]:
                print(f"  [주의] 본문 위치를 못 찾아 대비책으로 추출: {item['url']}")
            save_new_notice(conn, site["site_id"], item, detail)
            new_count += 1
            print(f"  + 신규 {item['article_no']} {item['title'][:40]}")
        elif recheck_existing:
            try:
                detail = parse_detail(fetch(item["url"]), item["url"])
            except LoginRequired:
                continue
            if update_notice_if_changed(conn, row, item, detail):
                updated_count += 1
                print(f"  ~ 수정 {item['article_no']} {item['title'][:40]}")
        elif bool(row["is_pinned"]) != item["is_pinned"]:
            conn.execute("UPDATE notices SET is_pinned = ? WHERE notice_id = ?",
                         (bool(item["is_pinned"]), row["notice_id"]))
        if row is None or recheck_existing:
            conn.commit()   # 새로 저장한 공지는 바로 확정 (중간에 멈춰도 남도록)

    conn.commit()
    return new_count, updated_count


MAX_NETWORK_FAILS = 3  # 연결 실패가 이만큼 연속되면 인터넷 상태를 확인


MAX_UNREACHABLE = 5  # 인터넷은 되는데 학교 사이트 접속 실패가 이만큼 연속되면 차단으로 보고 중단


def _is_unreachable(e) -> bool:
    """시간 초과·연결 거부 등 사이트에 접속 자체가 안 되는 오류인지"""
    return isinstance(e, (requests.ConnectionError, requests.Timeout))


def _is_network_down(e) -> bool:
    """도메인 주소를 찾지 못하거나 연결 자체가 안 되는 오류인지"""
    text = str(e)
    return isinstance(e, requests.ConnectionError) and (
        "NameResolution" in text or "getaddrinfo" in text or "Failed to establish" in text
    )


def internet_ok() -> bool:
    """인터넷이 연결되어 있는지 간단히 확인 (충남대 대표 주소의 DNS 조회)"""
    import socket
    try:
        socket.getaddrinfo("www.cnu.ac.kr", 443)
        return True
    except OSError:
        return False


def write_log(conn, site, started, finished, status, new_count, updated_count, error):
    """사이트 하나의 수집 결과를 crawl_logs에 남긴다"""
    conn.execute(
        """INSERT INTO crawl_logs (site_id, started_at, finished_at, status,
                                   new_count, updated_count, error_message)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (site["site_id"], started, finished, status, new_count, updated_count, error),
    )
    if status == "success":
        conn.execute("UPDATE sites SET last_crawled_at = ? WHERE site_id = ?",
                     (finished, site["site_id"]))
    conn.commit()


def crawl_all(site_ids=None, recheck_existing=False, db_path=None, priority=None):
    """등록된 사이트(또는 지정한 사이트)를 수집하고 사이트별 결과를 돌려준다.
    priority=1이면 '자주 수집' 사이트만, 2면 '가끔 수집' 사이트만 (Supabase의 sites.priority)"""
    results = []
    with get_conn(db_path) as conn:
        print(f"저장 위치: {conn.where}")
        if site_ids:
            marks = ",".join("?" * len(site_ids))
            sites = conn.execute(f"SELECT * FROM sites WHERE site_id IN ({marks})", site_ids).fetchall()
            unknown = set(site_ids) - {s["site_id"] for s in sites}
            if unknown:
                raise ValueError(f"등록되지 않은 site_id: {sorted(unknown)}")
        elif priority is not None:
            sites = conn.execute("SELECT * FROM sites WHERE is_active AND priority = ? ORDER BY site_id",
                                 (priority,)).fetchall()
        else:
            sites = conn.execute("SELECT * FROM sites WHERE is_active ORDER BY site_id").fetchall()

        network_fail = 0  # 연속 '인터넷 연결 실패' 횟수
        unreachable = 0   # 연속 '사이트 접속 실패' 횟수
        stop = False
        for site in sites:
            started = now_kst()
            print(f"[{site['site_id']}] 수집 시작")
            try:
                new_count, updated_count = crawl_site(conn, site, recheck_existing)
                status, error = "success", None
                network_fail = unreachable = 0
            except Exception as e:  # 한 사이트가 실패해도 나머지는 계속
                conn.rollback()
                new_count = updated_count = 0
                status, error = "fail", f"{type(e).__name__}: {e}"
                print(f"  실패: {error}")
                if _is_network_down(e):
                    network_fail += 1
                    if network_fail >= MAX_NETWORK_FAILS and not internet_ok():
                        print(f"\n[중단] 인터넷 연결이 끊긴 것 같습니다. "
                              f"연결을 확인한 뒤 같은 코드를 다시 실행하세요. "
                              f"이미 받은 공지는 저장되어 있고, 다음 실행 때 이어서 받습니다.")
                        stop = True
                else:
                    network_fail = 0
                unreachable = unreachable + 1 if _is_unreachable(e) else 0
                if not stop and unreachable >= MAX_UNREACHABLE:
                    print(f"\n[중단] 학교 사이트 {unreachable}곳에 연속으로 접속하지 못했습니다. "
                          f"이 컴퓨터(서버)의 접속을 학교 사이트가 막고 있을 수 있습니다. "
                          f"다른 네트워크(국내)에서 실행해 보세요.")
                    stop = True
            finished = now_kst()

            # DB 연결이 끊겼으면(와이파이 끊김·절전 등) 다시 연결하고 이어서 수집
            if conn.lost and not conn.reconnect():
                print("\n[중단] DB(Supabase) 연결이 끊겨 다시 연결하지 못했습니다. "
                      "인터넷 연결을 확인한 뒤 다시 실행하세요. 이미 받은 공지는 저장되어 있습니다.")
                break
            try:
                write_log(conn, site, started, finished, status, new_count, updated_count, error)
            except Exception:
                if not (conn.lost and conn.reconnect()):
                    raise
                write_log(conn, site, started, finished, status, new_count, updated_count, error)
            results.append({"site_id": site["site_id"], "status": status,
                            "new_count": new_count, "updated_count": updated_count,
                            "error_message": error})
            if status == "success":
                print(f"  완료: 신규 {new_count}건, 수정 {updated_count}건")
            if stop:
                break
    return results


# ──────────────────────────────────────────────
# 샘플 데이터 내보내기 (B·C 공유용, API 상세 응답과 같은 형식)
# ──────────────────────────────────────────────
def export_sample(path="sample_notices.json", limit=10, db_path=None):
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """SELECT n.*, s.name AS site_name FROM notices n
               JOIN sites s ON s.site_id = n.site_id
               ORDER BY n.posted_at DESC, n.notice_id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        data = []
        for r in rows:
            files = conn.execute(
                "SELECT file_name, file_url FROM attachments WHERE notice_id = ?",
                (r["notice_id"],),
            ).fetchall()
            data.append({
                "notice_id": r["notice_id"], "site_id": r["site_id"], "site_name": r["site_name"],
                "article_no": r["article_no"], "title": r["title"], "body": r["body"],
                "url": r["url"], "posted_at": r["posted_at"], "author": r["author"],
                "is_pinned": bool(r["is_pinned"]), "has_attachment": bool(r["has_attachment"]),
                "attachments": [dict(f) for f in files],
                "collected_at": r["collected_at"], "updated_at": r["updated_at"],
            })
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"{len(data)}건을 {path}에 저장했습니다.")
    return data


if __name__ == "__main__":
    # python crawler.py                      전체 수집
    # python crawler.py --priority 1         '자주 수집' 사이트만 (GitHub Actions에서 사용)
    # python crawler.py --recheck            기존 공지 수정 여부까지 확인
    # python crawler.py gymn_notice ...      특정 사이트만
    args = sys.argv[1:]
    recheck = "--recheck" in args
    priority = None
    if "--priority" in args:
        i = args.index("--priority")
        priority = int(args[i + 1])
        del args[i:i + 2]
    targets = [a for a in args if a != "--recheck"] or None

    init_db()
    results = crawl_all(targets, recheck_existing=recheck, priority=priority)
    ok = sum(r["status"] == "success" for r in results)
    new = sum(r["new_count"] for r in results)
    print(f"\n[요약] 게시판 {len(results)}개 중 성공 {ok}개, 실패 {len(results) - ok}개, 신규 공지 {new}건")
    for r in results:
        if r["status"] == "fail":
            print(f"  실패: {r['site_id']} - {r['error_message']}")
    # 전부 실패하면(인터넷·DB 문제 등) 오류로 끝내서 GitHub Actions에 빨간 표시가 나게 한다
    sys.exit(1 if results and ok == 0 else 0)
