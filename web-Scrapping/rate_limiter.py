"""Yelp Fusion API rate limiter — tracks daily usage (free tier = 5000 calls/day)."""
import json
import os
from datetime import datetime

USAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'yelp_usage.json')
DAILY_LIMIT = 5000
WARNING_THRESHOLD = 0.9  # warn at 90%


def _load_usage():
    if not os.path.exists(USAGE_FILE):
        return {}
    try:
        with open(USAGE_FILE, 'r') as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        return {}


def _save_usage(data):
    try:
        with open(USAGE_FILE, 'w') as f:
            json.dump(data, f)
    except IOError:
        pass


def _today_str():
    return datetime.now().strftime('%Y-%m-%d')


def get_yelp_usage():
    """Return dict with {date: count, last_reset: date}."""
    usage = _load_usage()
    today = _today_str()
    if usage.get('date') != today:
        usage = {'date': today, 'count': 0}
        _save_usage(usage)
    return usage


def increment_yelp_calls(n=1):
    """Increment the daily Yelp call counter by n."""
    usage = get_yelp_usage()
    usage['count'] = usage.get('count', 0) + n
    _save_usage(usage)
    return usage['count']


def yelp_calls_remaining():
    usage = get_yelp_usage()
    return max(0, DAILY_LIMIT - usage.get('count', 0))


def yelp_limit_warning():
    """Return a warning string if approaching limit, else None."""
    usage = get_yelp_usage()
    count = usage.get('count', 0)
    if count >= DAILY_LIMIT:
        return f"Yelp API daily limit reached ({count}/{DAILY_LIMIT}). Scraping will fail until tomorrow."
    if count >= DAILY_LIMIT * WARNING_THRESHOLD:
        return f"Yelp API warning: {count}/{DAILY_LIMIT} calls used today ({(count/DAILY_LIMIT)*100:.0f}%)."
    return None


def yelp_usage_summary():
    """Return a one-line summary for UI display."""
    usage = get_yelp_usage()
    count = usage.get('count', 0)
    return f"Yelp: {count}/{DAILY_LIMIT} calls today"
