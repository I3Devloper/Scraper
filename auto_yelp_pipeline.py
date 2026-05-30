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
import threading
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

from rate_limiter import (
    get_yelp_usage,
    yelp_calls_remaining,
    DAILY_LIMIT,
    YelpKeyPool,
    billing_period_info,
)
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

# -- Load Yelp API keys -------------------------------------------------------
from dotenv import load_dotenv
# override=True so the .env file is the source of truth — even if the user has
# a stale YELP_API_KEY set in their Windows/shell environment from earlier runs,
# editing .env will actually take effect on the next run.
load_dotenv(os.path.join(PROJECT_ROOT, '.env'), override=True)
# YelpKeyPool reads YELP_API_KEY / _2 / _3 from .env and tracks per-key usage
# via web-Scrapping/yelp_usage.json. The pool is created here so module-level
# constants stay accessible; run_pipeline() also re-validates that it's non-empty.
YELP_POOL = YelpKeyPool.from_env(env_path=os.path.join(PROJECT_ROOT, '.env'))
# Backwards-compat: a few helpers still expect a single key string
YELP_API_KEY = YELP_POOL.all_keys[0][0] if not YELP_POOL.empty else ""

# -- Tunables -----------------------------------------------------------------
# Default pagination cap per (city, category) location-search call.  240 was
# the original cap; 100 is enough for the vast majority of (city, category)
# combos and saves ~60% of pagination calls on average.  The cap auto-escalates
# to 240 when the first page is full (50 results) AND the city is large.
DEFAULT_PAGINATION_CAP = int(os.getenv("YELP_PAGINATION_CAP") or 100)
ESCALATED_PAGINATION_CAP = 240

# Cities considered "large" for purposes of escalating pagination & radius work.
# Anything not in this list uses cheaper defaults.
LARGE_CITIES = {"New Orleans", "Baton Rouge", "Shreveport", "Lafayette", "Metairie"}

# Empty-combo pruning: if a category returned 0 results in this many cities,
# skip it for the remaining (smaller) cities.
EMPTY_PRUNE_THRESHOLD = int(os.getenv("YELP_EMPTY_PRUNE_THRESHOLD") or 3)

