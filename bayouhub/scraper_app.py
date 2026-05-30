"""Streamlit app for the bayouhub description scraper."""
import asyncio
import csv
import sys
import threading
import queue
import os
import json
import shutil
import tempfile
from datetime import datetime

from logging_config import get_logger, setup_logging

logger = get_logger("scraper_app")

# Windows + Python 3.13 fix: ensure ProactorEventLoop supports subprocess
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    import nest_asyncio
    nest_asyncio.apply()

import streamlit as st
import pandas as pd
from streamlit_autorefresh import st_autorefresh

# Ensure scraper_new is on the path
scraper_new_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'scraper_new')
sys.path.insert(0, scraper_new_dir)

from scraper import process_csv, retry_blank_urls, retry_error_csv
from config import INPUT_CSV_PRIMARY, OUTPUT_CSV, BATCH_LIMIT, ERROR_RETRY_CSV, OPENROUTER_API_KEYS, YELP_API_KEYS
from analytics import get_analytics, get_daily_summary, get_model_stats as get_analytics_model_stats, get_browser_stats, get_recent_failures

# ── Startup Health Check ────────────────────────────────────────────────────
def _run_health_check():
    """Quickly verify API keys are functional. Returns list of error messages."""
    errors = []
    import requests

    # OpenRouter
    if OPENROUTER_API_KEYS:
        try:
            resp = requests.get(
                "https://openrouter.ai/api/v1/auth/key",
                headers={"Authorization": f"Bearer {OPENROUTER_API_KEYS[0]}"},
                timeout=10,
            )
            if resp.status_code == 401:
                errors.append("OpenRouter API key is invalid or expired. Check `.env`.")
            elif not resp.ok:
                errors.append(f"OpenRouter API returned {resp.status_code}. Check key health.")
        except Exception as e:
            errors.append(f"OpenRouter API unreachable: {e}")
    else:
        errors.append("No OpenRouter API key found in `.env`.")

    # Yelp
    if YELP_API_KEYS:
        try:
            resp = requests.get(
                "https://api.yelp.com/v3/businesses/search",
                headers={"Authorization": f"Bearer {YELP_API_KEYS[0]}"},
                params={"term": "test", "location": "Lafayette, LA", "limit": 1},
                timeout=10,
            )
            if resp.status_code == 401:
                errors.append("Yelp API key is invalid or expired. Check `.env`.")
            elif resp.status_code == 400:
                pass  # 400 means key works but query was bad — acceptable
            elif not resp.ok:
                errors.append(f"Yelp API returned {resp.status_code}. Check key health.")
        except Exception as e:
            errors.append(f"Yelp API unreachable: {e}")
    else:
        errors.append("No Yelp API key found in `.env`.")

    return errors


if "_health_check_done" not in st.session_state:
    # Run health check in a background thread so it doesn't block the UI
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        future = ex.submit(_run_health_check)
        try:
            st.session_state._health_errors = future.result(timeout=15)
        except concurrent.futures.TimeoutError:
            st.session_state._health_errors = ["Health check timed out — API may be slow."]
    st.session_state._health_check_done = True

if st.session_state.get("_health_errors"):
    with st.container(border=True):
        st.warning("⚠️ **API Key Issues Detected**")
        for err in st.session_state._health_errors:
            st.markdown(f"- {err}")
        st.caption("Fix your `.env` file and restart the app.")

# Per-session worker registry — keyed by session ID to support multiple concurrent sessions
if "_session_workers" not in globals():
    globals()["_session_workers"] = {}

def _get_session_id() -> str:
    """Return a stable ID for the current Streamlit session."""
    ctx = st.runtime.scriptrunner.get_script_run_ctx()
    return ctx.session_id if ctx else "default"

def _get_global_worker() -> dict:
    sid = _get_session_id()
    if sid not in globals()["_session_workers"]:
        globals()["_session_workers"][sid] = {
            "thread": None, "q": None, "stop_event": None,
            "last_status": [], "last_progress": (0, 0), "last_result": None,
        }
    return globals()["_session_workers"][sid]

