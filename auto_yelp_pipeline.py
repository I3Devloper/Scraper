"""Autonomous Step 1+2 Pipeline -- TUI with resume capability.

Scrapes all Yelp categories across top 15 LA cities, saves per-category CSVs,
merges with category_master.csv, and appends to new_testing_silver_v2.csv.

Usage:
    python auto_yelp_pipeline.py          # Start fresh
    python auto_yelp_pipeline.py          # Resume (automatic from pipeline_state.json)
    python auto_yelp_pipeline.py --reset  # Start fresh, ignore existing state

Press Ctrl+C to pause (state saved, resume next run).
"""
import os
import sys
import json
import time
import signal
import re
import logging
import requests
from datetime import datetime, timedelta
from pathlib import Path

from logging_config import get_logger, setup_logging, log_business_event

logger = get_logger("pipeline")

# -- ensure UTF-8 output on Windows consoles ----------------------------------
if sys.platform == 'win32':
    os.environ.setdefault('PYTHONIOENCODING', 'utf-8')

# -- Rich TUI -----------------------------------------------------------------
from rich.console import Console, Group, RenderableType
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text
from rich.align import Align


# -- Paths --------------------------------------------------------------------
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
WEB_SCRAPING_DIR = os.path.join(PROJECT_ROOT, 'web-Scrapping')
LISTING_FILES_DIR = os.path.join(PROJECT_ROOT, 'data', 'raw')
CATEGORIES_JSON = os.path.join(WEB_SCRAPING_DIR, 'categories_listing.json')
STATE_ABBREVIATIONS_JSON = os.path.join(WEB_SCRAPING_DIR, 'state_abbreviations.json')
RATE_LIMITER_PATH = os.path.join(WEB_SCRAPING_DIR, 'rate_limiter.py')
STATE_PATH = os.path.join(PROJECT_ROOT, 'pipeline_state.json')
MASTER_PATH = os.path.join(PROJECT_ROOT, 'data', 'silver', 'category_master.csv')
SILVER_V2_PATH = os.path.join(PROJECT_ROOT, 'data', 'silver', 'new_testing_silver_v2.csv')

sys.path.insert(0, WEB_SCRAPING_DIR)
sys.path.insert(0, PROJECT_ROOT)

from rate_limiter import get_yelp_usage, increment_yelp_calls, yelp_calls_remaining, DAILY_LIMIT
from master_merger import merge_with_master
from silver_appender import append_to_silver

# -- Load categories ----------------------------------------------------------
with open(CATEGORIES_JSON, 'r', encoding='utf-8') as f:
    _category_data = json.load(f)

category_dict = {cat["alias"].lower(): cat for cat in _category_data}
all_categories = [
    {'alias': cat['alias'], 'title': cat['title'], 'parent_alias': cat.get('parent_alias', '')}
    for cat in _category_data
]

# -- Load state abbreviations -------------------------------------------------
with open(STATE_ABBREVIATIONS_JSON, 'r', encoding='utf-8') as f:
    _state_data = json.load(f)
states_with_abbreviations = _state_data['states']['abbreviations']

# -- Top 15 Louisiana cities --------------------------------------------------
TOP_15_CITIES = [
    'New Orleans',
    'Baton Rouge',
    'Shreveport',
    'Lafayette',
    'Lake Charles',
    'Kenner',
    'Bossier City',
    'Monroe',
    'Alexandria',
    'Houma',
    'New Iberia',
    'Metairie',
    'Slidell',
    'Central',
    'Ruston',
]

# -- City Coordinates for radius-based search ---------------------------------
CITY_COORDINATES = {
    'New Orleans':     (29.9511, -90.0715),
    'Baton Rouge':     (30.4515, -91.1871),
    'Shreveport':      (32.5252, -93.7502),
    'Lafayette':       (30.2241, -92.0198),
    'Lake Charles':    (30.2266, -93.2174),
    'Kenner':          (29.9941, -90.2417),
    'Bossier City':    (32.5160, -93.7321),
    'Monroe':          (32.5093, -92.1193),
    'Alexandria':      (31.3113, -92.4451),
    'Houma':           (29.5958, -90.7195),
    'New Iberia':      (30.0035, -91.8187),
    'Metairie':        (29.9840, -90.1528),
    'Slidell':         (30.2752, -89.7812),
    'Central':         (30.5505, -91.0357),
    'Ruston':          (32.5324, -92.6357),
}

