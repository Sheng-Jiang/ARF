# ARF 2.0 New Year Sprint Plan

- **Status:** Current plan — **Waves 1A, 1B, 2, 3 & 4 + empirical loop merged to `main`; Cloud Run redeploy pending for PRs #32–#37 & 2026-12-25 review patches**
- **Last updated:** 2026-12-25
- **Anchor docs:**
  - [ADR-001: Code-First Ontology](./ADR-001-Next-Gen-Modeling-and-Lightweight-Ontology-for-Agents.md)
  - [ADR-0002: Native Fund Kernel Carve-Out](./ADR_0002_NATIVE_FUND_KERNEL_CARVEOUT.md)
  - [ARF / AI-CIO Master Development Plan](./ARF_AI_CIO_DEVELOPMENT_PLAN.md)
  - [The Closed-Loop AI Eco-Mesh](./AI%20Eco-Mesh%20Financial%20Architecture.md)
  - Cross-repo references: `ARCH-REVIEW-2026-V1` (`BidAgent/docs/vision/2026年度架构资产演进全景复盘报告.pdf`), `positioning-whats-next-2026-12-20.md` (`portfolio-review/releases/`), `Track1_Investor_Advisor_Playbook_AddOn.md` (`AI-Transform/10X/`)
- **Q1 2027 hard milestones:**
  - **2027-02-28:** ARF v2.0 (+32 thematic watch tickers + deterministic `S-Flag`) running stably on weekly Cloud Run cadence
  - **2027-03-31:** Publish Q1 2027 Flagship Memo — *Solvency & Vertical S-Curves*

---

## 1. Strategic Alignment & Hard Architectural Constraints

This sprint translates the 2026 cross-repo architecture review (`ARCH-REVIEW-2026-V1`) and Q1 2027 product positioning into four small, independently shippable waves:

1. **Close `ADR-001` audit gaps:** ARF already satisfies No-OWL (0 violations) and deterministic kernel isolation (`ADR-0002` native `arf.fund`). The two remaining gaps are **Pydantic `extra="forbid"` coverage** across config/model schemas and **Debt D1 (`nx: 0`)** — codifying the causal value chain as an in-memory `networkx.DiGraph` rather than static YAML lookups.
2. **Guards Must Bite:** Every risk circuit breaker — specifically the new **`S-Flag` (`solvency_stress_flag`)** and IDR **G3b gate (`GateVerdict.BLOCKED_SOLVENCY`)** — must be purely deterministic, strongly typed, tolerant of DuckDB 2.x / Pandas 3.x nullable `pd.NA` values, and covered by unit tests. Never delegate solvency gates to LLM discretion, and never let watch/solvency additions mutate the core 50/50 US/China ARF rankings.
3. **Commercial scorecard discipline:** Keep all sprint work tightly tied to the two Q1 2027 deliverables (**2/28** v2.0 weekly stability, **3/31** Q1 Flagship Memo). Heavy platform items slated for **Q3 2027** (read-only MCP server, paper-trading ledger) stay strictly out of scope.

---

## 2. 4-Wave Paced Roadmap & Status