# -- TUI Helpers --------------------------------------------------------------
class PipelineTUI:
    """Flicker-free terminal UI with scrollable log and persistent keybind help.

    Scrolling stays responsive even during long HTTP fetches because input is
    handled on a background daemon thread (Windows / msvcrt).  On other
    platforms the thread no-ops and the UI is still readable, just non-scrollable.
    """

    # Fixed layout: header(3) + stats(11) + progress(3) + log(remaining) + footer(4)
    HEADER_H   = 3
    MIDDLE_H   = 11
    PROGRESS_H = 3
    FOOTER_H   = 4
    RESERVED   = HEADER_H + MIDDLE_H + PROGRESS_H + FOOTER_H + 4  # borders + gaps

    # Keybinds shown in the footer.  Single source of truth.
    KEYBINDS = (
        "[bold]↑/↓[/bold] line  "
        "[bold]PgUp/PgDn[/bold] page  "
        "[bold]Home/End[/bold] top/bottom  "
        "[bold]Space/Enter[/bold] resume live  "
        "[bold]q[/bold] quit  "
        "[bold]Ctrl+C[/bold] pause"
    )

    def __init__(self):
        self.console = Console()
        self.live = None
        self.logs = []           # ALL log entries (never trimmed)
        self.scroll_top = 0      # top index of visible window
        self.scroll_mode = 'auto'  # 'auto' or 'manual'
        self.state = {}

        # Keyboard listener (Windows only, daemon thread)
        self._kb_thread = None
        self._kb_stop = threading.Event()
        self._kb_lock = threading.Lock()
        self._quit_requested = False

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
        self._start_keyboard_thread()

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
        with self._kb_lock:
            self.logs.append(f"[{style}]{ts}[/{style}]  {msg}")
            if self.scroll_mode == 'auto':
                visible = max(1, self._visible_lines())
                if len(self.logs) > self.scroll_top + visible:
                    self.scroll_top = max(0, len(self.logs) - visible)
        # Also write to standard logging so messages persist to files/SQLite
        log_map = {"INFO": logging.INFO, "OK": logging.INFO, "WARN": logging.WARNING, "ERROR": logging.ERROR, "SKIP": logging.INFO}
        logging.getLogger("lascraper.pipeline").log(log_map.get(level, logging.INFO), msg)
        if self.live:
            self.live.update(self._build_layout())

    def stop(self):
        self._kb_stop.set()
        if self._kb_thread is not None:
            self._kb_thread.join(timeout=0.5)
            self._kb_thread = None
        if self.live:
            self.live.stop()
            self.live = None

    @property
    def quit_requested(self):
        return self._quit_requested

    def handle_input(self):
        """Compatibility shim — kept so older call sites still work.

        With the keyboard thread running on Windows, this is a no-op.
        On non-Windows platforms it remains a no-op (no terminal input).
        """
        return None

    # -- Keyboard thread (Windows / msvcrt) ------------------------------
    def _start_keyboard_thread(self):
        if sys.platform != 'win32':
            return
        try:
            import msvcrt  # noqa: F401  (verify availability)
        except ImportError:
            return
        self._kb_thread = threading.Thread(
            target=self._kb_loop, daemon=True, name="lascraper-tui-kb"
        )
        self._kb_thread.start()

    def _kb_loop(self):
        try:
            import msvcrt
        except ImportError:
            return
        while not self._kb_stop.is_set():
            try:
                if msvcrt.kbhit():
                    key = msvcrt.getch()
                    self._process_key(msvcrt, key)
                else:
                    # ~25 Hz poll; cheap and responsive
                    time.sleep(0.04)
            except Exception:
                # Never let a key-handling error kill the listener
                time.sleep(0.1)

    def _process_key(self, msvcrt, key):
        with self._kb_lock:
            visible = self._visible_lines()
            total = len(self.logs)
            max_scroll = max(0, total - visible)

            if key in (b'\xe0', b'\x00'):
                # Special-key prefix — read the second byte
                try:
                    arrow = msvcrt.getch()
                except Exception:
                    return

                # Up arrow
                if arrow == b'H':
                    self.scroll_mode = 'manual'
                    self.scroll_top = max(0, self.scroll_top - 1)
                # Down arrow
                elif arrow == b'P':
                    self.scroll_mode = 'manual'
                    new_top = min(max_scroll, self.scroll_top + 1)
                    self.scroll_top = new_top
                    if new_top >= max_scroll:
                        # Reached the bottom — flip back to auto so new logs flow in
                        self.scroll_mode = 'auto'
                # PgUp
                elif arrow == b'I':
                    self.scroll_mode = 'manual'
                    self.scroll_top = max(0, self.scroll_top - max(1, visible - 2))
                # PgDn
                elif arrow == b'Q':
                    self.scroll_mode = 'manual'
                    new_top = min(max_scroll, self.scroll_top + max(1, visible - 2))
                    self.scroll_top = new_top
                    if new_top >= max_scroll:
                        self.scroll_mode = 'auto'
                # Home
                elif arrow == b'G':
                    self.scroll_mode = 'manual'
                    self.scroll_top = 0
                # End
                elif arrow == b'O':
                    self.scroll_mode = 'auto'
                    self.scroll_top = max_scroll
                # Left arrow — small step up (same as Up)
                elif arrow == b'K':
                    self.scroll_mode = 'manual'
                    self.scroll_top = max(0, self.scroll_top - 1)
                # Right arrow — small step down (same as Down)
                elif arrow == b'M':
                    self.scroll_mode = 'manual'
                    new_top = min(max_scroll, self.scroll_top + 1)
                    self.scroll_top = new_top
                    if new_top >= max_scroll:
                        self.scroll_mode = 'auto'
            elif key in (b'\r', b' '):
                # Enter or Space → resume live mode
                self.scroll_mode = 'auto'
                self.scroll_top = max_scroll
            elif key in (b'q', b'Q'):
                self._quit_requested = True
            # Ctrl+C is delivered to the process via the signal handler;
            # msvcrt.getch returns b'\x03' here too, but ignoring it lets
            # Python's signal mechanism handle the actual SIGINT.

        # Trigger a re-render outside the lock
        if self.live:
            try:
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

        # Footer: status bar + keybind help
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

        # Per-key Yelp usage (Phase 4)
        pool_status = s.get("pool_status") or []
        if pool_status:
            for ks in pool_status:
                flag = " [red]EXHAUSTED[/red]" if ks.get("exhausted") else ""
                table.add_row(
                    f"Yelp {ks['label']}",
                    f"{ks['daily_used']}/{ks['daily_limit']}d  •  "
                    f"{ks['monthly_used']}/{ks['monthly_limit']}m{flag}",
                )
        else:
            table.add_row("API Today",     f"{s.get('api_count', 0)} / {s.get('daily_limit', 0)}")

        soft_cap = s.get("soft_cap")
        soft_cap_used = s.get("soft_cap_used")
        if soft_cap is not None:
            table.add_row(
                "Pacing",
                f"{soft_cap_used or 0}/{soft_cap} calls today (soft cap)",
            )

        return Panel(table, title="[dim]Stats[/dim]", border_style="dim")

    def _log_panel(self):
        visible = self._visible_lines()
        with self._kb_lock:
            total = len(self.logs)
            top = max(0, min(self.scroll_top, max(0, total - visible)))
            end = min(top + visible, total)
            window = self.logs[top:end] if total > 0 else []
            mode = self.scroll_mode

        if not window:
            inner = Text("Waiting for activity...", style="dim")
        else:
            inner = Text.from_markup("\n".join(window))

        # Scroll badge — green when live, yellow when frozen
        if mode == 'auto':
            badge = "[bold green]● LIVE[/bold green]"
            border = "green"
        else:
            badge = "[bold yellow]⏸ FROZEN[/bold yellow]"
            border = "yellow"

        bar = self._scrollbar(top, visible, total)
        title = f"{badge}  Log [dim]{top+1}-{end}/{total}[/dim] {bar}"
        return Panel(inner, title=title, border_style=border, padding=(0, 1))

    @staticmethod
    def _scrollbar(top, visible, total):
        """A 12-cell vertical scrollbar with up/down hint glyphs."""
        if total <= visible:
            return ""
        pct = top / max(1, total - visible)
        h = 12
        filled = int(round(pct * (h - 1)))
        chars = []
        for i in range(h):
            if i == filled:
                chars.append("█")
            else:
                chars.append("░")
        bar = "".join(chars)
        # Up-arrow if more above, down-arrow if more below
        up = "▲" if top > 0 else " "
        down = "▼" if (top + visible) < total else " "
        return f"[dim]{up}│{bar}│{down}[/dim]"

    def _footer_panel(self):
        status = self.state.get("status_msg", "[dim]Initializing...[/dim]")
        # Two lines: dynamic status on top, persistent keybinds underneath.
        body = Text.from_markup(f"{status}\n[dim]{self.KEYBINDS}[/dim]")
        return Panel(body, border_style="dim", padding=(0, 1))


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
def _fetch_by_location(location, category_alias, pool, log_func=None, max_results=None):
    """Location-based Yelp fetch using a YelpKeyPool.

    Returns ``(results, api_calls)`` on success, ``(None, api_calls)`` on a
    fatal error (401, all keys exhausted, network failure with no progress).
    The caller decides how to handle the ``None`` result.

    On a 429 the current key is marked exhausted via ``pool.handle_429`` and
    the next available key is acquired; pagination continues with that key.
    """
    if max_results is None:
        max_results = DEFAULT_PAGINATION_CAP

    url = 'https://api.yelp.com/v3/businesses/search'
    params = {
        'term': '',
        'location': location,
        'categories': [category_alias],
        'limit': 50,
    }

    offset = 0
    results = []
    api_calls = 0

    # Pick the current key once per page; rotate inside the loop on 429
    acquired = pool.acquire()
    if acquired is None:
        if log_func:
            log_func(f'All Yelp keys exhausted before {location}/{category_alias}', 'WARN')
        return None, 0
    api_key, key_label = acquired

    while True:
        params['offset'] = offset
        headers = {'Authorization': f'Bearer {api_key}'}

        try:
            response = requests.get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException as e:
            if log_func:
                log_func(f'Network error fetching {location}/{category_alias}: {e}', 'ERROR')
            break

        api_calls += 1
        # We always charge the call against the key, then react to status.
        pool.record_call(api_key)

        if response.status_code == 401:
            if log_func:
                log_func(f'Yelp key {key_label} invalid (401). Marking dead.', 'ERROR')
            # Treat as exhausted-forever for this period — try next key
            from datetime import datetime as _dt, timezone as _tz
            pool.mark_exhausted(api_key, until=_dt.now(_tz.utc).replace(year=_dt.now(_tz.utc).year + 1))
            nxt = pool.acquire()
            if nxt is None:
                return None, api_calls
            api_key, key_label = nxt
            continue
        elif response.status_code == 429:
            until = pool.handle_429(api_key, response)
            if log_func:
                log_func(f'Yelp 429 on key {key_label} ({location}/{category_alias}). '
                         f'Marked exhausted until {until.isoformat(timespec="minutes")}.', 'WARN')
            nxt = pool.acquire()
            if nxt is None:
                if log_func:
                    log_func('All Yelp keys exhausted.', 'WARN')
                return None, api_calls
            api_key, key_label = nxt
            # Retry the same offset with the new key
            continue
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
        # Yelp returns at most 240 results across pagination; offset 200 needs limit=40
        if offset == 200:
            params['limit'] = 40

        if len(results) >= max_results:
            break

        if offset >= 240:
            break

        time.sleep(0.2)

    return results, api_calls