# -- Load Yelp API key --------------------------------------------------------
from dotenv import load_dotenv
load_dotenv(os.path.join(PROJECT_ROOT, '.env'))
YELP_API_KEY = (os.getenv("YELP_API_KEY") or "").strip()

# -- TUI Helpers --------------------------------------------------------------
class PipelineTUI:
    """Flicker-free terminal UI with scrollable log and fixed layout."""

    # Fixed layout: header(3) + stats(8) + progress(3) + log(remaining) + footer(3)
    HEADER_H   = 3
    MIDDLE_H   = 8
    PROGRESS_H = 3
    FOOTER_H   = 3
    RESERVED   = HEADER_H + MIDDLE_H + PROGRESS_H + FOOTER_H + 4  # borders + gaps

    def __init__(self):
        self.console = Console()
        self.live = None
        self.logs = []           # ALL log entries (never trimmed)
        self.scroll_top = 0      # top index of visible window
        self.scroll_mode = 'auto'  # 'auto' or 'manual'
        self.state = {}

        # Progress bar (used inside the layout)
        self.progress = Progress(
            SpinnerColumn(style="cyan", speed=1.5),
            TextColumn("[bold cyan]{task.description}"),
            BarColumn(complete_style="green", finished_style="green"),
            TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
            TextColumn("({task.completed}/{task.total})"),
            TimeElapsedColumn(),
            console=self.console,
            transient=True,
        )
        self.overall_task = None

    # -- Public API -------------------------------------------------------
    def start(self, total_combos):
        self.overall_task = self.progress.add_task("Overall", total=total_combos)
        self.live = Live(
            self._build_layout(),
            console=self.console,
            refresh_per_second=15,
            screen=True,           # uses full terminal, clears on exit
            vertical_overflow="crop",
        )
        self.live.start()

    def update(self, **kwargs):
        self.state.update(kwargs)
        combo_num = self.state.get("combo_num", 0)
        if self.overall_task is not None:
            self.progress.update(self.overall_task, completed=combo_num)
        if self.live:
            self.live.update(self._build_layout())

    def log(self, msg, level="INFO"):
        ts = datetime.now().strftime("%H:%M:%S")
        styles = {
            "INFO":  "cyan",
            "OK":    "green",
            "WARN":  "yellow",
            "ERROR": "red",
            "SKIP":  "magenta",
        }
        style = styles.get(level, "white")
        self.logs.append(f"[{style}]{ts}[/{style}]  {msg}")
        # Also write to standard logging so messages persist to files/SQLite
        log_map = {"INFO": logging.INFO, "OK": logging.INFO, "WARN": logging.WARNING, "ERROR": logging.ERROR, "SKIP": logging.INFO}
        logging.getLogger("lascraper.pipeline").log(log_map.get(level, logging.INFO), msg)
        if self.scroll_mode == 'auto':
            visible = max(1, self._visible_lines())
            if len(self.logs) > self.scroll_top + visible:
                self.scroll_top = max(0, len(self.logs) - visible)
        if self.live:
            self.live.update(self._build_layout())

    def stop(self):
        if self.live:
            self.live.stop()
            self.live = None

    def handle_input(self):
        """Non-blocking keyboard input for log scrolling (Windows)."""
        if sys.platform != 'win32':
            return
        try:
            import msvcrt
            if not msvcrt.kbhit():
                return
            key = msvcrt.getch()
            visible = self._visible_lines()
            total = len(self.logs)
            if key == b'\xe0':
                arrow = msvcrt.getch()
                if arrow == b'H':  # Up
                    self.scroll_mode = 'manual'
                    self.scroll_top = max(0, self.scroll_top - 5)
                elif arrow == b'P':  # Down
                    self.scroll_mode = 'manual'
                    self.scroll_top = min(max(0, total - visible), self.scroll_top + 5)
                elif arrow == b'K':  # Home (left arrow sends K on some terminals)
                    self.scroll_mode = 'manual'
                    self.scroll_top = 0
                elif arrow == b'M':  # End (right arrow)
                    self.scroll_mode = 'auto'
                    self.scroll_top = max(0, total - visible)
            elif key == b'\r':  # Enter
                self.scroll_mode = 'auto'
                self.scroll_top = max(0, total - visible)
            elif key == b'p':  # Page Up
                self.scroll_mode = 'manual'
                self.scroll_top = max(0, self.scroll_top - visible)
            elif key == b'n':  # Page Down
                self.scroll_mode = 'manual'
                self.scroll_top = min(max(0, total - visible), self.scroll_top + visible)
            elif key == b'h':  # Home
                self.scroll_mode = 'manual'
                self.scroll_top = 0
            elif key == b'e':  # End (auto-scroll)
                self.scroll_mode = 'auto'
                self.scroll_top = max(0, total - visible)
            if self.live:
                self.live.update(self._build_layout())
        except Exception:
            pass

    def print_summary(self, state):
        self.console.print()
        self.console.rule("[bold green]Pipeline Complete![/bold green]", style="green")
        self.console.print()
        table = Table(show_header=False, box=None, padding=(0, 2))
        table.add_column(style="dim cyan", width=24)
        table.add_column(style="white")
        table.add_row("Combos Processed:",    str(state.get("completed_count", 0)))
        table.add_row("Businesses Found:",    str(state.get("total_businesses_found", 0)))
        table.add_row("New to Silver:",       str(state.get("total_businesses_new_to_silver", 0)))
        table.add_row("Silver Rows Total:",   str(state.get("silver_rows_current", 0)))
        table.add_row("Errors:",              str(len(state.get("errors", []))))
        self.console.print(table)
        self.console.print()

    # -- Layout building --------------------------------------------------
    def _build_layout(self):
        layout = Layout(name="root")
        layout.split_column(
            Layout(name="header",   size=self.HEADER_H),
            Layout(name="middle",   size=self.MIDDLE_H),
            Layout(name="progress", size=self.PROGRESS_H),
            Layout(name="log"),                     # fills remaining space
            Layout(name="footer",   size=self.FOOTER_H),
        )

        # Header
        title = Text.assemble(
            ("LA DataScraper", "bold cyan"),
            ("  --  Autonomous Step 1+2 Pipeline", "dim"),
        )
        layout["header"].update(
            Panel(Align.center(title), border_style="cyan", padding=(0, 1))
        )

        # Middle: stats table
        layout["middle"].update(self._stats_panel())

        # Progress bar
        layout["progress"].update(self.progress)

        # Scrollable log
        layout["log"].update(self._log_panel())

        # Footer: status bar
        layout["footer"].update(self._footer_panel())

        return layout

    def _visible_lines(self):
        try:
            term_h = self.console.size.height
        except Exception:
            term_h = 24
        return max(4, term_h - self.RESERVED)

    def _stats_panel(self):
        s = self.state
        table = Table(show_header=False, box=None, padding=(0, 2), expand=True)
        table.add_column(style="dim cyan", ratio=1)
        table.add_column(style="white", ratio=1)

        city_idx = s.get("city_idx", 0)
        total_cities = s.get("total_cities", 1)
        cat_idx = s.get("cat_idx", 0)
        total_cats = s.get("total_cats", 1)

        table.add_row("City",        f"{s.get('city', '--')}  ({city_idx+1}/{total_cities})")
        table.add_row("Category",    f"{s.get('cat_title', '--')}  ({cat_idx+1}/{total_cats})")
        table.add_row("Businesses",  str(s.get("businesses_found", 0)))
        table.add_row("New to Silver", str(s.get("new_to_silver", 0)))
        table.add_row("Silver Rows",   str(s.get("silver_rows", 0)))
        table.add_row("API Today",     f"{s.get('api_count', 0)} / {s.get('daily_limit', 0)}")
        return Panel(table, title="[dim]Stats[/dim]", border_style="dim")

    def _log_panel(self):
        visible = self._visible_lines()
        if not self.logs:
            inner = Text("Waiting for activity...", style="dim")
        else:
            end = min(self.scroll_top + visible, len(self.logs))
            window = self.logs[self.scroll_top:end]
            inner = Text.from_markup("\n".join(window))

        total = len(self.logs)
        end = min(self.scroll_top + visible, total)
        bar = self._scrollbar(self.scroll_top, visible, total)
        mode_indicator = "[yellow][SCROLL][/yellow] " if self.scroll_mode == 'manual' else ""
        return Panel(inner, title=f"[dim]{mode_indicator}Log ({self.scroll_top+1}-{end}/{total})[/dim] {bar}",
                     border_style="dim", padding=(0, 1))

    @staticmethod
    def _scrollbar(top, visible, total):
        """Return a small visual scrollbar indicator."""
        if total <= visible:
            return ""
        pct = top / max(1, total - visible)
        h = 10
        filled = int(pct * (h - 1))
        bar_chars = ""
        for i in range(h):
            if i == filled:
                bar_chars += "█"
            else:
                bar_chars += "░"
        return f"[dim]│{bar_chars}│[/dim]"

    def _footer_panel(self):
        status = self.state.get("status_msg", "[dim]Initializing...[/dim]")
        return Panel(status, border_style="dim", padding=(0, 1))


