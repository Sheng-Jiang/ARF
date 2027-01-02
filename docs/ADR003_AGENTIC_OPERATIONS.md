# ADR-003 Agentic Operations Reference (`ARF 2.0` Zero-GUI Manual)

* **Status:** Accepted · `ADR-003 v1.0` Implementation Guide
* **Date:** `2027-01-02`
* **Companion Standards:** [ADR-001](./ADR-001-Next-Gen-Modeling-and-Lightweight-Ontology-for-Agents.md) (Deterministic Ontology), [ADR-0002](./ADR_0002_NATIVE_FUND_KERNEL_CARVEOUT.md) (`arf.fund` Kernel), [ARF Investment Philosophy](./ARF_INVESTMENT_PHILOSOPHY.md)
* **Operational Scope:** Dual-track portfolios (`cn_hk_100k` ¥100K China A+HK & `us_10k` $10K US), Intelligence Desk scorecards, and Flagship Research publishing

---

## 1. Architectural Principle — Headless Decapitation & Physical `AX` / `UX` Split

`ADR-003 v1.0` severs reverse coupling from `arf/` into `webapp/` (`0` AST imports from `webapp` anywhere inside `arf/`). All scoring, portfolio accounting, 5-layer concentration checks (`arf/cio_book.py:evaluate_portfolio_policy`), Gemini synthesis (`arf/gemini.py`), Backtrader execution (`arf/backtest_runner.py`), and exception packet emission (`arf/packets.py`) live inside the headless `arf/` kernel.

Every workflow physically separates:
- **Agent Experience (`AX`):** Compact, token-budgeted JSON (`--format json`, `detail="summary"`, `<1.2K`-token `latest_brief.json`, Pydantic `ConfigDict(extra="forbid")`).
- **User Experience (`UX`):** Diff Markdown (`.plan.md`, `.dd.md`, `latest_brief.md`), print/WeChat HTML (`arf-memo`), and the read-only visual cockpit (`stock.thekingfilter.com`).

---

## 2. The 5 Zero-GUI Interaction Forms Mapped onto `ARF 2.0`