def _fetch_radius_quadrant(location, category_alias, pool, lat, lng, radius, log_func=None, max_results=None):
    """Lat/lng + radius search using the YelpKeyPool.  Returns (results, api_calls)."""
    if max_results is None:
        # Quadrant searches are auxiliary — keep them cheaper than the main search
        max_results = max(100, DEFAULT_PAGINATION_CAP)

    url = 'https://api.yelp.com/v3/businesses/search'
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

    acquired = pool.acquire()
    if acquired is None:
        if log_func:
            log_func(f'All Yelp keys exhausted before radius {location}/{category_alias}', 'WARN')
        return [], 0
    api_key, key_label = acquired

    while True:
        params['offset'] = offset
        headers = {'Authorization': f'Bearer {api_key}'}
        try:
            response = requests.get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException:
            break

        api_calls += 1
        pool.record_call(api_key)

        if response.status_code == 429:
            until = pool.handle_429(api_key, response)
            if log_func:
                log_func(f'Radius 429 on key {key_label} ({location}/{category_alias}). '
                         f'Switching keys (exhausted until {until.isoformat(timespec="minutes")}).', 'WARN')
            nxt = pool.acquire()
            if nxt is None:
                return results, api_calls
            api_key, key_label = nxt
            continue
        elif response.status_code == 401:
            if log_func:
                log_func(f'Radius 401 on key {key_label} — marking dead, switching.', 'ERROR')
            from datetime import datetime as _dt, timezone as _tz
            pool.mark_exhausted(api_key, until=_dt.now(_tz.utc).replace(year=_dt.now(_tz.utc).year + 1))
            nxt = pool.acquire()
            if nxt is None:
                return results, api_calls
            api_key, key_label = nxt
            continue
        elif response.status_code != 200:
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

        if len(results) >= max_results:
            break

        if offset >= 240:
            break

        time.sleep(0.2)

    return results, api_calls