# -- Category Hierarchy -------------------------------------------------------
def find_category_hierarchy(alias):
    """Build category path like 'Restaurants > Indian' from alias."""
    alias = alias.lower()
    cat = category_dict.get(alias)
    if not cat:
        return alias

    hierarchy = []
    current = cat
    visited = set()
    while current:
        if current['alias'] in visited:
            break
        visited.add(current['alias'])
        hierarchy.insert(0, current['title'])
        parent_alias = current.get('parent_alias', '')
        parent_alias = parent_alias.lower() if parent_alias else None
        current = category_dict.get(parent_alias) if parent_alias else None

    return ' > '.join(hierarchy)


def make_safe_filename(hierarchy):
    """Convert 'Restaurants > Indian' to 'Restaurants_Indian'."""
    name = hierarchy.replace(' > ', '_')
    name = re.sub(r'[^\w\s-]', '', name)
    name = re.sub(r'\s+', '_', name.strip())
    name = name[:120]
    return name


# -- Format Business for CSV --------------------------------------------------
def format_business(info, log_func=None):
    """Format a single business dict into the listing CSV row format."""
    try:
        cats = info.get('categories', [])
        cat_paths = []
        for c in cats:
            cat_paths.append(find_category_hierarchy(c))

        return {
            'Listing Title': info.get('business_title', ''),
            'Listing SEO Title': f"{info.get('business_title', '')} {info.get('city', '')}",
            'Listing Email': '',
            'Listing URL': info.get('business_website', ''),
            'Listing Address': info.get('address', ''),
            'Listing Address2': '',
            'Listing country': 'United States',
            'Listing Country Abbreviation': info.get('country', ''),
            'Listing Region': '',
            'Listing Region Abbreviation': '',
            'Listing State': states_with_abbreviations.get(info.get('state', ''), ''),
            'Listing State Abbreviation': info.get('state', ''),
            'Listing City': info.get('city', ''),
            'Listing City Abbreviation': '',
            'Listing Neighborhood': '',
            'Listing Neighborhood Abbreviation': '',
            'Listing Postal Code': info.get('zip_code', ''),
            'Listing Latitude': '',
            'Listing Longitude': '',
            'Listing Phone': info.get('display_phone', ''),
            'Listing Short Description': '',
            'Listing Long Description': '',
            'Listing SEO Description': '',
            'Listing Keywords': '',
            'Listing Renewal Data': '12/31/2050',
            'Listing Status': 'Active',
            'Listing Level': 'Silver',
            'Listing Category 1': cat_paths[0] if len(cat_paths) > 0 else '',
            'Listing Category 2': cat_paths[1] if len(cat_paths) > 1 else '',
            'Listing Category 3': cat_paths[2] if len(cat_paths) > 2 else '',
            'Listing Category 4': cat_paths[3] if len(cat_paths) > 3 else '',
            'Listing Category 5': cat_paths[4] if len(cat_paths) > 4 else '',
            'Listing Template': 'New Listing Template',
            'Listing DB id': '',
            'Custom ID': '',
            'Account Username': '',
            'Account Password': '',
            'Account Contact First Name': '',
            'Account Contact Last Name': '',
            'Account Contact Company': '',
            'Account Contact Address': '',
            'Account Contact Address2': '',
            'Account Contact Country': '',
            'Account Contact State': '',
            'Account Contact City': '',
            'Account Contact Postal Code': '',
            'Account Contact Phone': '',
            'Account Contact Email': '',
            'Account Contact URL': '',
        }
    except Exception as e:
        if log_func:
            log_func(f'Error formatting business: {e}', 'ERROR')
        return None


