"""Yelp Fusion API rate limiter — per-key, per-billing-period usage tracking.

Yelp's Premium plan is 5,000 calls/month per key on a billing cycle that
starts on a fixed day of the month (set via ``YELP_BILLING_CYCLE_START_DAY``
in ``.env``; default ``30`` to match the dashboard plan that starts on the
30th of each month).  Some endpoints also have a 500/day cap.

Storage: ``yelp_usage.json`` next to this file.

Layout::

    {
      "version": 2,
      "keys": {
        "<sha256(key)[:12]>": {
          "key_label": "KEY_1",
          "daily":   {"YYYY-MM-DD": count, ...},
          "monthly": {"YYYY-MM-DD": count, ...},  # YYYY-MM-DD = billing period start
          "exhausted_until": "ISO datetime or null"
        }
      }
    }

Backwards-compat: keeps the old ``DAILY_LIMIT``, ``get_yelp_usage``,
``increment_yelp_calls``, ``yelp_calls_remaining``, ``yelp_limit_warning``,
and ``yelp_usage_summary`` symbols so legacy callers keep working.

The new code (``auto_yelp_pipeline.py`` and ``YelpKeyPool``) uses
``increment_key_usage`` / ``mark_key_exhausted`` / ``is_key_exhausted``
to track usage per individual key.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple


USAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'yelp_usage.json')

# -- Tunables (overridable via .env) ------------------------------------------
DEFAULT_MONTHLY_LIMIT = int(os.getenv("YELP_MONTHLY_LIMIT_PER_KEY") or 5000)
DEFAULT_DAILY_LIMIT = int(os.getenv("YELP_DAILY_LIMIT_PER_KEY") or 500)
BILLING_CYCLE_START_DAY = int(os.getenv("YELP_BILLING_CYCLE_START_DAY") or 30)

# Backwards-compat aliases
DAILY_LIMIT = DEFAULT_DAILY_LIMIT
MONTHLY_LIMIT = DEFAULT_MONTHLY_LIMIT
WARNING_THRESHOLD = 0.9


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------
def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _today_str(now: Optional[datetime] = None) -> str:
    return (now or _now_utc()).strftime("%Y-%m-%d")


def _safe_replace_day(dt: datetime, day: int) -> datetime:
    """Replace day of month, clamping to the month's last valid day."""
    # Move to first of month, find last day of that month
    first = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if first.month == 12:
        next_first = first.replace(year=first.year + 1, month=1)
    else:
        next_first = first.replace(month=first.month + 1)
    last_day = (next_first - timedelta(days=1)).day
    return first.replace(day=min(day, last_day))


def billing_period_start(now: Optional[datetime] = None) -> datetime:
    """Start of the current Yelp billing period in UTC.

    Plan starts on ``BILLING_CYCLE_START_DAY`` each month.  If today is on or
    after that day, the current period started this month; otherwise it
    started last month.
    """
    now = now or _now_utc()
    if now.day >= BILLING_CYCLE_START_DAY:
        return _safe_replace_day(now, BILLING_CYCLE_START_DAY)
    # Step into previous month
    first_of_this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_of_prev_month = first_of_this_month - timedelta(days=1)
    return _safe_replace_day(last_of_prev_month, BILLING_CYCLE_START_DAY)


def billing_period_end(now: Optional[datetime] = None) -> datetime:
    """End of current billing period (= start of next period)."""
    start = billing_period_start(now)
    if start.month == 12:
        next_anchor_seed = start.replace(year=start.year + 1, month=1, day=1)
    else:
        next_anchor_seed = start.replace(month=start.month + 1, day=1)
    return _safe_replace_day(next_anchor_seed, BILLING_CYCLE_START_DAY)


def billing_period_id(now: Optional[datetime] = None) -> str:
    return billing_period_start(now).strftime("%Y-%m-%d")


