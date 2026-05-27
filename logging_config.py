"""
Centralized logging configuration for LA DataScraper.

Provides three output destinations:
1. Terminal (colored, human-readable)
2. Rotating log files (structured, persistent)
3. SQLite database (queryable, structured events)

Usage:
    from logging_config import get_logger

    logger = get_logger("scraper")
    logger.info("Starting scrape")
    logger.error("Failed to fetch URL")
    logger.log_business_event("enrichment_success", business_name="Joe's Cafe", url="https://example.com")
"""

import logging
import logging.handlers
import os
import sqlite3
import sys
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Any

# ── Paths ────────────────────────────────────────────────────────────────────

PROJECT_ROOT = Path(__file__).parent
LOGS_DIR = PROJECT_ROOT / "logs"
LOGS_DIR.mkdir(exist_ok=True)

DB_PATH = LOGS_DIR / "scraper_logs.db"

# ── SQLite Handler ───────────────────────────────────────────────────────────


class SQLiteHandler(logging.Handler):
    """Writes log records to a SQLite database for structured querying."""

    def __init__(self, db_path: Path):
        super().__init__()
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    level TEXT NOT NULL,
                    logger_name TEXT NOT NULL,
                    message TEXT NOT NULL,
                    module TEXT,
                    function TEXT,
                    line INTEGER,
                    extra_data TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS business_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    business_name TEXT,
                    city TEXT,
                    category TEXT,
                    data TEXT
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_logs_timestamp ON logs(timestamp)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_logs_level ON logs(level)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_events_type ON business_events(event_type)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_events_timestamp ON business_events(timestamp)
            """)

    def emit(self, record: logging.LogRecord):
        try:
            ts = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat()
            extra_data = json.dumps(getattr(record, "extra_data", {}), default=str)

            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    """
                    INSERT INTO logs (timestamp, level, logger_name, message, module, function, line, extra_data)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ts,
                        record.levelname,
                        record.name,
                        record.getMessage(),
                        record.module,
                        record.funcName,
                        record.lineno,
                        extra_data,
                    ),
                )
        except Exception:
            self.handleError(record)

    def log_business_event(
        self,
        event_type: str,
        business_name: Optional[str] = None,
        city: Optional[str] = None,
        category: Optional[str] = None,
        data: Optional[dict] = None,
    ):
        ts = datetime.now(tz=timezone.utc).isoformat()
        data_json = json.dumps(data or {}, default=str)

        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO business_events (timestamp, event_type, business_name, city, category, data)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ts, event_type, business_name, city, category, data_json),
            )


# ── Colored Formatter ────────────────────────────────────────────────────────

class ColoredFormatter(logging.Formatter):
    """Terminal formatter with ANSI colors based on log level."""

    COLORS = {
        logging.DEBUG: "\033[36m",       # Cyan
        logging.INFO: "\033[32m",        # Green
        logging.WARNING: "\033[33m",     # Yellow
        logging.ERROR: "\033[31m",       # Red
        logging.CRITICAL: "\033[35m",    # Magenta
    }
    RESET = "\033[0m"

    def format(self, record: logging.LogRecord) -> str:
        color = self.COLORS.get(record.levelno, "")
        levelname = f"{color}{record.levelname:<8}{self.RESET}"
        ts = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
        name = f"\033[90m{record.name:<20}{self.RESET}"
        msg = record.getMessage()

        if record.exc_info and record.exc_info[0] is not None:
            msg += "\n" + self.formatException(record.exc_info)

        return f"{ts} | {levelname} | {name} | {msg}"


# ── File Formatter ───────────────────────────────────────────────────────────

FILE_FORMATTER = logging.Formatter(
    "%(asctime)s | %(levelname)-8s | %(name)-20s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


# ── Logger Factory ───────────────────────────────────────────────────────────

_initialized = False
sqlite_handler: Optional[SQLiteHandler] = None


def setup_logging(
    level: int = logging.INFO,
    log_file: Optional[Path] = None,
    max_bytes: int = 10 * 1024 * 1024,  # 10 MB
    backup_count: int = 5,
) -> SQLiteHandler:
    """
    Initialize the logging system. Call once at app startup.

    Args:
        level: Minimum log level (default: INFO)
        log_file: Path to log file (default: logs/scraper_YYYY-MM-DD.log)
        max_bytes: Max size per log file before rotation
        backup_count: Number of rotated files to keep

    Returns:
        SQLiteHandler instance for business event logging
    """
    global _initialized, sqlite_handler

    if _initialized:
        return sqlite_handler

    if log_file is None:
        # Include time in filename to ensure separate logs per run
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        log_file = LOGS_DIR / f"scraper_{timestamp}.log"

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    # Remove existing handlers (prevent duplicates on re-init)
    root_logger.handlers.clear()

    # Terminal handler
    terminal_handler = logging.StreamHandler(sys.stdout)
    terminal_handler.setLevel(level)
    terminal_handler.setFormatter(ColoredFormatter())
    root_logger.addHandler(terminal_handler)

    # File handler (rotating)
    file_handler = logging.handlers.RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(FILE_FORMATTER)
    root_logger.addHandler(file_handler)

    # SQLite handler
    sqlite_handler = SQLiteHandler(DB_PATH)
    sqlite_handler.setLevel(level)
    root_logger.addHandler(sqlite_handler)

    _initialized = True
    return sqlite_handler


def get_logger(name: str) -> logging.Logger:
    """
    Get a logger instance. Call setup_logging() first.

    Args:
        name: Logger name (typically module name, e.g., "scraper", "llm_client")

    Returns:
        Logger instance
    """
    return logging.getLogger(f"lascraper.{name}")


def log_business_event(
    event_type: str,
    business_name: Optional[str] = None,
    city: Optional[str] = None,
    category: Optional[str] = None,
    data: Optional[dict] = None,
):
    """
    Log a structured business event to SQLite.

    Args:
        event_type: Type of event (e.g., "enrichment_success", "url_discovered", "llm_failure")
        business_name: Name of the business
        city: City of the business
        category: Category of the business
        data: Additional structured data
    """
    global sqlite_handler
    if sqlite_handler:
        sqlite_handler.log_business_event(event_type, business_name, city, category, data)
    else:
        # Fallback: log as warning if SQLite not initialized
        logging.getLogger("lascraper").warning(
            f"Business event logged before init: {event_type} - {business_name}"
        )