# -- Yelp API Fetch -----------------------------------------------------------
def fetch_businesses(location, category_alias, api_key, log_func=None):
    """Fetch businesses from Yelp API for one city + one category. Returns list of dicts."""
    url = 'https://api.yelp.com/v3/businesses/search'
    headers = {'Authorization': f'Bearer {api_key}'}
    params = {
        'term': '',
        'location': location,
        'categories': [category_alias],
        'limit': 50,
    }

    offset = 0
    results = []
    hard_limit = 240
    api_calls = 0

    while True:
        params['offset'] = offset
        try:
            response = requests.get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException as e:
            if log_func:
                log_func(f'Network error fetching {location}/{category_alias}: {e}', 'ERROR')
            break

        api_calls += 1
        increment_yelp_calls(1)

        if response.status_code == 401:
            if log_func:
                log_func('Yelp API key invalid (401). Pipeline stopped.', 'ERROR')
            return None, api_calls
        elif response.status_code == 429:
            if log_func:
                log_func('Yelp API rate limited (429). Will retry after midnight.', 'WARN')
            return None, api_calls
        elif response.status_code != 200:
            if log_func:
                body = response.text[:300]
                log_func(f'Yelp API error {response.status_code} for {location}/{category_alias}: {body}', 'ERROR')
            break

        data = response.json()
        businesses = data.get('businesses', [])

        if not businesses:
            break

        for business in businesses:
            categories_list = [c['title'] for c in business.get('categories', [])]
            business_info = {
                'id': business['id'],
                'business_title': business['name'],
                'alias': business.get('alias', ''),
                'categories': categories_list,
                'address': business['location'].get('address1', ''),
                'city': business['location'].get('city', ''),
                'state': business['location'].get('state', ''),
                'country': business['location'].get('country', ''),
                'zip_code': business['location'].get('zip_code', ''),
                'display_address': ', '.join(business['location'].get('display_address', [])),
                'phone': business.get('phone', ''),
                'display_phone': business.get('display_phone', ''),
                'business_website': '',
            }
            results.append(business_info)

        if len(businesses) < params['limit']:
            break

        offset += params['limit']
        if offset == 200:
            params['limit'] = 40

        if len(results) >= hard_limit:
            break

        if offset >= 240:
            break

        time.sleep(0.2)

    return results, api_calls


