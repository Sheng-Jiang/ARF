# ARF Documentation Directory (`docs/`)

This directory contains product specifications, architecture decisions, engineering
reviews, operational plans, and research briefings. These documents have different
levels of authority; runtime code and tests are the final source of truth.

## Document status legend

- **Current engineering authority** — use this to understand or change the current system.
- **Current plan / proposal** — describes intended work, not guaranteed implementation.
- **Historical / superseded** — retained for provenance and must not override newer records.
- **Research briefing** — analysis or publication material, not a runtime specification.

## Reverse-chronological reading guide

Start here if you are catching up on the repository:

1. [ARF 2.0 Product Vision & Commercial Positioning](./ARF_2.0_PRODUCT_VISION.md) — target customer, competitive moat, and 4-layer intelligence-desk business model (supersedes v1.0 whitepaper positioning).
2. [Architecture Review (2026-10-21)](./REVIEW_2026-10-21.md) — code-review findings and remaining governance risks.
3. [ARF / AI-CIO Master Development Plan](./ARF_AI_CIO_DEVELOPMENT_PLAN.md) — roadmap and phase status.
4. [ADR-0002: Native Fund Kernel Carve-Out](./ADR_0002_NATIVE_FUND_KERNEL_CARVEOUT.md) — current fund/backtest architecture.
5. [AI-CIO Value Chain Financial Modeling](./AI_CIO_CONNECTING_THE_DOTS_FINANCIAL_MODELING.md) — current modeling intent.
6. [ARF PRD](./ARF_PRD.md) — original POC specification and baseline methodology.
7. [Architecture Review (2026-09-13)](./REVIEW_2026-09-13.md) — historical recommendations and known model limitations.

## Architecture Decision Records

| Document | Status | Scope |
| :--- | :--- | :--- |
| [ADR-0002: Native Fund Kernel Carve-Out](./ADR_0002_NATIVE_FUND_KERNEL_CARVEOUT.md) | **Accepted; current authority** | Native `arf.fund` kernel, removal of the Git-pinned `aihf` dependency |
| [ADR-0001: Hybrid-Repo Single-Container Architecture](./ADR_0001_HYBRID_REPO_SINGLE_CONTAINER_INTEGRATION.md) | **Superseded by ADR-0002** | Historical Git-pinned `aihf` integration |
| [ADR-001: Code-First Ontology](./ADR-001-Next-Gen-Modeling-and-Lightweight-Ontology-for-Agents.md) | **Cross-repository engineering standard** | Deterministic modeling and lightweight agent ontology |

## Product and engineering plans

- [ARF 2.0 Product Vision & Commercial Positioning](./ARF_2.0_PRODUCT_VISION.md) —
  **current commercial positioning**: Productized Intelligence Desk (SemiAnalysis +
  Citrini playbook localized to APAC cross-border AI), ICP hierarchy, competitive
  landscape, 4-layer monetization pyramid, and 90-day validation gates.
- [ARF 2.0 New Year Sprint Plan](./ARF%202.0%20new%20year%20sprint.md) — paced 4-wave
  execution plan (Waves 1A–4 & empirical loop merged; Christmas Day sprint adds
  Intelligence Desk UI, 48-hr wrapper audit, shock simulator & `arf-mcp`).
- [ARF 2.0 Read-Only MCP Server](./MCP_SERVER.md) — zero-dependency stdio MCP
  endpoint exposing 6 deterministic read-only ARF 2.0 tools to Claude / Copilot.
- [ARF / AI-CIO Master Development Plan](./ARF_AI_CIO_DEVELOPMENT_PLAN.md) — active roadmap:
  Phase 1 is complete, Phase 2 is implemented with remaining governance hardening,
  and Phases 3–4 remain future work.
- [ARF Digital Investment Analyst Vision](./ARF_DIGITAL_INVESTMENT_ANALYST_VISION.md) /
  [Chinese version](./ARF_DIGITAL_INVESTMENT_ANALYST_VISION_ZH.md) — product vision,
  lifecycle, IDR design, and multi-agent architecture.
- [AI-CIO Value Chain Financial Modeling](./AI_CIO_CONNECTING_THE_DOTS_FINANCIAL_MODELING.md) /
  [Chinese PDF](./AI_CIO_CONNECTING_THE_DOTS_FINANCIAL_MODELING_ZH.pdf) — value-chain
  transmission, Leontief propagation, forecast modeling, and verification approaches.
- [ARF PRD](./ARF_PRD.md) — historical POC v1 specification. Treat later ADRs and code
  reviews as changes to the baseline rather than extending this document silently.
- [ARF Investor Whitepaper](./ARF_Investor_Whitepaper.md) — historical v1.0 SaaS-terminal
  concept (positioning superseded by [ARF 2.0 Product Vision](./ARF_2.0_PRODUCT_VISION.md)).
- [ARF China Data Plan](./ARF_CHINA_DATA_PLAN.md) — Lighthouse proxy and domestic batch
  ingestion architecture.

## Engineering reviews

- [Architecture Review (2026-10-21)](./REVIEW_2026-10-21.md) — latest code review.
  Several correctness fixes are recorded as completed; the remaining open findings
  should be treated as unresolved implementation risks.
- [Architecture Review (2026-09-13)](./REVIEW_2026-09-13.md) — historical system audit.
  Its immutability, coverage, quality-bias, and forecast-grading recommendations
  remain useful; compare each recommendation with current code before acting.

## Research and publication briefs

- [The Closed-Loop AI Eco-Mesh](./AI%20Eco-Mesh%20Financial%20Architecture.md) —
  bilingual 2026–2030 eco-mesh and solvency analysis.
- [China AI Chip Shortage Assessment](./China%20AI%20Chip%20Shortage%20Assessment.md) —
  end-of-2026 quantitative China-chip assessment.
- [Eco-Mesh WeChat Publication Kit](./wechat/) — publishable Chinese adaptation and
  source figures.
- [China Chip Crisis WeChat Kit](./wechat/china-ai-chip-crisis-wechat.md) —
  Chinese publication source and preview HTML.

## Future proposals

- [Google Finance vs. WSJ/NYT Market Intelligence](./PROPOSAL_GOOGLE_FINANCE_INTEGRATION.md) —
  proposed future integration, not an implemented news or scoring dependency.