def fetch_businesses(location, category_alias, pool, log_func=None):
    """Fetch businesses for one (city, category) using the YelpKeyPool.

    Strategy (Phase 2 — fewer calls per combo):
      1. Location-based search with a default cap of ``DEFAULT_PAGINATION_CAP`` (100).
         If the first page is full AND the city is "large", escalate the cap to 240.
      2. If we hit the escalated cap and the city has known coordinates, expand
         with a *radius search*.  Default to 2 quadrants (NE + SW); only escalate
         to all 4 if the first quadrant adds significant unique results.

    Worst-case calls/combo drops from ~25 (5 pages × 1 + 5 pages × 4 quadrants)
    to ~10 in the typical case (2 pages × 1 + 2 quadrants × 2 pages).
    """
    is_large_city = location in LARGE_CITIES

    # ----- Stage 1: location search with low cap -------------------------
    results, api_calls = _fetch_by_location(
        location, category_alias, pool, log_func,
        max_results=DEFAULT_PAGINATION_CAP,
    )

    if results is None:
        return None, api_calls

    # If we hit the low cap AND city is large, escalate to 240 cap
    hit_low_cap = len(results) >= DEFAULT_PAGINATION_CAP
    if hit_low_cap and is_large_city and DEFAULT_PAGINATION_CAP < ESCALATED_PAGINATION_CAP:
        if log_func:
            log_func(f'{location}/{category_alias}: hit {DEFAULT_PAGINATION_CAP} cap, escalating to {ESCALATED_PAGINATION_CAP}', 'INFO')
        more, more_calls = _fetch_by_location(
            location, category_alias, pool, log_func,
            max_results=ESCALATED_PAGINATION_CAP,
        )
        api_calls += more_calls
        if more is not None:
            seen = {b['id'] for b in results}
            for b in more:
                if b['id'] not in seen:
                    results.append(b)
                    seen.add(b['id'])

    # ----- Stage 2: radius expansion only if escalated cap saturated -----
    if len(results) >= ESCALATED_PAGINATION_CAP and location in CITY_COORDINATES:
        if log_func:
            log_func(f'{location}/{category_alias}: hit {ESCALATED_PAGINATION_CAP} cap — adaptive radius search', 'WARN')
        lat, lng = CITY_COORDINATES[location]
        offset_deg = 0.04
        # Adaptive: probe 2 quadrants first; only run 4 if the first probe
        # adds significant unique results (>= 20).
        probe_quadrants = [
            (lat + offset_deg, lng + offset_deg, 'NE'),
            (lat - offset_deg, lng - offset_deg, 'SW'),
        ]
        full_quadrants = [
            (lat + offset_deg, lng - offset_deg, 'NW'),
            (lat - offset_deg, lng + offset_deg, 'SE'),
        ]
        seen_ids = {b['id'] for b in results}
        radius_calls = 0

        # Probe pass
        first_probe_added = 0
        for q_lat, q_lng, q_name in probe_quadrants:
            q_results, q_calls = _fetch_radius_quadrant(
                location, category_alias, pool, q_lat, q_lng, 4000, log_func,
                max_results=DEFAULT_PAGINATION_CAP,
            )
            radius_calls += q_calls
            added_here = 0
            for biz in q_results:
                if biz['id'] not in seen_ids:
                    seen_ids.add(biz['id'])
                    results.append(biz)
                    added_here += 1
            if q_name == 'NE':
                first_probe_added = added_here
            if log_func:
                log_func(f'  Radius {q_name}: {len(q_results)} found, {added_here} new, {len(results)} total unique', 'INFO')

        # Escalate to remaining quadrants only if probe was productive
        if first_probe_added >= 20:
            for q_lat, q_lng, q_name in full_quadrants:
                q_results, q_calls = _fetch_radius_quadrant(
                    location, category_alias, pool, q_lat, q_lng, 4000, log_func,
                    max_results=DEFAULT_PAGINATION_CAP,
                )
                radius_calls += q_calls
                added_here = 0
                for biz in q_results:
                    if biz['id'] not in seen_ids:
                        seen_ids.add(biz['id'])
                        results.append(biz)
                        added_here += 1
                if log_func:
                    log_func(f'  Radius {q_name}: {len(q_results)} found, {added_here} new, {len(results)} total unique', 'INFO')
        elif log_func:
            log_func(f'  Radius probe added only {first_probe_added} unique — skipping NW/SE quadrants', 'INFO')

        api_calls += radius_calls
        if log_func:
            log_func(f'{location}/{category_alias}: Radius search complete — {len(results)} total businesses', 'OK')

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
        'version': 2,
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
        # Phase 2c: per-category counts of how many cities returned 0 results.
        # Once a category has been 0 in EMPTY_PRUNE_THRESHOLD cities, the
        # remaining (smaller) cities skip it without an API call.
        'empty_category_counts': {},
        # Phase 3 pacing: track soft-cap state across runs so we don't refill
        # immediately after a paced sleep.
        'paced_until': None,
        'errors': [],
    }