def _fetch_radius_quadrant(location, category_alias, api_key, lat, lng, radius, log_func=None):
    """Fetch businesses using lat/lng + radius search. Returns (results, api_calls)."""
    url = 'https://api.yelp.com/v3/businesses/search'
    headers = {'Authorization': f'Bearer {api_key}'}
    params = {
        'term': '',
        'latitude': lat,
        'longitude': lng,
        'categories': [category_alias],
        'radius': radius,
        'limit': 50,
        'sort_by': 'distance',
    }

    offset = 0
    results = []
    api_calls = 0
    hard_limit = 1000

    while True:
        params['offset'] = offset
        try:
            response = requests.get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException:
            break

        api_calls += 1
        increment_yelp_calls(1)

        if response.status_code != 200:
            if log_func:
                body = response.text[:200]
                log_func(f'Radius search error {response.status_code} for {location}/{category_alias}: {body}', 'ERROR')
            break

        data = response.json()
        businesses = data.get('businesses', [])

        if not businesses:
            break

        for business in businesses:
            categories_list = [c['title'] for c in business.get('categories', [])]
            business_info = {
                'id': business['id'],
                'business_title': business['name'],
                'alias': business.get('alias', ''),
                'categories': categories_list,
                'address': business['location'].get('address1', ''),
                'city': business['location'].get('city', ''),
                'state': business['location'].get('state', ''),
                'country': business['location'].get('country', ''),
                'zip_code': business['location'].get('zip_code', ''),
                'display_address': ', '.join(business['location'].get('display_address', [])),
                'phone': business.get('phone', ''),
                'display_phone': business.get('display_phone', ''),
                'business_website': '',
            }
            results.append(business_info)

        if len(businesses) < params['limit']:
            break

        offset += params['limit']
        if offset == 200:
            params['limit'] = 40

        if len(results) >= hard_limit:
            break

        if offset >= 240:
            break

        time.sleep(0.2)

    return results, api_calls