| Wave | Window | Status | PR / Revision | Key Deliverables & Scope |
| :--- | :--- | :--- | :--- | :--- |
| **Wave 1A** | 2026-12-23 | **Done** | PR #31 (`856b8f4`) | **Universe v2.0 expansion (+32 thematic watch names) & strict schema:** Expanded `config/universe.yaml` via `scripts/build_pool_universe.py` to 148 total entries (core 50/50 US/China pool untouched). Upgraded `UniverseEntry` in `arf/config.py` to Pydantic v2 `BaseModel` with `ConfigDict(extra="forbid")`, `Theme` literal, `get_theme()`, and `off_balance_sheet_stress`. |
| **Wave 1B** | 2026-12-23 | **Done** | PR #31 (`856b8f4`) | **Deterministic Eco-Mesh `S-Flag` engine & G3b gate:** Added solvency inputs to `arf/fetchers/{base,us,china}.py` and `_stock_data_to_dict` in `arf/run.py`; added 8 solvency columns + idempotent `_ADDED_COLUMNS` migration before `CREATE OR REPLACE VIEW snapshots` in `arf/db.py`; implemented `pd.NA`-safe 2-of-3 `S-Flag` in `arf/scoring.py`; wired `GateVerdict.BLOCKED_SOLVENCY` (G3b) and kill condition across `arf/agent/{schemas,tools,thesis,cio_loop}.py`. |
| **Wave 2** | 2026-12-23 | **Done** | PR #31 (`856b8f4`) · Cloud Run | **v2.0 UI & Cloud Run rollout:** Side-by-side `★ Froth` & `⚠ S-Flag` badges (`webapp/ui.py`, `webapp/views/00_executive_overview.py`); `🌐 3-Pole Themes` tab (`webapp/views/01_valuation_leaderboard.py`, guarded with `UNIVERSE_PATH`); Eco-Mesh solvency stress presets (`webapp/views/10_cio_desk.py`). Live verification on 2026-12-23: pipeline `fff6836023fe40378aaf3a5b951bf44b` completed with 100 tickers OK / 0 failed; DuckDB migration and S-Flag columns were present. |
| **Wave 3** | 2026-12-24 | **Implemented** | PR #32 (`eeca7bb`) | **Close ADR-001 Debt D1 — `networkx` causal value chain:** Added `config/value_chain.yaml` and `arf/value_chain.py` with an in-memory `networkx.DiGraph`, DAG/cycle validation, 5-layer causal shock propagation across US/China/EU nodes, and deterministic counterfactual simulation in the CIO Desk. |
| **Hardening** | 2026-12-24 | **Done** | PR #33 (`cfee0a5`) · PR #34 (`1c4589f`) · PR #35 (`a3b57cd`) | **Schema, fetcher & thesis hardening:** Tightened `extra="forbid"` across `arf/fund/` and preserved `off_balance_sheet_stress: true` curation on `CRWV`/`NBIS`; deduplicated yfinance income-statement fetches, retried historical price fetches, normalized EV/Sales history by reporting currency, tightened 3-year CAGR/FCF handling; hardened G3 gates and malformed LLM output, persisted thesis-to-IDR links, and surfaced gate verdict badges in the Radar UI. |
| **Wave 4** | 2026-12-24 | **Done** *(merged; pending Cloud Run deploy)* | PR #36 (`1537e45`) | **`config/skills/` templates & Q1 Flagship Memo data pack:** Strict templates and wet-lab scorecard, plus deterministic CSV/JSON/Markdown exporter (`arf-memo`) for 3-pole tables, S-Flag/Froth matrix, themes, vertical S-curves, and value-chain data. 2026-12-25 patch: USD-normalized `median_free_cash_flow_usd` across CNY/HKD/TWD/USD. |
| **Empirical loop** | 2026-12-24 | **Done** *(merged; pending Cloud Run deploy)* | PR #36 (`1537e45`) · PR #37 (`5e72e84`) | **Point-in-time replay and lead-lag harness:** `arf-replay` audits revision visibility, rank stability, and realized-return IC; `arf-lead-lag` compares sourced customer CapEx changes to point-in-time supplier EPS revisions. 2026-12-25 patch: added `--strict-pit` mode (`fetched_at <= snapshot_date`) to prevent restatement lookahead. |
| **Briefing & Ledger Suite** | 2026-12-25 | **In branch** *(pending merge & deploy)* | `dd09a74` · `desk-ui` | **Printable memo, diligence archive, weekly deltas & desk upgrades:** Added self-contained EN/ZH HTML executive briefing export with print-to-PDF layout & optional 1-page advisory tear-sheet (`arf/memo_render.py`, `arf/templates/flagship_memo.html`); append-only `diligence_assessments` DuckDB ledger (`arf/db.py`); deterministic weekly movers/flag-transition engine & Monday SFO briefing renderer (`arf/alerts.py`, `arf-alerts`); read-only MCP Tools #7–#8 (`get_diligence_assessments`, `get_weekly_delta`); Bubble Thermometer S-Flag dual-track overlay (`webapp/views/03_bubble_thermometer.py`); and 4-tab Intelligence Desk with HTML export, Weekly Movers panel, Saved Diligence Archive, and CapEx→EPS Lead-Lag Studio (`webapp/views/11_intelligence_desk.py`). |

