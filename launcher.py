"""Unified launcher for the LA DataScraper suite."""
import streamlit as st

st.set_page_config(page_title="LA DataScraper", page_icon="🔍", layout="wide")

yelp_scraper = st.Page(
    "web-Scrapping/main.py",
    title="Step 1: Yelp Scraper",
    icon="🔎",
)

dedup_append = st.Page(
    "dedup_append.py",
    title="Step 2: Dedup & Append",
    icon="🔄",
)

bayouhub_scraper = st.Page(
    "bayouhub/scraper_app.py",
    title="Step 3: Bayouhub Scraper",
    icon="🤖",
)

final_merge = st.Page(
    "final_merge.py",
    title="Step 4: Final Merge",
    icon="📦",
)

dashboard = st.Page(
    "bayouhub/dashboard.py",
    title="Step 5: Dashboard",
    icon="📊",
)

pg = st.navigation(
    [yelp_scraper, dedup_append, bayouhub_scraper, final_merge, dashboard],
    position="sidebar",
    expanded=True,
)

pg.run()
