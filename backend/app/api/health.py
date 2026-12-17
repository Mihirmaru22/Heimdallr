"""Liveness and readiness probes."""

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.config import get_settings
from app.db import engine
from app.deps import current_user
from app.models import User
from app.version import report

router = APIRouter(tags=["health"])


@router.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
def readyz() -> JSONResponse:
    checks: dict[str, str] = {}
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:  # noqa: BLE001
        checks["database"] = f"error: {type(exc).__name__}"
    try:
        import redis

        redis.Redis.from_url(get_settings().redis_url, socket_timeout=2).ping()
        checks["redis"] = "ok"
    except Exception as exc:  # noqa: BLE001
        checks["redis"] = f"error: {type(exc).__name__}"
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse({"status": "ok" if ok else "degraded", "checks": checks}, status_code=200 if ok else 503)


@router.get("/api/v1/version")
def version(frontend: str | None = Query(None, max_length=64, pattern=r"^[0-9a-zA-Z._-]*$"),
            _user: User = Depends(current_user)) -> dict:
    """Which commit the API, workers and this page run, compared with the code checked out on disk."""
    return report(frontend)


@router.get("/api/v1/llm/status")
async def llm_status(_user: User = Depends(current_user)) -> dict:
    """The free-model allowance: key configured, requests used today, the free models available."""
    from app.llm.openrouter import OpenRouter

    router_ = OpenRouter()
    try:
        return await router_.status()
    finally:
        await router_.aclose()


_BRAHMAN_STATS: dict = {"at": 0.0, "body": None}


@router.get("/api/v1/brahman/stats")
def brahman_stats(_user: User = Depends(current_user)) -> dict:
    """How many companies Brahman (kb.company_profile) holds, for the run page's Brahman planet.

    Uses Postgres's own row estimate (instant even at millions of rows) and keeps it for 10 minutes.
    None when the knowledge base can't be reached or isn't built.
    """
    import time

    now = time.monotonic()
    if _BRAHMAN_STATS["body"] is not None and now - _BRAHMAN_STATS["at"] < 600:
        return _BRAHMAN_STATS["body"]
    companies: int | None = None
    try:
        import psycopg

        from app.kb.pdl import kb_dsn

        with psycopg.connect(kb_dsn(), connect_timeout=3) as conn:
            row = conn.execute(
                "SELECT c.reltuples::bigint FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'kb' AND c.relname = 'company_profile'"
            ).fetchone()
            if row is not None:
                companies = int(row[0])
                if companies < 0:  # never analysed: count it once
                    companies = int(conn.execute("SELECT count(*) FROM kb.company_profile").fetchone()[0])
    except Exception:  # noqa: BLE001
        companies = None
    body = {"companies": companies}
    _BRAHMAN_STATS.update(at=now, body=body)
    return body
