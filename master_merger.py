"""Headless category merge engine — extracted from dedup_append.py (no Streamlit).

Bidirectional merge: listing categories → master, master categories → listing.
Tracks phones, timestamps, and returns new businesses for silver_v2 append.
"""
import os
import re
import time
import pandas as pd
from datetime import datetime
from typing import Callable, Optional

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
MASTER_PATH = os.path.join(PROJECT_ROOT, 'data', 'silver', 'category_master.csv')
SILVER_V2_PATH = os.path.join(PROJECT_ROOT, 'data', 'silver', 'new_testing_silver_v2.csv')

CATEGORY_COL_PREFIX = 'Listing Category '

SILVER_COLUMNS = [
    'Listing Title', 'Listing Email', 'Listing URL', 'Listing Address',
    'Listing Short Description', 'Listing Long Description'
]


def _retry_with_backoff(func: Callable, operation_name: str, max_retries: int = 5, log_func: Optional[Callable] = None):
    """Execute a file operation with exponential backoff retry on PermissionError/OSError."""
    delays = [1, 2, 4, 8, 16]
    last_exc = None
    for attempt in range(max_retries):
        try:
            return func()
        except (PermissionError, OSError) as e:
            last_exc = e
            if attempt < max_retries - 1:
                delay = delays[attempt]
                msg = f'Retry {attempt + 1}/{max_retries} for {operation_name} ({e.strerror or "file locked"}, waiting {delay}s...)'
                if log_func:
                    log_func(msg, 'WARN')
                time.sleep(delay)
    raise last_exc


def _make_key(title: str, address: str) -> str:
    return f"{str(title).strip().lower()}|{str(address).strip().lower()}"


def _get_category_cols(df: pd.DataFrame):
    cols = [c for c in df.columns if c.startswith(CATEGORY_COL_PREFIX)]
    def _sort_key(c):
        try:
            return int(c.replace(CATEGORY_COL_PREFIX, ''))
        except ValueError:
            return 9999
    return sorted(cols, key=_sort_key)


def _extract_categories(row, cat_cols):
    cats = []
    for c in cat_cols:
        val = str(row.get(c, '')).strip()
        if val and val.upper() not in ('NAN', 'NONE', ''):
            cats.append(val)
    return cats


def _set_categories(row_dict, cat_cols, categories):
    for c in cat_cols:
        row_dict[c] = ''
    for i, cat in enumerate(categories):
        if i < len(cat_cols):
            row_dict[cat_cols[i]] = cat


def _normalize_phone(phone):
    digits = re.sub(r'\D', '', str(phone))
    return digits if len(digits) >= 7 else ''


def _load_or_create_master(path: str, max_cats: int = 20) -> pd.DataFrame:
    cols = _build_master_cols(max_cats)
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        df = pd.read_csv(path, keep_default_na=False)
        for c in cols:
            if c not in df.columns:
                df[c] = ''
        return df[cols]
    return pd.DataFrame(columns=cols)


def _build_master_cols(max_cats: int = 20):
    cats = [f"{CATEGORY_COL_PREFIX}{i}" for i in range(1, max_cats + 1)]
    return ['Listing Title', 'Listing Address'] + cats + ['Past Phones', 'Last Updated']


def _ensure_category_columns(df: pd.DataFrame, needed: int) -> pd.DataFrame:
    current = len(_get_category_cols(df))
    for i in range(current + 1, needed + 1):
        col = f"{CATEGORY_COL_PREFIX}{i}"
        if col not in df.columns:
            df[col] = ''
    return df


