import streamlit as st
import pandas as pd
import os
import sys
from dotenv import load_dotenv

from logging_config import get_logger, setup_logging

logger = get_logger("yelp_main")

setup_logging()

script_dir = os.path.dirname(os.path.abspath(__file__))
if script_dir not in sys.path:
    sys.path.insert(0, script_dir)

from scrape import scrape_website
from generate_csv_file import generate_csv
from rate_limiter import yelp_usage_summary, YelpKeyPool

project_root = os.path.dirname(script_dir)
load_dotenv(os.path.join(project_root, '.env'), override=True)

# Build the Yelp key pool (loads YELP_API_KEY / _2 / _3 from .env and shares
# usage tracking with auto_yelp_pipeline.py via web-Scrapping/yelp_usage.json).
@st.cache_resource
def _build_yelp_pool():
    return YelpKeyPool.from_env(env_path=os.path.join(project_root, '.env'))

YELP_POOL = _build_yelp_pool()

if YELP_POOL.empty:
    st.error("No YELP_API_KEY / YELP_API_KEY_2 / YELP_API_KEY_3 found in .env. Please check your configuration.")
    st.stop()


@st.cache_data
def load_categories():
    csv_path = os.path.join(script_dir, 'yelp_categories.csv')
    if not os.path.exists(csv_path):
        return None
    df = pd.read_csv(csv_path)
    df.columns = df.columns.str.strip()
    return df


@st.cache_data
def build_category_tree(_df):
    cat_map = {}
    children = {}
    for _, row in _df.iterrows():
        alias = str(row['Alias']).strip()
        title = str(row['Title']).strip()
        parent = str(row['Parent Aliases']).strip() if pd.notna(row['Parent Aliases']) else ''
        cat_map[alias] = {'title': title, 'parent': parent}
        children.setdefault(parent, []).append(alias)
    return cat_map, children


@st.cache_data
def build_display_options(_cat_map):
    options = []
    for alias, info in _cat_map.items():
        path = [info['title']]
        parent = info['parent']
        while parent and parent in _cat_map:
            path.insert(0, _cat_map[parent]['title'])
            parent = _cat_map[parent]['parent']
        label = ' > '.join(path)
        options.append((label, alias))
    options.sort(key=lambda x: x[0].lower())
    return options


def scrape_site():
    st.title('Step 1: Web Scraper')
    st.caption(yelp_usage_summary())

    term = st.text_input("Search term (optional). Example: 'Coffee'")
    location = st.text_input("Enter location. Example: 'Los Angeles, CA'")

    categories_df = load_categories()

    if categories_df is None:
        st.error("yelp_categories.csv not found. Run web-Scrapping/new-categories.py first.")
        st.stop()

    cat_map, children_map = build_category_tree(categories_df)
    display_options = build_display_options(cat_map)
    label_to_alias = {label: alias for label, alias in display_options}
    all_labels = [label for label, _ in display_options]

    selected_labels = st.multiselect(
        "Select Yelp categories (type to search)",
        options=all_labels,
        placeholder="Start typing to search from 1,576 categories...",
        help="Pick one or more categories. Use the expand toggle below to split parent categories into subcategories."
    )

    if not selected_labels:
        st.info("No category selected — will search without category filter.")

    expand = st.checkbox(
        "Expand selected parent categories into subcategories",
        value=False,
        help="Splits parent categories into all their direct child searches. "
             "Bypasses Yelp's 240-result-per-search limit for maximum coverage in large cities."
    )

    if expand and selected_labels:
        expanded_aliases = []
        for label in selected_labels:
            alias = label_to_alias[label]
            if alias in children_map and children_map[alias]:
                expanded_aliases.extend(children_map[alias])
            else:
                expanded_aliases.append(alias)
        final_aliases = list(dict.fromkeys(expanded_aliases))
    else:
        final_aliases = [label_to_alias[label] for label in selected_labels]

    if expand and selected_labels:
        with st.expander("Expansion preview", expanded=True):
            for label in selected_labels:
                alias = label_to_alias[label]
                children_list = children_map.get(alias, [])
                if children_list:
                    st.write(f"- **{label}** expands to {len(children_list)} subcategories")
                else:
                    st.write(f"- **{label}** has no children - searched directly")
            st.write(f"**Total API searches: {len(final_aliases)}**")
            if len(final_aliases) > 50:
                st.warning(f"This will make approximately {len(final_aliases) * 5} API calls. May take several minutes.")

    search_info = {
        'term': term.strip(),
        'location': location.strip(),
        'categories': final_aliases,
        # Pass the pool so scrape.py rotates per request and tracks per-key usage
        'pool': YELP_POOL,
    }

    if st.button('Scrape Site'):
        if search_info != st.session_state.get("last_search_info"):
            st.session_state.last_search_info = search_info
            progress_bar = st.progress(0, text="Starting category searches...")
            status_text = st.empty()

            def update_progress(current_cat, total_cats, unique_businesses, current_alias=""):
                progress = current_cat / max(total_cats, 1)
                progress_bar.progress(
                    min(progress, 1.0),
                    text=f"[{current_cat}/{total_cats}] {current_alias} | {unique_businesses} unique"
                )

            with st.spinner('Fetching businesses from Yelp...'):
                result = scrape_website(search_info, progress_callback=update_progress)

            progress_bar.empty()
            # Pool handles per-request rotation; no need to bump a session-state index here.

            if isinstance(result, pd.DataFrame) and not result.empty:
                st.session_state.business_data = result
                st.session_state.current_action = 'Generate CSV'
                st.rerun()
            else:
                st.warning("No results found. Try adjusting the category or location.")
        else:
            st.info("You've already searched this input. Please modify and try again.")


def generate_csv_action():
    st.header("CSV File Generation")

    if 'business_data' in st.session_state and not st.session_state.business_data.empty:
        st.write('Generating CSV file...')
        result = generate_csv(
            st.session_state.business_data,
            st.session_state.last_search_info["location"]
        )

        if st.session_state.get('bayouhub_prompt'):
            return

        if result:
            st.success("CSV file generated successfully!")
            st.write(result)

        if st.button("Proceed to Dedup & Append"):
            st.switch_page("dedup_append.py")

        if st.button("Continue"):
            st.session_state.current_action = 'Scrape Site'
            st.rerun()

        if st.button("Exit"):
            st.session_state.current_action = 'Exit'
            st.rerun()


def main():
    if 'current_action' not in st.session_state:
        st.session_state.current_action = 'Scrape Site'

    if st.session_state.current_action == 'Exit':
        st.write("Exiting the application...")
        st.stop()

    if st.session_state.current_action == 'Scrape Site':
        scrape_site()
    elif st.session_state.current_action == 'Generate CSV':
        generate_csv_action()


main()