# Sync session state with this session's worker state
_gw = _get_global_worker()
if "worker" not in st.session_state or st.session_state.worker is None:
    st.session_state.worker = _gw["thread"]
    st.session_state.q = _gw["q"]
    st.session_state.stop_event = _gw["stop_event"]
    st.session_state.last_status = _gw["last_status"]
    st.session_state.last_progress = _gw["last_progress"]
    st.session_state.last_result = _gw["last_result"]

for key in ["run_mode", "cleanup_done"]:
    if key not in st.session_state:
        st.session_state[key] = None

# ── Helper: detect next start row from output file ───────────────────────────
def detect_start_row(output_path: str) -> int:
    """Return the 1-based row number to resume from (= number of data rows already written + 1)."""
    if not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
        return 1
    try:
        import csv
        with open(output_path, 'r', encoding='utf-8') as f:
            reader = csv.reader(f)
            # Count rows excluding header
            row_count = sum(1 for _ in reader) - 1
        return max(1, row_count + 1)
    except Exception as e:
        logger.error(f"Error reading output file for start row detection: {e}")
        return 1

# ── Worker thread helpers ────────────────────────────────────────────────────
def _run_worker(coro_factory, q: queue.Queue, stop_event: threading.Event):
    """Runs an async coroutine in a fresh event loop inside a thread."""
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    async def main():
        return await coro_factory()

    try:
        result = asyncio.run(main())
        q.put(("done", result))
    except Exception as e:
        q.put(("error", str(e)))


def _drain_queue(q: queue.Queue):
    """Pull all messages from the worker queue into session state."""
    from datetime import datetime
    status_updates = []
    prog_current, prog_total = st.session_state.last_progress
    while True:
        try:
            kind, payload = q.get_nowait()
            if kind == "status":
                ts = datetime.now().strftime("%H:%M:%S")
                status_updates.append(f"[{ts}] {payload}")
            elif kind == "progress":
                prog_current, prog_total = payload
            elif kind in ("done", "error"):
                st.session_state.last_result = (kind, payload)
                _get_global_worker()["last_result"] = (kind, payload)
                st.session_state.worker = None
                _get_global_worker()["thread"] = None
        except queue.Empty:
            break
    if status_updates:
        st.session_state.last_status.extend(status_updates)
        # Cap at 500 entries to avoid memory growth
        if len(st.session_state.last_status) > 500:
            st.session_state.last_status = st.session_state.last_status[-500:]
    st.session_state.last_progress = (prog_current, prog_total)
    _get_global_worker()["last_progress"] = (prog_current, prog_total)
    _get_global_worker()["last_status"] = st.session_state.last_status


def start_daemon_thread(coro_creator):
    """Helper to start the background thread, registering it in this session's worker slot."""
    q = queue.Queue()
    stop_event = threading.Event()
    
    def coro_factory():
        return coro_creator(q, stop_event)
        
    t = threading.Thread(target=_run_worker, args=(coro_factory, q, stop_event), daemon=True)
    
    gw = _get_global_worker()
    gw.update({
        "thread": t, "q": q, "stop_event": stop_event,
        "last_status": [], "last_progress": (0, 0), "last_result": None,
    })
    
    st.session_state.worker = t
    st.session_state.q = q
    st.session_state.stop_event = stop_event
    st.session_state.last_status = []
    st.session_state.last_progress = (0, 0)
    st.session_state.last_result = None
    st.session_state.cleanup_done = None
    t.start()


# ── Post-processing helpers ──────────────────────────────────────────────────
def _is_failed_value(val, field_name=None):
    if pd.isna(val):
        return True
    s = str(val).strip()
    if s == '' or s.upper() == 'SCRAPE_FAILED':
        return True
    # Email: N/A is acceptable
    if field_name == 'email' and s.upper() in ('N/A', 'NA'):
        return False
    if s.upper() in ('N/A', 'NA'):
        return True
    return False

def _backup_file(path: str):
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        base, ext = os.path.splitext(path)
        backup_path = f"{base}_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}"
        shutil.copy2(path, backup_path)
        return backup_path
    return None