def merge_with_master(listing_df: pd.DataFrame, master_path: str = MASTER_PATH, log_func: Optional[Callable] = None) -> tuple:
    """Bidirectional category merge between listing_df and category_master.csv.

    Returns:
        (updated_listing_df, new_businesses_for_silver, master_stats)
        - updated_listing_df: listing with merged categories
        - new_businesses_for_silver: list of dicts for silver_v2 append
        - master_stats: dict with counts
    """
    listing_df = listing_df.copy()
    listing_df = _ensure_category_columns(listing_df, 20)
    listing_cat_cols = _get_category_cols(listing_df)

    # Build silver_v2 key set for dedup
    silver_keys = set()
    if os.path.isfile(SILVER_V2_PATH) and os.path.getsize(SILVER_V2_PATH) > 0:
        silver_df = _retry_with_backoff(
            lambda: pd.read_csv(SILVER_V2_PATH, keep_default_na=False),
            'silver_v2.csv read',
            log_func=log_func
        )
        for _, row in silver_df.iterrows():
            key = _make_key(row.get('Listing Title', ''), row.get('Listing Address', ''))
            if key and key != '|':
                silver_keys.add(key)

    # Load master
    max_cats_needed = 20
    master_lookup = {}
    master_cat_cols = []

    if os.path.isfile(master_path) and os.path.getsize(master_path) > 0:
        master_df = _retry_with_backoff(
            lambda: pd.read_csv(master_path, keep_default_na=False),
            'category_master.csv read',
            log_func=log_func
        )
        master_cat_cols = _get_category_cols(master_df)
        for _, row in master_df.iterrows():
            key = _make_key(row['Listing Title'], row['Listing Address'])
            master_lookup[key] = row.to_dict()
            max_cats_needed = max(max_cats_needed, len(master_cat_cols))
    else:
        master_df = pd.DataFrame()

    # Pre-scan to determine max categories needed
    for _, row in listing_df.iterrows():
        current_cats = _extract_categories(row, listing_cat_cols)
        key = _make_key(row['Listing Title'], row['Listing Address'])
        if key in master_lookup:
            master_cats = _extract_categories(master_lookup[key], master_cat_cols)
            merged = master_cats + [c for c in current_cats if c.lower() not in {m.lower() for m in master_cats}]
            max_cats_needed = max(max_cats_needed, len(merged))
        else:
            max_cats_needed = max(max_cats_needed, len(current_cats))

    listing_df = _ensure_category_columns(listing_df, max_cats_needed)
    listing_cat_cols = _get_category_cols(listing_df)
    all_master_cat_cols = [f"{CATEGORY_COL_PREFIX}{i}" for i in range(1, max_cats_needed + 1)]

    for mrow in master_lookup.values():
        for c in all_master_cat_cols:
            if c not in mrow:
                mrow[c] = ''

    new_to_master_count = 0
    restored_to_listing_count = 0
    new_businesses = []

    for idx, row in listing_df.iterrows():
        title = str(row.get('Listing Title', '')).strip()
        address = str(row.get('Listing Address', '')).strip()
        key = _make_key(title, address)
        current_cats = _extract_categories(row, listing_cat_cols)
        phone = str(row.get('Listing Phone', '')).strip()
        norm_phone = _normalize_phone(phone)

        if key in master_lookup:
            master_row = master_lookup[key]
            master_cats = _extract_categories(master_row, all_master_cat_cols)

            new_to_master = [c for c in current_cats if c.lower() not in {m.lower() for m in master_cats}]
            missing_in_listing = [c for c in master_cats if c.lower() not in {l.lower() for l in current_cats}]

            merged_listing = current_cats + missing_in_listing
            merged_master = master_cats + new_to_master

            _set_categories(listing_df.loc[idx], listing_cat_cols, merged_listing)
            _set_categories(master_lookup[key], all_master_cat_cols, merged_master)

            past_phones = str(master_lookup[key].get('Past Phones', '')).strip()
            existing_phones = [p.strip() for p in past_phones.split('|') if p.strip()]
            existing_norms = {_normalize_phone(p) for p in existing_phones}
            if norm_phone and norm_phone not in existing_norms:
                existing_phones.append(phone)
                master_lookup[key]['Past Phones'] = ' | '.join(existing_phones)

            master_lookup[key]['Last Updated'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

            if missing_in_listing:
                restored_to_listing_count += len(missing_in_listing)
            if new_to_master:
                new_to_master_count += len(new_to_master)
        else:
            master_lookup[key] = {}
            _set_categories(master_lookup[key], all_master_cat_cols, current_cats)
            master_lookup[key]['Listing Title'] = title
            master_lookup[key]['Listing Address'] = address
            master_lookup[key]['Past Phones'] = phone if norm_phone else ''
            master_lookup[key]['Last Updated'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            new_to_master_count += len(current_cats)

        if key not in silver_keys:
            new_businesses.append({
                'Listing Title': title,
                'Listing Email': '',
                'Listing URL': '',
                'Listing Address': address,
                'Listing Short Description': '',
                'Listing Long Description': ''
            })

    # Save updated master
    master_cols = _build_master_cols(max_cats_needed)
    master_records = []
    for key, mrow in master_lookup.items():
        record = {c: mrow.get(c, '') for c in master_cols}
        master_records.append(record)
    if master_records:
        os.makedirs(os.path.dirname(master_path), exist_ok=True)
        master_out = pd.DataFrame(master_records, columns=master_cols)
        _retry_with_backoff(
            lambda: master_out.to_csv(master_path, index=False),
            'category_master.csv write',
            log_func=log_func
        )

    stats = {
        'total_in_listing': len(listing_df),
        'new_to_silver': len(new_businesses),
        'new_to_master': new_to_master_count,
        'restored_to_listing': restored_to_listing_count,
        'total_in_master': len(master_lookup),
    }

    return listing_df, new_businesses, stats