| Form | Pattern | `ARF 2.0` Runtime Artifact / Entrypoint | Operator Cadence & Purpose |
| :--- | :--- | :--- | :--- |
| **Form 1** | **Autonomous Exception Packet** (Push-by-exception) | `arf/packets.py` → `gs://arf-data-ai-rf/packets/latest_brief.{json,md}` + `skills/cio-morning-brief/SKILL.md` | **Daily 30s check:** `ALL_CLEAR` vs `[DECISION REQUIRED]` Watchdog / `S-Flag` / `Froth` breaches after `daily-mtm` & `weekly` batch runs. |
| **Form 2** | **Conversational Read & Causal Triage** (Stateless pull) | `arf-mcp` (Tools #1–10), `arf-cio --format json`, `arf-alerts` | **Ad-hoc inquiry:** Cross-Pacific lead-lag shocks, `S-Flag` screens, replay IC audits, and live MTM attribution in IDE/Desktop chat. |
| **Form 3** | **Staged Deterministic Diff & Human Gate** (`plan` → `apply`) | `arf-book plan\|apply`, `arf-diligence plan\|apply` + `monday-ic-rotation` & `vertical-diligence` skills | **Monday IC & 48h DD:** Zero-LLM accounting/scoring staged to `data/proposals/*.{plan,dd}.{json,md}`; mutated only on human sign-off. |
| **Form 4** | **Artifact-Native Forensic Publishing** (`BidAgent` Gate) | `arf-memo` + `scripts/verify_memo_numbers.py` + `skills/flagship-publishing/SKILL.md` | **Quarterly / WeChat releases:** Export ground-truth CSV/JSON/HTML packs and block hallucinated `ARF`/`Decile`/`ROE`/`P/S` citations (`exit 1`). |
| **Form 5** | **Lego Glass-Box Inspection** (Read-only UI observer) | `stock.thekingfilter.com` (`arf-webapp` reading GCS `arf.db` & `config/cio_book.yaml`) | **Visual exploration:** Interactive ECharts, Bubble Thermometer, and Causal DAG views — zero exclusive domain logic, zero redeploy on book rotation. |

---

## 3. Hybrid Surface Topology (`ADR-003` Decision 2)

```
┌────────────────────────────────────────────────────────────────────────────┐
│                        HEADLESS KERNEL (`arf/` + `arf.db`)                 │
│  scoring · cio_book · diligence · alerts · memo · value_chain · packets    │
└───────────────┬──────────────────────────────┬─────────────────────────────┘
                │                              │
   ┌────────────▼────────────┐    ┌────────────▼────────────┐    ┌───────────▼───────────┐
   │ 1. Local Operator Agent │    │ 2. Remote Analyst MCP   │    │ 3. Visual Glass Box   │
   │ CLI + Lazy `SKILL.md`   │    │ Stateless `arf-mcp`     │    │ `stock.thekingfilter` │
   │ (`arf-book`, `arf-cio`, │    │ 10 Read-Only AX-5 Tools │    │ Streamlit over GCS    │
   │  `arf-diligence`)       │    │ (`readOnlyHint: true`)  │    │ (`no-store` YAML/DB)  │
   │ Read + Gated Write      │    │ Strictly Read-Only      │    │ Visual Observer Only  │
   └─────────────────────────┘    └─────────────────────────┘    └───────────────────────┘
```

### Surface A — Local CLI + Lazy-Loaded Repo Skills (`skills/*/SKILL.md`)
- Each operational playbook is a `<110`-line cheat-sheet lazy-loaded only when its task triggers, avoiding permanent system-prompt bloat.
- Owns **all state-changing workflows** (`arf-book`, `arf-diligence`, `git commit`, GCS publication) behind the 5-Stage `WriteGate`.

### Surface B — Stateless Read-Only `arf-mcp` (`AX-5` Contract, Tools #1–10)
Every tool carries MCP `2026-07-28` annotations (`readOnlyHint=True`, `destructiveHint=False`, `idempotentHint=True`, `openWorldHint=False`), flat schemas (`<= 8` parameters, `extra="forbid"`), directive recovery hints, and `detail="summary"|"full"` token budgeting:
1. `get_arf_snapshot` — Point-in-time `ARF`, `E/V`, `decile`, `Froth`, `S-Flag`, ratios, and theme tags (`detail` cuts payload ~55–70%).
2. `screen_solvency_and_froth` — Active `D1` Froth and 2-of-3 `S-Flag` solvency triggers.
3. `simulate_causal_shock` — Multi-hop lagged shock propagation across the 15-node US/China/EU 5-layer DAG.
4. `get_memo_pack_summary` — 3-pole medians, `Froth` × `S-Flag` matrix, themes, and USD-normalized S-curves.
5. `get_replay_audit` — Strict point-in-time factor stability and forward realized-return IC audit.
6. `list_diligence_scorecards` — Validated 10-criterion rubrics (`wrapper_red_flag_audit`, `ai_biopharma_wetlab_diligence`).
7. `get_diligence_assessments` — Append-only archived diligence verdicts, critical vetoes, and quant context.
8. `get_weekly_delta` — Deterministic week-over-week flag transitions, score movers, and leg deltas.
9. `get_operational_books` — Live MTM valuation, P&L, and 5-layer/sub-factor policy audit for `cn_hk_100k` and `us_10k`.
10. `get_cio_decision_packet` — Structured Watchdog alerts and `G1–G4` candidate proposals (zero DB writes on read-only connections).

### Surface C — Visual Lego Glass Box (`stock.thekingfilter.com`)
- Consumes `gs://arf-data-ai-rf/arf.db` and `gs://arf-data-ai-rf/config/cio_book.yaml` (`cache-control: no-store`).
- Publishing via `arf-book apply ... --publish-gcs` or `scripts/publish_cio_book.py` updates the live cockpit on next load without a Cloud Build or container restart.

---

## 4. The 5-Stage `WriteGate` Protocol (`plan` → `apply`)

No LLM or MCP tool ever mutates `config/cio_book.yaml` or `data/arf.db` directly:

1. **Stage 1 — State & Concurrency Pinning:** `plan` records `as_of_date` and SHA-256 optimistic lock (`base_book_sha256` of `config/cio_book.yaml` or assessment digest).
2. **Stage 2 — Deterministic Domain Math:** Python executes `SELL`-before-`BUY` cash funding, cross-currency FX cost basis (`0700.HK` HKD inside CNY book), ledger conservation (`cost_invested + cash_reserve == initial_capital + realized_pnl`), or 10-criterion floored weighted scoring.
3. **Stage 3 — Hard Veto & Policy Scan:** Evaluates `G1–G4` (`Froth`, `S-Flag`, implied growth `g*`), 5-layer bounds (`60–75%` L1–L3), `<= 30%` sub-factor cluster cap, or `weight >= 12%` & `score <= 3.0` critical diligence vetoes.
4. **Stage 4 — Dual Staging Artifacts (Zero Live Mutation):** Writes `data/proposals/<slug>.plan.{json,md}` or `<slug>.dd.{json,md}`.
5. **Stage 5 — Human Sign-Off & Atomic `apply`:** After explicit human CIO approval, `apply` verifies `base_book_sha256` (failing closed on drift), blocks unoverridden hard vetoes (`exit 2`), validates Pydantic round-trip integrity, writes atomically, and syncs GCS (`--publish-gcs` / `--upload-gcs`).

---

## 5. Lethal Trifecta Containment & Forensic Integrity (`ADR-003` Decisions 3, 5, 6, 7)

To prevent the **Lethal Trifecta** (*Untrusted External Input × Private DB/Book Access × Autonomous Mutation/Exfiltration*):

- **DuckDB Sandbox (`arf/agent/tools.py`):** `query_quant_database` enforces single-statement read-only SQL (`read_only=True`, `SET enable_external_access = false`) and blocks DDL/DML plus external file/network readers (`COPY`, `ATTACH`, `INSTALL`, `LOAD`, `PRAGMA`, `SET`, `READ_CSV*`, `READ_PARQUET*`, `READ_JSON*`, `GLOB`, `HTTPFS`).
- **Open-Web Isolation (`arf/agent/radar.py`, `arf/agent/thesis.py`):** Functions grounded on untrusted `GoogleSearch()` default to `stage_to_db=False` (`status="staged_draft"`) and `persist=False` so prompt-injected web content cannot silently write into `arf.db`.
- **HTML Injection Containment (`arf/oneclick.py`):** Search-grounded Markdown synthesis is sanitized with raw HTML disabled (`html=False`) and `javascript:` links neutralized — never rendered via raw Jinja `|safe`.
- **Forensic Publishing Gate (`scripts/verify_memo_numbers.py`):** Scans every prose sentence and Markdown table row mentioning a universe ticker and blocks publication (`exit 1`) if cited `ARF` (`±0.6`), `Decile` (exact), `ROE` (`±2.0` pp), or `P/S` (`±1.5x`) diverges from `arf.db`.

---

## 6. Operator Playbook Quick Reference

| Workflow | Lazy-Loaded Skill | Primary Headless Commands | Mutation / Release Gate |
| :--- | :--- | :--- | :--- |
| **Daily 30s Check** | `skills/cio-morning-brief/SKILL.md` | `gcloud storage cat gs://arf-data-ai-rf/packets/latest_brief.json` | Read-only (escalate only on breach) |
| **Monday IC Rotation** | `skills/monday-ic-rotation/SKILL.md` | `arf-cio --format json` → `arf-book plan` → `arf-book apply --publish-gcs` | Human CIO sign-off + 3 Hard Vetoes + SHA-256 lock |
| **48h Vertical DD** | `skills/vertical-diligence/SKILL.md` | `arf-diligence list` → `arf-diligence plan` → `arf-diligence apply --upload-gcs` | Human review of `.dd.md` + `weight>=12%, score<=3` veto check |
| **Flagship / WeChat** | `skills/flagship-publishing/SKILL.md` | `arf-memo` → `arf-alerts` → `python scripts/verify_memo_numbers.py` | Exit code `0` forensic verification against `arf.db` |

---

## 7. Headless Command Recipes & Verification Invariants

### Daily Exception Packet (`Form 1`)
```bash
gcloud storage cat gs://arf-data-ai-rf/packets/latest_brief.json
```
Key fields: `as_of_date`, `status` (`ALL_CLEAR` | `ATTENTION_REQUIRED` | `CRITICAL_BREACH`), `decision_required`, `portfolios` (`cn_hk_100k`, `us_10k`), `watchdog_alerts`, and `flag_transitions`.

### Monday IC Staged Rotation (`Form 3` — `arf-book`)
```bash
python scripts/sync_cloud_data.py --source all --target data/arf.db
arf-cio --db data/arf.db --book config/cio_book.yaml --format json
arf-book plan \
  --portfolio cn_hk_100k \
  --trade SELL:300308.SZ:10 \
  --trade BUY:688825.SH:100@36.44 \
  --as-of 2027-01-04 \
  --rationale "Two-Key upgrade: trim optical cluster, add L2 DRAM chokepoint" \
  --out data/proposals/2027-01-04-cnhk.plan.json
# Review data/proposals/2027-01-04-cnhk.plan.md with human CIO, then:
arf-book apply data/proposals/2027-01-04-cnhk.plan.json --publish-gcs
```

### 10-Criterion Vertical Diligence (`Form 3` — `arf-diligence`)
```bash
arf-diligence list --skills config/skills --format json
arf-diligence plan \
  --scorecard wrapper_red_flag_audit \
  --target "Example Corp" --ticker PLTR \
  --scores '@data/proposals/pltr_scores.json' \
  --notes '@data/proposals/pltr_notes.json' \
  --summary "Layer 5 moat and guardrail audit" \
  --out data/proposals/pltr.dd.json
# Review data/proposals/pltr.dd.md with human analyst, then:
arf-diligence apply data/proposals/pltr.dd.json --db data/arf.db --upload-gcs
```

### Forensic Research Publishing (`Form 4`)
```bash
arf-memo --db data/arf.db --output reports/memo --lang en
python scripts/verify_memo_numbers.py --draft reports/memo/q1_2027_draft.md --db data/arf.db
```

