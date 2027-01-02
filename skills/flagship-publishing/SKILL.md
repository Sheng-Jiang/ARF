---
name: flagship-publishing
description: Produce artifact-native ARF 2.0 Quarterly Flagship Memos and WeChat long-form essays grounded strictly in DuckDB snapshots. Export deterministic memo packs via arf-memo and arf-alerts, draft prose without arithmetic invention, enforce scripts/verify_memo_numbers.py forensic verification, and emit print-ready Markdown and HTML artifacts.
---

# Flagship Quarterly Memo & WeChat Essay Publishing Pipeline

Produce institutional Quarterly Flagship Memos and 677px WeChat essays (`ADR-003 Interaction Form 4`) where every cited stock figure is forensically verified against `data/arf.db` before release.

## Step 1 — Export Ground-Truth Data Pack (Zero-LLM Computation)

Sync the authoritative snapshot and export deterministic CSV, JSON, Markdown, and HTML memo tables:

```bash
python scripts/sync_cloud_data.py --source gcs --target data/arf.db
python -m arf.memo --db data/arf.db --output reports/memo --lang en
python -m arf.memo --db data/arf.db --output reports/memo --lang zh
python -m arf.alerts --db data/arf.db --lang en --output reports/memo/weekly_delta.md
```

*(Console aliases: `arf-memo`, `arf-alerts`; or query read-only `arf-mcp` `get_memo_pack_summary(detail="summary")`, `simulate_causal_shock`, and `get_replay_audit(detail="summary")`.)*

Treat `reports/memo/arf_memo_<date>.json`, CSV tables (3-pole medians, `Froth` × `S-Flag` matrix, theme cohorts, USD-normalized 5-layer S-curves), and `weekly_delta.md` as the **sole numeric source of truth**.

## Step 2 — Draft Narrative Strictly Anchored to Snapshot Numbers

Write the institutional memo (`reports/memo/<slug>.md`) or Chinese WeChat essay (`reports/<slug>-wechat.md`, following `docs/wechat/README.md` structure):
1. **Cross-Pacific Segregation:** Never merge US (`WACC 10%`) and China (`WACC 12%`) percentile rankings; state leg and cohort (`core` vs `newcomer`) explicitly.
2. **Accounting Fidelity:** Cite China ROE on 扣非 (after non-recurring items) basis and reverse-DCF implied growth (`g*`) on reporting-currency basis.
3. **Explicit Verifiable Citations:** Label ticker metrics clearly (`NVDA` at `ARF 61.0`, `D4`, `ROE 114.0%`, `P/S 21.0x`) directly from `arf.db` — zero memory recall, mental interpolation, or ungrounded estimates.

## Step 3 — Run Forensic Numeric Verifier (`BidAgent` Invariant #1 & #2)

Run the deterministic verifier against the Markdown draft before delivering or rendering HTML:

```bash
python scripts/verify_memo_numbers.py \
  --draft reports/memo/<slug>.md \
  --db data/arf.db \
  --format text
```

*(Add `--as-of YYYY-MM-DD` when verifying a draft pinned to a specific historical snapshot date; pass `--format json` for structured CI output.)*

What the forensic gate enforces on every prose sentence and Markdown table row mentioning a universe ticker:
- **`ARF` score** (e.g. `ARF 61.0`, `ARF=61.0`, `ARF: 61`) within `±0.6` of `snapshots.arf`
- **`Decile`** (e.g. `D1`, `D10`) exact match against `D{snapshots.decile}`
- **`ROE`** (e.g. `ROE 35.8%`, `ROE=114%`, `114% ROE`) within `±2.0` percentage points of `snapshots.roe * 100`
- **`P/S`** (e.g. `P/S 21.0x`, `P/S=67`) within `±1.5x` of `snapshots.ps_ratio`

**HARD RELEASE GATE:** Exit code `1` blocks publication immediately. Correct every mismatched number from `data/arf.db` (never widen tolerances to silence a discrepancy) and re-run until `verify_memo_numbers.py` exits `0`.

## Step 4 — Emit Print-Ready & WeChat-Ready Artifacts

1. Keep the verified Markdown source in `reports/memo/<slug>.md` (or `reports/<slug>-wechat.md`).
2. Pair institutional releases with `arf-memo` print-ready tearsheets (`reports/memo/arf_memo_<date>_{en,zh}.html`), or render WeChat essays as inline-CSS `max-width: 677px` HTML per `docs/wechat/README.md` (with raw HTML sanitization enforced on any search-grounded text).
3. Attach the `verify_memo_numbers.py` PASS receipt (`as_of_date`, `checked_claims` count, `0` mismatches) when presenting artifacts for human editorial sign-off.