def run_cleanup():
    """Scan silver_output for failed rows, move them from silver_v2 to error_retry."""
    if not os.path.isfile(OUTPUT_CSV) or os.path.getsize(OUTPUT_CSV) == 0:
        st.warning("No silver_output.csv found — nothing to clean.")
        return

    output_df = pd.read_csv(OUTPUT_CSV, keep_default_na=False)
    if output_df.empty:
        st.warning("silver_output.csv is empty — nothing to clean.")
        return

    # Identify failed rows
    # URL = N/A is acceptable if descriptions are present (no-website enrichment)
    short_failed = output_df['Listing Short Description'].apply(lambda x: _is_failed_value(x, 'short_desc'))
    long_failed = output_df['Listing Long Description'].apply(lambda x: _is_failed_value(x, 'long_desc'))
    desc_failed = short_failed | long_failed

    url_failed = output_df['Listing URL'].apply(lambda x: _is_failed_value(x, 'url'))
    # Only count URL as a failure cause if descriptions are also failed
    url_real_failed = url_failed & desc_failed

    failed_mask = (
        output_df['Listing Email'].apply(lambda x: _is_failed_value(x, 'email')) |
        output_df['Listing Address'].apply(lambda x: _is_failed_value(x, 'address')) |
        desc_failed |
        url_real_failed
    )
    failed_df = output_df[failed_mask].copy()
    success_df = output_df[~failed_mask].copy()

    if failed_df.empty:
        st.success("✅ No failed rows found in silver_output.csv. All rows look good!")
        st.session_state.cleanup_done = True
        return

    # Backup silver_v2
    _backup_file(INPUT_CSV_PRIMARY)

    # Load silver_v2 and remove failed rows
    if os.path.isfile(INPUT_CSV_PRIMARY) and os.path.getsize(INPUT_CSV_PRIMARY) > 0:
        silver_v2_df = pd.read_csv(INPUT_CSV_PRIMARY, keep_default_na=False)
        if not silver_v2_df.empty:
            failed_df['_dup_key'] = (
                failed_df['Listing Title'].astype(str).str.lower().str.strip() + '|' +
                failed_df['Listing Address'].astype(str).str.lower().str.strip()
            )
            silver_v2_df['_dup_key'] = (
                silver_v2_df['Listing Title'].astype(str).str.lower().str.strip() + '|' +
                silver_v2_df['Listing Address'].astype(str).str.lower().str.strip()
            )
            before_count = len(silver_v2_df)
            silver_v2_df = silver_v2_df[~silver_v2_df['_dup_key'].isin(set(failed_df['_dup_key']))].copy()
            after_count = len(silver_v2_df)
            silver_v2_df = silver_v2_df.drop(columns=['_dup_key'], errors='ignore')
            silver_v2_df.to_csv(INPUT_CSV_PRIMARY, index=False)
            removed_count = before_count - after_count
        else:
            removed_count = 0
    else:
        removed_count = 0

    # Build error_retry rows
    error_retry_path = ERROR_RETRY_CSV
    error_retry_header = [
        'Listing Title', 'Listing Email', 'Listing URL', 'Listing Address',
        'Listing Short Description', 'Listing Long Description',
        'Failure Reason', 'Timestamp', 'Retry Count'
    ]

    new_error_rows = []
    for _, row in failed_df.iterrows():
        reasons = []
        short_ok = not _is_failed_value(row.get('Listing Short Description', ''), 'short_desc')
        long_ok = not _is_failed_value(row.get('Listing Long Description', ''), 'long_desc')
        desc_ok = short_ok and long_ok

        if _is_failed_value(row.get('Listing Email', ''), 'email'):
            reasons.append('Email failed')
        # URL N/A is not a failure if descriptions are present
        if _is_failed_value(row.get('Listing URL', ''), 'url') and not desc_ok:
            reasons.append('URL failed')
        if _is_failed_value(row.get('Listing Address', ''), 'address'):
            reasons.append('Address failed')
        if _is_failed_value(row.get('Listing Short Description', ''), 'short_desc'):
            reasons.append('Short description failed')
        if _is_failed_value(row.get('Listing Long Description', ''), 'long_desc'):
            reasons.append('Long description failed')
        new_error_rows.append({
            'Listing Title': row.get('Listing Title', ''),
            'Listing Email': row.get('Listing Email', ''),
            'Listing URL': row.get('Listing URL', ''),
            'Listing Address': row.get('Listing Address', ''),
            'Listing Short Description': row.get('Listing Short Description', ''),
            'Listing Long Description': row.get('Listing Long Description', ''),
            'Failure Reason': '; '.join(reasons),
            'Timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'Retry Count': 0
        })

    # Atomic merge: read existing error_retry.csv, dedupe with new rows, rewrite entirely
    existing_rows = []
    if os.path.isfile(error_retry_path) and os.path.getsize(error_retry_path) > 0:
        try:
            with open(error_retry_path, 'r', encoding='utf-8') as f:
                reader = csv.DictReader(f)
                for r in reader:
                    # Strip None keys from corrupted headers
                    clean = {k: v for k, v in r.items() if k is not None}
                    if str(clean.get('Listing Title', '')).strip():
                        existing_rows.append(clean)
        except Exception as e:
            logger.error(f"Error reading existing error_retry.csv: {e}")

    # Build merged lookup by title|address (new rows overwrite old)
    merged_lookup = {}
    for r in existing_rows:
        key = f"{str(r.get('Listing Title', '')).strip().lower()}|{str(r.get('Listing Address', '')).strip().lower()}"
        if key:
            merged_lookup[key] = r
    for r in new_error_rows:
        key = f"{str(r.get('Listing Title', '')).strip().lower()}|{str(r.get('Listing Address', '')).strip().lower()}"
        if key:
            merged_lookup[key] = r

    merged_rows = list(merged_lookup.values())

    # Atomic rewrite
    try:
        with tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False,
                                          dir=os.path.dirname(error_retry_path),
                                          newline='', encoding='utf-8') as tmp:
            writer = csv.DictWriter(tmp, fieldnames=error_retry_header)
            writer.writeheader()
            writer.writerows(merged_rows)
            tmp_path = tmp.name
        os.replace(tmp_path, error_retry_path)
    except Exception as e:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        st.error(f"Failed to write error_retry.csv: {e}")
        return

    # Overwrite silver_output with only successful rows
    success_df.to_csv(OUTPUT_CSV, index=False)

    st.session_state.cleanup_done = True
    st.session_state.cleanup_stats = {
        'failed': len(failed_df),
        'removed': removed_count,
        'success': len(success_df)
    }


