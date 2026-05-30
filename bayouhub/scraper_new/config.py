import os
from dotenv import load_dotenv

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.dirname(SCRIPT_DIR)
ROOT_DIR = os.path.dirname(PARENT_DIR)

load_dotenv(os.path.join(ROOT_DIR, '.env'), override=True)

# Initialize logging when config is loaded
try:
    from logging_config import setup_logging
    setup_logging()
except Exception:
    pass  # Logging init is optional if config loaded before logging_config is available

# ── Yelp Fusion API (used by no-website enricher) ───────────────────────────
# Load all available keys from .env so no_website_enricher's built-in
# round-robin rotation actually has multiple keys to rotate through.
YELP_API_KEYS = [
    k for k in (
        (os.getenv("YELP_API_KEY") or "").strip(),
        (os.getenv("YELP_API_KEY_2") or "").strip(),
        (os.getenv("YELP_API_KEY_3") or "").strip(),
    ) if k
]

# ── LLM Provider: OpenRouter ─────────────────────────────────────────────────
OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip()
OPENROUTER_API_KEY_2 = (os.getenv("OPENROUTER_API_KEY_2") or "").strip()
OPENROUTER_API_KEYS = [k for k in [OPENROUTER_API_KEY, OPENROUTER_API_KEY_2] if k]

OPENROUTER_MODELS = [
    "google/gemini-2.0-flash-lite:free",
    "meta-llama/llama-3.3-70b-instruct:free",
    "qwen/qwen3-8b:free",
    "microsoft/phi-4-reasoning-plus:free",
    "mistralai/mistral-7b-instruct:free",
    "google/gemini-2.0-flash-exp:free",
]

# ── LLM Provider: Groq ───────────────────────────────────────────────────────
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_TIMEOUT = 15

GROQ_MODELS = [
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "mixtral-8x7b-32768",
]

# Tiered fallback: OpenRouter first, Groq second
MODELS = OPENROUTER_MODELS + GROQ_MODELS

MODEL_FAILURE_THRESHOLD = 3
MODEL_COOLDOWN_SECONDS = 300

MIN_LLM_INTERVAL = 10          # seconds between calls to same model
LLM_COOLDOWN_ON_429 = 120      # seconds cooldown after rate limit
NA_RETRY_COOLDOWN = 5          # seconds cooldown between LLM model attempts after N/A
MAX_CRAWL_RETRIES = 2          # max re-crawl attempts per business (HTTP → Firecrawl)

MAX_CONCURRENT_PAGES = 5
REQUEST_TIMEOUT = 15
MAX_PAGES_PER_SITE = 20
BATCH_LIMIT = 180

# ── Multi-Agent Concurrency Limits ──────────────────────────────────────────
MAX_CONCURRENT_YELP = 3         # Yelp Fusion API rate limit
MAX_CONCURRENT_HTTP_CRAWLS = 10 # HTTP fetches across all businesses
MAX_CONCURRENT_DDG = 3          # DuckDuckGo search rate limit
MAX_CONCURRENT_FIRECRAWL = 2    # Firecrawl browser instances

# ── Feature Toggles ────────────────────────────────────────────────────
ENABLE_FIRECRAWL = False        # Set True if Firecrawl Docker container is running
SKIP_OPENROUTER_ON_401 = True   # Skip all OpenRouter models if all keys get 401

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

SKIP_PATTERNS = [
    '/blog/', '/privacy', '/terms', '/careers', '/jobs', '/hiring',
    '/login', '/signup', '/register', '/account', '/cart', '/checkout',
    '/search', '/tag/', '/category/', '/author/',
    '.pdf', '.jpg', '.jpeg', '.png', '.gif', '.svg', '.css', '.js',
    'mailto:', 'tel:', 'javascript:',
    'facebook.com', 'instagram.com', 'twitter.com', 'linkedin.com',
    'youtube.com', 'yelp.com', 'mapquest.com', 'google.com/maps',
]

DATA_DIR = os.path.join(ROOT_DIR, 'data')
SILVER_DIR = os.path.join(DATA_DIR, 'silver')

INPUT_CSV_PRIMARY = os.path.join(SILVER_DIR, 'new_testing_silver_v2.csv')
INPUT_CSV_SECONDARY = os.path.join(SCRIPT_DIR, 'empty_long_and_short_description.csv')
OUTPUT_CSV = os.path.join(SILVER_DIR, 'silver_output.csv')
FAILED_CSV = os.path.join(SILVER_DIR, 'scrape_failed_rows.csv')
ERROR_RETRY_CSV = os.path.join(SILVER_DIR, 'error_retry.csv')
ANALYTICS_FILE = os.path.join(SILVER_DIR, 'analytics.json')
SOCIALS_CSV = os.path.join(SILVER_DIR, 'socials.csv')

# ── Shared skip-domain list (single source of truth for scraper, layer2, firecrawl) ──
DIRECTORY_SKIP_DOMAINS = [
    'yellowpages.com', 'manta.com', 'bbb.org',
    'chamberofcommerce.com', 'superpages.com', 'merchantcircle.com',
    'citysearch.com', 'angi.com', 'thumbtack.com', 'bizjournals.com',
    'hotfrog.com', 'cylex.us.com', 'infobel.com', 'tupalo.com',
    'lafayettetravel.com', 'restaurantji.com', 'local.yahoo.com',
    'usarestaurants.info', 'findglocal.com', 'edan.io',
    'res-menu.net', 'cybo.com', 'menu-res.com', 'menupix.com',
    'goto-restaurants.com', 'hey-restaurants.com', 'allbiz.com',
    'mymenuweb.com', 'mapquest.com',
    'google.com', 'duckduckgo.com', 'bing.com', 'yahoo.com',
    'wheree.com', 'menu-world.com', 'menu-world.org',
    'restaurantguru.com', 'restaurantjump.com', 'restaurantnearme.com',
    'restaurant360.com', 'restaurant-near-me.com',
    'doordash.com', 'order.online', 'ubereats.com', 'grubhub.com',
    'seamless.com', 'postmates.com', 'menufy.com', 'ezcater.com',
    'tripadvisor.com', 'foursquare.com',
    'macaronikid.com', 'zoominfo.com', 'groupon.com', 'opentable.com',
    'yellowbook.com', 'dexknows.com', 'local.com', 'whitepages.com',
    'yelp.com',
    'facebook.com', 'instagram.com', 'twitter.com', 'x.com',
    'linkedin.com', 'tiktok.com', 'pinterest.com', 'youtube.com',
]

# --- Browser configuration ---
def _find_chrome():
    """Auto-detect Chrome path across platforms."""
    custom = os.getenv("CHROME_PATH", "")
    if custom and os.path.isfile(custom):
        return custom
    candidates = [
        r'C:\Program Files\Google\Chrome\Application\chrome.exe',
        r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
        os.path.expanduser(r'~\AppData\Local\Google\Chrome\Application\chrome.exe'),
        '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        '/usr/bin/google-chrome',
        '/usr/bin/chromium',
        '/usr/bin/chromium-browser',
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return candidates[0]  # Fallback to Windows default

CHROME_PATH = _find_chrome()
HEADLESS_FIRST = False
BROWSER_MAX_STEPS = 10
STEP_TIMEOUT = 8  # seconds per step before forcing next

# --- Firecrawl configuration ---
FIRECRAWL_BASE_URL = os.getenv("FIRECRAWL_BASE_URL", "http://localhost:3002")
FIRECRAWL_API_KEY = os.getenv("FIRECRAWL_API_KEY", "")
