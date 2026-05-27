"""Standalone Model Health Dashboard for the bayouhub scraper."""
import sys
import streamlit as st
import os
import json
import pandas as pd
from datetime import datetime, timedelta
from streamlit_autorefresh import st_autorefresh

from logging_config import get_logger

logger = get_logger("dashboard")

scraper_new_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'scraper_new')
sys.path.insert(0, scraper_new_dir)

from config import OUTPUT_CSV
state_file = os.path.join(scraper_new_dir, 'scraper_state.json')
output_csv = OUTPUT_CSV

from analytics import (
    get_analytics, get_daily_summary, get_model_stats as get_analytics_model_stats,
    get_browser_stats, get_recent_failures, get_recent_events
)

# ── Auto-refresh ─────────────────────────────────────────────────────────────
st.sidebar.header("⚙️ Controls")
auto_refresh = st.sidebar.checkbox("Auto-refresh every 5s", value=True, key="dash_auto_refresh")
if auto_refresh:
    st_autorefresh(interval=5 * 1000, key="autorefresh")

if st.sidebar.button("Refresh now"):
    st.rerun()

# ── Load scraper state ───────────────────────────────────────────────────────
state = {}
if os.path.exists(state_file):
    try:
        with open(state_file, 'r', encoding='utf-8') as f:
            state = json.load(f)
    except Exception as e:
        print(f"[dashboard] Error loading scraper state: {e}", file=sys.stderr)
        pass

analytics = get_analytics()
daily_summary = get_daily_summary(days=30)

