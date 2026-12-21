# ADR-0002: Native Fund Kernel Carve-Out (`arf.fund`)

* **Status:** Accepted
* **Date:** 2026-12-21
* **Deciders:** Sheng Jiang (Lead), Antigravity AI
* **Supersedes:** [ADR-0001](file:///Users/sheng/Developer/ARF/docs/ADR_0001_HYBRID_REPO_SINGLE_CONTAINER_INTEGRATION.md)
* **Context:** Carve-out of the deterministic fund/backtest/scorecard kernel from `ai-hedge-fund` into native `arf.fund`

---

## 1. Context and Problem Statement

Under [ADR-0001](file:///Users/sheng/Developer/ARF/docs/ADR_0001_HYBRID_REPO_SINGLE_CONTAINER_INTEGRATION.md), `ARF` installed the entire `ai-hedge-fund` (`aihf`) fork from a GitHub release tag inside `[project.optional-dependencies].webapp`. In practice, that coupling cost far more than it delivered:

* **Tiny used surface:** `ARF` consumed only ~2,457 of `ai-hedge-fund`'s ~12,350 non-test LOC, plus ~426 LOC of `ARF`-owned signal code (`arf` / `arf_forecast`).
* **Heavy transitive bloat:** Installing `aihf` dragged in 5 LangChain provider SDKs, Textual (TUI), Matplotlib, and LLM plumbing that the CIO cockpit never imports.
* **Dependency & ABI lock-in:** `ai-hedge-fund` pinned `numpy < 2.0`, forcing `ARF` to hold `"pyarrow>=14.0,<19"` in `pyproject.toml` to avoid Linux import failures.
* **Build friction:** The production `Dockerfile` had to install `git` and clone GitHub during Cloud Build just to resolve `aihf`.
* **Two-repo release churn:** Every change to `arf-mandate.yaml` or `ARFForecastModel` required keeping two copies in sync, cutting a new annotated tag in `Sheng-Jiang/ai-hedge-fund`, and bumping the tag in `ARF/pyproject.toml` (e.g. `arf-prod-2026-10-23` -> `arf-prod-2026-10-30`).

Meanwhile, the next phase of `ARF` (`v2.0`) needs direct ownership of the mandate, backtest, and scoring primitives to build the `S-Flag`, a DuckDB-backed paper/approval ledger, and a read-only MCP interface.

---

## 2. Decision

Carve the minimal deterministic portfolio/simulation kernel directly into `arf.fund` inside this repository and remove the `aihf` dependency entirely.

* **`arf/fund/`** owns the public contract (`Fund`, `FundSpec`, `load_spec`, `backtest_fund`, `FundBacktestResult`, `Scorecard`, `score`, `Price`, `PriceSnapshot`, `PriceClient`, `ALPHA_MODEL_REGISTRY`, `ARFModel`, `ARFForecastModel`, risk limits, blending, and normalization helpers).
* **`PreloadedDataClient`** in [arf/cio.py](file:///Users/sheng/Developer/ARF/arf/cio.py) implements only the minimal `PriceClient` protocol (`get_prices`, `get_snapshot`), dropping the 7 unused fundamental/news/insider/earnings stubs.
* **`config/arf-mandate.yaml`** becomes the single authoritative mandate file inside `ARF`.
* **Packaging & container:** Add `"pydantic>=2.7"` to core dependencies, remove `aihf`, relax `"pyarrow>=14.0"`, and drop `git` from [Dockerfile](file:///Users/sheng/Developer/ARF/Dockerfile).
* **Licensing & attribution:** Preserve the upstream MIT license and copyright notice in `arf/fund/LICENSE_MIT.txt`.
* **Upstream repository status:** `Sheng-Jiang/ai-hedge-fund` becomes a separate, frozen Tier-4 reference repository with no runtime or build-time tie to `ARF`.

---

## 3. Consequences

### Positive Consequences
* **Self-contained builds:** Zero build-time GitHub clones, no `git` binary in the runtime image, and deterministic single-repo versioning.
* **Leaner dependency graph:** Drops 5 LangChain SDKs, Textual, Matplotlib, and the `pyarrow<19` / NumPy 1.x ceiling.
* **Tighter interface:** `PriceClient` replaces a broad `DataClient` interface and removes 7 dead stub methods from `arf/cio.py`.
* **Single source of truth:** `config/arf-mandate.yaml` and `ARFModel`/`ARFForecastModel` evolve directly in `ARF` without cross-repo tag churn.
* **Unblocks `ARF` v2.0:** Direct kernel ownership enables `S-Flag` integration, a persistent DuckDB paper/approval ledger, and a read-only MCP server.

### Trade-offs & Mitigations
* **No automatic upstream sync:** Fixes in `ai-hedge-fund` will not flow in automatically. Acceptable because `ai-hedge-fund` is frozen as a Tier-4 repo and the carved-out kernel is small, deterministic, and unit-tested directly inside `ARF`.
