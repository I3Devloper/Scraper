import requests
import pandas as pd
import streamlit as st
import time
import os
import sys

from logging_config import get_logger

logger = get_logger("yelp_scraper")

script_dir = os.path.dirname(os.path.abspath(__file__))
if script_dir not in sys.path:
    sys.path.insert(0, script_dir)

from format_csv import format_csv
from rate_limiter import yelp_limit_warning


def scrape_website(search_info, progress_callback=None):
    """
    Search Yelp with subcategory splitting for maximum coverage.
    search_info['categories'] should be a list of aliases (not titles).
    Each alias is searched separately and results are deduplicated by business ID.

    search_info should provide either:
      - 'pool': a YelpKeyPool (preferred — handles per-request rotation + 429 switching), or
      - 'api_key': a single key string (legacy fallback)
    """
    category_aliases = search_info.get("categories", [])

    if not category_aliases:
        businesses = _fetch_businesses(search_info)
        try:
            return format_csv(businesses)
        except Exception as e:
            return f'Error: CSV file generation failed. {e}'

    all_businesses = {}
    total_cats = len(category_aliases)
    rate_limited = False
    failed_searches = 0

    for idx, alias in enumerate(category_aliases):
        if rate_limited:
            break

        warning = yelp_limit_warning()
        if warning:
            st.warning(warning)
            if 'limit reached' in warning.lower():
                rate_limited = True
                break

        search_single = {
            'term': search_info.get('term', ''),
            'location': search_info['location'],
            'categories': [alias],
            'pool': search_info.get('pool'),
            'api_key': search_info.get('api_key'),
        }

        try:
            businesses = _fetch_businesses(search_single)
        except Exception as e:
            failed_searches += 1
            continue

        for biz in businesses:
            if biz['id'] not in all_businesses:
                all_businesses[biz['id']] = biz

        if progress_callback:
            progress_callback(idx + 1, total_cats, len(all_businesses), alias)

        if idx < total_cats - 1:
            time.sleep(0.3)

    if not all_businesses:
        return 'Error: No businesses found across any of the selected categories.'

    summary = f"Completed: {len(all_businesses)} unique businesses from {total_cats - failed_searches} categories"
    if failed_searches:
        summary += f" ({failed_searches} failed)"
    st.success(summary)

    try:
        return format_csv(list(all_businesses.values()))
    except Exception as e:
        return f'Error: CSV file generation failed. {e}'


def _acquire_key(search_info):
    """Return (key, label) using pool if available, else fall back to api_key."""
    pool = search_info.get('pool')
    if pool is not None:
        acquired = pool.acquire()
        if acquired is None:
            return None, None
        return acquired
    legacy = search_info.get('api_key', '')
    return (legacy, 'KEY_1') if legacy else (None, None)


def _record_call(search_info, key):
    pool = search_info.get('pool')
    if pool is not None and key:
        pool.record_call(key)


def _handle_429(search_info, key, response):
    """Mark current key exhausted and try to acquire a new one. Returns (key, label) or (None, None)."""
    pool = search_info.get('pool')
    if pool is None or not key:
        return None, None
    pool.handle_429(key, response)
    nxt = pool.acquire()
    return nxt if nxt else (None, None)


def _fetch_businesses(search_info):
    """Silently fetch businesses from Yelp API. No Streamlit output. Returns list of business dicts."""
    url = 'https://api.yelp.com/v3/businesses/search'

    api_key, key_label = _acquire_key(search_info)
    if not api_key:
        logger.warning("No Yelp API key available (pool exhausted or no key set)")
        return []

    params = {
        'term': search_info.get('term', ''),
        'location': search_info['location'],
        'categories': search_info.get('categories', []),
        'limit': 50,
    }

    offset = 0
    results = []
    hard_limit = 240

    while True:
        params['offset'] = offset
        headers = {'Authorization': f'Bearer {api_key}'}
        response = requests.get(url, headers=headers, params=params, timeout=30)
        _record_call(search_info, api_key)

        if response.status_code == 429:
            api_key, key_label = _handle_429(search_info, api_key, response)
            if not api_key:
                logger.warning("All keys exhausted mid-search; returning partial results")
                break
            continue
        if response.status_code != 200:
            break

        data = response.json()
        businesses = data.get("businesses", [])

        if not businesses:
            break

        for business in businesses:
            categories_list = [c['title'] for c in business.get("categories", [])]
            # Note: Yelp HTML scraping for website URLs is blocked (403 JS challenge).
            # Website URLs are discovered in Step 3 via DuckDuckGo search.
            website_url = ""

            business_info = {
                "id": business["id"],
                "business_title": business["name"],
                "alias": business.get("alias", ""),
                "categories": categories_list,
                "address": business["location"]["address1"],
                "city": business["location"]["city"],
                "state": business["location"]["state"],
                "country": business["location"]["country"],
                "zip_code": business["location"]["zip_code"],
                "display_address": business["location"]["display_address"],
                "phone": business.get("phone", ""),
                "display_phone": business.get("display_phone", ""),
                "business_website": website_url
            }
            results.append(business_info)

        if len(businesses) < params["limit"]:
            break

        offset += params["limit"]
        if offset == 200:
            params["limit"] = 40

        if len(results) >= hard_limit:
            break

        if offset >= 1000:
            break

    return results
