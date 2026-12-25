# ARF 2.0 Read-Only MCP Server (`arf-mcp`)

Inspired by the distribution lesson from **IDC Quanta** (see [ARF 2.0 Product Vision](./ARF_2.0_PRODUCT_VISION.md)), `arf-mcp` exposes ARF 2.0's deterministic valuation, solvency (`S-Flag`), causal shock DAG, memo data pack, point-in-time replay audit, and diligence scorecards directly inside **Claude Desktop, Claude Code, Microsoft Copilot, or Antigravity** over stdio.

## Security & Architecture

- **Zero new dependencies:** built purely on Python stdlib + existing repo deps (`pydantic`, `duckdb`, `pandas`, `yaml`, `networkx`).
- **Strictly read-only:** connects to DuckDB with `read_only=True`; never writes, migrates, or mutates snapshot history.
- **ADR-001 schema validation:** every tool input uses Pydantic v2 `ConfigDict(extra="forbid")`.
- **Deterministic outputs:** all numbers, flags, and shock propagations are computed in Python/SQL outside any LLM.

## Tool Catalog (8 Read-Only Tools)

| Tool | Purpose | Key Inputs |
| :--- | :--- | :--- |
| `get_arf_snapshot` | Query snapshot rows with `ARF`, `E/V`, decile, `Froth`, `S-Flag`, ratios & theme tags | `ticker`, `leg`, `cohort`, `theme`, `as_of_date`, `limit` |
| `screen_solvency_and_froth` | List flagged `Froth` and 2-of-3 `S-Flag` names with trigger metrics | `leg`, `as_of_date`, `include_froth`, `include_solvency` |
| `simulate_causal_shock` | Multi-hop lagged shock propagation on the `networkx` 3-pole DAG | `source`, `magnitude`, `horizon_months`, `direction` |
| `get_memo_pack_summary` | Q1 Flagship Memo tables (3-pole, Froth/S-Flag matrix, themes, USD-normalized S-curves) | `as_of_date` |
| `get_replay_audit` | Point-in-time factor stability & forward realized-return IC audit | `as_of_date`, `horizons_days`, `min_common_tickers`, `core_only`, `strict_point_in_time` |
| `list_diligence_scorecards` | Validated 10-point scorecards (`wrapper_red_flag_audit`, `ai_biopharma_wetlab_diligence`) | *(none)* |
| `get_diligence_assessments` | Query the append-only diligence assessment archive with parsed vetoes, scores & context | `scorecard_id`, `ticker`, `verdict`, `limit` |
| `get_weekly_delta` | Compute deterministic week-over-week `S-Flag`/Froth transitions, score movers & leg deltas | `as_of_date`, `previous_as_of_date`, `min_arf_move`, `min_decile_move` |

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
        "/path/to/ARF/config/skills"
      ]
    }
  }
}
```

Or run the installed console script directly:

```bash
arf-mcp --db data/arf.db
```

> **Note:** For external Layer 2 commercial memberships, wrap `arf-mcp` behind authenticated HTTP/SSE transport + per-seat API keys and swap ingestion to a commercial redistribution data license once the ≥5 founding-seat validation gate is cleared.

