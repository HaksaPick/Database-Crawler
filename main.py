"""
충남대 공지 알림 서비스 - FastAPI 서버 (A 담당)
API 명세서 v2의 F1~F5를 구현한다. 공지 조회(S1~S4)는 Supabase 자동 API가 담당한다.

  F1  GET  /api/users/{user_id}/sites      선택 사이트 조회
  F2  PUT  /api/users/{user_id}/sites      선택 사이트 저장 (전체 교체)
  F3  POST /api/users/{user_id}/refresh    보충 수집 (로그인할 때)
  F4  POST /api/crawl/run                  수동 수집 (관리용)
  F5  GET  /api/crawl/logs                 수집 기록 (관리용)
      GET  /api/health                     서버·DB 상태 확인

실행 (crawler.py, .env와 같은 폴더의 터미널에서)
  pip install -r requirements.txt
  uvicorn main:app --reload
  → 브라우저에서 http://localhost:8000/docs 를 열면 API를 직접 눌러 볼 수 있다.

.env 설정
  DATABASE_URL=...        (필수, Supabase 접속 주소. 없으면 notice.db 사용)
  ADMIN_TOKEN=...         (선택, 설정하면 F4·F5 호출 시 X-Admin-Token 헤더 필요)
  CORS_ORIGINS=...        (선택, C의 화면 주소. 쉼표로 여러 개. 기본값은 모두 허용)
"""

import os
import threading
from datetime import datetime, timedelta
from typing import List, Literal, Optional

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

import crawler


# ──────────────────────────────────────────────
# 설정 (.env)
# ──────────────────────────────────────────────
def env(name, default=None):
    value = os.environ.get(name)
    if value is None and crawler.ENV_PATH.exists():
        for line in crawler.ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(f"{name}="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
    return value if value not in (None, "") else default


ADMIN_TOKEN = env("ADMIN_TOKEN")
CORS_ORIGINS = [o.strip() for o in env("CORS_ORIGINS", "*").split(",") if o.strip()]

app = FastAPI(
    title="충남대 공지 알림 API",
    version="2.0",
    description="A 담당 FastAPI (API 명세서 v2의 F1~F5). 공지 조회는 Supabase 자동 API를 사용하세요.",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["GET", "PUT", "POST"],
    allow_headers=["*"],
)


# ──────────────────────────────────────────────
# 공통 오류 형식: {"error": {"code": ..., "message": ...}}
# ──────────────────────────────────────────────
class APIError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


def error_body(code, message):
    return {"error": {"code": code, "message": message}}


@app.exception_handler(APIError)
async def api_error_handler(request: Request, exc: APIError):
    return JSONResponse(status_code=exc.status, content=error_body(exc.code, exc.message))


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(x) for x in first.get("loc", []) if x != "body")
    return JSONResponse(status_code=400, content=error_body(
        "INVALID_PARAMETER", f"요청 값이 올바르지 않습니다: {where} ({first.get('msg', '')})"))


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(exc.status_code, "HTTP_ERROR")
    return JSONResponse(status_code=exc.status_code, content=error_body(code, str(exc.detail)))


@app.exception_handler(Exception)
async def unexpected_handler(request: Request, exc: Exception):
    return JSONResponse(status_code=500, content=error_body(
        "INTERNAL_ERROR", f"서버 오류가 발생했습니다: {type(exc).__name__}"))


# ──────────────────────────────────────────────
# 도구
# ──────────────────────────────────────────────
def require_user(conn, user_id: int):
    if not conn.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,)).fetchone():
        raise APIError(404, "USER_NOT_FOUND", f"해당 사용자가 없습니다. (user_id={user_id})")


def require_admin(token: Optional[str]):
    if ADMIN_TOKEN and token != ADMIN_TOKEN:
        raise APIError(401, "UNAUTHORIZED", "관리용 API입니다. X-Admin-Token 헤더가 필요합니다.")


def as_datetime(value):
    """DB의 시각 값 → 시간대가 있는 datetime (SQLite 문자열도 처리)"""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=crawler.KST)
    return value