# ── Sidebar: Settings ────────────────────────────────────────────────────────
st.sidebar.header("⚙️ Settings")
input_file = st.sidebar.text_input(
    "Input CSV",
    value=INPUT_CSV_PRIMARY,
    help="Path to the CSV with listings to enrich"
)
output_file = st.sidebar.text_input(
    "Output CSV",
    value=OUTPUT_CSV,
    help="Path where enriched results will be appended"
)

auto_start = detect_start_row(output_file)
if auto_start > 1:
    st.sidebar.caption(f"Detected: {auto_start - 1} rows already in output. Suggested start: {auto_start}")

start_line = st.sidebar.number_input(
    "Start at row",
    min_value=1,
    value=auto_start,
    step=1,
    help="1-based row index to start from"
)
batch_limit = st.sidebar.number_input(
    "Batch limit",
    min_value=1,
    value=BATCH_LIMIT,
    step=10,
    help="Max rows to process in this run"
)

st.sidebar.divider()
with st.sidebar.expander("⚠️ Danger Zone"):
    if st.button("Reset Analytics", help="Clears all tracked analytics data"):
        from analytics import reset_analytics
        reset_analytics(confirm=True)
        st.sidebar.success("Analytics reset!")
        st.rerun()

# ── Initialize logging ───────────────────────────────────────────────────────
setup_logging()