# ── Header ───────────────────────────────────────────────────────────────────
st.title("📊 Bayouhub Live Dashboard")
st.caption(f"Last updated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

# ── Tab Layout ───────────────────────────────────────────────────────────────
tab_overview, tab_models, tab_browser, tab_failures, tab_quality, tab_history = st.tabs([
    "🖥️ Overview", "🧠 Model Analytics", "🌐 Browser Analytics",
    "🚨 Failures & Logs", "📁 Data Quality", "📈 History"
])

# ═════════════════════════════════════════════════════════════════════════════
# TAB 1: OVERVIEW
# ═════════════════════════════════════════════════════════════════════════════
with tab_overview:
    # KPI Row
    c1, c2, c3, c4, c5 = st.columns(5)
    current_row = state.get('current_row', 0)
    total_rows = state.get('total_rows', 0)
    rows_processed = state.get('rows_processed', 0)
    failed_count = state.get('failed_count', 0)
    success_count = max(rows_processed - failed_count, 0)

    c1.metric("Current Row", f"{current_row:,}", delta=None)
    c2.metric("Total Rows", f"{total_rows:,}", delta=None)
    c3.metric("Processed", f"{rows_processed:,}", delta=None)
    c4.metric("Failed", f"{failed_count:,}", delta=None)
    c5.metric("Success Rate", f"{(success_count / max(rows_processed, 1)) * 100:.1f}%", delta=None)

    # Progress
    st.subheader("Overall Progress")
    if total_rows > 0:
        pct = min(current_row / total_rows, 1.0)
        st.progress(pct, text=f"Progress: {current_row:,} / {total_rows:,} ({pct*100:.1f}%)")
    else:
        st.progress(0, text="No active scrape detected")

    # Today's summary vs yesterday
    st.subheader("Today's Activity")
    today_str = datetime.now().strftime("%Y-%m-%d")
    yesterday_str = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    today_data = daily_summary.get(today_str, {})
    yest_data = daily_summary.get(yesterday_str, {})

    a1, a2, a3, a4, a5 = st.columns(5)
    a1.metric("Rows", today_data.get("rows_processed", 0),
              delta=today_data.get("rows_processed", 0) - yest_data.get("rows_processed", 0))
    a2.metric("LLM Calls", today_data.get("llm_calls", 0),
              delta=today_data.get("llm_calls", 0) - yest_data.get("llm_calls", 0))
    a3.metric("HTTP Fetches", today_data.get("http_fetches", 0),
              delta=today_data.get("http_fetches", 0) - yest_data.get("http_fetches", 0))
    a4.metric("Browser Runs", today_data.get("browser_runs", 0),
              delta=today_data.get("browser_runs", 0) - yest_data.get("browser_runs", 0))
    a5.metric("No-Website Enriched", today_data.get("no_website_enriched", 0),
              delta=today_data.get("no_website_enriched", 0) - yest_data.get("no_website_enriched", 0))

    # Live model stats from current session
    st.subheader("Live Model Health")
    live_stats = state.get('model_stats', {})
    if live_stats:
        live_total = live_stats.pop('_session_total', 0)
        st.metric("Session LLM Requests", live_total)
        rows = []
        for model, s in live_stats.items():
            rows.append({
                'Model': model.split(":")[0].split("/")[-1],
                'Requests': s.get('requests', 0),
                'Successes': s.get('successes', 0),
                'Failures': s.get('failures', 0),
                'Healthy': '✅ Yes' if s.get('healthy') else '❌ Cooldown',
            })
        if rows:
            st.dataframe(pd.DataFrame(rows), width='stretch', hide_index=True)
    else:
        st.info("No live model stats available yet. Start a scrape to populate.")

# ═════════════════════════════════════════════════════════════════════════════
# TAB 2: MODEL ANALYTICS
# ═════════════════════════════════════════════════════════════════════════════
with tab_models:
    model_stats = get_analytics_model_stats()
    if not model_stats:
        st.info("No model analytics yet. Data will appear after the first LLM calls.")
    else:
        st.subheader("Model Performance Overview")
        df_models = []
        for model, s in model_stats.items():
            total = max(s.get("requests", 1), 1)
            df_models.append({
                "Model": model,
                "Requests": s.get("requests", 0),
                "Successes": s.get("successes", 0),
                "Failures": s.get("failures", 0),
                "Success Rate %": round((s.get("successes", 0) / total) * 100, 1),
                "Avg Latency (ms)": round(s.get("total_latency_ms", 0) / total, 1),
            })
        df_models = pd.DataFrame(df_models).sort_values("Requests", ascending=False)
        st.dataframe(df_models, width='stretch', hide_index=True)

        col1, col2 = st.columns(2)
        with col1:
            st.subheader("Requests per Model")
            st.bar_chart(df_models.set_index("Model")["Requests"])
        with col2:
            st.subheader("Success Rate %")
            st.bar_chart(df_models.set_index("Model")["Success Rate %"])

        st.subheader("Average Latency per Model")
        st.line_chart(df_models.set_index("Model")["Avg Latency (ms)"])

# ═════════════════════════════════════════════════════════════════════════════
# TAB 3: BROWSER ANALYTICS
# ═════════════════════════════════════════════════════════════════════════════
with tab_browser:
    bs = get_browser_stats()
    st.subheader("Browser Agent Lifetime Stats")
    b1, b2, b3, b4 = st.columns(4)
    total_runs = bs.get("total_runs", 0)
    total_successes = bs.get("total_successes", 0)
    total_failures = bs.get("total_failures", 0)
    total_steps = bs.get("total_steps", 0)
    total_dur = bs.get("total_duration_ms", 0)

    b1.metric("Total Runs", total_runs)
    b2.metric("Success Rate", f"{(total_successes / max(total_runs, 1)) * 100:.1f}%")
    b3.metric("Total Steps", f"{total_steps:,}")
    b4.metric("Avg Duration", f"{total_dur / max(total_runs, 1) / 1000:.1f}s" if total_runs else "N/A")

    # Layer resolution breakdown (live from scraper state)
    layer_stats = state.get('layer_stats', {})
    if layer_stats:
        st.subheader("Resolution Layer Breakdown")
        df_layer = pd.DataFrame({
            'Layer': ['HTTP (Yelp URL)', 'Browser', 'Enriched (No Website)', 'Failed'],
            'Count': [
                layer_stats.get('yelp', 0),
                layer_stats.get('browser', 0),
                layer_stats.get('enriched', 0),
                layer_stats.get('failed', 0),
            ]
        })
        st.bar_chart(df_layer.set_index('Layer'))

    # Daily browser trend
    st.subheader("Daily Browser Activity")
    browser_daily = []
    for day in sorted(daily_summary.keys())[-14:]:
        d = daily_summary[day]
        browser_daily.append({
            "Date": day,
            "Runs": d.get("browser_runs", 0),
            "Successes": d.get("browser_successes", 0),
            "Steps": d.get("browser_steps", 0),
            "Time (s)": round(d.get("browser_time_ms", 0) / 1000, 1),
        })
    df_bd = pd.DataFrame(browser_daily)
    if not df_bd.empty:
        st.line_chart(df_bd.set_index("Date")[["Runs", "Successes"]])
        st.dataframe(df_bd, width='stretch', hide_index=True)
    else:
        st.info("No browser data yet.")

# ═════════════════════════════════════════════════════════════════════════════
# TAB 4: FAILURES & LOGS
# ═════════════════════════════════════════════════════════════════════════════
with tab_failures:
    st.subheader("Failure Analysis")
    failures = get_recent_failures(limit=100)
    if failures:
        df_fail = pd.DataFrame(failures)
        df_fail["time"] = pd.to_datetime(df_fail["timestamp"]).dt.strftime("%Y-%m-%d %H:%M:%S")
        df_fail = df_fail.sort_values("timestamp", ascending=False)

        # Group by reason
        reason_counts = df_fail["reason"].str.split(":").str[0].value_counts().reset_index()
        reason_counts.columns = ["Category", "Count"]
        c1, c2 = st.columns([1, 2])
        with c1:
            st.markdown("#### Failure Categories")
            st.dataframe(reason_counts, width='stretch', hide_index=True)
        with c2:
            st.markdown("#### Recent Failures")
            st.dataframe(
                df_fail[["time", "title", "reason"]].rename(
                    columns={"title": "Business", "reason": "Reason", "time": "Time"}
                ),
                width='stretch', hide_index=True
            )

        st.markdown("#### Failure Trend (last 7 days)")
        fail_daily = []
        for day in sorted(daily_summary.keys())[-7:]:
            d = daily_summary[day]
            fail_daily.append({"Date": day, "Failures": d.get("rows_failed", 0)})
        st.bar_chart(pd.DataFrame(fail_daily).set_index("Date"))
    else:
        st.info("No failures recorded yet. 🎉")

    st.divider()
    st.subheader("Recent Events")
    events = get_recent_events(limit=50)
    if events:
        df_ev = pd.DataFrame(events)
        df_ev["time"] = pd.to_datetime(df_ev["timestamp"]).dt.strftime("%H:%M:%S")
        st.dataframe(
            df_ev[["time", "type", "title", "success", "reason"]].rename(
                columns={"type": "Type", "title": "Business", "success": "OK", "reason": "Detail", "time": "Time"}
            ),
            width='stretch', hide_index=True
        )
    else:
        st.info("No events yet.")

# ═════════════════════════════════════════════════════════════════════════════
# TAB 5: DATA QUALITY
# ═════════════════════════════════════════════════════════════════════════════
with tab_quality:
    st.subheader("Output File Quality")
    if os.path.exists(output_csv):
        try:
            df = pd.read_csv(output_csv, keep_default_na=False)
            st.metric("Total Output Rows", len(df))

            empty_short = (df['Listing Short Description'] == '').sum()
            empty_long = (df['Listing Long Description'] == '').sum()
            failed = (df['Listing Short Description'] == 'SCRAPE_FAILED').sum()
            empty_url = (df['Listing URL'] == '').sum() + (df['Listing URL'].str.upper() == 'N/A').sum()
            empty_email = (df['Listing Email'] == '').sum() + (df['Listing Email'].str.upper() == 'N/A').sum()

            q1, q2, q3, q4, q5 = st.columns(5)
            q1.metric("Missing Short Desc", empty_short)
            q2.metric("Missing Long Desc", empty_long)
            q3.metric("Failed Scrapes", failed)
            q4.metric("Missing URL", empty_url)
            q5.metric("Missing Email", empty_email)

            st.subheader("Output Preview (last 10 rows)")
            st.dataframe(df.tail(10), width='stretch')

            # Quality breakdown pie-ish via bar
            quality_df = pd.DataFrame({
                "Metric": ["OK", "Missing Short", "Missing Long", "Failed", "Missing URL", "Missing Email"],
                "Count": [
                    len(df) - max(empty_short, empty_long, failed),
                    empty_short, empty_long, failed, empty_url, empty_email
                ]
            })
            st.bar_chart(quality_df.set_index("Metric"))
        except Exception as e:
            st.warning(f"Could not read output CSV: {e}")
    else:
        st.info("No output CSV found yet.")

# ═════════════════════════════════════════════════════════════════════════════
# TAB 6: HISTORY
# ═════════════════════════════════════════════════════════════════════════════
with tab_history:
    st.subheader("Daily Trends (Last 14 Days)")
    hist = []
    for day in sorted(daily_summary.keys())[-14:]:
        d = daily_summary[day]
        hist.append({
            "Date": day,
            "Rows": d.get("rows_processed", 0),
            "LLM Calls": d.get("llm_calls", 0),
            "HTTP Fetches": d.get("http_fetches", 0),
            "Browser Runs": d.get("browser_runs", 0),
            "Failures": d.get("rows_failed", 0),
            "URLs Found": d.get("urls_found", 0),
            "No-Website Enriched": d.get("no_website_enriched", 0),
        })
    df_hist = pd.DataFrame(hist)
    if not df_hist.empty:
        st.line_chart(df_hist.set_index("Date")[["Rows", "LLM Calls", "Browser Runs", "Failures", "No-Website Enriched"]])
        st.dataframe(df_hist, width='stretch', hide_index=True)
    else:
        st.info("No historical data yet.")

    st.subheader("Recent Sessions")
    sessions = analytics.get("sessions", [])
    if sessions:
        df_sess = pd.DataFrame(sessions)
        df_sess = df_sess.sort_values("start", ascending=False).head(10)
        df_sess["start_fmt"] = pd.to_datetime(df_sess["start"]).dt.strftime("%Y-%m-%d %H:%M:%S")
        def _fmt_end(val):
            if val is None or (isinstance(val, float) and pd.isna(val)):
                return "—"
            try:
                return pd.to_datetime(val).strftime("%Y-%m-%d %H:%M:%S")
            except Exception as e:
                print(f"[dashboard] Error formatting timestamp: {e}", file=sys.stderr)
                return str(val)[:19]
        df_sess["end_fmt"] = df_sess["end"].apply(_fmt_end)
        st.dataframe(
            df_sess[["start_fmt", "end_fmt", "rows_processed", "rows_failed", "llm_calls", "browser_runs"]].rename(
                columns={
                    "start_fmt": "Started", "end_fmt": "Ended",
                    "rows_processed": "Rows", "rows_failed": "Fails",
                    "llm_calls": "LLM", "browser_runs": "Browser"
                }
            ),
            width='stretch', hide_index=True
        )
    else:
        st.info("No sessions recorded yet.")
