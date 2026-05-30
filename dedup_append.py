import streamlit as st
import pandas as pd
import os
import shutil
import re
from datetime import datetime

from logging_config import get_logger

logger = get_logger("dedup_append")

# ── Paths ────────────────────────────────────────────────────────────────────
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
LISTING_FILES_DIR = os.path.join(PROJECT_ROOT, 'data', 'raw')
SILVER_V2_PATH = os.path.join(PROJECT_ROOT, 'data', 'silver', 'new_testing_silver_v2.csv')
MASTER_PATH = os.path.join(PROJECT_ROOT, 'data', 'silver', 'category_master.csv')

SILVER_COLUMNS = [
    'Listing Title', 'Listing Email', 'Listing URL', 'Listing Address',
    'Listing Short Description', 'Listing Long Description'
]

CATEGORY_COL_PREFIX = 'Listing Category '

def _build_master_cols(max_cats: int = 20):
    cats = [f"{CATEGORY_COL_PREFIX}{i}" for i in range(1, max_cats + 1)]
    return ['Listing Title', 'Listing Address'] + cats + ['Past Phones', 'Last Updated']

# ── Helpers ──────────────────────────────────────────────────────────────────
def _timestamp() -> str:
    return datetime.now().strftime('%Y%m%d_%H%M%S')

def _backup_file(path: str):
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        base, ext = os.path.splitext(path)
        backup_path = f"{base}_backup_{_timestamp()}{ext}"
        shutil.copy2(path, backup_path)
        return backup_path
    return None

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
    """Write categories into row_dict for given cat_cols, left-aligned."""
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

def _ensure_category_columns(df: pd.DataFrame, needed: int) -> pd.DataFrame:
    """Ensure df has at least 'needed' Listing Category N columns."""
    current = len(_get_category_cols(df))
    for i in range(current + 1, needed + 1):
        col = f"{CATEGORY_COL_PREFIX}{i}"
        if col not in df.columns:
            df[col] = ''
    return df


# ── Page ─────────────────────────────────────────────────────────────────────
st.title("🔄 Step 2: Dedup & Append")
st.markdown("Compare scraped listings against `new_testing_silver_v2.csv`, merge categories via the **Category Master**, and append new businesses.")

# Phase A: Load data
st.subheader("Phase A: Load Data")

listing_csv_path = None

if st.session_state.get('last_saved_csv_path') and os.path.isfile(st.session_state.last_saved_csv_path):
    listing_csv_path = st.session_state.last_saved_csv_path
    st.info(f"Auto-detected listing CSV: `{listing_csv_path}`")

st.markdown("#### Or manually select a listing CSV")
manual_files = []
if os.path.isdir(LISTING_FILES_DIR):
    for root, _, files in os.walk(LISTING_FILES_DIR):
        for f in files:
            if f.endswith('.csv'):
                manual_files.append(os.path.join(root, f))

selected_manual = st.selectbox(
    "Browse Listing Files/",
    options=['-- auto-detected --'] + manual_files,
    index=0,
    format_func=lambda x: os.path.relpath(x, PROJECT_ROOT) if x != '-- auto-detected --' else x,
    key='manual_listing_select'
)

if selected_manual != '-- auto-detected --':
    listing_csv_path = selected_manual

if not listing_csv_path:
    st.warning("Please run Step 1 (Web Scraper) first, or manually select a listing CSV.")
    st.stop()

if not os.path.isfile(listing_csv_path):
    st.error(f"Listing CSV not found: {listing_csv_path}")
    st.stop()

listing_df = pd.read_csv(listing_csv_path, keep_default_na=False)
if listing_df.empty:
    st.error("Listing CSV is empty.")
    st.stop()

# Ensure category columns exist in listing
listing_df = _ensure_category_columns(listing_df, 20)

if not os.path.isfile(SILVER_V2_PATH):
    os.makedirs(os.path.dirname(SILVER_V2_PATH), exist_ok=True)
    pd.DataFrame(columns=SILVER_COLUMNS).to_csv(SILVER_V2_PATH, index=False)
    st.info("Created new `new_testing_silver_v2.csv` (did not exist).")

silver_df = pd.read_csv(SILVER_V2_PATH, keep_default_na=False)