# ── Header ───────────────────────────────────────────────────────────────────
st.title("🤖 Bayouhub Description Scraper")
st.caption("AI-powered business enrichment with live monitoring & analytics")

# ── Determine if a worker is running ─────────────────────────────────────────
worker_alive = (
    st.session_state.worker is not None
    and isinstance(st.session_state.worker, threading.Thread)
    and st.session_state.worker.is_alive()
)

# Check if stop was requested
stop_requested = (
    st.session_state.stop_event is not None
    and st.session_state.stop_event.is_set()
)

# Auto-refresh when running (keep refreshing during stop to show final state)
if worker_alive:
    st_autorefresh(interval=1500, key="scraper_poll")

# Drain queue on every run
if st.session_state.q is not None:
    _drain_queue(st.session_state.q)

# Detect when worker just finished — force rerun to show clean final state
_was_running = st.session_state.get('_was_running', False)
if not worker_alive and _was_running:
    st.session_state['_was_running'] = False
    st.rerun()
st.session_state['_was_running'] = worker_alive

# ── Control Panel ────────────────────────────────────────────────────────────
control_col1, control_col2, control_col3, control_col4, control_col5 = st.columns([1, 1, 1, 1, 2])

with control_col1:
    if not worker_alive:
        if st.button("🚀 Start Scraping", type="primary", width='stretch'):
            start_daemon_thread(lambda q, stop_event: process_csv(
                csv_input_file=input_file,
                csv_output_file=output_file,
                start_line=int(start_line),
                batch_limit=int(batch_limit),
                progress_callback=lambda c, t: q.put(("progress", (c, t))),
                status_callback=lambda msg: q.put(("status", msg)),
                stop_event=stop_event,
            ))
            st.rerun()
    else:
        if st.button("🛑 Stop Scraping", type="secondary", width='stretch'):
            if st.session_state.stop_event is not None:
                st.session_state.stop_event.set()
            st.rerun()

with control_col2:
    if not worker_alive:
        if st.button("🔁 Retry Blank URLs", width='stretch'):
            start_daemon_thread(lambda q, stop_event: retry_blank_urls(
                csv_input_file=input_file,
                csv_output_file=output_file,
                batch_limit=int(batch_limit),
                progress_callback=lambda c, t: q.put(("progress", (c, t))),
                status_callback=lambda msg: q.put(("status", msg)),
                stop_event=stop_event,
            ))
            st.rerun()
    else:
        st.button("🔁 Retry Blank URLs", disabled=True, width='stretch')

with control_col3:
    if not worker_alive:
        error_retry_exists = os.path.isfile(ERROR_RETRY_CSV) and os.path.getsize(ERROR_RETRY_CSV) > 0
        error_retry_count = 0
        if error_retry_exists:
            try:
                with open(ERROR_RETRY_CSV, 'r', encoding='utf-8') as _f:
                    error_retry_count = max(0, sum(1 for _ in _f) - 1)
            except Exception:
                pass
        btn_label = f"🔄 Retry error_retry.csv ({error_retry_count})" if error_retry_count > 0 else "🔄 Retry error_retry.csv"
        if st.button(btn_label, width='stretch'):
            start_daemon_thread(lambda q, stop_event: retry_error_csv(
                csv_output_file=output_file,
                csv_silver_v2_file=input_file,
                batch_limit=int(batch_limit),
                progress_callback=lambda c, t: q.put(("progress", (c, t))),
                status_callback=lambda msg: q.put(("status", msg)),
                stop_event=stop_event,
            ))
            st.rerun()
    else:
        st.button("🔄 Retry error_retry.csv", disabled=True, width='stretch')

with control_col4:
    if worker_alive:
        if st.button("🔄 Refresh", width='stretch'):
            st.rerun()

