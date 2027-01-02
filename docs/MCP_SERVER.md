# ARF 2.0 Read-Only MCP Server (`arf-mcp`)

Inspired by the distribution lesson from **IDC Quanta** (see [ARF 2.0 Product Vision](./ARF_2.0_PRODUCT_VISION.md)) and hardened under **ADR-003 Decision 2 (AX-5 Agent Experience Design)**, `arf-mcp` exposes ARF 2.0's deterministic valuation snapshots, solvency (`S-Flag`) screens, causal shock DAG, memo data pack, point-in-time replay audit, diligence scorecards, operational CIO portfolio ledgers, and autonomous CIO decision packets directly inside **Claude Desktop, Claude Code, Microsoft Copilot, or Antigravity** over stdio.

## Security, Stateless Annotations & AX-5 Guarantees

- **Zero new dependencies:** built purely on Python stdlib + existing repo deps (`pydantic`, `duckdb`, `pandas`, `numpy`, `yaml`, `networkx`).
- **Strictly read-only (100% mutation-free):** connects to DuckDB with `read_only=True`; never calls `init_db()`, never seeds supply-chain tables, never persists on-demand forecasts, and never mutates `config/cio_book.yaml` or snapshot history. All state-mutating CIO and diligence actions live exclusively behind CLI `WriteGate` (`plan -> apply`) workflows.
- **MCP `2026-07-28` Stateless Tool Annotations:** every tool in `tools/list` publishes explicit safety hints:
  ```json
  {
    "title": "Human-Readable Tool Title",
    "readOnlyHint": true,
    "destructiveHint": false,
    "idempotentHint": true,
    "openWorldHint": false
  }
  ```
- **AX-5 Law #2 — Flat, Strict Schemas (`<= 8` parameters):** every tool input uses flat scalar/enum fields with Pydantic v2 `ConfigDict(extra="forbid")` and closed `Literal[...]` enums (`leg`, `cohort`, `verdict`, `direction`, `detail`, `ValueChainNode`); `portfolio_id` is validated dynamically against `config/cio_book.yaml`.
- **AX-5 Law #3 — Physical AX/UX Separation:** agent calls receive structured RFC 8259 JSON payloads without presentation bloat (`get_cio_decision_packet` omits `markdown_brief` by default in `detail="summary"`).
- **AX-5 Law #4 — Directive Error & Empty-Result Hints:** schema violations return offending field diagnostics alongside valid parameter names and allowed enum choices; empty queries (`count == 0`) include recovery `"hint"` metadata (latest available `as_of_date`, valid universe theme slugs, or valid diligence scorecard IDs).
- **AX-5 Law #5 — Response Budget Control (`detail` Tiers):** high-volume tools support `detail: "summary" | "full"` to cut context-window token usage by ~55–75%.

## Tool Catalog (10 Read-Only Tools)

| # | Tool | Purpose | Key Inputs (`<= 8` flat params) | Default `detail` |
| :-: | :--- | :--- | :--- | :---: |
| 1 | `get_arf_snapshot` | Query snapshot rows with `ARF`, `E/V`, decile, `Froth`, `S-Flag`, ratios & theme tags | `ticker`, `leg`, `cohort`, `theme`, `as_of_date`, `limit`, `detail` | `"full"` |
| 2 | `screen_solvency_and_froth` | List flagged `Froth` and 2-of-3 `S-Flag` names across US/China with trigger metrics | `leg`, `as_of_date`, `include_froth`, `include_solvency` | — |
| 3 | `simulate_causal_shock` | Multi-hop lagged shock propagation on the `networkx` 3-pole 5-layer DAG | `source`, `magnitude`, `horizon_months`, `direction` | — |
| 4 | `get_memo_pack_summary` | Q1 Flagship Memo data pack (3-pole, Froth/S-Flag matrix, themes, USD-normalized S-curves) | `as_of_date`, `detail` | `"full"` |
| 5 | `get_replay_audit` | Point-in-time factor rank stability & forward realized-return Spearman IC audit | `as_of_date`, `horizons_days`, `min_common_tickers`, `core_only`, `strict_point_in_time` | — |
| 6 | `list_diligence_scorecards` | Validated 10-point scorecards (`wrapper_red_flag_audit`, `ai_biopharma_wetlab_diligence`) | *(none)* | — |
| 7 | `get_diligence_assessments` | Query the append-only diligence assessment archive with parsed vetoes, scores & context | `scorecard_id`, `ticker`, `verdict`, `limit` | — |
| 8 | `get_weekly_delta` | Compute deterministic week-over-week `S-Flag`/Froth transitions, score movers & leg deltas | `as_of_date`, `previous_as_of_date`, `min_arf_move`, `min_decile_move` | — |
| 9 | `get_operational_books` | Read-only operational CIO portfolio MTM (`cn_hk_100k`, `us_10k`), P&L & 5-Layer sleeve checks | `portfolio_id`, `as_of_date`, `detail` | `"summary"` |
| 10 | `get_cio_decision_packet` | Read-only 5-stage CIO Watchdog alerts & deterministic `G1–G4` proposal tickets | `as_of_date`, `max_proposals`, `detail` | `"summary"` |