def fetch_businesses(location, category_alias, api_key, log_func=None):
    """Fetch businesses from Yelp API for one city + one category. Returns list of dicts."""
    results, api_calls = _fetch_by_location(location, category_alias, api_key, log_func)

    if results is None:
        return None, api_calls

    if len(results) >= 240 and location in CITY_COORDINATES:
        if log_func:
            log_func(f'{location}/{category_alias}: Hit 240 limit — expanding with radius search', 'WARN')
        lat, lng = CITY_COORDINATES[location]
        offset_deg = 0.04
        quadrants = [
            (lat + offset_deg, lng + offset_deg, 'NE'),
            (lat + offset_deg, lng - offset_deg, 'NW'),
            (lat - offset_deg, lng + offset_deg, 'SE'),
            (lat - offset_deg, lng - offset_deg, 'SW'),
        ]
        seen_ids = {b['id'] for b in results}
        radius_calls = 0
        for q_lat, q_lng, q_name in quadrants:
            q_results, q_calls = _fetch_radius_quadrant(
                location, category_alias, api_key, q_lat, q_lng, 4000, log_func
            )
            radius_calls += q_calls
            for biz in q_results:
                if biz['id'] not in seen_ids:
                    seen_ids.add(biz['id'])
                    results.append(biz)
            if log_func:
                log_func(f'  Radius {q_name}: {len(q_results)} found, {len(results)} total unique', 'INFO')
        api_calls += radius_calls
        if log_func:
            log_func(f'{location}/{category_alias}: Radius search complete — {len(results)} total businesses', 'OK')

    return results, api_calls


def _fetch_by_location(location, category_alias, api_key, log_func=None):
    """Original location-based fetch. Returns (results, api_calls) or (None, api_calls) on error."""
    url = 'https://api.yelp.com/v3/businesses/search'
    headers = {'Authorization': f'Bearer {api_key}'}
    params = {
        'term': '',
        'location': location,
        'categories': [category_alias],
        'limit': 50,
    }

    offset = 0
    results = []
    hard_limit = 240
    api_calls = 0

    while True:
        params['offset'] = offset
        try:
            response = requests.get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException as e:
            if log_func:
                log_func(f'Network error fetching {location}/{category_alias}: {e}', 'ERROR')
            break

        api_calls += 1
        increment_yelp_calls(1)

        if response.status_code == 401:
            if log_func:
                log_func('Yelp API key invalid (401). Pipeline stopped.', 'ERROR')
            return None, api_calls
        elif response.status_code == 429:
            if log_func:
                log_func('Yelp API rate limited (429). Will retry after midnight.', 'WARN')
            return None, api_calls
        elif response.status_code != 200:
            if log_func:
                log_func(f'Yelp API error {response.status_code} for {location}/{category_alias}', 'ERROR')
            break

        data = response.json()
        businesses = data.get('businesses', [])

        if not businesses:
            break

        for business in businesses:
            categories_list = [c['title'] for c in business.get('categories', [])]
            business_info = {
                'id': business['id'],
                'business_title': business['name'],
                'alias': business.get('alias', ''),
                'categories': categories_list,
                'address': business['location'].get('address1', ''),
                'city': business['location'].get('city', ''),
                'state': business['location'].get('state', ''),
                'country': business['location'].get('country', ''),
                'zip_code': business['location'].get('zip_code', ''),
                'display_address': ', '.join(business['location'].get('display_address', [])),
                'phone': business.get('phone', ''),
                'display_phone': business.get('display_phone', ''),
                'business_website': '',
            }
            results.append(business_info)

        if len(businesses) < params['limit']:
            break

        offset += params['limit']
        if offset == 200:
            params['limit'] = 40

        if len(results) >= hard_limit:
            break

        if offset >= 240:
            break

        time.sleep(0.2)

    return results, api_calls


# -- Pipeline State -----------------------------------------------------------
def load_state():
    if os.path.isfile(STATE_PATH) and os.path.getsize(STATE_PATH) > 0:
        with open(STATE_PATH, 'r', encoding='utf-8') as f:
            return json.load(f)
    return None


def save_state(state):
    state['last_updated'] = datetime.now().isoformat()
    with open(STATE_PATH, 'w', encoding='utf-8') as f:
        json.dump(state, f, indent=2)