with control_col5:
    if worker_alive and stop_requested:
        st.warning("🛑 Stopping after current row completes...", icon="🛑")
    elif worker_alive:
        st.info("⏳ Scraping in progress… (click 🔄 Refresh to update)", icon="⏳")
    elif st.session_state.last_result is not None:
        kind, payload = st.session_state.last_result
        if kind == "done":
            rows = payload.get('rows_processed', 0)
            failed = payload.get('failed_rows', payload.get('still_failed', 0))
            succeeded = payload.get('succeeded', None)
            no_website = payload.get('no_website', None)
            msg = f"✅ Finished! Processed **{rows}** rows."
            if succeeded is not None:
                msg += f" Succeeded: **{succeeded}**."
            if failed is not None:
                msg += f" Failed: **{failed}**."
            if no_website is not None:
                msg += f" No website: **{no_website}**."
            st.success(msg, icon="✅")
        else:
            st.error(f"❌ Scraper crashed: {payload}", icon="❌")

# ── Progress ─────────────────────────────────────────────────────────────────
prog_current, prog_total = st.session_state.last_progress
if worker_alive and prog_total > 0:
    pct = min(prog_current / prog_total, 1.0)
    st.progress(pct, text=f"Row {prog_current} / {prog_total} ({pct*100:.1f}%)")
elif worker_alive:
    st.progress(0, text="Counting rows…")
else:
    st.progress(0, text="Ready")

# ── Live Status Log ──────────────────────────────────────────────────────────
if st.session_state.last_status:
    with st.container(border=True):
        st.markdown("#### 📋 Live Log")
        log_lines = []
        for line in st.session_state.last_status:
            if line.startswith('['):
                try:
                    bracket_end = line.index(']') + 1
                    ts = line[:bracket_end]
                    msg = line[bracket_end:].replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

                    # Color-code by message type
                    if msg.startswith('❌'):
                        msg_color = '#f44747'   # red for failures
                    elif msg.startswith('✅'):
                        msg_color = '#6a9955'   # green for success
                    elif msg.startswith('🔄') or msg.startswith('⚠️'):
                        msg_color = '#dcdcaa'   # yellow for retries/warnings
                    elif msg.startswith('⚡'):
                        msg_color = '#569cd6'   # blue for HTTP
                    elif msg.startswith('🌐'):
                        msg_color = '#4ec9b0'   # teal for browser
                    elif msg.startswith('🔍'):
                        msg_color = '#c586c0'   # purple for DDG
                    else:
                        msg_color = '#d4d4d4'   # default grey

                    log_lines.append(
                        f"<span style='color:#6a9955'>{ts}</span>"
                        f"<span style='color:{msg_color}'>{msg}</span>"
                    )
                except ValueError:
                    log_lines.append(f"<span style='color:#d4d4d4'>{line}</span>")
            else:
                log_lines.append(f"<span style='color:#d4d4d4'>{line}</span>")
        log_html = (
            "<div style='background:#1e1e1e;color:#d4d4d4;"
            "font-family:Consolas,\"Courier New\",monospace;font-size:13px;"
            "padding:12px;max-height:380px;overflow-y:auto;"
            "border-radius:4px;white-space:pre-wrap;line-height:1.6'>"
            + "<br>".join(log_lines) +
            "</div>"
        )
        st.markdown(log_html, unsafe_allow_html=True)

# ── Quick Analytics Panel (always visible) ───────────────────────────────────
st.divider()
st.markdown("### 📊 Quick Analytics")