### Notes on Shipped Waves (1A, 1B & 2)

- **2026-12-24 fetcher hardening (PR #34):** fetched each yfinance income statement once per ticker and reused it for solvency and EV/Sales percentile extraction; added retried 5-year history fetches; normalized historical market cap into the reporting currency; replaced 1-year `revenueGrowth` misuse with a true 3-year revenue CAGR; removed the unreliable sub-$1M FCF rescale heuristic; and expanded focused fetcher tests.
- **2026-12-24 thesis and lifecycle hardening (PR #35):** applied WACC hurdles consistently to long/GARP theses, strengthened froth/hurdle/invalidation gates, normalized top-level JSON and malformed text/list/number fields, allowed explicit lifecycle field clearing with `_UNSET` semantics, persisted `idr_id` from the compile/persist path, joined gate verdicts into thesis queries, and added Radar gate badges. The follow-up review pass fixed 11 review findings and ended with 439 tests passing and Ruff clean.
- **Empirical loop implementation:** `arf-replay` uses only revisions and prices available by the replay cutoff, preserves forecast reruns in `forecast_revisions`, and compares factor ranks and forward price returns separately by leg and cohort; see [the replay audit methodology](./replay_audit.md). `arf-lead-lag` compares the latest pre-event institution estimates with same-institution estimates in the 30–60-day post-event window; see [the study methodology](./lead_lag_study.md). Historical CapEx events must be supplied with auditable source references; no numeric events are fabricated from sentiment or headlines.

- **`S-Flag` 2-of-3 deterministic triggers (`arf/scoring.py`):**
  1. Net Debt / EBITDA > 4.5×
  2. GAAP Operating Income / |Interest Expense| < 2.0× (no `operatingCashflow` fallback — prevents D&A from inflating coverage)
  3. Manual `off_balance_sheet_stress` (SPV/RVG guarantees) **OR** negative FCF with > \$5B USD debt (reporting-currency debt converted to USD via `financial_fx_usd` → `fx_rate_usd` → `1.0`, matching `_local_market_cap`)
- **A-share vs. HK/ADR coverage (`arf/fetchers/china.py`):** HK/ADR names fetch solvency inputs via `yfinance` (`populate_solvency_inputs`). Baostock's free tier does not expose balance-sheet debt/interest fields, so A-share rows keep solvency inputs `NULL` and do not fire `S-Flag` until a richer domestic source is added.
- **Live deployment baseline (`2026-12-23`):**
  - `arf-webapp`: build `99a67689-45c0-4ab1-b514-e27b742f04fc` → revision **`arf-webapp-00065-pdc`** (100% traffic)
  - `arf-pipeline`: build `0b469c34-2ee4-42ae-9628-a2e9cccc04ba` → job generation **`34`**
  - Health checks: `https://stock.thekingfilter.com/_stcore/health` and `run.app/_stcore/health` both return `ok` (`HTTP 200`).

---

## 3. Detailed Breakdown of Upcoming Waves

### Wave 3 — `networkx` Causal Value Chain (ADR-001 Debt D1)

- **Window:** `2027-01-04` to `2027-01-12` (single focused PR)
- **Target files:**
  - [config/value_chain.yaml](../config/value_chain.yaml) — add typed edge metadata (layer link, elasticity/weight, substitution lag, region/chokepoint tag)
  - [arf/value_chain.py](../arf/value_chain.py) — build an in-memory `networkx.DiGraph`, enforce DAG validation (fail loudly on unexpected cycles), compute multi-hop causal shock propagation across the 5-layer stack (US, China, and EU chokepoints), and expose counterfactual shock simulation functions
  - [webapp/views/10_cio_desk.py](../webapp/views/10_cio_desk.py) / Dual Value Chain view — wire graph-driven shock scenarios alongside the existing Eco-Mesh solvency stress presets
  - Remaining Pydantic config/model schemas — tighten `ConfigDict(extra="forbid")` coverage where missing
  - Tests — add `networkx` DAG validation, cycle rejection, multi-hop propagation determinism, and conservation/bounds tests
- **Architectural constraints:**
  - Strict **No-OWL / No-Neo4j** compliance (`ADR-001`) — pure in-memory `networkx.DiGraph` loaded from versioned YAML.
  - Purely deterministic outputs; LLM agents may consume propagation outputs as read-only evidence, never invent edge weights.
- **Acceptance criteria:**
  - `ruff check` clean and all unit tests green.
  - Cycle test fails deterministically on malformed YAML; valid graph matches documented 5-layer chokepoints.
  - Running a shock preset (e.g., L3 credit crunch or HBM/EUV bottleneck) returns reproducible downstream impact scores across US/China/EU nodes.

### Wave 4 — `config/skills/` Templates & Q1 Flagship Memo Data Pack

- **Window:** `2027-01-13` to `2027-01-24` (single focused PR)
- **Target files:**
  - `config/skills/` *(new directory)* — reusable, version-controlled investment workflow templates modeled on Anthropic's *The AI Investment Firm*
  - AI Biopharma Wet-Lab Diligence Scorecard — 10-point structured rubric targeting the `ai_biopharma` theme basket
  - Flagship Memo data-pack exporter (script/module reading directly from DuckDB `snapshots` + `value_chain`) — emits reproducible tables and chart-ready CSV/JSON/Markdown bundles for Q1 2027 *Solvency & Vertical S-Curves* (3-pole comparison, `S-Flag` vs. `Froth` matrix, theme cohort summary)
  - Tests — validate every skill template schema, scorecard bounds (0–10), and exporter determinism against a fixture DuckDB
- **Acceptance criteria:**
  - Every `config/skills/` template passes schema validation (`extra="forbid"`).
  - Data-pack export runs offline from a snapshot DuckDB with zero manual edits and clean `pd.NA` handling.
  - `ruff check` clean and all unit tests green.

---

## 4. Operational & Hardening Backlog (from PR #31 Review)

Small follow-ups identified during PR #31 review and deployment — knock these out alongside Wave 2 close-out or folded cleanly into Wave 3:

1. **First live v2.0 `arf-pipeline` execution (Wave 2 close-out):** Trigger `arf-pipeline` (gen `34`) on Cloud Run and inspect `gs://arf-data-ai-rf/arf.db` to confirm `_ADDED_COLUMNS` migration runs cleanly in production, US/HK/ADR solvency fields populate as expected, and `S-Flag` triggers calibrate sensibly (no false-positive floods or unexpected all-`NULL` columns).
2. **Manual `off_balance_sheet_stress` curation & generator parity:** Tag SPV/RVG-exposed names (e.g., neoclouds with material off-balance-sheet guarantees) with `off_balance_sheet_stress: true` in [config/universe.yaml](../config/universe.yaml), and update [scripts/build_pool_universe.py](../scripts/build_pool_universe.py) so regenerating the YAML preserves or emits that field instead of silently dropping it.
3. **Standalone DB migration guard (`arf/agent/tools.py`):** `_connect_db` only calls `init_db` when `snapshots` is missing. If a standalone script opens a pre-PR#31 DB directly via `get_stock_quant_profile` without running `init_db` first, it would hit a missing-column error on `solvency_stress_flag`. Guard or document clearly.
4. **Deduplicate `income_stmt` fetches (`arf/fetchers/us.py`) — Done (PR #34):** `fetch_income_stmt` now fetches once per ticker and passes the frame into solvency and EV/Sales percentile extraction.

---

## 5. Execution Guardrails & Milestones

### Working Discipline

- **One PR per wave:** Keep each PR scoped to a single architectural boundary — small diffs, easy review, safe rollback.
- **Token-paced execution:** Avoid broad repo scans and unnecessary parallel fan-out; read targeted file slices before editing.
- **Release gate on every PR:** `ruff check` clean + full affected `pytest` suite green (including `pd.NA` / nullable Pandas 3.x checks) before merging to `main` and deploying via Cloud Build.
- **Cloud Build target:** Always deploy to project `ai-rf-497701`, region `asia-east1`, service `arf-webapp`, job `arf-pipeline` (and verify `/_stcore/health` returns `HTTP 200` on `stock.thekingfilter.com`). Note: refresh the default global `gcloud` login (`invalid_grant` observed on 2026-12-23) when convenient; repo-local `.gcloud-config` remains functional.

### Q1 2027 Milestone Timeline

| Date | Milestone | Exit Criterion |
| :--- | :--- | :--- |
| **2026-12-23** | PR #31 merged & ARF v2.0 deployed | `main` at `856b8f4`; `arf-webapp-00065-pdc` & `arf-pipeline` gen `34` live |
| **2026-12-24** | Wave 3, hardening, Wave 4 & empirical loop merged | PRs #32–#37 merged (`5e72e84`); 464 tests green; Ruff clean |
| **2026-12-25** | Review patches & ARF 2.0 Product Vision | USD-normalized memo FCF, `--strict-pit` replay, preset-aware 18m CIO Desk DAG; see [ARF 2.0 Product Vision](./ARF_2.0_PRODUCT_VISION.md) |
| **2026-12-25** | Christmas Day Intelligence Desk sprint | Added `wrapper_red_flag_audit.yaml`, `arf/diligence.py`, `webapp/views/11_intelligence_desk.py`, Dual Value Chain shock simulator, and zero-dep `arf-mcp` ([MCP docs](./MCP_SERVER.md)) |
| **2026-12-25** | Briefing, Diligence Ledger & Lead-Lag Suite | Added printable EN/ZH Flagship Memo HTML (`arf/memo_render.py`), append-only `diligence_assessments` ledger (`arf/db.py`), `arf-alerts` weekly delta engine (`arf/alerts.py`), MCP Tools #7–#8 (`get_diligence_assessments`, `get_weekly_delta`), S-Flag dual-track Bubble Thermometer (`webapp/views/03_bubble_thermometer.py`), and 4-tab Intelligence Desk with Archive & Lead-Lag Studio |
| **2026-12-28** | First live v2.0 weekly snapshot verified | `gs://arf-data-ai-rf/arf.db` audited for solvency coverage & `S-Flag` sanity |
| **2027-01-12** | Wave 3 shipped (`networkx` value chain) | ADR-001 Debt D1 closed; DAG & shock tests green |
| **2027-01-24** | Wave 4 shipped (`config/skills/` + data pack) | Templates validated; Flagship Memo exporter reproducible from DuckDB |
| **2027-02-28** | ARF v2.0 weekly stability gate | Consecutive clean weekly Cloud Run runs covering +32 watch tickers & `S-Flag` |
| **2027-03-31** | Q1 2027 Flagship Memo published | *Solvency & Vertical S-Curves* released from Wave 4 data pack |

### Explicitly Deferred to Q3 2027

- Read-only MCP server exposing ARF snapshots & causal graph queries
- Paper-trading ledger / simulated live portfolio tracking
- Automated domestic A-share balance-sheet solvency source (beyond Baostock free tier)