def build_initial_state():
    silver_rows = 0
    if os.path.isfile(SILVER_V2_PATH) and os.path.getsize(SILVER_V2_PATH) > 0:
        import csv
        with open(SILVER_V2_PATH, 'r', encoding='utf-8') as f:
            silver_rows = sum(1 for _ in csv.reader(f)) - 1

    usage = get_yelp_usage()
    return {
        'version': 1,
        'started_at': datetime.now().isoformat(),
        'last_updated': datetime.now().isoformat(),
        'status': 'running',
        'current_city_index': 0,
        'current_city': '',
        'current_category_index': 0,
        'current_category_alias': '',
        'completed_count': 0,
        'total_combos': len(TOP_15_CITIES) * len(all_categories),
        'api_calls_today': usage.get('count', 0),
        'api_calls_total': usage.get('count', 0),
        'silver_rows_before_start': max(0, silver_rows),
        'silver_rows_current': max(0, silver_rows),
        'total_businesses_found': 0,
        'total_businesses_new_to_silver': 0,
        'errors': [],
    }


# -- Sleep Until Midnight -----------------------------------------------------
def sleep_until_midnight(tui):
    """Sleep until 00:01 next day, updating the TUI with a countdown."""
    now = datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    seconds = int((tomorrow - now).total_seconds())

    tui.log(f'Daily API limit reached. Sleeping until {tomorrow.strftime("%H:%M")} ({seconds // 3600}h {(seconds % 3600) // 60}m)', 'WARN')

    while seconds > 0:
        tui.update(status_msg=f'[yellow]Rate limited -- sleeping {seconds}s until midnight[/yellow]')
        time.sleep(1)
        seconds -= 1

    tui.log('Midnight reached -- resuming pipeline', 'OK')