def billing_period_info() -> dict:
    """Convenience snapshot for UI/logging."""
    start = billing_period_start()
    end = billing_period_end()
    now = _now_utc()
    seconds_left = max(0, (end - now).total_seconds())
    return {
        "start": start,
        "end": end,
        "now": now,
        "days_left": max(1, int(seconds_left / 86400) + 1),
        "days_total": max(1, int((end - start).total_seconds() / 86400)),
    }


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def _key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _load() -> dict:
    if not os.path.exists(USAGE_FILE):
        return {"version": 2, "keys": {}}
    try:
        with open(USAGE_FILE, "r") as f:
            data = json.load(f)
        # Migrate legacy {date, count} format
        if isinstance(data, dict) and "keys" not in data:
            return {"version": 2, "keys": {}}
        data.setdefault("version", 2)
        data.setdefault("keys", {})
        return data
    except (json.JSONDecodeError, IOError):
        return {"version": 2, "keys": {}}


def _save(data: dict) -> None:
    """Persist usage to disk with a small retry loop.

    The repository often lives inside a OneDrive-synced folder which
    occasionally holds the file open while writing.  Retry briefly on
    ``PermissionError``/``OSError`` so we don't lose counter increments.
    """
    last_err: Optional[Exception] = None
    for attempt in range(5):
        try:
            tmp = USAGE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    # Some platforms / FS don't support fsync; ignore.
                    pass
            os.replace(tmp, USAGE_FILE)
            return
        except (PermissionError, OSError) as e:
            last_err = e
            # Tiny back-off: 5ms, 20ms, 80ms, 320ms
            try:
                import time as _time
                _time.sleep(0.005 * (4 ** attempt))
            except Exception:
                pass
    # Last-ditch: write directly (non-atomic) if replace keeps failing.
    try:
        with open(USAGE_FILE, "w") as f:
            json.dump(data, f, indent=2)
    except OSError:
        pass


def _ensure_key(data: dict, key: str, label: str = "") -> dict:
    h = _key_hash(key)
    rec = data["keys"].get(h)
    if rec is None:
        rec = {
            "key_label": label or h[:6],
            "daily": {},
            "monthly": {},
            "exhausted_until": None,
        }
        data["keys"][h] = rec
    elif label and not rec.get("key_label"):
        rec["key_label"] = label
    return rec


# ---------------------------------------------------------------------------
# Per-key API
# ---------------------------------------------------------------------------
def increment_key_usage(key: str, n: int = 1, label: str = "") -> None:
    """Record ``n`` calls against ``key`` in the current daily and monthly buckets."""
    if not key or n <= 0:
        return
    data = _load()
    rec = _ensure_key(data, key, label)
    today = _today_str()
    period = billing_period_id()
    rec["daily"][today] = rec["daily"].get(today, 0) + n
    rec["monthly"][period] = rec["monthly"].get(period, 0) + n
    _save(data)


def get_key_usage(key: str) -> dict:
    """Return current usage snapshot for ``key``."""
    data = _load()
    if not key:
        return {
            "key_label": "?",
            "daily_used": 0, "daily_limit": DEFAULT_DAILY_LIMIT,
            "monthly_used": 0, "monthly_limit": DEFAULT_MONTHLY_LIMIT,
            "exhausted_until": None,
        }
    h = _key_hash(key)
    rec = data["keys"].get(h, {})
    today = _today_str()
    period = billing_period_id()
    return {
        "key_label": rec.get("key_label", h[:6]),
        "daily_used": rec.get("daily", {}).get(today, 0),
        "daily_limit": DEFAULT_DAILY_LIMIT,
        "monthly_used": rec.get("monthly", {}).get(period, 0),
        "monthly_limit": DEFAULT_MONTHLY_LIMIT,
        "exhausted_until": rec.get("exhausted_until"),
    }


def is_key_exhausted(key: str) -> Tuple[bool, str]:
    """Return ``(True, reason)`` if ``key`` is currently unusable.

    Reasons checked, in order:
      * server-marked ``exhausted_until`` is in the future,
      * monthly bucket >= monthly limit,
      * daily bucket >= daily limit.
    """
    if not key:
        return True, "no key"
    u = get_key_usage(key)
    eu = u.get("exhausted_until")
    if eu:
        try:
            until = datetime.fromisoformat(str(eu).replace("Z", "+00:00"))
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            if until > _now_utc():
                return True, f"server-marked exhausted until {until.isoformat()}"
        except Exception:
            pass
    if u["monthly_used"] >= u["monthly_limit"]:
        return True, f"monthly cap ({u['monthly_used']}/{u['monthly_limit']})"
    if u["daily_used"] >= u["daily_limit"]:
        return True, f"daily cap ({u['daily_used']}/{u['daily_limit']})"
    return False, ""


