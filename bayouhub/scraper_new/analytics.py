"""Thread-safe analytics tracker for the bayouhub scraper.

Stores aggregated metrics and recent events to a JSON file for dashboard
consumption.  Uses atomic writes and an in-memory cache to stay fast.
"""
import json
import os
import sys
import shutil
import time
import threading
from datetime import datetime, timedelta
from collections import deque
from typing import Optional

from logging_config import get_logger

logger = get_logger("analytics")

from config import ANALYTICS_FILE

_LOCK = threading.Lock()
_CACHE: Optional[dict] = None
_CACHE_TS: float = 0.0
_CACHE_TTL: float = 2.0  # seconds
_DIRTY: bool = False
_LAST_FLUSH: float = 0.0
_FLUSH_INTERVAL: float = 5.0  # flush to disk at most every 5 seconds


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _now_iso() -> str:
    return datetime.now().isoformat()


def _load() -> dict:
    """Load analytics data. Must be called with _LOCK held."""
    global _CACHE, _CACHE_TS
    if _CACHE is not None and (time.time() - _CACHE_TS) < _CACHE_TTL:
        return _CACHE
    if os.path.exists(ANALYTICS_FILE):
        try:
            with open(ANALYTICS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            if os.path.getsize(ANALYTICS_FILE) > 0:
                corrupted_bak = ANALYTICS_FILE + '.corrupted.' + datetime.now().strftime('%Y%m%d_%H%M%S')
                try:
                    shutil.copy2(ANALYTICS_FILE, corrupted_bak)
                    logger.warning(f"Corrupted analytics file backed up to {corrupted_bak}")
                except Exception:
                    pass
            else:
                logger.info("Empty analytics file detected, starting fresh")
            data = {}
    else:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("version", 1)
    data.setdefault("daily", {})
    data.setdefault("model_stats", {})
    data.setdefault("failures", [])
    data.setdefault("events", [])
    data.setdefault("sessions", [])
    data.setdefault("browser_stats", {
        "total_runs": 0,
        "total_successes": 0,
        "total_failures": 0,
        "total_steps": 0,
        "total_duration_ms": 0,
    })
    _CACHE = data
    _CACHE_TS = time.time()
    return _CACHE


def _flush_if_needed(force: bool = False) -> None:
    """Write cache to disk if dirty and flush interval has elapsed. Must be called with _LOCK held."""
    global _DIRTY, _LAST_FLUSH
    if not _DIRTY:
        return
    now = time.time()
    if not force and (now - _LAST_FLUSH) < _FLUSH_INTERVAL:
        return
    _save_unlocked(_CACHE)
    _DIRTY = False
    _LAST_FLUSH = now


def _save_unlocked(data: dict) -> None:
    """Write data to disk. Must be called with _LOCK held."""
    global _CACHE, _CACHE_TS
    _CACHE = data
    _CACHE_TS = time.time()
    tmp = ANALYTICS_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, default=str)
        for attempt in range(5):
            try:
                os.replace(tmp, ANALYTICS_FILE)
                break
            except PermissionError:
                if attempt < 4:
                    time.sleep(0.05 * (attempt + 1))
                else:
                    raise
    except Exception as e:
        logger.error(f"Failed to save analytics: {e}")
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass


def _save(data: dict) -> None:
    """Mark cache dirty and flush if interval elapsed. Must be called with _LOCK held."""
    global _DIRTY
    _DIRTY = True
    _flush_if_needed()


def _ensure_daily(data: dict, day: Optional[str] = None) -> dict:
    day = day or _today()
    if day not in data["daily"]:
        data["daily"][day] = {
            "llm_calls": 0,
            "llm_successes": 0,
            "llm_failures": 0,
            "http_fetches": 0,
            "http_successes": 0,
            "browser_runs": 0,
            "browser_successes": 0,
            "browser_steps": 0,
            "browser_time_ms": 0,
            "rows_processed": 0,
            "rows_failed": 0,
            "urls_found": 0,
            "no_website_enriched": 0,
        }
    return data["daily"][day]


def _trim_events(data: dict, max_events: int = 500, max_failures: int = 200) -> None:
    if len(data["events"]) > max_events:
        data["events"] = data["events"][-max_events:]
    if len(data["failures"]) > max_failures:
        data["failures"] = data["failures"][-max_failures:]


# ------------------------------------------------------------------
# Public API
# ------------------------------------------------------------------

def record_llm_call(model: str, success: bool, latency_ms: float = 0.0) -> None:
    with _LOCK:
        data = _load()
        day = _ensure_daily(data)
        day["llm_calls"] += 1
        if success:
            day["llm_successes"] += 1
        else:
            day["llm_failures"] += 1

        if model not in data["model_stats"]:
            data["model_stats"][model] = {
                "requests": 0,
                "successes": 0,
                "failures": 0,
                "total_latency_ms": 0,
            }
        data["model_stats"][model]["requests"] += 1
        data["model_stats"][model]["total_latency_ms"] += latency_ms
        if success:
            data["model_stats"][model]["successes"] += 1
        else:
            data["model_stats"][model]["failures"] += 1

        data["events"].append({
            "type": "llm_call",
            "model": model,
            "success": success,
            "latency_ms": round(latency_ms, 2),
            "timestamp": _now_iso(),
        })
        _trim_events(data)
        _save(data)