# -- Sleep / Pacing -----------------------------------------------------------
def sleep_until_pool_recovery(tui, pool):
    """Sleep until at least one Yelp key becomes available again.

    Uses ``pool.soonest_reset()`` which considers per-key
    ``exhausted_until`` deadlines, the next UTC midnight (for daily caps),
    and the billing-period end (for monthly caps).  Falls back to next
    UTC midnight if the pool can't determine a reset time.
    """
    from datetime import datetime as _dt, timezone as _tz
    now = _dt.now(_tz.utc)
    target = pool.soonest_reset() if pool else None
    if target is None:
        target = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if target.tzinfo is None:
        target = target.replace(tzinfo=_tz.utc)

    seconds = max(0, int((target - now).total_seconds()))
    if seconds <= 0:
        return

    info = billing_period_info()
    tui.log(
        f'All Yelp keys exhausted. Sleeping {seconds // 3600}h {(seconds % 3600) // 60}m '
        f'until {target.strftime("%Y-%m-%d %H:%M UTC")} '
        f'(billing period ends {info["end"].date()}, {info["days_left"]}d left).',
        'WARN',
    )

    while seconds > 0:
        h = seconds // 3600
        m = (seconds % 3600) // 60
        s = seconds % 60
        tui.update(status_msg=f'[yellow]Rate limited — resuming in {h}h{m:02d}m{s:02d}s[/yellow]')
        try:
            tui.handle_input()
        except Exception:
            pass
        time.sleep(1)
        seconds -= 1

    tui.log('Sleep window over — checking pool and resuming.', 'OK')