### `detail` Tier Projections (`AX-5` Law #5)

- **`get_arf_snapshot`**:
  - `"summary"`: projects 14 high-signal columns (`ticker`, `name`, `leg`, `cohort`, `layer`, `arf`, `decile`, `e_score`, `v_score`, `froth_flag`, `solvency_stress_flag`, `roe`, `ps_ratio`, `themes`).
  - `"full"` *(default for backward compatibility)*: includes all 22 snapshot columns (`free_cash_flow`, `implied_growth`, `implied_growth_gap`, `net_debt_to_ebitda`, `interest_coverage`, `forward_pe`, FX rates, etc.) plus `themes`.
- **`get_memo_pack_summary`**:
  - `"summary"`: compact `totals`, per-pole headline medians/flag counts (`poles`), USD-normalized layer FCF map (`scurve_fcf_usd`), and `theme_median_arf`.
  - `"full"` *(default for backward compatibility)*: full `three_pole`, `froth_solvency`, `theme_cohorts`, `vertical_scurves`, and `value_chain` row tables.
- **`get_operational_books`**:
  - `"summary"` *(default)*: per-portfolio `summary` NAV/P&L metrics, 5-Layer `allocation` (`l1_l3_weight`, `l4_l5_weight`, `max_single_weight`, `policy_warnings`), `position_count`, and compact `top_holdings`.
  - `"full"`: adds complete `positions` ledger rows (including shares, cost basis, live prices, theses) and `trade_log` history.
- **`get_cio_decision_packet`**:
  - `"summary"` *(default)*: structured JSON (`as_of_date`, `regime_summary`, `watchdog_alerts`, compact `proposals` without per-ticket kill-condition arrays or Markdown prose).
  - `"full"`: includes full `kill_conditions` + `gate_details` on every `ProposalTicket` and the rendered institutional `markdown_brief`.

## Client Configuration (Stdio)

Replace `/path/to/ARF` with your local checkout path:

```json
{
  "mcpServers": {
    "arf-intelligence-desk": {
      "command": "/path/to/ARF/.venv/bin/python",
      "args": [
        "-m",
        "arf.mcp_server",
        "--db",
        "/path/to/ARF/data/arf.db",
        "--universe",
        "/path/to/ARF/config/universe.yaml",
        "--value-chain",
        "/path/to/ARF/config/value_chain.yaml",
        "--skills",
        "/path/to/ARF/config/skills",
        "--cio-book",
        "/path/to/ARF/config/cio_book.yaml"
      ]
    }
  }
}
```

Or run the installed console script directly:

```bash
arf-mcp --db data/arf.db --cio-book config/cio_book.yaml
```

> **Note:** For external Layer 2 commercial memberships, wrap `arf-mcp` behind authenticated stateless HTTP transport + per-seat API keys and swap ingestion to a commercial redistribution data license once the ≥5 founding-seat validation gate is cleared.
