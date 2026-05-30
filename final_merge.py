import streamlit as st
import pandas as pd
import os
import re
from datetime import datetime

from logging_config import get_logger

logger = get_logger("final_merge")

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
LISTING_FILES_DIR = os.path.join(PROJECT_ROOT, 'data', 'raw')
SILVER_OUTPUT_PATH = os.path.join(PROJECT_ROOT, 'data', 'silver', 'silver_output.csv')
MASTER_PATH = os.path.join(PROJECT_ROOT, 'data', 'silver', 'category_master.csv')
CLEANED_FINAL_PATH = os.path.join(PROJECT_ROOT, 'data', 'silver', 'final_cleaned', 'cleaned_final.csv')

CATEGORY_COL_PREFIX = 'Listing Category '

ENRICHMENT_FIELDS = ['Listing Email', 'Listing URL', 'Listing Short Description', 'Listing Long Description']


def _make_key(title, address):
    return f"{str(title).strip().lower()}|{str(address).strip().lower()}"


def _extract_categories(row):
    cats = []
    for col in sorted(row.keys(), key=lambda c: int(c.replace(CATEGORY_COL_PREFIX, '')) if c.startswith(CATEGORY_COL_PREFIX) and c.replace(CATEGORY_COL_PREFIX, '').isdigit() else 9999):
        if col.startswith(CATEGORY_COL_PREFIX):
            val = str(row.get(col, '')).strip()
            if val and val.upper() not in ('NAN', 'NONE', ''):
                cats.append(val)
    return cats


def _set_categories(row_dict, categories):
    # Write all categories up to however many exist (not capped at 5)
    max_cats = max(len(categories), 5)
    for i in range(1, max_cats + 1):
        row_dict[f"{CATEGORY_COL_PREFIX}{i}"] = ''
    for i, cat in enumerate(categories, start=1):
        row_dict[f"{CATEGORY_COL_PREFIX}{i}"] = cat


def _normalize_phone(phone):
    digits = re.sub(r'\D', '', str(phone))
    return digits if len(digits) >= 7 else ''


def _is_blank_or_na(val):
    if pd.isna(val):
        return True
    s = str(val).strip()
    return s == '' or s.upper() in ('N/A', 'NA', 'SCRAPE_FAILED')


def _is_backup_file(filename):
    return '_backup_' in filename


st.title("📦 Step 4: Final Merge")
st.markdown("Auto-merges `silver_output.csv` with source listing CSVs and `category_master.csv`.")

# Phase A: Load silver_output
st.subheader("Phase A: Load silver_output")

if not os.path.isfile(SILVER_OUTPUT_PATH):
    st.error(f"`silver_output.csv` not found at `{SILVER_OUTPUT_PATH}`. Run Step 3 first.")
    st.stop()

silver_df = pd.read_csv(SILVER_OUTPUT_PATH, keep_default_na=False)
if silver_df.empty:
    st.error("`silver_output.csv` is empty.")
    st.stop()

st.success(f"Loaded silver_output: **{len(silver_df)}** rows")

# Phase B: Scan listing CSVs
st.subheader("Phase B: Find source listing CSVs")

listing_lookup = {}
scanned_files = 0
total_businesses = 0

if os.path.isdir(LISTING_FILES_DIR):
    for root, dirs, files in os.walk(LISTING_FILES_DIR):
        for f in files:
            if not f.endswith('.csv') or _is_backup_file(f):
                continue
            path = os.path.join(root, f)
            try:
                df = pd.read_csv(path, keep_default_na=False)
                if 'Listing Title' not in df.columns or 'Listing Address' not in df.columns:
                    continue
                for _, row in df.iterrows():
                    key = _make_key(row['Listing Title'], row['Listing Address'])
                    if key and key != '|':
                        listing_lookup[key] = row.to_dict()
                scanned_files += 1
                total_businesses += len(df)
            except Exception:
                pass

st.success(f"Scanned **{scanned_files}** listing files → **{len(listing_lookup)}** businesses indexed")