def mark_key_exhausted(key: str, until: datetime, label: str = "") -> None:
    """Flag ``key`` as unusable until ``until``."""
    if not key:
        return
    data = _load()
    rec = _ensure_key(data, key, label)
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    rec["exhausted_until"] = until.astimezone(timezone.utc).isoformat()
    _save(data)


def clear_key_exhaustion(key: str) -> None:
    """Manually clear an exhausted_until timestamp (e.g. after operator action)."""
    if not key:
        return
    data = _load()
    h = _key_hash(key)
    rec = data["keys"].get(h)
    if rec is not None and rec.get("exhausted_until"):
        rec["exhausted_until"] = None
        _save(data)


def parse_resettime_header(value: str) -> Optional[datetime]:
    """Parse Yelp's ``RateLimit-ResetTime`` header (ISO 8601) to UTC datetime."""
    if not value:
        return None
    try:
        # Examples: '2026-05-30T00:00:00+00:00'
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Backwards-compat shim
# ---------------------------------------------------------------------------
def get_yelp_usage() -> dict:
    """Aggregate daily count across all keys (legacy API)."""
    data = _load()
    today = _today_str()
    total = sum(rec.get("daily", {}).get(today, 0) for rec in data["keys"].values())
    return {"date": today, "count": total}


def increment_yelp_calls(n: int = 1) -> None:
    """Legacy entry-point.  No-op now: per-key tracking happens via the pool.

    Kept so that older imports don't crash; new code should call
    :func:`increment_key_usage` (or use :class:`YelpKeyPool`).
    """
    return None


def yelp_calls_remaining() -> int:
    """Aggregate remaining daily across all known keys (legacy)."""
    data = _load()
    today = _today_str()
    if not data["keys"]:
        return DEFAULT_DAILY_LIMIT
    used = sum(rec.get("daily", {}).get(today, 0) for rec in data["keys"].values())
    total_limit = max(1, len(data["keys"])) * DEFAULT_DAILY_LIMIT
    return max(0, total_limit - used)


def yelp_limit_warning() -> Optional[str]:
    """Return a single-line warning if any key is at >= 90% of any cap, else None."""
    data = _load()
    if not data["keys"]:
        return None
    today = _today_str()
    period = billing_period_id()
    msgs: List[str] = []
    for h, rec in data["keys"].items():
        label = rec.get("key_label", h[:6])
        daily_used = rec.get("daily", {}).get(today, 0)
        monthly_used = rec.get("monthly", {}).get(period, 0)
        if monthly_used >= DEFAULT_MONTHLY_LIMIT:
            msgs.append(f"Yelp {label} monthly limit reached ({monthly_used}/{DEFAULT_MONTHLY_LIMIT}).")
        elif monthly_used >= DEFAULT_MONTHLY_LIMIT * WARNING_THRESHOLD:
            msgs.append(f"Yelp {label} monthly: {monthly_used}/{DEFAULT_MONTHLY_LIMIT}.")
        if daily_used >= DEFAULT_DAILY_LIMIT:
            msgs.append(f"Yelp {label} daily limit reached ({daily_used}/{DEFAULT_DAILY_LIMIT}).")
    return " ".join(msgs) if msgs else None