st.success(f"Loaded listing CSV: **{len(listing_df)}** rows")
st.success(f"Loaded silver_v2: **{len(silver_df)}** rows")

# Phase B & C: Merge categories and track against master
st.subheader("Phase B/C: Category Merge & Master Sync")

listing_cat_cols = _get_category_cols(listing_df)

# Build silver lookup
silver_df['_dup_key'] = silver_df['Listing Title'].astype(str).str.strip().str.lower() + '|' + silver_df['Listing Address'].astype(str).str.strip().str.lower()
silver_keys = set(silver_df['_dup_key'])

# Determine max categories needed across listing + existing master
max_cats_needed = 20
master_lookup = {}

if os.path.isfile(MASTER_PATH) and os.path.getsize(MASTER_PATH) > 0:
    master_df = pd.read_csv(MASTER_PATH, keep_default_na=False)
    master_cat_cols = _get_category_cols(master_df)
    for _, row in master_df.iterrows():
        key = _make_key(row['Listing Title'], row['Listing Address'])
        master_lookup[key] = row.to_dict()
        max_cats_needed = max(max_cats_needed, len(master_cat_cols))
else:
    master_df = pd.DataFrame()
    master_cat_cols = []

for _, row in listing_df.iterrows():
    current_cats = _extract_categories(row, listing_cat_cols)
    key = _make_key(row['Listing Title'], row['Listing Address'])
    if key in master_lookup:
        master_cats = _extract_categories(master_lookup[key], master_cat_cols)
        new_to_master = [c for c in current_cats if c.lower() not in {m.lower() for m in master_cats}]
        missing_in_listing = [c for c in master_cats if c.lower() not in {l.lower() for l in current_cats}]
        merged = master_cats + new_to_master
        max_cats_needed = max(max_cats_needed, len(merged))
    else:
        max_cats_needed = max(max_cats_needed, len(current_cats))

# Ensure both listing and master have enough columns
listing_df = _ensure_category_columns(listing_df, max_cats_needed)
listing_cat_cols = _get_category_cols(listing_df)

# Ensure every master entry has keys for all category columns
all_master_cat_cols = [f"{CATEGORY_COL_PREFIX}{i}" for i in range(1, max_cats_needed + 1)]
for mrow in master_lookup.values():
    for c in all_master_cat_cols:
        if c not in mrow:
            mrow[c] = ''

preview_rows = []
new_to_master_count = 0
restored_to_listing_count = 0
new_businesses_mask = []