# -- Main Pipeline ------------------------------------------------------------
def run_pipeline(reset=False):
    setup_logging()

    tui = PipelineTUI()
    console = tui.console

    def cleanup(signum=None, frame=None):
        tui.stop()
        if state:
            state['status'] = 'paused'
            save_state(state)
            logger.info("Pipeline paused. Run again to resume.")
            console.print('[yellow]Pipeline paused. Run again to resume.[/yellow]')
        sys.exit(0)

    signal.signal(signal.SIGINT, cleanup)

    # -- Validate ---------------------------------------------------------
    if not YELP_API_KEY:
        logger.error("YELP_API_KEY not found in .env file")
        console.print('[bold red]YELP_API_KEY not found in .env file[/bold red]')
        sys.exit(1)

    if not os.path.isfile(CATEGORIES_JSON):
        logger.error("categories_listing.json not found")
        console.print('[bold red]categories_listing.json not found[/bold red]')
        sys.exit(1)

    # -- Load or init state -----------------------------------------------
    global state
    state = load_state() if not reset else None

    is_resume = state and state.get('status') in ('running', 'paused', 'error')
    if not is_resume:
        state = build_initial_state()

    # Start the TUI immediately -- no pre-start echo spam
    tui.start(state['total_combos'])
    save_state(state)

    if is_resume:
        tui.log(f'Resuming from: {state.get("current_city", "start")}', 'INFO')
        tui.log(f'Progress: {state.get("completed_count", 0)}/{state.get("total_combos", 0)} combos done', 'INFO')
    else:
        tui.log('Starting fresh pipeline run', 'INFO')
        tui.log(f'Total: {len(TOP_15_CITIES)} cities x {len(all_categories)} categories = {state["total_combos"]}', 'INFO')

    # -- Main loop --------------------------------------------------------
    city_start = state['current_city_index']
    cat_start = state['current_category_index'] if state['current_city_index'] == city_start else 0

    for city_idx in range(city_start, len(TOP_15_CITIES)):
        city = TOP_15_CITIES[city_idx]
        state['current_city_index'] = city_idx
        state['current_city'] = city

        city_dir = os.path.join(LISTING_FILES_DIR, city)
        os.makedirs(city_dir, exist_ok=True)

        for cat_idx in range(cat_start if city_idx == city_start else 0, len(all_categories)):
            cat = all_categories[cat_idx]
            alias = cat['alias']
            title = cat['title']

            state['current_category_index'] = cat_idx
            state['current_category_alias'] = alias

            # -- Check rate limit -------------------------------------
            usage = get_yelp_usage()
            if usage.get('count', 0) >= DAILY_LIMIT:
                save_state(state)
                sleep_until_midnight(tui)

            # -- Display status ---------------------------------------
            combo_num = city_idx * len(all_categories) + cat_idx + 1
            total = state['total_combos']

            tui.update(
                city=city,
                city_idx=city_idx,
                total_cities=len(TOP_15_CITIES),
                cat_title=title,
                cat_idx=cat_idx,
                total_cats=len(all_categories),
                combo_num=combo_num,
                total=total,
                businesses_found=state['total_businesses_found'],
                new_to_silver=state['total_businesses_new_to_silver'],
                silver_rows=state['silver_rows_current'],
                api_count=usage.get('count', 0),
                daily_limit=DAILY_LIMIT,
                status_msg='[bold cyan]Fetching from Yelp API...[/bold cyan]  [dim]Press Ctrl+C to pause[/dim]',
            )

            # -- Fetch from Yelp --------------------------------------
            businesses, api_calls = fetch_businesses(city, alias, YELP_API_KEY, log_func=tui.log)

            if businesses is None:
                if api_calls == 0:
                    tui.log(f'Skipped {city}/{title} -- network/API error', 'ERROR')
                    state['errors'].append(f'{city}/{alias}: API error')
                else:
                    tui.log(f'Skipped {city}/{title} -- rate limited', 'WARN')
                save_state(state)
                sleep_until_midnight(tui)
                continue

            # -- Dedup by business ID ---------------------------------
            seen_ids = set()
            unique_businesses = []
            for biz in businesses:
                if biz['id'] not in seen_ids:
                    seen_ids.add(biz['id'])
                    unique_businesses.append(biz)

            if not unique_businesses:
                tui.log(f'{city}/{title}: 0 businesses found', 'SKIP')
                state['completed_count'] += 1
                save_state(state)
                cat_start = 0
                continue

            # -- Format and save CSV ----------------------------------
            hierarchy = find_category_hierarchy(alias)
            safe_city = re.sub(r'\s+', '_', re.sub(r'[^\w\s-]', '', city).strip())
            filename = f"{safe_city}_{make_safe_filename(hierarchy)}.csv"
            csv_path = os.path.join(city_dir, filename)

            formatted_rows = []
            for biz in unique_businesses:
                row = format_business(biz, log_func=tui.log)
                if row:
                    formatted_rows.append(row)

            if formatted_rows:
                import pandas as pd
                df = pd.DataFrame(formatted_rows)
                df.to_csv(csv_path, index=False, encoding='utf-8')

            # -- Merge with master ------------------------------------
            listing_df = pd.DataFrame(formatted_rows) if formatted_rows else pd.DataFrame()
            if not listing_df.empty:
                try:
                    updated_df, new_for_silver, merge_stats = merge_with_master(listing_df, MASTER_PATH, log_func=tui.log)

                    # -- Append to silver -----------------------------
                    if new_for_silver:
                        append_result = append_to_silver(new_for_silver, SILVER_V2_PATH, log_func=tui.log)
                        state['total_businesses_new_to_silver'] += append_result['appended']
                        state['silver_rows_current'] = append_result['total_rows']

                    state['total_businesses_found'] += len(unique_businesses)
                except Exception as e:
                    tui.log(f'Merge/append error for {city}/{title}: {e}', 'ERROR')
                    state['errors'].append(f'{city}/{alias}: {str(e)[:100]}')
            else:
                state['total_businesses_found'] += len(unique_businesses)

            # -- Update state -----------------------------------------
            state['completed_count'] += 1
            state['status'] = 'running'
            save_state(state)

            # -- Log result -------------------------------------------
            tui.log(f'{city}/{title}: {len(unique_businesses)} businesses -> {filename}', 'OK')

            for _ in range(6):
                tui.handle_input()
                time.sleep(0.05)

        cat_start = 0

    # -- Pipeline complete ------------------------------------------------
    state['status'] = 'completed'
    state['completed_at'] = datetime.now().isoformat()
    save_state(state)

    tui.stop()
    tui.print_summary(state)


if __name__ == '__main__':
    reset = '--reset' in sys.argv
    run_pipeline(reset=reset)
