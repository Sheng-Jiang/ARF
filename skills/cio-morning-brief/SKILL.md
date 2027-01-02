---
name: cio-morning-brief
description: Run the 30-second zero-GUI daily CIO morning brief for ARF 2.0. Pull the latest Exception Packet from GCS or sync arf.db locally, inspect ALL_CLEAR vs Watchdog/S-Flag/Froth breaches across cn_hk_100k and us_10k, and report only actionable exceptions.
---

# CIO Morning Brief (30-Second Zero-GUI Daily Triage)

Deliver **ADR-003 Interaction Form 1** (Autonomous Exception Packet) without opening Streamlit. Triage `cn_hk_100k` (¥100K China A+HK, WACC 12%, benchmark `510300.SH`) and `us_10k` ($10K US, WACC 10%, benchmark `SPY`) strictly by exception.

## 1. Fast Path — Pull Deterministic Exception Packet (`<1.2K` Tokens)

Read the dual-channel packet emitted by `daily-mtm` and `weekly` pipeline runs:

```bash
# Machine-readable AX JSON (preferred for agent parsing)
gcloud storage cat gs://arf-data-ai-rf/packets/latest_brief.json

# Or 1-page UX Markdown brief
gcloud storage cat gs://arf-data-ai-rf/packets/latest_brief.md
```

If working offline after a local run, read `data/packets/latest_brief.json` or `data/packets/latest_brief.md`.

## 2. Fallback / Drill-Down — Sync `arf.db` & Query Dual-Book Status

Run this path only if `latest_brief.json` is unavailable, stale (`as_of_date` lags last market close), or a breach requires position-level inspection:

```bash
python scripts/sync_cloud_data.py --source gcs --target data/arf.db
python -m arf.book_cli status --book config/cio_book.yaml --db data/arf.db --format json
```

*(Console alias: `arf-book status --format json`; or query read-only `arf-mcp` tools `get_operational_books(detail="summary")` and `screen_solvency_and_froth(include_froth=True, include_solvency=True)`.)*

## 3. Triage Rules & Response Contract

Inspect `status` (`ALL_CLEAR` | `ATTENTION_REQUIRED` | `CRITICAL_BREACH`), `decision_required`, `portfolios`, `watchdog_alerts`, and `flag_transitions`:

### Case A — `status == "ALL_CLEAR"` and `decision_required == false`
Output **at most 6 lines** and stop (zero market commentary or filler):
1. Status header: `🟢 ALL CLEAR (as-of YYYY-MM-DD)`
2. `cn_hk_100k` (CNY): `NAV`, `total_return_pct`, `cash_pct`, `realized_pnl`, `open_unrealized_pnl`
3. `us_10k` (USD): `NAV`, `total_return_pct`, `cash_pct`, `realized_pnl`, `open_unrealized_pnl`
4. Confirmation: `0 Watchdog breaches · 0 new S-Flag / D1 Froth transitions on held books.`

### Case B — `[REVIEW REQUIRED]` or `[DECISION REQUIRED]` Breaches Present
Report **only actionable exceptions** in priority order:
1. **Held Portfolio Breaches (`cn_hk_100k`, `us_10k`):**
   - Exact ticker, portfolio leg, breached rule (`S-Flag` 2-of-3 solvency stress, `D1` Froth, custom `KillCondition`, L1–L3 sleeve drift outside `60–75%`, or sub-factor cluster `> 30%`), and current trigger metric.
2. **Watchlist Canaries & Graduation Signals:**
   - Separate non-held canaries (`CRWV` neocloud debt/RVG solvency canary; `ANT` / `SPCX` post-IPO `P/S < 30x` watch; `RXRX` / `2228.HK` / `1801.HK` biopharma watch) from live capital at risk.
3. **Recommended Next Action (`docs/ARF_INVESTMENT_PHILOSOPHY.md` Principle 5 — Anti-Whipsaw):**
   - Never recommend selling a core holding on 1-week price noise alone.
   - Escalate to `skills/monday-ic-rotation/SKILL.md` (`arf-book plan`) **only** when Key A (Hard Veto / KillCondition breach) or Key B (Two-Key Structural Upgrade) is triggered.

## 4. Non-Negotiable Guardrails

- **Read-Only Triage:** Never edit `config/cio_book.yaml`, stage trades, or mutate `data/arf.db` inside the morning brief.
- **Cross-Pacific Segregation:** Never sum or convert CNY (`cn_hk_100k`) and USD (`us_10k`) books into a pooled NAV or pooled ranking.
- **Zero Arithmetic Invention:** Copy `nav`, `cash_pct`, `total_return_pct`, and alert counts verbatim from `latest_brief.json` or `arf-book status --format json`.