# Backwards-compat alias for any leftover call sites; new code should use
# sleep_until_pool_recovery directly.
def sleep_until_midnight(tui):
    """Legacy: sleep until 00:01 next UTC day. Prefer sleep_until_pool_recovery."""
    from datetime import datetime as _dt, timezone as _tz
    now = _dt.now(_tz.utc)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    seconds = max(0, int((tomorrow - now).total_seconds()))
    tui.log(
        f'Sleeping until {tomorrow.strftime("%H:%M UTC")} '
        f'({seconds // 3600}h {(seconds % 3600) // 60}m)',
        'WARN',
    )
    while seconds > 0:
        tui.update(status_msg=f'[yellow]Rate limited -- sleeping {seconds}s until midnight UTC[/yellow]')
        time.sleep(1)
        seconds -= 1
    tui.log('Midnight reached -- resuming pipeline', 'OK')


def compute_daily_soft_cap(pool):
    """Phase 3 pacing: how many calls we should allow today.

    Given the monthly remaining across all keys and days left in the billing
    period, compute an averaged daily allowance plus a 10% headroom.  The
    pacer's aim is to avoid burning the whole monthly bucket in week 1 when
    there's no daily cap.  Returns ``(soft_cap, monthly_remaining, days_left)``.
    """
    if pool is None or pool.empty:
        return 0, 0, 1
    monthly_remaining = pool.total_monthly_remaining()
    info = billing_period_info()
    days_left = max(1, info["days_left"])
    soft_cap = int((monthly_remaining / days_left) * 1.1)
    daily_capacity = pool.total_daily_remaining()
    if daily_capacity > 0:
        soft_cap = min(soft_cap, daily_capacity)
    return max(1, soft_cap), monthly_remaining, days_left