# Phase C: Load category_master
st.subheader("Phase C: Load category_master")

master_lookup = {}
master_max_cats = 5

if os.path.isfile(MASTER_PATH) and os.path.getsize(MASTER_PATH) > 0:
    master_df = pd.read_csv(MASTER_PATH, keep_default_na=False)
    for _, row in master_df.iterrows():
        key = _make_key(row['Listing Title'], row['Listing Address'])
        if key and key != '|':
            master_lookup[key] = row.to_dict()
            cats = _extract_categories(row)
            master_max_cats = max(master_max_cats, len(cats))
    st.success(f"Loaded category_master: **{len(master_lookup)}** entries")
else:
    st.info("category_master.csv not found — categories from listing CSV only.")

# Phase D: Merge
st.subheader("Phase D: Merge & Build")

if not st.button("▶️ Run Final Merge", type="primary"):
    st.info("Click **Run Final Merge** to build `cleaned_final.csv`.")
    st.stop()

merged_rows = []
found_in_listing = 0
not_found_in_listing = 0
master_enriched = 0

for _, silver_row in silver_df.iterrows():
    key = _make_key(silver_row['Listing Title'], silver_row['Listing Address'])

    if key in listing_lookup:
        merged = dict(listing_lookup[key])
        found_in_listing += 1
    else:
        merged = {}
        not_found_in_listing += 1

    # Overlay silver_output enriched fields
    merged['Listing Title'] = str(silver_row.get('Listing Title', '')).strip()
    merged['Listing Address'] = str(silver_row.get('Listing Address', '')).strip()
    for field in ENRICHMENT_FIELDS:
        val = str(silver_row.get(field, '')).strip()
        if not _is_blank_or_na(val):
            merged[field] = val
        elif field not in merged or _is_blank_or_na(merged.get(field)):
            merged[field] = ''

    # Category_master enrichment
    if key in master_lookup:
        master_row = master_lookup[key]
        master_enriched += 1

        # Categories from master (authoritative) + any extras from listing
        master_cats = _extract_categories(master_row)
        listing_cats = _extract_categories(merged)
        all_cats = master_cats + [c for c in listing_cats if c not in master_cats]
        _set_categories(merged, all_cats)

        # Merge phones (listing phone + past phones from master, deduplicated)
        listing_phone = str(merged.get('Listing Phone', '')).strip()
        master_past = str(master_row.get('Past Phones', '')).strip()
        phone_set = []
        seen_norms = set()
        for p in listing_phone.split('|') + master_past.split('|'):
            p = p.strip()
            if p:
                norm = _normalize_phone(p)
                if norm and norm not in seen_norms:
                    seen_norms.add(norm)
                    phone_set.append(p)
        merged['Listing Phone'] = ' | '.join(phone_set)

        merged['Last Updated'] = str(master_row.get('Last Updated', '')).strip()

    merged_rows.append(merged)

# Phase E: Save
st.subheader("Phase E: Save Output")

out_df = pd.DataFrame(merged_rows)
os.makedirs(os.path.dirname(CLEANED_FINAL_PATH), exist_ok=True)
out_df.to_csv(CLEANED_FINAL_PATH, index=False)

col1, col2, col3, col4 = st.columns(4)
col1.metric("Total rows (silver_output)", len(silver_df))
col2.metric("Found in listing CSVs", found_in_listing)
col3.metric("Not found in listing CSVs", not_found_in_listing)
col4.metric("Enriched from master", master_enriched)

st.success(f"✅ Saved `cleaned_final.csv` ({len(out_df)} rows, {len(out_df.columns)} columns)")

with open(CLEANED_FINAL_PATH, 'rb') as f:
    st.download_button(
        label="📥 Download cleaned_final.csv",
        data=f,
        file_name='cleaned_final.csv',
        mime='text/csv'
    )

st.markdown("#### Sample Preview")
st.dataframe(out_df.head(10), width='stretch')

if st.button("➡️ Go to Dashboard"):
    st.switch_page("bayouhub/dashboard.py")
