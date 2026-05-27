"""Headless silver_v2 appender — extracted from generate_csv_file.py (no Streamlit).

Appends new businesses to new_testing_silver_v2.csv with dedup by title|address|url.
"""
import os
import time
import pandas as pd
from typing import Callable, Optional

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
SILVER_V2_PATH = os.path.join(PROJECT_ROOT, 'data', 'silver', 'new_testing_silver_v2.csv')

BAYOUHUB_COLUMNS = [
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


def _clean_value(val):
    if pd.isna(val):
        return ''
    val = str(val).strip()
    return val if val else ''


def append_to_silver(new_businesses: list, silver_path: str = SILVER_V2_PATH, log_func: Optional[Callable] = None) -> dict:
    """Append new businesses to silver_v2 CSV with dedup.

    Args:
        new_businesses: list of dicts with silver columns
        silver_path: path to new_testing_silver_v2.csv

    Returns:
        dict with 'appended', 'skipped', 'total_rows' counts
    """
    if not new_businesses:
        return {'appended': 0, 'skipped': 0, 'total_rows': 0}

    bayou_data = pd.DataFrame(new_businesses)

    for col in BAYOUHUB_COLUMNS:
        if col not in bayou_data.columns:
            bayou_data[col] = ''

    bayou_data = bayou_data[[c for c in BAYOUHUB_COLUMNS if c in bayou_data.columns]]

    for col in bayou_data.columns:
        bayou_data[col] = bayou_data[col].apply(_clean_value)

    bayou_data['_dup_key'] = (
        bayou_data['Listing Title'].str.lower().str.strip() + '|' +
        bayou_data['Listing Address'].str.lower().str.strip() + '|' +
        bayou_data['Listing URL'].str.lower().str.strip()
    )

    existing_keys = set()
    existing_rows = 0
    if os.path.isfile(silver_path) and os.path.getsize(silver_path) > 0:
        existing = _retry_with_backoff(
            lambda: pd.read_csv(silver_path, encoding='utf-8', keep_default_na=False),
            'silver_v2.csv read',
            log_func=log_func
        )
        existing['_dup_key'] = (
            existing['Listing Title'].astype(str).str.lower().str.strip() + '|' +
            existing['Listing Address'].astype(str).str.lower().str.strip() + '|' +
            existing['Listing URL'].astype(str).str.lower().str.strip()
        )
        existing_keys = set(existing['_dup_key'])
        existing_rows = len(existing)

    new_rows = bayou_data[~bayou_data['_dup_key'].isin(existing_keys)].copy()
    new_rows = new_rows.drop(columns=['_dup_key'])
    skipped = len(bayou_data) - len(new_rows)

    if new_rows.empty:
        return {'appended': 0, 'skipped': skipped, 'total_rows': existing_rows}

    os.makedirs(os.path.dirname(silver_path), exist_ok=True)
    file_exists = os.path.isfile(silver_path) and os.path.getsize(silver_path) > 0

    def _write_csv():
        new_rows.to_csv(
            silver_path,
            mode='a',
            index=False,
            header=not file_exists,
            encoding='utf-8'
        )

    _retry_with_backoff(_write_csv, 'silver_v2.csv write', log_func=log_func)

    new_total = existing_rows + len(new_rows)
    return {'appended': len(new_rows), 'skipped': skipped, 'total_rows': new_total}
