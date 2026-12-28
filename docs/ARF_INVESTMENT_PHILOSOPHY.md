# ARF 5-Layer Supply-Chain Investment Philosophy & Monday IC SOP

> **Effective Date:** `2026-12-28`  
> **Scope:** Dual-track operational portfolios (`cn_hk_100k` ¥100K China A+HK & `us_10k` \$10K US) managed via [config/cio_book.yaml](../config/cio_book.yaml)

---

## 1. North Star & Edge — Why We Don't Echo Consensus

Most AI investors trade **headlines**: model demos, consensus price targets, or crowded narrative winners priced for perfection. ARF trades the **balance sheet of the physical AI stack**.

Our structural edge rests on three pillars:

1. **5-Layer Physical Balance-Sheet Discipline:** Anchor capital in physical bottlenecks where hyperscaler capex turns directly into high-ROE free cash flow (energy, cooling, foundry, HBM/DRAM, GPU/ASIC, optical/PCB interconnect), rather than paying speculative multiples for undifferentiated application stories.
2. **Dual-Track Cross-Pacific Segregation:** US (`us_10k`, WACC 10%) and China A+HK (`cn_hk_100k`, WACC 12%) operate as strictly independent capital pools with separate policy regimes, currencies, and valuation cycles — never pooled into a single ranking.
3. **Quant Ranking + Non-Negotiable Hard Vetoes:** Native `ARFModel` + `ARFForecastModel` scores surface candidates systematically, while **Three Hard Vetoes** filter out solvency traps, regulatory/integrity landmines, and story-only froth before a single share is bought.

---

## 2. The Six Prevailing Principles

### Principle 1 — 5-Layer Physical-First Stack Allocation
Keep portfolio weights disciplined across Jensen Huang's 5-layer cake:

| Stack Sleeve | Target Weight | Role in Portfolio | Representative Names |
| :--- | :---: | :--- | :--- |
| **L1–L3 Physical Chokepoints** (Energy/Cooling, Compute/Memory/Foundry, Interconnect/PCB/Optics) | **60–75%** | Primary earnings-compounding engine tied to physical capex scarcity | `NVDA`, `AVGO`, `MU`, `TSM`, `VRT`, `300308.SZ`, `300502.SZ`, `002463.SZ`, `688825.SH` |
| **L4–L5 Sovereign Cash-Flow Platforms** | **20–30%** | Durable cash-flow ballast with proprietary distribution and captive compute demand | `GOOGL`, `ORCL`, `0700.HK`, `688111.SH` |
| **Satellite / Newcomers / Frontier** | **0–10%** | Asymmetric optionality after clearing all 3 Hard Vetoes and post-IPO seasoning | Graduated 2026 IPOs & AI biotech watchlist |

### Principle 2 — High-E, Rational-V ("Buy Bottlenecks, Sell Froth")
- Favor high AI Exposure (`E_score`) paired with rational valuation (`D4–D10`, high ROE, low implied growth gap `g* − consensus`).
- Treat `D1` froth-flagged names as **trim or watch candidates**, not core capital sinks, unless realized cash-flow compounding consistently outruns valuation stretch.
- Scoring `E` and `V` separately enforces the core distinction: a great AI company at an absurd multiple is a **bad trade**; a physical chokepoint earning 40–100% ROE at a rational forward P/E is a **compounder**.

### Principle 3 — Sub-Factor Concentration Cap (≤30% per Single Supply-Chain Factor)
Distinct tickers do not guarantee diversification. Two optical transceiver leaders (`300308.SZ` + `300502.SZ`) or two US-export interconnect names share the same hyperscaler capex, tariff, and positioning factor.
- **Rule:** Cap correlated sub-factor exposure near **30%**, trimming toward that band whenever an uncorrelated chokepoint clears all vetoes.
- Balance export-linked supply chains with domestic sovereign chokepoints (e.g., domestic DRAM/HBM memory alongside optical modules).

