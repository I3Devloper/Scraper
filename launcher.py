"""Unified launcher for the LA DataScraper suite."""
import streamlit as st

st.set_page_config(page_title="LA DataScraper", page_icon="🔍", layout="wide")

# Define the remaining apps as pages
bayouhub_scraper = st.Page(
    "bayouhub/scraper_app.py",
    title="Step 1: Bayouhub Scraper",
    icon="🤖",
)

final_merge = st.Page(
    "final_merge.py",
    title="Step 2: Final Merge",
    icon="📦",
)

dashboard = st.Page(
    "bayouhub/dashboard.py",
    title="Step 3: Dashboard",
    icon="📊",
)

# Build navigation menu
pg = st.navigation(
    [bayouhub_scraper, final_merge, dashboard],
    position="sidebar",
    expanded=True,
)

# Run the selected page
pg.run()
