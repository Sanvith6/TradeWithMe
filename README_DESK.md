# SkopaqTrader Paper/Shadow Quant Desk Extensions

> **DISCLAIMER:** This repository is an **educational and systems-engineering research framework only**. It is **NOT** SEBI-registered investment advice, carries **NO** guarantee of profitability, and keeps live broker execution **strictly locked (`LIVE_EXECUTION_ENABLED=false`, `mode='SHADOW'`)** by default.

Built cleanly inside `extensions/` on top of upstream [`Skopaq-AI/skopaqtrader`](https://github.com/Skopaq-AI/skopaqtrader) and [`TauricResearch/TradingAgents`](https://github.com/TauricResearch/TradingAgents) under the preserved Apache 2.0 `LICENSE`.

## What This Adds

- **Deterministic `Decimal` Risk Cage (`extensions/risk_cage.py`)**: 1% per-trade risk sizing, 20% single-name cap, 2 concurrent positions / 35% notional sector caps, India VIX regime scaling (`CALM`/`ELEVATED`/`STRESS`), persistent 2% daily drawdown kill switch, and exact 2026 NSE statutory charges (nearest-rupee STT rounding, stamp duty, exchange/SEBI fees, 18% GST, 10 bps slippage).
- **Offline Bitemporal NSE XBRL Lake (`extensions/xbrl_ingest.py`)**: Uses offline `FilingResult.from_xbrl()` (zero live NSE scraping) with `filing_available_at` separated from `period_end`.
- **Two-Stage Catalyst Funnel (`extensions/catalyst_worker.py`)**: Zero-browser RSS discovery + targeted Crawl4AI stealth fetching with anti-bot block-page hygiene and `<untrusted_news>` prompt-injection delimiters.
- **Strictly Read-Only `kite-cli` Wrapper (`extensions/kite_reader.py`)**: Subprocess allowlist with hard `PermissionError` blocking `--confirm`, `orders`, `gtt`, `alerts`, `request`, `auth`, and all write actions. Clean automatic fallback to `yfinance` / cached CSVs.
- **Antigravity + FastMCP Zero-API-Cost Analyst Bridge**: `.agents/mcp_config.example.json`, `.agents/skills/skopaq-analyst/SKILL.md`, `extensions/data_mcp_server.py` (`get_verified_financials`, `get_fresh_catalysts`, `get_past_lessons`), `extensions/run_daily_brief.py --brain antigravity`, and `extensions/submit_analysis.py`.
- **Gap-Realistic, `^NSEI`-Benchmarked Walk-Forward Backtester (`extensions/backtest_wfa.py`)**: Overnight gap-through-stop fills (`min(open, stop_loss)`), lagged `prev_dt` VIX, `Adj Close / Close` total-return OHLC adjustment, 20-day ADV `₹25 Cr` filter, Information Ratio, deterministic bootstrap p-value, and 5-stage `CrossSectionalMomentumStrategy`.
- **HITL Approval Queue, Shadow OMS & SEBI 2026 Firewall**: `paper_proposals`, atomic `approval_cli.py`, idempotent `oms.py`, `broker_session.py` daily IST OAuth check, `execution_audit_log` SHA-256 hash chain, and `LiveBrokerAdapter` hard lock.
- **Operations & Observability**: 2027 NSE holiday calendar (`nse_calendar.py`), `backup_db.sh`, automated `verify_restore.sh` drill, `watchdog.py --dry-run`, `drift_monitor.py`, `weekly_attribution.py`, and read-only FastAPI dashboard (`127.0.0.1:8050`, Tabs 1–5).

## Architecture

```mermaid
flowchart LR
    XBRL["Local NSE XBRL\n(data/xbrl/*.xml)"] --> XI["xbrl_ingest.py"]
    RSS["RSS + Crawl4AI\n(Anti-Bot Guard)"] --> CW["catalyst_worker.py"]
    KITE["Read-Only kite-cli\n(or yfinance fallback)"] --> KR["kite_reader.py"]
    XI --> PG[("PostgreSQL 16\nmarket_intel")]
    CW --> PG
    KR --> RG["regime_guard.py\n(Redis 7 cache)"]
    PG --> MCP["FastMCP\nMarketIntel"]
    MCP --> AG["Antigravity Analyst\nBull vs Bear Debate"]
    AG --> SUB["submit_analysis.py"]
    SUB --> RC["RiskCage\n(Decimal Invariants)"]
    RC --> HITL["paper_proposals\nHITL Queue"]
    HITL --> OMS["Shadow OMS +\nSEBI Compliance +\nSHA-256 Audit Chain"]
    OMS --> EOD["eod_reconcile.py\n& reflection_memory.py"]
    EOD --> PG
```

## 5-Minute Quickstart

```bash
# 1. Start PostgreSQL 16 (5433) and Redis 7 (6380)
docker compose -f extensions/docker-compose.infra.yml up -d --wait

# 2. Set up Python 3.12+ virtualenv and install dependencies
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]" nse-xbrl "psycopg[binary]" crawl4ai feedparser fastmcp

# 3. Configure local .env (keep LIVE_EXECUTION_ENABLED=false)
cp .env.example .env

# 4. Apply idempotent schema and run all 14 pre-flight gates
docker compose -f extensions/docker-compose.infra.yml exec -T postgres \
  psql -U trader -d market_intel -v ON_ERROR_STOP=1 < extensions/schema.sql
python extensions/verify_all.py

# 5. Launch read-only dashboard on http://127.0.0.1:8050
uvicorn extensions.dashboard:app --host 127.0.0.1 --port 8050
```

### Offline XBRL Ingestion
Download NSE **Integrated Filing - Financials → XBRL** `.xml` files manually into `data/xbrl/` (e.g., `RELIANCE_Q2FY27.xml`) and run:
```bash
python extensions/xbrl_ingest.py --dir data/xbrl
```

## 7-Gate Graduation Scorecard (`extensions/graduation_gate.py`)
Live execution remains hard-locked until all 7 criteria pass simultaneously:
1. **Sample Size:** `>= 25` closed paper trades across `>= 20` distinct trading days
2. **Post-Fee Edge:** Net PnL `> 0`, Profit Factor `>= 1.25`, Expectancy `> 0`
3. **Drawdown Discipline:** Max Drawdown `<= 8.0%`, kill switch clear
4. **Walk-Forward Survival:** `WFE >= 0.50` and positive stitched OOS return
5. **Data & Audit Hygiene:** Complete XBRL coverage, 0 blocked catalysts, intact SHA-256 chain
6. **SEBI 2026 Infra Ready:** Whitelisted static egress IP, `SKOPAQ_ALGO_TAG`, valid daily OAuth token
7. **Initial Live Ramp Cap:** `LIVE_CAPITAL_CAP_INR <= 20%` of paper capital and HITL approval enabled