### Principle 4 — The Three Hard Vetoes (Quantitative Signals Never Override)
Every new entry or add must clear all three gates. **A failing veto blocks entry regardless of quant rank, ROE, or forward P/E:**

1. **Solvency Veto (`S-Flag`):** Reject leveraged cash-burners with negative/weak interest coverage or extreme `Net Debt / EBITDA`.  
   - *Canary / Case Study:* **`CRWV` (CoreWeave)** — tracked strictly on the Watchlist as a neocloud debt/RVG solvency stress canary, never eligible for core capital.
2. **Integrity, Regulatory & Gatekeeper Veto:** Reject companies facing active SEC/regulatory investigations, credible multi-wave short-seller fraud or attribution allegations, or existential single-gatekeeper TOS dependency.  
   - *Case Study:* **`APP` (AppLovin)** — **hard vetoed on `2026-12-28`** despite top-decile quant metrics (210% ROE, 23x fPE). Active Oct 2025 SEC Cyber & Emerging Technologies investigation into data-collection/TOS practices, four short-seller waves culminating in Culper Research's Dec 8, 2026 report (*"The Pixel Pig Butchers"*), and structural Apple/Google app-store & SDK gatekeeper dependency disqualify it from core compounder capital.
3. **Story-Only Valuation Veto:** Reject `P/S > 30` with `ROE < WACC` (`10%` US / `12%` China) for core capital.  
   - *Case Studies:* Hot 2026 mega-IPOs **`ANT` (Anthropic)** and **`SPCX` (SpaceX)** remain on the **Watchlist** until lockup overhang clears, price discovery stabilizes, and either `P/S` compresses below `30x` or ROE exceeds WACC.

### Principle 5 — Anti-Whipsaw Two-Key Exit Rule
Never sell a core holding on **1-week price noise alone**. Exiting a core position requires either:
- **Key A (Hard Breach):** A Watchdog kill-condition fires or one of the 3 Hard Vetoes is newly triggered; **OR**
- **Key B (Two-Key Structural Upgrade):** A replacement candidate (1) clears all 3 Hard Vetoes **and** (2) measurably improves stack balance, ROE/valuation quality, or sub-factor diversification.

### Principle 6 — Cross-Pacific Lead-Lag & Dual-Track Independence
- Never commingle USD and CNY/HKD rankings or transfer capital across legs to chase whichever market outperformed over a short window.
- Use **US hyperscaler capex revisions, supply-chain earnings, and sovereign export-control shifts** as leading indicators for Asian interconnect, foundry, PCB, and domestic-substitution memory/equipment cycles.

### One-Page Pre-Trade Gate Checklist
Complete before approving any buy, add, or rotation:

- [ ] **Veto 1 — Solvency (`S-Flag`):** Positive/healthy interest coverage and manageable `Net Debt / EBITDA` (no `S-Flag` breach).
- [ ] **Veto 2 — Integrity, Regulatory & Gatekeeper:** No active SEC/regulatory probe, unresolved multi-wave short-seller fraud/attribution claims, or existential single-gatekeeper TOS dependency.
- [ ] **Veto 3 — Story-Only Valuation:** Not `P/S > 30` with `ROE < WACC` (`10%` US / `12%` China) for core capital.
- [ ] **Stack Sleeve Fit (Principle 1):** Keeps L1–L3 at 60–75%, L4–L5 at 20–30%, and Satellite at 0–10%.
- [ ] **Sub-Factor Cap (Principle 3):** Post-trade correlated supply-chain factor exposure remains near/below 30%.
- [ ] **Two-Key Exit Rule (Principle 5):** If funding via a sell, exit satisfies Key A (Hard Breach) or Key B (Two-Key Structural Upgrade).
- [ ] **Track Independence (Principle 6):** Trade stays strictly inside its segregated leg (`cn_hk_100k` or `us_10k`) using verified market-close pricing.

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
   - Append `SELL`/`BUY` entries to `trade_log` with rationale, update the IC Decision Log below, run tests/PR, and deploy post-merge.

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