analytics = get_analytics()
daily = get_daily_summary(days=7)
today = daily.get(pd.Timestamp.now().strftime("%Y-%m-%d"), {})
yesterday_key = (pd.Timestamp.now() - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
yesterday = daily.get(yesterday_key, {})

qa_col1, qa_col2, qa_col3, qa_col4, qa_col5 = st.columns(5)
qa_col1.metric("Rows Today", today.get("rows_processed", 0), delta=today.get("rows_processed", 0) - yesterday.get("rows_processed", 0))
qa_col2.metric("LLM Calls Today", today.get("llm_calls", 0), delta=today.get("llm_calls", 0) - yesterday.get("llm_calls", 0))
qa_col3.metric("Browser Runs Today", today.get("browser_runs", 0), delta=today.get("browser_runs", 0) - yesterday.get("browser_runs", 0))
qa_col4.metric("HTTP Fetches Today", today.get("http_fetches", 0), delta=today.get("http_fetches", 0) - yesterday.get("http_fetches", 0))
qa_col5.metric("Fails Today", today.get("rows_failed", 0), delta=today.get("rows_failed", 0) - yesterday.get("rows_failed", 0))

# ── Layer Metrics (live from scraper state) ──────────────────────────────────
state_path = os.path.join(scraper_new_dir, 'scraper_state.json')
layer_stats = {}
if os.path.exists(state_path):
    try:
        with open(state_path, 'r', encoding='utf-8') as f:
            layer_stats = json.load(f).get('layer_stats', {})
    except Exception as e:
        logger.error(f"Error reading scraper state: {e}")
        pass

if layer_stats:
    st.markdown("#### 🔀 Resolution Layer")
    l1, l2, l3, l4 = st.columns(4)
    l1.metric("⚡ HTTP (Yelp URL)", layer_stats.get('yelp', 0))
    l2.metric("🌐 Browser Used", layer_stats.get('browser', 0))
    l3.metric("🎯 Enriched (No Website)", layer_stats.get('enriched', 0))
    l4.metric("❌ Failed", layer_stats.get('failed', 0))

# ── Model Health Mini-Table ──────────────────────────────────────────────────
model_stats = get_analytics_model_stats()
if model_stats:
    st.markdown("#### 🧠 Model Performance")
    rows = []
    for model, s in model_stats.items():
        total = max(s.get("requests", 1), 1)
        rows.append({
            "Model": model.split(":")[0].split("/")[-1],
            "Requests": s.get("requests", 0),
            "Successes": s.get("successes", 0),
            "Failures": s.get("failures", 0),
            "Success Rate": f"{(s.get('successes', 0) / total) * 100:.1f}%",
            "Avg Latency": f"{s.get('total_latency_ms', 0) / max(s.get('requests', 1), 1):.0f} ms",
        })
    st.dataframe(pd.DataFrame(rows), width='stretch', hide_index=True)

# ── Recent Failures ──────────────────────────────────────────────────────────
failures = get_recent_failures(limit=20)
if failures:
    with st.expander(f"🚨 Recent Failures ({len(failures)} shown)"):
        df_fail = pd.DataFrame(failures)
        df_fail["time"] = pd.to_datetime(df_fail["timestamp"]).dt.strftime("%H:%M:%S")
        st.dataframe(df_fail[["time", "title", "reason"]].rename(columns={"title": "Business", "reason": "Reason"}),
                     width='stretch', hide_index=True)

# ── Post-Processing ──────────────────────────────────────────────────────────
if not worker_alive and st.session_state.last_result is not None:
    st.divider()
    st.markdown("### 🧹 Post-Processing")

    if st.session_state.cleanup_done:
        stats = st.session_state.get('cleanup_stats', {})
        st.success(f"✅ Cleanup complete.")
        st.markdown(f"- 🧹 Cleaned **{stats.get('failed', 0)}** failed rows from `new_testing_silver_v2.csv`")
        st.markdown(f"- 📋 Failed rows saved to `error_retry.csv`")
        st.markdown(f"- ✅ **{stats.get('success', 0)}** successful rows remain in `silver_output.csv`")

        if st.button("➡️ Proceed to Final Merge"):
            st.switch_page("final_merge.py")
    else:
        # Count failed rows in output
        failed_count = 0
        if os.path.isfile(OUTPUT_CSV) and os.path.getsize(OUTPUT_CSV) > 0:
            try:
                out_df = pd.read_csv(OUTPUT_CSV, keep_default_na=False)
                short_failed = out_df['Listing Short Description'].apply(lambda x: _is_failed_value(x, 'short_desc'))
                long_failed = out_df['Listing Long Description'].apply(lambda x: _is_failed_value(x, 'long_desc'))
                desc_failed = short_failed | long_failed
                url_failed = out_df['Listing URL'].apply(lambda x: _is_failed_value(x, 'url'))
                url_real_failed = url_failed & desc_failed
                failed_count = (
                    out_df['Listing Email'].apply(lambda x: _is_failed_value(x, 'email')) |
                    out_df['Listing Address'].apply(lambda x: _is_failed_value(x, 'address')) |
                    desc_failed |
                    url_real_failed
                ).sum()
            except Exception as e:
                logger.error(f"Error counting failed rows: {e}")
                pass

        if failed_count > 0:
            st.warning(f"⚠️ Found **{failed_count}** failed/N/A rows in `silver_output.csv`")
            if st.button("🧹 Clean Up Failed Rows", type="primary"):
                run_cleanup()
                st.rerun()
        else:
            st.info("✅ No failed rows detected in `silver_output.csv`.")
            if st.button("➡️ Proceed to Final Merge"):
                st.switch_page("final_merge.py")

# ── Interactive Spreadsheet Editor & Validation ─────────────────────────────
st.divider()
st.markdown("### ✏️ Edit & Validate Silver Data")

edit_option = st.radio(
    "Select File to Edit",
    options=["Input File (new_testing_silver_v2.csv)", "Output File (silver_output.csv)"],
    horizontal=True
)

target_edit_path = INPUT_CSV_PRIMARY if edit_option.startswith("Input") else OUTPUT_CSV

if os.path.isfile(target_edit_path) and os.path.getsize(target_edit_path) > 0:
    try:
        edit_df = pd.read_csv(target_edit_path, keep_default_na=False)
        if not edit_df.empty:
            st.caption("Double-click any cell to edit directly. Saving edits will rewrite the CSV file.")
            
            # Simple validation check
            def flag_rows(df):
                flags = []
                for idx, row in df.iterrows():
                    reasons = []
                    if _is_failed_value(row.get('Listing Email', ''), 'email'):
                        reasons.append("Email missing/failed")
                    if _is_failed_value(row.get('Listing Address', ''), 'address'):
                        reasons.append("Address missing/failed")
                    if _is_failed_value(row.get('Listing Short Description', ''), 'short_desc'):
                        reasons.append("Short Description missing/failed")
                    if _is_failed_value(row.get('Listing Long Description', ''), 'long_desc'):
                        reasons.append("Long Description missing/failed")
                    if _is_failed_value(row.get('Listing URL', ''), 'url') and reasons:
                        reasons.append("URL missing/failed")
                    flags.append("; ".join(reasons) if reasons else "OK")
                return flags

            edit_df['Validation Status'] = flag_rows(edit_df)
            
            # Use st.data_editor to edit columns
            edited_df = st.data_editor(
                edit_df,
                use_container_width=True,
                num_rows="dynamic",
                disabled=["Validation Status"], # Validation status is computed
                key="silver_data_editor"
            )
            
            # Only save when user explicitly clicks Save
            clean_edited_df = edited_df.drop(columns=['Validation Status'], errors='ignore')
            clean_original_df = edit_df.drop(columns=['Validation Status'], errors='ignore')
            
            has_changes = not clean_edited_df.equals(clean_original_df)
            if has_changes:
                st.warning("⚠️ You have unsaved changes.")
                if st.button("💾 Save Changes", type="primary"):
                    clean_edited_df.to_csv(target_edit_path, index=False)
                    st.success("✅ Changes saved successfully!")
                    st.rerun()
                
            # Show validation summary
            failed_count = (edited_df['Validation Status'] != 'OK').sum()
            if failed_count > 0:
                st.warning(f"⚠️ Validation warnings: **{failed_count}** rows need attention (missing critical fields or containing SCRAPE_FAILED).")
            else:
                st.success("✨ All rows pass validation checks!")
        else:
            st.info("The selected file is empty.")
    except Exception as e:
        st.error(f"Error loading data editor: {e}")
else:
    st.info(f"File `{os.path.basename(target_edit_path)}` does not exist yet. Run the scraper or place it in the data folder.")

# ── Footer ───────────────────────────────────────────────────────────────────
st.divider()
st.caption("Run `streamlit run bayouhub/dashboard.py` for the full live dashboard.")