def record_http_fetch(url: str, success: bool) -> None:
    with _LOCK:
        data = _load()
        day = _ensure_daily(data)
        day["http_fetches"] += 1
        if success:
            day["http_successes"] += 1

        data["events"].append({
            "type": "http_fetch",
            "url": url[:200],
            "success": success,
            "timestamp": _now_iso(),
        })
        _trim_events(data)
        _save(data)


def record_browser_run(title: str, success: bool, steps: int = 0, duration_ms: float = 0.0) -> None:
    with _LOCK:
        data = _load()
        day = _ensure_daily(data)
        day["browser_runs"] += 1
        if success:
            day["browser_successes"] += 1
        day["browser_steps"] += steps
        day["browser_time_ms"] += duration_ms

        bs = data["browser_stats"]
        bs["total_runs"] += 1
        bs["total_steps"] += steps
        bs["total_duration_ms"] += duration_ms
        if success:
            bs["total_successes"] += 1
        else:
            bs["total_failures"] += 1

        data["events"].append({
            "type": "browser_run",
            "title": title[:100],
            "success": success,
            "steps": steps,
            "duration_ms": round(duration_ms, 2),
            "timestamp": _now_iso(),
        })
        _trim_events(data)
        _save(data)


def record_row_processed(title: str, success: bool, reason: str = "", urls_found: int = 0) -> None:
    with _LOCK:
        data = _load()
        day = _ensure_daily(data)
        day["rows_processed"] += 1
        day["urls_found"] += urls_found
        if not success:
            day["rows_failed"] += 1
            data["failures"].append({
                "title": title[:100],
                "reason": reason or "Unknown",
                "timestamp": _now_iso(),
            })
            _trim_events(data)

        data["events"].append({
            "type": "row_processed",
            "title": title[:100],
            "success": success,
            "reason": reason,
            "timestamp": _now_iso(),
        })
        _trim_events(data)
        _save(data)


def record_no_website_enriched(title: str) -> None:
    with _LOCK:
        data = _load()
        day = _ensure_daily(data)
        day["no_website_enriched"] = day.get("no_website_enriched", 0) + 1
        data["events"].append({
            "type": "no_website_enriched",
            "title": title[:100],
            "timestamp": _now_iso(),
        })
        _trim_events(data)
        _save(data)


def start_session() -> str:
    with _LOCK:
        data = _load()
        sid = _now_iso()
        data["sessions"].append({
            "id": sid,
            "start": sid,
            "end": None,
            "llm_calls": 0,
            "http_fetches": 0,
            "browser_runs": 0,
            "rows_processed": 0,
            "rows_failed": 0,
        })
        if len(data["sessions"]) > 20:
            data["sessions"] = data["sessions"][-20:]
        _save(data)
        _flush_if_needed(force=True)
        return sid


def end_session(session_id: str, rows_processed: int = 0, rows_failed: int = 0,
                llm_calls: int = 0, http_fetches: int = 0, browser_runs: int = 0) -> None:
    with _LOCK:
        data = _load()
        for s in data["sessions"]:
            if s.get("id") == session_id:
                s["end"] = _now_iso()
                s["rows_processed"] = rows_processed
                s["rows_failed"] = rows_failed
                s["llm_calls"] = llm_calls
                s["http_fetches"] = http_fetches
                s["browser_runs"] = browser_runs
                break
        _save(data)
        _flush_if_needed(force=True)


def get_analytics() -> dict:
    with _LOCK:
        return dict(_load())


def get_daily_summary(days: int = 7) -> dict:
    with _LOCK:
        data = _load()
    out = {}
    for i in range(days):
        d = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
        out[d] = data["daily"].get(d, {
            "llm_calls": 0, "llm_successes": 0, "llm_failures": 0,
            "http_fetches": 0, "http_successes": 0,
            "browser_runs": 0, "browser_successes": 0,
            "browser_steps": 0, "browser_time_ms": 0,
            "rows_processed": 0, "rows_failed": 0,
            "urls_found": 0,
            "no_website_enriched": 0,
        })
    return out


def get_model_stats() -> dict:
    with _LOCK:
        data = _load()
    return dict(data.get("model_stats", {}))


def get_browser_stats() -> dict:
    with _LOCK:
        data = _load()
    return dict(data.get("browser_stats", {}))


def get_recent_failures(limit: int = 50) -> list:
    with _LOCK:
        data = _load()
    return list(data.get("failures", []))[-limit:]


def get_recent_events(limit: int = 100) -> list:
    with _LOCK:
        data = _load()
    return list(data.get("events", []))[-limit:]


def reset_analytics(confirm: bool = False) -> None:
    if not confirm:
        return
    blank = {
        "version": 1,
        "daily": {},
        "model_stats": {},
        "failures": [],
        "events": [],
        "sessions": [],
        "browser_stats": {
            "total_runs": 0,
            "total_successes": 0,
            "total_failures": 0,
            "total_steps": 0,
            "total_duration_ms": 0,
        },
    }
    with _LOCK:
        _save_unlocked(blank)
        global _DIRTY
        _DIRTY = False