def yelp_usage_summary() -> str:
    """One-line, multi-key summary suitable for st.caption() and TUI."""
    data = _load()
    if not data["keys"]:
        info = billing_period_info()
        return (
            f"Yelp: no usage recorded yet.  Billing period "
            f"{info['start'].date()} -> {info['end'].date()} "
            f"({info['days_left']} days left)."
        )
    today = _today_str()
    period = billing_period_id()
    parts: List[str] = []
    for h, rec in data["keys"].items():
        label = rec.get("key_label", h[:6])
        daily = rec.get("daily", {}).get(today, 0)
        monthly = rec.get("monthly", {}).get(period, 0)
        parts.append(f"{label}: {daily}/{DEFAULT_DAILY_LIMIT}d • {monthly}/{DEFAULT_MONTHLY_LIMIT}m")
    info = billing_period_info()
    return (
        f"Yelp — {' | '.join(parts)} — period ends "
        f"{info['end'].date()} ({info['days_left']}d left)"
    )


# ---------------------------------------------------------------------------
# YelpKeyPool
# ---------------------------------------------------------------------------
class YelpKeyPool:
    """Round-robin Yelp API key pool with per-key exhaustion tracking.

    Typical usage::

        pool = YelpKeyPool.from_env()
        if pool.empty:
            raise SystemExit("no YELP_API_KEY set in .env")

        acquired = pool.acquire()
        if acquired is None:
            wait = pool.soonest_reset()
            time.sleep((wait - now_utc).total_seconds())
        else:
            key, label = acquired
            r = requests.get(url, headers={"Authorization": f"Bearer {key}"})
            pool.record_call(key)            # successful call -> bump counter
            if r.status_code == 429:
                pool.handle_429(key, r)     # mark exhausted, switch keys
    """

    def __init__(self, keys: List[Tuple[str, str]]):
        self._keys = list(keys)  # list of (key, label)
        self._cursor = 0

    # ----- construction ---------------------------------------------------
    @classmethod
    def from_env(cls, env_path: Optional[str] = None) -> "YelpKeyPool":
        """Load keys from .env: ``YELP_API_KEY`` / ``_2`` / ``_3`` (in that order).

        ``.env`` values take precedence over already-set OS environment
        variables (override=True).  This matches user intent: editing
        ``.env`` should change which keys the pipeline uses, even if a
        stale key is still set in the user's shell or Windows env.
        """
        # Resolve which .env file to load
        candidates: List[str] = []
        if env_path:
            candidates.append(env_path)
        candidates += [
            os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.env'),
            os.path.join(os.getcwd(), '.env'),
        ]
        chosen: Optional[str] = next((p for p in candidates if p and os.path.isfile(p)), None)

        # Try python-dotenv first; fall back to manual parser if unavailable.
        loaded = False
        if chosen:
            try:
                from dotenv import load_dotenv  # type: ignore
                load_dotenv(chosen, override=True)
                loaded = True
            except Exception:
                loaded = False
            if not loaded:
                # Minimal .env parser — handles KEY=VALUE lines, ignores
                # comments and blanks, strips matching quotes.
                try:
                    with open(chosen, 'r', encoding='utf-8') as f:
                        for raw in f:
                            line = raw.strip()
                            if not line or line.startswith('#') or '=' not in line:
                                continue
                            k, _, v = line.partition('=')
                            k = k.strip()
                            v = v.strip()
                            if (v.startswith('"') and v.endswith('"')) or (
                                v.startswith("'") and v.endswith("'")
                            ):
                                v = v[1:-1]
                            if k:
                                os.environ[k] = v  # override
                    loaded = True
                except Exception:
                    pass

        keys: List[Tuple[str, str]] = []
        env_specs = [
            ("KEY_1", "YELP_API_KEY"),
            ("KEY_2", "YELP_API_KEY_2"),
            ("KEY_3", "YELP_API_KEY_3"),
        ]
        for label, env_var in env_specs:
            value = (os.getenv(env_var) or "").strip()
            if value:
                # Pre-register label so usage records show friendly name
                data = _load()
                _ensure_key(data, value, label)
                _save(data)
                keys.append((value, label))
        return cls(keys)

    # ----- accessors ------------------------------------------------------
    @property
    def empty(self) -> bool:
        return len(self._keys) == 0

    @property
    def size(self) -> int:
        return len(self._keys)

    @property
    def all_keys(self) -> List[Tuple[str, str]]:
        return list(self._keys)

    def label_for(self, key: str) -> str:
        for k, lbl in self._keys:
            if k == key:
                return lbl
        return _key_hash(key)[:6] if key else "?"

    # ----- core operations -----------------------------------------------
    def acquire(self) -> Optional[Tuple[str, str]]:
        """Return ``(key, label)`` for the next non-exhausted key.

        Returns ``None`` if every key is currently exhausted.
        """
        n = len(self._keys)
        if n == 0:
            return None
        for _ in range(n):
            key, label = self._keys[self._cursor % n]
            self._cursor += 1
            exhausted, _reason = is_key_exhausted(key)
            if not exhausted:
                return key, label
        return None

    def record_call(self, key: str, n: int = 1) -> None:
        increment_key_usage(key, n, self.label_for(key))

    def mark_exhausted(self, key: str, until: Optional[datetime] = None) -> None:
        """Flag ``key`` as exhausted until ``until`` (default: end of billing period)."""
        if until is None:
            until = billing_period_end()
        mark_key_exhausted(key, until, self.label_for(key))

    def handle_429(self, key: str, response) -> datetime:
        """Process a 429 from Yelp.

        Reads the ``RateLimit-ResetTime`` header if present, otherwise falls
        back to the earlier of (next UTC midnight, billing period end).
        Returns the chosen exhaustion deadline.
        """
        until: Optional[datetime] = None
        try:
            header = response.headers.get("RateLimit-ResetTime") or response.headers.get(
                "ratelimit-resettime"
            )
            until = parse_resettime_header(header) if header else None
        except Exception:
            until = None

        now = _now_utc()
        next_midnight_utc = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        period_end = billing_period_end(now)

        # If the body says ACCESS_LIMIT_REACHED, this is a hard cap (likely monthly)
        # and we should treat the period_end as an upper bound.
        is_hard_cap = False
        try:
            body = response.json() if hasattr(response, "json") else {}
            err_code = (body.get("error") or {}).get("code", "") if isinstance(body, dict) else ""
            if err_code == "ACCESS_LIMIT_REACHED":
                is_hard_cap = True
        except Exception:
            pass

        if until is None:
            until = period_end if is_hard_cap else next_midnight_utc
        # Sanity bound
        if until < now + timedelta(seconds=30):
            until = now + timedelta(minutes=10)

        self.mark_exhausted(key, until=until)
        return until

    def soonest_reset(self) -> Optional[datetime]:
        """When (UTC) at least one key is expected to become available again."""
        if not self._keys:
            return None
        now = _now_utc()
        candidates: List[datetime] = []
        next_midnight = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        period_end = billing_period_end(now)
        for key, _ in self._keys:
            u = get_key_usage(key)
            eu = u.get("exhausted_until")
            if eu:
                try:
                    dt = datetime.fromisoformat(str(eu).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    candidates.append(dt)
                except Exception:
                    pass
            # If only daily-cap is hit (monthly room remains), the next midnight unlocks it
            if u["monthly_used"] < u["monthly_limit"] and u["daily_used"] >= u["daily_limit"]:
                candidates.append(next_midnight)
        if not candidates:
            candidates.append(next_midnight)
        # Cap by period_end (anything beyond is useless to wait for; period reset would unlock all)
        candidates.append(period_end)
        return min(candidates)

    # ----- monitoring -----------------------------------------------------
    def status(self) -> List[dict]:
        """Per-key snapshot suitable for TUI display."""
        out: List[dict] = []
        for key, label in self._keys:
            u = get_key_usage(key)
            exh, reason = is_key_exhausted(key)
            out.append({
                "label": label,
                "daily_used": u["daily_used"],
                "daily_limit": u["daily_limit"],
                "monthly_used": u["monthly_used"],
                "monthly_limit": u["monthly_limit"],
                "exhausted": exh,
                "reason": reason,
                "exhausted_until": u.get("exhausted_until"),
            })
        return out

    def total_monthly_remaining(self) -> int:
        return sum(
            max(0, s["monthly_limit"] - s["monthly_used"]) for s in self.status()
        )

    def total_daily_remaining(self) -> int:
        return sum(
            max(0, s["daily_limit"] - s["daily_used"]) for s in self.status()
        )
