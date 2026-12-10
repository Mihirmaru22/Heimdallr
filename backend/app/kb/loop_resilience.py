"""Per-item loop failure tracking, capped retries (<=3), and exponential backoff helpers."""

from __future__ import annotations

import logging
import traceback

log = logging.getLogger(__name__)
_SCHEMA_ENSURED = False


def _ensure_schema(conn) -> None:
    global _SCHEMA_ENSURED
    if not _SCHEMA_ENSURED:
        conn.execute(SCHEMA_SQL)
        _SCHEMA_ENSURED = True

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS kb;
CREATE TABLE IF NOT EXISTS kb.loop_failure (
    loop_name text NOT NULL,
    domain text NOT NULL,
    attempts integer NOT NULL DEFAULT 1,
    max_attempts integer NOT NULL DEFAULT 3,
    error_type text NOT NULL,
    last_error text,
    traceback text,
    status text NOT NULL DEFAULT 'retrying',
    first_failed_at timestamptz NOT NULL DEFAULT now(),
    last_failed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (loop_name, domain)
);
CREATE INDEX IF NOT EXISTS loop_failure_status_idx
    ON kb.loop_failure (loop_name, status, last_failed_at DESC);
"""


def safe_backoff_seconds(attempt: int, base: float = 15.0, cap: float = 600.0) -> float:
    """Exponential backoff capped around 10 minutes (600s)."""
    return min(cap, base * (2 ** max(0, min(attempt, 8))))


def error_label(exc_or_msg: Exception | str) -> tuple[str, str]:
    if isinstance(exc_or_msg, BaseException):
        etype = type(exc_or_msg).__name__
        msg = f"{etype}: {exc_or_msg}"
    else:
        msg = str(exc_or_msg or "unknown")
        if msg.startswith("HTTP "):
            etype = msg.split(":", 1)[0].strip()
        elif ":" in msg:
            etype = msg.split(":", 1)[0].strip()[:60] or "Error"
        else:
            etype = msg.split()[0][:60] if msg.split() else "Error"
    return etype[:80], msg[:500]


def record_failure(
    conn,
    loop_name: str,
    domain: str,
    exc_or_msg: Exception | str,
    tb: str | None = None,
    max_attempts: int = 3,
) -> tuple[int, str]:
    """Record one domain failure cleanly; mark `exhausted` once `attempts >= max_attempts`."""
    _ensure_schema(conn)
    etype, msg = error_label(exc_or_msg)
    trace_txt = (tb or (traceback.format_exc() if isinstance(exc_or_msg, BaseException) else "")).replace("\x00", "")
    trace_txt = trace_txt[:3000] if trace_txt and trace_txt.strip() != "NoneType: None" else ""
    row = conn.execute(
        """INSERT INTO kb.loop_failure (
               loop_name, domain, attempts, max_attempts, error_type, last_error, traceback, status, last_failed_at
           ) VALUES (
               %s, %s, 1, %s, %s, %s, %s, CASE WHEN 1 >= %s THEN 'exhausted' ELSE 'retrying' END, now()
           )
           ON CONFLICT (loop_name, domain) DO UPDATE SET
               attempts = kb.loop_failure.attempts + 1,
               max_attempts = EXCLUDED.max_attempts,
               error_type = EXCLUDED.error_type,
               last_error = EXCLUDED.last_error,
               traceback = COALESCE(NULLIF(EXCLUDED.traceback, ''), kb.loop_failure.traceback),
               status = CASE WHEN kb.loop_failure.attempts + 1 >= EXCLUDED.max_attempts
                             THEN 'exhausted' ELSE 'retrying' END,
               last_failed_at = now()
           RETURNING attempts, status""",
        (loop_name, domain[:253], max_attempts, etype, msg, trace_txt, max_attempts),
    ).fetchone()
    attempts, status = int(row[0]), str(row[1])
    log.warning("[%s] FAIL domain=%s attempt=%d/%d (%s) %s", loop_name, domain, attempts, max_attempts, status, msg)
    return attempts, status


def clear_failure(conn, loop_name: str, domain: str) -> None:
    """Remove domain from active failure queue once processed cleanly."""
    _ensure_schema(conn)
    conn.execute(
        "DELETE FROM kb.loop_failure WHERE loop_name = %s AND domain = %s",
        (loop_name, domain[:253]),
    )


def failed_queue_summary(conn, hours: int = 24) -> dict[str, object]:
    """Summarize failed-items queues per loop and top 10 error types in the last N hours."""
    if not conn.execute("SELECT to_regclass('kb.loop_failure')").fetchone()[0]:
        return {"by_loop": {}, "top_errors": []}
    by_loop_rows = conn.execute(
        """SELECT loop_name,
                  count(*) FILTER (WHERE status = 'retrying'),
                  count(*) FILTER (WHERE status = 'exhausted'),
                  count(*) FILTER (WHERE last_failed_at >= now() - (%s * interval '1 hour'))
           FROM kb.loop_failure
           GROUP BY loop_name ORDER BY loop_name""",
        (hours,),
    ).fetchall()
    top_rows = conn.execute(
        """SELECT loop_name, error_type, count(*)::int
           FROM kb.loop_failure
           WHERE last_failed_at >= now() - (%s * interval '1 hour')
           GROUP BY 1, 2
           ORDER BY 3 DESC, 1, 2
           LIMIT 10""",
        (hours,),
    ).fetchall()
    return {
        "by_loop": {
            lp: {"retrying": int(ret), "exhausted": int(exh), "errors_24h": int(r24)}
            for lp, ret, exh, r24 in by_loop_rows
        },
        "top_errors": [
            {"loop": lp, "error_type": et, "count": int(cnt)}
            for lp, et, cnt in top_rows
        ],
    }
