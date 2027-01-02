---
name: monday-ic-rotation
description: Execute the 4-step Monday Morning Investment Committee (IC) portfolio rotation SOP for cn_hk_100k and us_10k without Streamlit. Sync GCS DuckDB, triage arf-cio and arf-alerts deltas, stage deterministic trades via arf-book plan with the 3 Hard Vetoes, and wait for explicit human approval before arf-book apply.
---

# Monday Morning IC Rotation SOP (Headless 5-Stage `WriteGate`)

Run the weekly committee review for `cn_hk_100k` (¥100K China A+HK, benchmark `510300.SH`, WACC 12%) and `us_10k` ($10K US, benchmark `SPY`, WACC 10%) per `docs/ARF_INVESTMENT_PHILOSOPHY.md` §3 without touching Streamlit.

## Step 1 — Sync Latest Cloud DB & Check Dual-Book Attribution

```bash
python scripts/sync_cloud_data.py --source all --target data/arf.db
python -m arf.book_cli status --book config/cio_book.yaml --db data/arf.db --format json
```

*(Console alias: `arf-book status --format json`; or `arf-mcp` `get_operational_books(detail="full")`.)*
- Compare `cn_hk_100k` vs `510300.SH` and `us_10k` vs `SPY`.
- Separate **FX noise**, **correlated sub-factor drawdowns** (e.g., US-export optical modules), and **stock-specific thesis breaks**.

## Step 2 — Run Autonomous CIO Packet & Weekly Delta Triage

```bash
python -m arf.agent.cio_loop --db data/arf.db --book config/cio_book.yaml --format json
python -m arf.alerts --db data/arf.db --min-arf-move 10.0 --min-decile-move 2
```

*(Console aliases: `arf-cio --format json`, `arf-alerts`; or `arf-mcp` `get_cio_decision_packet(detail="summary")` + `get_weekly_delta`.)*
- Review Watchdog alerts, `S-Flag` / `Froth` transitions, score movers, and newly graduated `newcomer` / `hotspot` candidates.
- **Anti-Whipsaw Rule (Principle 5):** Hold positions unchanged unless **Key A** (Hard Veto / Watchdog kill-condition breach) or **Key B** (Two-Key Structural Upgrade clearing all vetoes and improving stack/factor quality) holds.

## Step 3 — Stage Candidate Rotation via `arf-book plan` (Zero-LLM Math)

Never compute proceeds, FX basis, or `realized_pnl` in LLM text. `arf-book plan` processes `SELL` before `BUY`, locks `base_book_sha256`, enforces `cost_invested + cash_reserve == initial_capital + realized_pnl`, and runs `G1–G4` + portfolio policy checks without mutating `config/cio_book.yaml`:

```bash
python -m arf.book_cli plan \
  --portfolio cn_hk_100k \
  --trade SELL:300308.SZ:10 \
  --trade BUY:688825.SH:100@36.44 \
  --as-of YYYY-MM-DD \
  --rationale "Two-Key upgrade: trim optical cluster, add L2 DRAM chokepoint" \
  --out data/proposals/YYYY-MM-DD-cnhk.plan.json
```

*(Omit `@PRICE` to auto-resolve the latest verified close `<= --as-of` from `daily_prices` / `snapshots`.)*

Present `data/proposals/YYYY-MM-DD-cnhk.plan.md` Before→After Diff alongside the **Pre-Trade Gate Checklist** (`docs/ARF_INVESTMENT_PHILOSOPHY.md`):
- [ ] **Veto 1 — Solvency (`S-Flag` / `G3b`):** Healthy interest coverage and `Net Debt / EBITDA` (no `CRWV`-style debt trap).
- [ ] **Veto 2 — Integrity, Regulatory & Gatekeeper:** Fresh web/news check confirms no active SEC/CSRC probe, credible multi-wave short-seller fraud report, or existential single-gatekeeper TOS dependency (`APP` precedent — quant rank never overrides).
- [ ] **Veto 3 — Story-Only Valuation & `G1–G4`:** Not `P/S > 30` with `ROE < WACC` (`10%` US / `12%` China), no `D1` Froth (`G3`), and consistent supplier-customer `g*` (`G4`).
- [ ] **5-Layer Sleeve Fit (Principle 1):** Post-trade L1–L3 physical chokepoints `60–75%`, L4–L5 platforms `20–30%`, Satellite `0–10%`.
- [ ] **Sub-Factor Concentration Cap (Principle 3):** Correlated supply-chain theme cluster stays `<= 30%`.
- [ ] **Segregated Track & Verified Close (Principle 6):** Strictly inside `cn_hk_100k` or `us_10k` at verified market-close prices.

## Step 4 — STOP & Wait for Explicit Human Sign-Off (`WriteGate` Stage 5)

**HARD APPROVAL GATE:** Stop immediately after presenting `.plan.md` and the 3-Veto audit. **Never** run `arf-book apply` or edit `config/cio_book.yaml` until the human CIO explicitly approves in chat.

Once approved, execute atomic commit + live GCS publication (no Cloud Run rebuild needed):

```bash
python -m arf.book_cli apply data/proposals/YYYY-MM-DD-cnhk.plan.json --publish-gcs
git add config/cio_book.yaml docs/ARF_INVESTMENT_PHILOSOPHY.md
git commit -m "chore(cio-book): execute YYYY-MM-DD Monday IC rotation"
```

*(`apply` fails closed with non-zero exit if `base_book_sha256` drifted or `has_hard_veto` is true.)*