# Process each row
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

        # Bidirectional merge
        new_to_master = [c for c in current_cats if c.lower() not in {m.lower() for m in master_cats}]
        missing_in_listing = [c for c in master_cats if c.lower() not in {l.lower() for l in current_cats}]

        merged_listing = current_cats + missing_in_listing
        merged_master = master_cats + new_to_master

        # Update listing row (must update via dict then assign back to DataFrame)
        row_dict = listing_df.loc[idx].to_dict()
        _set_categories(row_dict, listing_cat_cols, merged_listing)
        for c in listing_cat_cols:
            listing_df.at[idx, c] = row_dict.get(c, '')

        # Update master row
        master_lookup[key] = dict(master_row)
        _set_categories(master_lookup[key], all_master_cat_cols, merged_master)

        # Update phone in master
        past_phones = str(master_lookup[key].get('Past Phones', '')).strip()
        existing_phones = [p.strip() for p in past_phones.split('|') if p.strip()]
        existing_norms = {_normalize_phone(p) for p in existing_phones}
        if norm_phone and norm_phone not in existing_norms:
            existing_phones.append(phone)
            master_lookup[key]['Past Phones'] = ' | '.join(existing_phones)

        master_lookup[key]['Last Updated'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        if new_to_master or missing_in_listing:
            preview_rows.append({
                'Business': title,
                'Master Categories': '\n'.join([f'Cat{i+1}: {c}' for i, c in enumerate(master_cats)]) if master_cats else '(none)',
                'Listing Categories': '\n'.join([f'Cat{i+1}: {c}' for i, c in enumerate(current_cats)]) if current_cats else '(none)',
                'Restored to Listing': '\n'.join([f'Cat{i+1}: {c}' for i, c in enumerate(missing_in_listing)]) if missing_in_listing else '(none)',
                'Added to Master': '\n'.join([f'Cat{i+1}: {c}' for i, c in enumerate(new_to_master)]) if new_to_master else '(none)',
                'Past Phones': master_lookup[key].get('Past Phones', '')
            })

        if missing_in_listing:
            restored_to_listing_count += len(missing_in_listing)
        if new_to_master:
            new_to_master_count += len(new_to_master)

    else:
        # New to master
        master_lookup[key] = {}
        _set_categories(master_lookup[key], all_master_cat_cols, current_cats)
        master_lookup[key]['Listing Title'] = title
        master_lookup[key]['Listing Address'] = address
        master_lookup[key]['Past Phones'] = phone if norm_phone else ''
        master_lookup[key]['Last Updated'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        new_to_master_count += len(current_cats)

    # Check silver_v2 duplicate
    new_businesses_mask.append(key not in silver_keys)

# ── Save category master only when user clicks Append (deferred) ─────────────
master_cols = _build_master_cols(max_cats_needed)
master_records = []
for key, mrow in master_lookup.items():
    record = {c: mrow.get(c, '') for c in master_cols}
    master_records.append(record)
master_out = pd.DataFrame(master_records, columns=master_cols)

listing_df['is_new_for_silver'] = new_businesses_mask
new_businesses = listing_df[listing_df['is_new_for_silver']].copy()
duplicates_for_silver = listing_df[~listing_df['is_new_for_silver']].copy()

if preview_rows:
    st.markdown("#### Category Merge Preview (changes only)")
    st.dataframe(pd.DataFrame(preview_rows), width='stretch')
else:
    st.info("No category changes needed — all categories already in sync with master.")

col1, col2, col3 = st.columns(3)
col1.metric("✅ New for silver_v2", len(new_businesses))
col2.metric("🔄 Already in silver_v2", len(duplicates_for_silver))
col3.metric("📊 Total in master", len(master_lookup))
st.caption(f"Category master will be saved when you click Append ({len(master_lookup)} entries pending)")

# Phase D: Append new businesses to silver_v2
st.subheader("Phase D: Append New Businesses to Silver V2")

if len(new_businesses) == 0:
    st.info("No new businesses to append to silver_v2.")
else:
    new_silver_rows = []
    for _, row in new_businesses.iterrows():
        new_silver_rows.append({
            'Listing Title': row['Listing Title'],
            'Listing Email': '',
            'Listing URL': row.get('Listing URL', ''),
            'Listing Address': row['Listing Address'],
            'Listing Short Description': '',
            'Listing Long Description': ''
        })
    new_silver_df = pd.DataFrame(new_silver_rows)

    if st.button("➡️ Append to new_testing_silver_v2.csv", type="primary"):
        with st.spinner("Saving changes..."):
            # Backups
            lb = _backup_file(listing_csv_path)
            sb = _backup_file(SILVER_V2_PATH)
            if lb: st.caption(f"Listing backup: `{os.path.basename(lb)}`")
            if sb: st.caption(f"Silver backup: `{os.path.basename(sb)}`")

            # Save category master (only on explicit user action)
            if len(master_out) > 0:
                _backup_file(MASTER_PATH)
                master_out.to_csv(MASTER_PATH, index=False)

            # Save updated listing CSV (drop helper columns)
            out_listing = listing_df.drop(columns=['is_new_for_silver'], errors='ignore')
            out_listing.to_csv(listing_csv_path, index=False)

            # Append to silver_v2
            file_exists = os.path.isfile(SILVER_V2_PATH) and os.path.getsize(SILVER_V2_PATH) > 0
            new_silver_df.to_csv(
                SILVER_V2_PATH,
                mode='a',
                index=False,
                header=not file_exists,
                encoding='utf-8'
            )

        st.success(f"✅ {len(new_silver_df)} new businesses appended to `new_testing_silver_v2.csv`")
        if restored_to_listing_count:
            st.info(f"🔄 {restored_to_listing_count} categories restored to listing CSV from master")
        if new_to_master_count:
            st.info(f"📊 {new_to_master_count} categories added/updated in category master")

        if st.button("➡️ Proceed to Bayouhub Scraper"):
            st.switch_page("bayouhub/scraper_app.py")