def selected_sites(conn, user_id: int):
    rows = conn.execute(
        """SELECT s.site_id, s.name, us.selected_at
           FROM user_sites us JOIN sites s ON s.site_id = us.site_id
           WHERE us.user_id = ? ORDER BY s.category, s.name""",
        (user_id,),
    ).fetchall()
    return [{"site_id": r["site_id"], "name": r["name"], "selected_at": as_datetime(r["selected_at"])}
            for r in rows]


# 동시 실행 막기
_guard = threading.Lock()
_refreshing_users = set()          # 보충 수집 중인 사용자
_site_locks = {}                    # 사이트별 잠금 (같은 사이트를 동시에 두 번 수집하지 않게)
_crawl_lock = threading.Lock()      # 수동 수집(F4) 잠금


def _site_lock(site_id):
    with _guard:
        return _site_locks.setdefault(site_id, threading.Lock())


# ──────────────────────────────────────────────
# 요청·응답 모양
# ──────────────────────────────────────────────
class SelectedSite(BaseModel):
    site_id: str
    name: str
    selected_at: Optional[datetime]


class UserSites(BaseModel):
    user_id: int
    sites: List[SelectedSite]


class SaveSitesRequest(BaseModel):
    site_ids: List[str] = Field(..., description="선택한 사이트 ID 목록. 빈 배열이면 전체 해제")


class RefreshRequest(BaseModel):
    max_age_minutes: int = Field(30, ge=1, le=1440, description="이보다 오래전에 수집한 사이트만 다시 수집")


class RefreshResult(BaseModel):
    user_id: int
    checked_sites: List[str]
    skipped_sites: List[str]
    new_count: int
    new_notice_ids: List[int]
    finished_at: datetime


class CrawlRunRequest(BaseModel):
    site_ids: Optional[List[str]] = Field(None, description="수집할 사이트. 생략하면 수집 중인 사이트 전체")


# ──────────────────────────────────────────────
# API
# ──────────────────────────────────────────────
@app.get("/api/health", tags=["상태"])
def health():
    with crawler.get_conn() as conn:
        n_sites = conn.execute("SELECT COUNT(*) FROM sites").fetchone()[0]
        n_notices = conn.execute("SELECT COUNT(*) FROM notices").fetchone()[0]
        return {"status": "ok", "database": conn.where, "sites": n_sites, "notices": n_notices}


@app.get("/api/users/{user_id}/sites", response_model=UserSites, tags=["F1·F2 선택 사이트"])
def get_user_sites(user_id: int):
    """F1. 사용자가 선택한 사이트 목록"""
    with crawler.get_conn() as conn:
        require_user(conn, user_id)
        return {"user_id": user_id, "sites": selected_sites(conn, user_id)}


@app.put("/api/users/{user_id}/sites", response_model=UserSites, tags=["F1·F2 선택 사이트"])
def save_user_sites(user_id: int, req: SaveSitesRequest):
    """F2. 선택 사이트 저장. 보낸 목록으로 전체를 교체한다 (하나라도 틀리면 아무것도 저장하지 않음)"""
    site_ids = list(dict.fromkeys(req.site_ids))  # 중복 제거, 순서 유지
    with crawler.get_conn() as conn:
        require_user(conn, user_id)
        if site_ids:
            marks = ",".join("?" * len(site_ids))
            known = {r[0] for r in conn.execute(
                f"SELECT site_id FROM sites WHERE site_id IN ({marks})", site_ids).fetchall()}
            unknown = [s for s in site_ids if s not in known]
            if unknown:
                raise APIError(400, "UNKNOWN_SITE_ID", f"등록되지 않은 site_id: {', '.join(unknown)}")
        now = crawler.now_kst()
        conn.execute("DELETE FROM user_sites WHERE user_id = ?", (user_id,))
        conn.executemany(
            "INSERT INTO user_sites (user_id, site_id, selected_at) VALUES (?, ?, ?)",
            [(user_id, s, now) for s in site_ids],
        )
        conn.commit()
        return {"user_id": user_id, "sites": selected_sites(conn, user_id)}


