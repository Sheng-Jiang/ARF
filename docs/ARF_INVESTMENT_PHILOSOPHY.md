# ARF 5-Layer Supply-Chain Investment Philosophy & Monday IC SOP

> [!IMPORTANT]
> **Standalone Principles Charter:** For the evergreen, shareable reference rules (the 6 Prevailing Principles, 3 Hard Vetoes, case studies, and 1-page pre-trade checklist), see **[ARF_INVESTMENT_PRINCIPLES.md](./ARF_INVESTMENT_PRINCIPLES.md)**.

> **Effective Date:** `2026-12-28`  
> **Scope:** Dual-track operational portfolios (`cn_hk_100k` ¥100K China A+HK & `us_10k` \$10K US) managed via [config/cio_book.yaml](../config/cio_book.yaml)

---

## 1. North Star & Edge — Why We Don't Echo Consensus

Most AI investors trade **headlines**: model demos, consensus price targets, or crowded narrative winners priced for perfection. ARF trades the **balance sheet of the physical AI stack** — combining physical bottleneck exposure, strictly segregated US (`10%` WACC) and China A+HK (`12%` WACC) pools, and quantitative rankings gated by non-negotiable qualitative vetoes.

---

## 2. The Six Prevailing Principles (Summary)

*Full definitions, target weights, case studies (`CRWV`, `APP`, `ANT`, `SPCX`), and the pre-trade gate checklist live in **[ARF_INVESTMENT_PRINCIPLES.md](./ARF_INVESTMENT_PRINCIPLES.md)** so both documents stay free of drift:*

1. **5-Layer Physical-First Stack Allocation:** 60–75% L1–L3 Physical Chokepoints, 20–30% L4–L5 Sovereign Cash-Flow Platforms, 0–10% Satellite/Newcomers.
2. **High-E, Rational-V ("Buy Bottlenecks, Sell Froth"):** Favor high `E_score` with `D4–D10` valuation discipline; avoid sinking core capital into `D1` froth.
3. **Sub-Factor Concentration Cap (≤30%):** Cap correlated supply-chain factor exposure (e.g., US-export optical modules) even across distinct tickers.
4. **Three Hard Vetoes (Quant Never Overrides):** (1) Solvency `S-Flag`, (2) Integrity/Regulatory/Gatekeeper (`APP` vetoed `2026-12-28`), and (3) Story-Only `P/S > 30` with `ROE < WACC` (`ANT`, `SPCX` on Watchlist).
5. **Anti-Whipsaw Two-Key Exit Rule:** No selling core names on 1-week noise alone — requires a Hard Breach (Key A) or a vetted Two-Key Structural Upgrade (Key B).
6. **Cross-Pacific Lead-Lag & Dual-Track Independence:** Keep US and China pools segregated while using US capex/policy shifts as leading indicators for Asian supply chains.

---

## 3. Recurring Monday Morning IC SOP (4-Step Checklist)

Run this lightweight committee routine every **Monday morning** after the Sunday full weekly pipeline snapshot and ahead of the weekly session:

1. **Performance & Attribution Check:**
   - Review `cn_hk_100k` vs. `510300.SH` and `us_10k` vs. `SPY` (both cumulative and 1-week delta) from the live MTM ledger (`portfolio_mtm_history` / CIO Desk Tab 3).
   - Separate **FX noise**, **single-factor drawdowns**, and **stock-specific thesis breaks**.
2. **Watchdog & Pool Discovery Review:**
   - Inspect Watchdog alerts (`S-Flag`, `Froth`, custom `KillCondition` breaches) across held and canary names.
   - Review newly graduated IPOs and auto-discovered `hotspot` / `newcomer` candidates surfaced by `arf/discovery.py`.
3. **Hard Veto & Live Diligence Gate:**
   - For every proposed buy or replacement, verify all **3 Hard Vetoes** with fresh regulatory, litigation, short-report, and gatekeeper news checks (never rely on backward-looking financial ratios alone).
   - Check sub-factor concentration against the ≤30% band and verify the **Two-Key Exit Rule** for any proposed sell.
4. **Verified Execution, Exact Accounting & Decision Log:**
   - Record trades only at **verified market closes** in [config/cio_book.yaml](../config/cio_book.yaml).
   - Preserve exact capital conservation:  
     `cost_invested + cash_reserve == initial_capital + realized_pnl`
   - Append `SELL`/`BUY` entries to `trade_log` with rationale, update `docs/ARF_INVESTMENT_PHILOSOPHY.md` Decision Log below, run tests/PR, and deploy post-merge.

---

## 4. IC Decision Log

### Week 1 — `2026-12-28` (Inception `2026-12-21` → First Monday Review)

**MTM Snapshot (prior to rotation, `2026-12-24/25` marks):**
- **`cn_hk_100k`:** ¥90,040.47 (**−9.96%**) vs. `510300.SH` (−1.59%) — heavy drawdown driven by correlated optical/US-export interconnect cluster (`300308.SZ`, `300502.SZ`, `688008.SH`).
- **`us_10k`:** \$9,844.64 (**−1.55%**) vs. `SPY` (+1.20%) — modest lag; core physical chokepoints (`MU`, `NVDA`, `AVGO`, `TSM`, `VRT`) and `GOOGL`/`ORCL` thesis intact.

**Decisions Executed (`2026-12-28`):**
1. **China `cn_hk_100k` Rotation (Two-Key Structural Upgrade):**
   - **SELL** `80` sh `688008.SH` (Montage 澜起科技) @ verified `2026-12-28` close **`¥133.20`** (cost `¥147.40`, proceeds `¥10,656.00`, realized P&L **`−¥1,136.00`**).
   - **BUY** `300` sh `688825.SH` (CXMT 长鑫存储) @ verified `2026-12-28` close **`¥36.44`** (cost `¥10,932.00`, ~12% weight; ROE `84.2%`, fPE `18.0x`, P/S `8.4x`, ARF `16.7`).
   - **Capital Reconciliation:** `cash_reserve` moves from `¥6,307.74` → **`¥6,031.74`**; `realized_pnl` = **`−¥1,136.00`**; `cost_invested` (`¥92,832.26`) + `cash_reserve` (`¥6,031.74`) = **`¥98,864.00`** (`¥100,000.00 − ¥1,136.00`, exact).
   - **Why:** Trims US-hyperscaler interconnect overlap and initiates a domestic sovereign DRAM/HBM chokepoint with far superior ROE/valuation asymmetry.
2. **US `us_10k` Held Unchanged:**
   - **HARD VETO `APP` (AppLovin):** Auto-discovered with strong quant screens (210% ROE, 23x fPE), but rejected under **Veto #2 (Integrity, Regulatory & Gatekeeper)** due to active Oct 2025 SEC probe + Dec 8, 2026 Culper report + Apple/Google SDK gatekeeper risk.
   - `ORCL` and all 6 other US positions retained under **Principle 5 (Anti-Whipsaw)**.
3. **Watchlist Additions:**
   - Added **`ANT`** (Anthropic) and **`SPCX`** (SpaceX) to the CIO Watchlist pending post-IPO seasoning and **Veto #3 (Story-Only Valuation)** clearance.