def todays_calls_so_far(pool):
    """Sum of calls made today across all pool keys (UTC)."""
    if pool is None or pool.empty:
        return 0
    return sum(s["daily_used"] for s in pool.status())


def sleep_until_next_utc_day(tui, reason="daily soft cap reached"):
    """Sleep until the next UTC midnight (used by the pacer)."""
    from datetime import datetime as _dt, timezone as _tz
    now = _dt.now(_tz.utc)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    seconds = max(0, int((tomorrow - now).total_seconds()))
    tui.log(
        f'{reason}. Pacing — sleeping {seconds // 3600}h {(seconds % 3600) // 60}m to next UTC day.',
        'WARN',
    )
    while seconds > 0:
        h = seconds // 3600
        m = (seconds % 3600) // 60
        s = seconds % 60
        tui.update(status_msg=f'[yellow]Pacing — resuming in {h}h{m:02d}m{s:02d}s[/yellow]')
        try:
            tui.handle_input()
        except Exception:
            pass
        time.sleep(1)
        seconds -= 1
    tui.log('Pacing window over — resuming pipeline.', 'OK')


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
    if YELP_POOL.empty:
        logger.error("No YELP_API_KEY / _2 / _3 found in .env file")
        console.print('[bold red]No Yelp API keys found in .env (YELP_API_KEY / _2 / _3)[/bold red]')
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

    # Migrate old state files that lack new fields
    state.setdefault('empty_category_counts', {})
    state.setdefault('paced_until', None)

    # Start the TUI immediately -- no pre-start echo spam
    tui.start(state['total_combos'])
    save_state(state)

    # -- Initial Yelp pool diagnostics ------------------------------------
    info = billing_period_info()
    tui.log(
        f'Yelp keys loaded: {YELP_POOL.size}.  Billing period '
        f'{info["start"].date()} -> {info["end"].date()} '
        f'({info["days_left"]} days left).',
        'INFO',
    )
    for s in YELP_POOL.status():
        flag = ' [EXHAUSTED]' if s['exhausted'] else ''
        tui.log(
            f"  {s['label']}: {s['daily_used']}/{s['daily_limit']} today, "
            f"{s['monthly_used']}/{s['monthly_limit']} this period{flag}",
            'INFO',
        )
    soft_cap, monthly_remaining, days_left = compute_daily_soft_cap(YELP_POOL)
    tui.log(
        f'Pacing: {monthly_remaining} calls left across pool, {days_left} days left, '
        f'soft cap today = {soft_cap} calls.',
        'INFO',
    )

    if is_resume:
        tui.log(f'Resuming from: {state.get("current_city", "start")}', 'INFO')
        tui.log(f'Progress: {state.get("completed_count", 0)}/{state.get("total_combos", 0)} combos done', 'INFO')
    else:
        tui.log('Starting fresh pipeline run', 'INFO')
        tui.log(f'Total: {len(TOP_15_CITIES)} cities x {len(all_categories)} categories = {state["total_combos"]}', 'INFO')

    # -- Main loop --------------------------------------------------------
    city_start = state['current_city_index']
    cat_start = state['current_category_index'] if state['current_city_index'] == city_start else 0

    # Pre-compute today's call budget once; it's refreshed on day rollover
    daily_soft_cap, _, _ = compute_daily_soft_cap(YELP_POOL)
    today_baseline_calls = todays_calls_so_far(YELP_POOL)
    pacing_disabled = os.getenv("YELP_DISABLE_PACING", "").strip() == "1"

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

            # -- Phase 2c: empty-combo pruning ------------------------
            empty_count = state['empty_category_counts'].get(alias, 0)
            if empty_count >= EMPTY_PRUNE_THRESHOLD and city not in LARGE_CITIES:
                tui.log(
                    f'Skipping {city}/{title} — category empty in {empty_count} prior cities (saved 1 call)',
                    'SKIP',
                )
                state['completed_count'] += 1
                save_state(state)
                continue

            # -- Phase 1c: pool exhaustion check ----------------------
            if YELP_POOL.acquire() is None:
                save_state(state)
                sleep_until_pool_recovery(tui, YELP_POOL)
                # Refresh pacing after sleep (we crossed a UTC day boundary likely)
                daily_soft_cap, _, _ = compute_daily_soft_cap(YELP_POOL)
                today_baseline_calls = todays_calls_so_far(YELP_POOL)

            # -- Phase 3: daily soft cap check ------------------------
            if not pacing_disabled:
                used_today = todays_calls_so_far(YELP_POOL) - today_baseline_calls
                # `used_today` is >= 0 across the same UTC day, but resets when day rolls over
                if used_today >= daily_soft_cap:
                    save_state(state)
                    tui.log(
                        f'Daily soft cap reached ({used_today}/{daily_soft_cap} pacing calls).  Pausing to next UTC day.',
                        'INFO',
                    )
                    sleep_until_next_utc_day(tui, reason='daily soft cap reached')
                    daily_soft_cap, _, _ = compute_daily_soft_cap(YELP_POOL)
                    today_baseline_calls = todays_calls_so_far(YELP_POOL)

            # -- Display status ---------------------------------------
            combo_num = city_idx * len(all_categories) + cat_idx + 1
            total = state['total_combos']

            pool_status = YELP_POOL.status()
            api_count = sum(s["daily_used"] for s in pool_status)
            api_limit = sum(s["daily_limit"] for s in pool_status)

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
                api_count=api_count,
                daily_limit=api_limit,
                pool_status=pool_status,
                soft_cap=daily_soft_cap,
                soft_cap_used=todays_calls_so_far(YELP_POOL) - today_baseline_calls,
                status_msg='[bold cyan]Fetching from Yelp API...[/bold cyan]  [dim]Press Ctrl+C to pause[/dim]',
            )

            # -- Fetch from Yelp --------------------------------------
            businesses, api_calls = fetch_businesses(city, alias, YELP_POOL, log_func=tui.log)

            if businesses is None:
                if api_calls == 0:
                    # Either pool exhausted before we started, or hard network failure.
                    if YELP_POOL.acquire() is None:
                        tui.log(f'All keys exhausted before {city}/{title}. Sleeping until recovery.', 'WARN')
                        save_state(state)
                        sleep_until_pool_recovery(tui, YELP_POOL)
                        # Don't increment completed; retry this combo on the next loop pass
                        continue
                    tui.log(f'Skipped {city}/{title} -- network/API error', 'ERROR')
                    state['errors'].append(f'{city}/{alias}: API error')
                    save_state(state)
                    continue
                else:
                    # We started fetching but ran out of keys mid-way.
                    if YELP_POOL.acquire() is None:
                        tui.log(f'Pool exhausted mid-fetch on {city}/{title}. Sleeping until recovery.', 'WARN')
                        save_state(state)
                        sleep_until_pool_recovery(tui, YELP_POOL)
                    else:
                        tui.log(f'Transient error on {city}/{title}; skipping and continuing.', 'WARN')
                        state['errors'].append(f'{city}/{alias}: transient (skipped)')
                        save_state(state)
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
                # Phase 2c: track empty results
                state['empty_category_counts'][alias] = state['empty_category_counts'].get(alias, 0) + 1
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

            # Tiny breather between combos and a check for user-requested quit.
            # The keyboard thread handles scrolling continuously, so no polling
            # loop is needed here.
            time.sleep(0.5)
            if tui.quit_requested:
                tui.log('Quit requested by user (q). Saving state and exiting.', 'WARN')
                state['status'] = 'paused'
                save_state(state)
                tui.stop()
                console.print('[yellow]Pipeline paused. Run again to resume.[/yellow]')
                sys.exit(0)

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