@app.post("/api/users/{user_id}/refresh", response_model=RefreshResult, tags=["F3 보충 수집"])
def refresh_user(user_id: int, req: Optional[RefreshRequest] = None):
    """F3. 로그인할 때 호출. 사용자가 고른 사이트 중 오래전에 수집한 곳만 다시 수집하고 새 공지 번호를 돌려준다."""
    req = req or RefreshRequest()
    with _guard:
        if user_id in _refreshing_users:
            raise APIError(409, "REFRESH_IN_PROGRESS", "이 사용자의 보충 수집이 이미 진행 중입니다.")
        _refreshing_users.add(user_id)
    locked = []
    try:
        cutoff = datetime.now(crawler.KST) - timedelta(minutes=req.max_age_minutes)
        with crawler.get_conn() as conn:
            require_user(conn, user_id)
            rows = conn.execute(
                """SELECT s.site_id, s.last_crawled_at FROM user_sites us
                   JOIN sites s ON s.site_id = us.site_id
                   WHERE us.user_id = ? AND s.is_active ORDER BY s.site_id""",
                (user_id,),
            ).fetchall()
            before_max = conn.execute("SELECT COALESCE(MAX(notice_id), 0) FROM notices").fetchone()[0]

        stale, skipped = [], []
        for r in rows:
            last = as_datetime(r["last_crawled_at"])
            if last is not None and last >= cutoff:
                skipped.append(r["site_id"])          # 최근에 이미 수집함
                continue
            lock = _site_lock(r["site_id"])
            if lock.acquire(blocking=False):
                locked.append(lock)
                stale.append(r["site_id"])
            else:
                skipped.append(r["site_id"])          # 다른 요청이 지금 수집 중

        new_ids = []
        if stale:
            crawler.crawl_all(stale)
            marks = ",".join("?" * len(stale))
            with crawler.get_conn() as conn:
                new_ids = [r[0] for r in conn.execute(
                    f"SELECT notice_id FROM notices WHERE notice_id > ? AND site_id IN ({marks}) "
                    f"ORDER BY notice_id", (before_max, *stale)).fetchall()]

        return {"user_id": user_id, "checked_sites": stale, "skipped_sites": skipped,
                "new_count": len(new_ids), "new_notice_ids": new_ids,
                "finished_at": datetime.now(crawler.KST)}
    finally:
        for lock in locked:
            lock.release()
        with _guard:
            _refreshing_users.discard(user_id)


@app.post("/api/crawl/run", tags=["F4·F5 관리용"])
def crawl_run(req: Optional[CrawlRunRequest] = None,
              x_admin_token: Optional[str] = Header(None)):
    """F4. 지금 바로 수집 (관리용). 사이트 하나가 실패해도 나머지는 계속한다."""
    require_admin(x_admin_token)
    if not _crawl_lock.acquire(blocking=False):
        raise APIError(409, "CRAWL_ALREADY_RUNNING", "이미 수집이 진행 중입니다.")
    try:
        started = datetime.now(crawler.KST)
        try:
            results = crawler.crawl_all((req.site_ids if req else None) or None)
        except ValueError as e:   # 등록되지 않은 site_id
            raise APIError(400, "UNKNOWN_SITE_ID", str(e))
        return {"results": results, "started_at": started, "finished_at": datetime.now(crawler.KST)}
    finally:
        _crawl_lock.release()


@app.get("/api/crawl/logs", tags=["F4·F5 관리용"])
def crawl_logs(site_id: Optional[str] = None,
               status: Optional[Literal["success", "fail"]] = None,
               limit: int = 20,
               x_admin_token: Optional[str] = Header(None)):
    """F5. 수집 기록 (최신순, 관리용)"""
    require_admin(x_admin_token)
    if not 1 <= limit <= 100:
        raise APIError(400, "INVALID_PARAMETER", "limit은 1~100 사이여야 합니다.")
    where, params = [], []
    if site_id:
        where.append("site_id = ?"); params.append(site_id)
    if status:
        where.append("status = ?"); params.append(status)
    sql = "SELECT * FROM crawl_logs" + (" WHERE " + " AND ".join(where) if where else "")
    sql += " ORDER BY started_at DESC, log_id DESC LIMIT ?"
    with crawler.get_conn() as conn:
        rows = conn.execute(sql, (*params, limit)).fetchall()
        items = [{k: (as_datetime(r[k]) if k in ("started_at", "finished_at") else r[k]) for k in r.keys()}
                 for r in rows]
    return {"items": items}
