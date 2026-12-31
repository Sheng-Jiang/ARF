# ARF Operational Analyst Desktop & IAM Specification (`v1.0`)

> **Status:** Draft Specification for Review (`2026-12-31`)  
> **Scope:** UI/UX restructuring, role-based OIDC IAM (Google OAuth + Microsoft Entra ID), simulation isolation, and Anthropic *AI Investment Firm* workflow controls — **zero new analytical engines**.  
> **References:**  
> - Approved Proposal (`arf_operational_desktop_proposal.md`)  
> - Anthropic, *The AI Investment Firm: How leading firms are rebuilding around AI* (`docs/The AI Investment firm.pdf`)  
> - Track A Playbook (`Track1_Investor_Advisor_Playbook_AddOn.md`, `v1.2`)  
> - Investment Charter ([ARF_INVESTMENT_PHILOSOPHY.md](./ARF_INVESTMENT_PHILOSOPHY.md))

---

## 1. Objectives & Non-Goals

### 1.1 Objectives
1. **Replace demo navigation with an analyst's operating workflow:** Re-organize the 10 existing Streamlit views (`6,531` LOC across `webapp/views/`) around *daily/weekly/monthly cadence* and *institutional seats* (`Today`, `Books`, `Research`, `Risk & Regime`, `Decisions & Publishing`, `Lab`, `Operations`).
2. **Add first-class OIDC IAM (Google OAuth + Microsoft Entra ID):** Authenticate users inside the same Streamlit app (`stock.thekingfilter.com`) using native Streamlit OIDC (`streamlit[auth]` / `Authlib`), mapping authenticated identities to deterministic roles (`guest`, `viewer`, `operator`).
3. **Fence off simulations, live ledgers, and operator controls behind IAM:** Move all backtests and synthetic replays (`$100K L/S` mandate replay, Point-in-Time audit, Lead-Lag study, Backtrader backtest) into **`Lab (Simulation)` behind IAM**, and restrict **Decisions (`Monday IC`)**, **Operations**, and paid API/job triggers to **`operator`**.
4. **Make *The AI Investment Firm* Ch. 5 controls visible:** Clearly distinguish deterministic code outputs (`[Computed]`) from LLM-generated prose (`[Draft · Review Required]`), display point-in-time provenance (`as_of`, snapshot revision, GCS book generation) on every screen, and surface the human sign-off chain.
5. **Preserve English-first (`en`) default & deep-link compatibility:** Keep `en` as the default language with `?lang=zh` deep-linking and sidebar toggle intact, and preserve existing `url_path` slugs.

### 1.2 Explicit Non-Goals
- **No changes to `arf/` scoring, forecasting, fund kernel, or DuckDB schemas** (`arf/scoring.py`, `arf/forecast.py`, `arf/fund/*`, `arf/cio_book.py`, `arf/db.py` remain untouched).
- **No new external data connectors** (no Excel add-in, CRM connector, or overnight earnings parser in this spec).
- **No separate auth proxy container** (no extra OAuth2-Proxy VM or Load Balancer rewrite required).

---

## 2. IAM & Access Control Specification (Google OAuth + Microsoft Entra ID)

### 2.1 Why Native Streamlit 1.68 OIDC (`st.login` / `st.user`)
`arf-webapp` already runs **Streamlit `1.68.0`** on Cloud Run (`--allow-unauthenticated`, custom domain `https://stock.thekingfilter.com`), which includes native multi-provider OpenID Connect via `Authlib>=1.3.2`:
- Keeps `/_stcore/health` returning `HTTP 200` for Cloud Run startup/liveness probes without IAP/proxy bypass rules.
- Supports **Google OAuth** and **Microsoft Entra ID** side-by-side in one app with signed, chunked encrypted session cookies (`30-day` expiry), automatic OIDC `state`/`nonce` verification, and automatic CORS/XSRF enforcement.
- Allows **tiered in-app routing** (public Track A research visibility if enabled, or 100% sign-in gated via a single env flag, while keeping `Books`, `Lab`, `Decisions`, and `Operations` strictly behind IAM inside the same app).

> [!WARNING]
> **Streamlit 1.68 Provider Naming Constraint:** `streamlit.auth_util.validate_auth_credentials()` explicitly rejects underscores (`_`) in provider names with `StreamlitAuthError`. Provider blocks MUST be named **`[auth.google]`** and **`[auth.entra]`** (never `entra_id` or `azure_ad`).

### 2.2 OIDC Configuration & Cloud Run Secret Mount

1. **Dependency (`pyproject.toml`):**
   - Update `webapp` extras from `"streamlit>=1.53"` to `"streamlit[auth]>=1.68"` (installs `Authlib>=1.3.2`).
2. **Secret Manager Secret (`arf-webapp-auth-secrets`):**
   Mounted into Cloud Run as a file at `/app/.streamlit/secrets.toml` via `--update-secrets=/app/.streamlit/secrets.toml=arf-webapp-auth-secrets:latest,GEMINI_API_KEY=gemini-api-key:latest` in `cloudbuild.yaml`.

```toml
# /app/.streamlit/secrets.toml (stored in Secret Manager: arf-webapp-auth-secrets)
[auth]
redirect_uri = "https://stock.thekingfilter.com/oauth2callback"
cookie_secret = "<64-hex-char-random-secret>"

[auth.google]
client_id = "<google-client-id>.apps.googleusercontent.com"
client_secret = "<google-client-secret>"
server_metadata_url = "https://accounts.google.com/.well-known/openid-configuration"

[auth.entra]
client_id = "<entra-application-client-id>"
client_secret = "<entra-client-secret-value>"
server_metadata_url = "https://login.microsoftonline.com/<tenant-id-or-common>/v2.0/.well-known/openid-configuration"
client_kwargs = { "prompt" = "select_account" }
```

*(Either `[auth.google]`, `[auth.entra]`, or both may be present; `webapp/auth.py` dynamically renders login buttons for every configured provider in `st.secrets["auth"]`.)*

3. **Provider Redirect URI Registration:**
   - **Google Cloud Console** (`APIs & Services → Credentials → OAuth 2.0 Client ID`, Web application):
     - Authorized redirect URI: `https://stock.thekingfilter.com/oauth2callback` (plus `http://localhost:8501/oauth2callback` for local OIDC testing).
   - **Microsoft Entra Admin Center** (`App registrations → Authentication → Web`):
     - Redirect URI: `https://stock.thekingfilter.com/oauth2callback`
     - ID tokens enabled; Supported account types: Single-tenant (`<tenant-id>`) or Multi-tenant (`organizations` / `common`) restricted by email/domain allowlist below.

### 2.3 Role Model & Authorization Policy (`webapp/auth.py`)

```mermaid
flowchart TD
    Req["Incoming Browser Session"] --> Mode{"ARF_AUTH_MODE"}
    Mode -->|"local_operator (DATA_SOURCE=local only)"| Op["Role: operator (Local Dev Badge)"]
    Mode -->|"enforced (default in DATA_SOURCE=gcs)"| LoggedIn{"st.user.is_logged_in?"}
    LoggedIn -->|"No"| PubFlag{"ARF_PUBLIC_READ == true?"}
    PubFlag -->|"Yes (default)"| Guest["Role: guest (Public Research Only)"]
    PubFlag -->|"No"| Gate["Full-Screen Sign-In Gate (Google / Entra)"]
    LoggedIn -->|"Yes"| MatchOp{"Email in ARF_OPERATOR_EMAILS?"}
    MatchOp -->|"Yes"| OpReal["Role: operator (Full Desk + Mutations)"]
    MatchOp -->|"No"| MatchView{"Email/Domain in ARF_VIEWER_EMAILS or ARF_ALLOWED_DOMAINS?"}
    MatchView -->|"Yes"| Viewer["Role: viewer (Books + Lab Read-Only)"]
    MatchView -->|"No"| Denied["Role: unauthorized (Access Denied Card + Sign Out)"]
```

#### Role Definitions (`Role = Literal["unauthorized", "guest", "viewer", "operator"]`)

| Role | Who | Navigation & Capability Scope |
| :--- | :--- | :--- |
| **`guest`** | Unauthenticated visitor (when `ARF_PUBLIC_READ=true`) | Read-only access to public Track A sense-making views: **Morning Brief (market & hotspot summary only — live portfolio holdings/NAV hidden)**, **Coverage**, **Regime & Thermometer**, **Value Chain & Shocks**, and **Publishing (precomputed memos)**. Cannot see `Books`, `Lab`, `Monday IC`, or `Operations`; cannot invoke live LLM/job buttons. |
| **`viewer`** | Signed-in partner, advisor, or prospective LP matching `ARF_VIEWER_EMAILS` or `ARF_ALLOWED_DOMAINS` (or `"*"` if any verified Google/Entra login is permitted as viewer) | Everything in `guest` **plus** read-only access to **Books (`China A+HK ¥100K` & `US $10K` ledgers, NAV curves, trade logs)**, **Company Workspace (saved diligence archive)**, and **Lab (`$100K L/S` Mandate Simulation, Point-in-Time Replay Audit, CapEx→EPS Lead-Lag Study, Strategy Backtest)**. All state-mutating & paid-compute buttons disabled. |
| **`operator`** | Owner / CIO matching `ARF_OPERATOR_EMAILS` | Full desktop access: **Monday IC** (Decision Packet, 3-Veto sign-off, GCS book publish status), **Operations** (Cloud Run pipeline trigger, WSJ/NYT press sync, Dual-Cloud DB sync, health/calibration gates, skill registry), **saving Diligence Scorecards**, **live Gemini regeneration**, and **Open-World Discovery agent runs**. |

#### Environment Configuration Variables

| Variable | Default (`DATA_SOURCE=gcs`) | Default (`DATA_SOURCE=local`) | Purpose |
| :--- | :--- | :--- | :--- |
| `ARF_AUTH_MODE` | `enforced` | `local_operator` (if `[auth]` absent) | `enforced` requires real OIDC; `local_operator` preserves frictionless local dev & headless `pytest`/`AppTest`. **Hard rule:** `local_operator` is rejected if `DATA_SOURCE=gcs`. |
| `ARF_PUBLIC_READ` | `true` | `true` | `true` allows `guest` access to public research views; `false` requires OIDC sign-in before rendering *any* page. |
| `ARF_OPERATOR_EMAILS` | *(required in prod)* | `local@localhost` | Comma-separated case-insensitive operator emails (e.g. `sheng@...`). |
| `ARF_VIEWER_EMAILS` | `""` | `""` | Comma-separated viewer emails (`*` grants `viewer` to any signed-in OIDC user with verified email). |
| `ARF_ALLOWED_DOMAINS` | `""` | `""` | Comma-separated email domains automatically granted `viewer` upon sign-in (with Entra `email` / `preferred_username` claim normalization). |

#### Defense-in-Depth Enforcement Rules
1. **Email Claim Verification:** Normalize `(st.user.get("email") or st.user.get("preferred_username") or "").strip().lower()`. For Google OIDC, require `st.user.get("email_verified") is True`. For Entra ID (which omits `email_verified` on organizational v2.0 ID tokens), require non-empty `tid` (tenant ID) + `oid` claims and restrict `preferred_username` fallback strictly to organizational tokens (or configure Entra optional `email` claim).
2. **Router Exclusion (`webapp/app.py`):** `_build_pages(lang, role)` omits pages above the caller's `role`. Streamlit's `st.navigation()` does not register omitted pages, blocking URL-slug probing.
3. **Top-of-View Guard:** Every view with `min_role != "guest"` calls `require_role("viewer")` or `require_role("operator")` immediately after `st.set_page_config()`. If unauthorized, it renders a clean sign-in / insufficient-permission card and calls `st.stop()`.
4. **Action-Level Guard:** Shared helpers `can_operate() -> bool` gate every paid/mutating button (`Ask Gemini` regeneration, `Generate Research Synthesis`, `Trigger Agent Discovery`, `Save Diligence Assessment`, `Trigger Pipeline`, `Sync Cloud Data`, `Persist DB`).
5. **Fail-Closed Guarantee:** In `DATA_SOURCE=gcs`, if `.streamlit/secrets.toml` is missing or invalid, `get_auth_context()` logs an error, treats the session as `guest` (never `operator`), and displays an auth-misconfiguration notice inside the sidebar sign-in card.

---

## 3. Information Architecture & Page Decomposition

### 3.1 Target Navigation Tree (7 Groups, 13 Pages)

Every page is composed strictly from already-shipped loaders and engines. Legacy `url_path` slugs are preserved so existing links and `AppTest` navigation hashes keep working.

| Nav Group (EN / ZH) | Page Title (EN / ZH) | `url_path` | `min_role` | View File & Source Mapping |
| :--- | :--- | :--- | :---: | :--- |
| **1. Today** / `今日` | **Morning Brief** / `晨会简报` *(default)* | *(default)* | `guest`* | `views/00_executive_overview.py` — *(`viewer`+ sees Dual-Book MTM strip & Watchdog/Delta Action Queue at top; `guest` sees Regime strip, Top-5 ARF, Mega-IPOs/Hotspots, Press Pulse, precomputed News Digest)* |
| **2. Books** / `实盘账本` | **China A+HK Book (¥100K)** / `中国 A+H 账本` | `book-cn-hk` | `viewer` | **New** `views/02_book_cn_hk.py` → calls shared `webapp/book_views.py` (extracted from `10_cio_desk.py` Tab 3 for `cn_hk_100k`) |
| | **US Book (\$10K)** / `美股账本` | `book-us` | `viewer` | **New** `views/02b_book_us.py` → calls shared `webapp/book_views.py` (extracted from `10_cio_desk.py` Tab 3 for `us_10k`) |
| **3. Research** / `投研覆盖` | **Coverage** / `覆盖池与估值` | `valuation-leaderboard` | `guest` | `views/01_valuation_leaderboard.py` (US Leg, China Leg, Pool & Rotation, 3-Pole Themes) |
| | **Company Workspace** / `个股工作台` | `research-note` | `guest`* | `views/07_oneclick_report.py` + Diligence Scorecard Studio tab extracted from `11_intelligence_desk.py` Tab 2 *(saving assessments requires `operator`)* |
| | **Discovery** / `标的发现` | `ai-radar` | `guest`* | `views/09_ai_radar.py` (Anomaly Scan, Open-World Discovery, Candidate Pool, Opportunity Cards; *agent trigger requires `operator`*) |
| | **Stock Screener** / `多因子选股` | `ai-screener` | `guest` | `views/05_ai_screener.py` (Multi-factor fundamental + technical screener) |
| **4. Risk & Regime** / `风险与政体` | **Regime & Thermometer** / `宏观政体与温度计` | `bubble-thermometer` | `guest` | `views/03_bubble_thermometer.py` + Macro AI Valuation Regime section extracted from `10_cio_desk.py` Tab 1 |
| | **Value Chain & Shocks** / `双价值链与冲击` | `dual-value-chain` | `guest` | `views/08_dual_value_chain.py` (5-Layer × 3-Pole market cap comparison + Causal Shock Simulator) |
| **5. Decisions** / `投委会与发布` | **Monday IC** / `周一投委会` | `cio-desk` | `operator` | `views/10_cio_desk.py` *(refactored to ~450 LOC: Watchdog Alert Triage, 4-Layer Predictive Barometer & CapEx What-Ifs, Decision Packet Proposals, 3-Veto & Two-Key Pre-Trade Checklist, GCS Book Sign-Off & Publish Status)* |
| | **Publishing** / `备忘录与发布` | `intelligence-desk` | `guest`* | `views/11_intelligence_desk.py` *(refactored to ~450 LOC: Quarterly Memo Pack, Weekly Delta Briefing, HTML/Markdown Export)* |
| **6. Lab (Simulation)** / `量化实验室` | **Mandate Replay (\$100K L/S)** / `多空委托回放` | `lab-mandate-replay` | `viewer` | **New** `views/12_lab_mandate_replay.py` (extracted from `10_cio_desk.py` `ls_benchmark` mode: simulated positions, T+1 rebalance orders & risk clamps, analyst & strategy scorecard) |
| | **Empirical & Lead-Lag Audits** / `时点回放与领先滞后` | `lab-audits` | `viewer` | **New** `views/13_lab_audits.py` (extracted from `11_intelligence_desk.py` Tabs 3 & 4: Point-in-Time Replay Audit + CapEx→EPS Lead-Lag Study) |
| | **Strategy Backtest** / `技术与策略回测` | `technical-backtest` | `viewer` | `views/04_technical_backtest.py` (Multi-factor technical evaluation + strategy historical backtest; *live LLM report gated to `operator`*) |
| **7. Operations** / `系统运维` | **Pipeline & Governance** / `管道与系统治理` | `system-admin` | `operator` | `views/06_system_admin.py` + Dual-Cloud Data Sync panel (moved from `10_cio_desk.py` Tab 6) + Skills & Owners Governance Table (`config/skills/*.yaml`, `ARF_INVESTMENT_PHILOSOPHY.md`) |

*(Total: 14 focused pages across 7 groups; `guest` sees 7 clean research pages, `viewer` adds the 2 live Books + 3 Lab simulation pages, and `operator` adds `Monday IC` + `Pipeline & Governance`.)*

### 3.2 Decomposing the Two Mega-Views (Zero Code Duplication)

```mermaid
flowchart TD
    Old10["10_cio_desk.py (1,625 LOC)"] --> SharedBook["webapp/book_views.py<br/>render_operational_book()"]
    SharedBook --> P_CN["02_book_cn_hk.py (¥100K Book)"]
    SharedBook --> P_US["02b_book_us.py ($10K Book)"]
    Old10 --> P_Regime["03_bubble_thermometer.py<br/>(+ Macro Regime section)"]
    Old10 --> P_IC["10_cio_desk.py (~450 LOC)<br/>Monday IC & Decision Packet"]
    Old10 --> P_LabSim["12_lab_mandate_replay.py<br/>($100K L/S Replay, Orders, Scorecard)"]
    Old10 --> P_Ops["06_system_admin.py<br/>(+ Dual-Cloud Sync)"]

    Old11["11_intelligence_desk.py (1,186 LOC)"] --> P_Pub["11_intelligence_desk.py (~450 LOC)<br/>Quarterly Memo & Weekly Delta"]
    Old11 --> SharedDD["webapp/diligence_views.py<br/>render_diligence_studio()"]
    SharedDD --> P_Co["07_oneclick_report.py<br/>Company Workspace"]
    Old11 --> P_LabAud["13_lab_audits.py<br/>Point-in-Time & Lead-Lag Audits"]
```

- **`webapp/book_views.py` (`render_operational_book(portfolio_id, as_of)`):**
  - Renders one operational portfolio (`cn_hk_100k` or `us_10k`) cleanly with:
    1. **6-KPI Header:** Operational NAV (with total return delta), Cash Reserve (`cash_pct`), Invested Ratio (`market_value`), Realized P&L, Open Unrealized P&L, Benchmark Comparison (`510300.SH` or `SPY` over matching MTM dates).
    2. **Live NAV vs. Benchmark Chart** (`portfolio_mtm_history`, rebased to `100` on first MTM date).
    3. **Open Positions Table** (`[Computed]` badge): Ticker, Company, Layer, Ccy, Shares, Cost Basis, Live Price, Value, P&L, Return, Weight, ARF, Decile, Flags (`★` / `⚠`), Thesis.
    4. **5-Layer Stack Allocation Check** (`[Computed]` badge): Compares current L1–L3 weight, L4–L5 weight, and largest correlated sub-factor cluster against [ARF_INVESTMENT_PHILOSOPHY.md](./ARF_INVESTMENT_PHILOSOPHY.md) Principle 1 (`60–75%` L1–L3, `20–30%` L4–L5) and Principle 3 (`≤30%` sub-factor cap).
    5. **Point-in-Time Rebalance Trade Log** (`active_mtm["trade_log"]`) and **Active Watchdog / Kill Conditions** for that leg.
- **No replay engine runs when opening `Morning Brief`, `China A+HK Book`, or `US Book`!** Today, opening `10_cio_desk.py` runs the 120-day `arf.fund` backtest replay even when you just want to check live book MTM. Splitting `12_lab_mandate_replay.py` out makes daily book checks and Monday IC load **5–10× faster** and saves Cloud Run memory!

---

## 4. Workflow & Control Conventions (*The AI Investment Firm* Mapping)

### 4.1 Global Context & Provenance Bar (`webapp/ui.py`)
Every page calls `render_context_bar(as_of)` immediately below its title, rendering a compact single-line instrument strip:
- **`Snapshot:`** `2026-12-27 (rev 2)` · **`Freshness:`** `🟢 Fresh (3d)` · **`CIO Book:`** `gs://…/cio_book.yaml (gen 1798546596216198 · 2026-12-29)` *(shown to `viewer`+)* · **`Mode:`** `Live Operational` or `🧪 Simulation (Lab)`

### 4.2 Deterministic vs. AI-Draft Badges (`webapp/ui.py`)
Two lightweight HTML pill helpers in `webapp/ui.py`:
- `badge_computed(label=None)` → neutral slate pill **`Computed · Deterministic Code`** (`确定性代码计算`). Placed on ARF tables, Thermometer, MTM Ledgers, Causal DAG shocks, Watchdog triggers, Scorecard math, Replay audits.
- `badge_ai_draft(model_name=None)` → amber pill **`Draft · Review Before Use`** (`AI 草稿 · 使用前需人工复核`). Placed on Gemini News Digest, Sell-Side Narrative Synthesis, 1-Click Report narrative prose, Radar Opportunity Card prose.

### 4.3 Sidebar Account & Session Card (`webapp/auth.py`)
Rendered in `app.py` right above `render_language_switcher()`:
- **When signed out (`guest`):** Compact caption `Guest · Public Research View` + **`Sign in with Google`** / **`Sign in with Microsoft`** buttons (for configured providers).
- **When signed in (`viewer` / `operator`):** Displays `👤 <name or email>` + role pill (`Operator` or `Viewer`) + **`Sign out`** button.
- **When in local dev (`local_operator`):** Displays `🛠️ Local Dev · Operator` caption.

### 4.4 Instrument Copy & Naming Polish (Phase A Rules)
1. **Browser & Sidebar Brand:** `ARF — AI Analyst Desk` / `ARF — AI 投研工作台`.
2. **Plain Noun Titles (Zero Marketing Hyperbole, Zero Library Names in Headings):**
   - `AI Relevance Factor (ARF) Dashboard` → **`Morning Brief`** (`晨会简报`)
   - `Valuation Leaderboard` → **`Coverage`** (`覆盖池与估值`)
   - `1-Click Research Note` / `Generate Comprehensive Research Report` → **`Company Workspace`** (`个股工作台`)
   - `AI Opportunity & Supply-Chain Radar` → **`Discovery`** (`标的发现`)
   - `AI Multi-Factor Stock Screener` → **`Stock Screener`** (`多因子选股`)
   - `Bubble Thermometer` → **`Regime & Thermometer`** (`宏观政体与温度计`)
   - `Dual Value Chain — Market Cap Comparison` → **`Value Chain & Shocks`** (`双价值链与冲击推演`)
   - `AI CIO Executive Desk Cockpit` → **`Monday IC`** (`周一投委会`)
   - `ARF 2.0 Intelligence Desk & Diligence Studio` → **`Publishing`** (`备忘录与发布`)
   - `Q1 Flagship Memo Pack` → **`Quarterly Memo`** (`季度备忘录`)
   - Remove `Backtrader`, `NetworkX DAG`, `Ask Gemini`, `arf.fund`, and `PR #39` from `st.title` / `st.header` / `st.subheader` (move engine/model names to subtle captions or provenance footers, e.g. `News & Narrative Digest` with footer `Model: gemini-2.5-pro`).
3. **Emoji Discipline:** Keep 1 icon per sidebar nav entry (`st.Page(..., icon=...)`); strip decorative emojis from in-page `st.title` and `st.subheader` headings (retain functional data symbols `★` Froth and `⚠` S-Flag).
4. **Consistent Pre-Inception & Empty States:** Single helper `render_pre_inception_notice(inception_date)` across Books and Monday IC: *"Book opened 2026-12-21; earlier snapshots value holdings at inception cost basis with zero P&L."*

---

## 5. Operating Cadence Mapped to Screens

| Cadence | Automated Job (Already Live) | Human Seat Action | Screen Path | Required Role |
| :--- | :--- | :--- | :--- | :---: |
| **Daily 06:30 & 16:45 CST** | `arf-daily-us` / `arf-daily-asia` (`daily-mtm` + Watchdog + press sync) | **5–10 min:** Check Dual-Book MTM delta, acknowledge any Watchdog or `S-Flag` breach | `Today → Morning Brief` | `viewer` / `operator` |
| **Monday Morning (45–60 min)** | Sunday `12:00 CST` `arf-weekly-run` snapshot + Decision Packet | **4-Step Monday IC SOP:** (1) MTM attribution on Books → (2) Triage Watchdog & newcomers → (3) Complete 3-Veto & Two-Key checklist → (4) Commit `cio_book.yaml` & run `publish_cio_book.py`, verify new GCS generation | `Books` → `Decisions → Monday IC` | `operator` |
| **Weekly 3-Hour Track A Ritual** | Precomputed research notes & memo tables | **Hr 1:** Books & Delta · **Hr 2:** Deep dive one vertical arena in Company Workspace · **Hr 3:** Draft essay / memo | `Books` → `Research → Company Workspace` → `Decisions → Publishing` | `operator` |
| **1st of Month (30 min)** | `arf-monthly-rotate` + `arf/discovery.py` | Review graduated mega-IPOs & auto-discovered hotspots; promote/prune watch candidates | `Research → Discovery` & `Coverage (Pool tab)` | `operator` |
| **Quarterly** | Historical `portfolio_mtm_history` & `diligence_assessments` | Export bilingual Quarterly Memo HTML; run Point-in-Time & OODA attribution | `Decisions → Publishing` & `Lab → Empirical Audits` | `operator` / `viewer` |

---

## 6. File-by-File Change Map

| File | Action | Description |
| :--- | :---: | :--- |
| `pyproject.toml` & `uv.lock` | Modify | Upgrade `streamlit>=1.53` → `streamlit[auth]>=1.68` in `[project.optional-dependencies].webapp` so `Authlib` ships in Docker and `.venv`. |
| `cloudbuild.yaml` | Modify | Add `ARF_AUTH_MODE=enforced` and mount `/app/.streamlit/secrets.toml=arf-webapp-auth-secrets:latest` alongside `GEMINI_API_KEY`. `public_read` and the role allowlists live in `[auth_policy]` inside the mounted secret (defaults: `public_read = true`, empty allowlists) so flipping them needs no rebuild; any non-blank `ARF_*` env var still overrides the secret. |
| `webapp/auth.py` | **New** | `AuthContext`, `get_auth_context()`, `has_role()`, `require_role()`, `can_operate()`, `render_account_sidebar()`, provider discovery (`google`, `entra`), fail-closed `gcs` check, and `local_operator` dev fallback. |
| `webapp/ui.py` | Modify | Add `render_context_bar()`, `badge_computed()`, `badge_ai_draft()`, `render_pre_inception_notice()`; rename `Ask Gemini` heading to `News & Narrative Digest` with `[Draft · Review Required]` badge and `can_operate()` gate on regeneration buttons. |
| `webapp/app.py` | Modify | Update browser title to `ARF — AI Analyst Desk`, wire `get_auth_context()` + `render_account_sidebar()`, replace 4-group `_PAGES` with role-filtered 7-group `_build_pages(lang, role)`. |
| `webapp/book_views.py` | **New** | Shared `render_operational_book(portfolio_id)` extracted from `10_cio_desk.py` Tab 3 + 5-Layer / 30%-Sub-Factor sleeve compliance check (decoupled from `arf.fund` replay). |
| `webapp/diligence_views.py` | **New** | Shared `render_diligence_studio(as_of, default_ticker)` extracted from `11_intelligence_desk.py` Tab 2, with `can_operate()` gating on `save_diligence_assessment`. |
| `webapp/views/00_executive_overview.py` | Modify | Refactor into **`Morning Brief`**: add role-gated Dual-Book MTM summary cards + Watchdog/Weekly-Delta Action Queue above the public regime/Top-5/Hotspots/Press sections. |
| `webapp/views/02_book_cn_hk.py` | **New** | Thin page wrapper (`require_role("viewer")`) rendering `China A+HK Book (¥100K)` (`cn_hk_100k`). |
| `webapp/views/02b_book_us.py` | **New** | Thin page wrapper (`require_role("viewer")`) rendering `US Book ($10K)` (`us_10k`). |
| `webapp/views/01_valuation_leaderboard.py` | Modify | Retitle to **`Coverage`**, add `render_context_bar()` and `badge_computed()`, clean headings. |
| `webapp/views/03_bubble_thermometer.py` | Modify | Retitle to **`Regime & Thermometer`**, absorb Macro Valuation Regime banner from `10_cio_desk.py` Tab 1, add `badge_computed()`. |
| `webapp/views/04_technical_backtest.py` | Modify | Move to **`Lab`**, add `require_role("viewer")`, gate live Gemini analysis button on `can_operate()`, remove `Backtrader`/`Gemini` from headings. |
| `webapp/views/05_ai_screener.py` | Modify | Retitle to **`Stock Screener`**, add `render_context_bar()` and `badge_computed()`. |
| `webapp/views/06_system_admin.py` | Modify | Move to **`Operations`**, add `require_role("operator")`, absorb Dual-Cloud Sync panel from `10_cio_desk.py` Tab 6, add Skills & Owners governance registry table. |
| `webapp/views/07_oneclick_report.py` | Modify | Retitle to **`Company Workspace`**, combine 1-Click Research Note + Technical Score snapshot + `render_diligence_studio()` tabs for the selected ticker. |
| `webapp/views/08_dual_value_chain.py` | Modify | Retitle to **`Value Chain & Shocks`**, remove `NetworkX DAG` from heading, add `badge_computed()`. |
| `webapp/views/09_ai_radar.py` | Modify | Retitle to **`Discovery`**, mark Opportunity Card prose `[Draft · Review Required]`, gate live agent triggers on `can_operate()`. |
| `webapp/views/10_cio_desk.py` | Modify | Refactor into **`Monday IC`** (`require_role("operator")`): Watchdog triage, Predictive Barometer & CapEx shocks, Decision Packet proposals, interactive 3-Veto & Two-Key checklist, GCS book generation & publish sign-off card. |
| `webapp/views/11_intelligence_desk.py` | Modify | Refactor into **`Publishing`**: Quarterly Memo Pack, Weekly Delta Briefing, HTML/MD downloads (`can_operate()` gate on live custom shock runs if heavy). |
| `webapp/views/12_lab_mandate_replay.py` | **New** | **`Mandate Replay ($100K L/S)`** (`require_role("viewer")`): `arf.fund` US L/S replay, T+1 orders & risk clamps, analyst/strategy scorecard, bannered `🧪 Simulation — Not Live Capital`. |
| `webapp/views/13_lab_audits.py` | **New** | **`Empirical & Lead-Lag Audits`** (`require_role("viewer")`): Point-in-Time Empirical Audit + CapEx→EPS Lead-Lag Study extracted from `11_intelligence_desk.py` Tabs 3–4. |
| `tests/test_auth.py` | **New** | Unit & `AppTest` suite covering `guest` / `viewer` / `operator` / `unauthorized` resolution, Google `email_verified` & Entra `tid`/`oid` checks, fail-closed `DATA_SOURCE=gcs` behavior, router exclusion per role, and action-level `can_operate()` gating. |
| `tests/test_i18n.py` | Modify | Update expected page titles for preserved `url_path` slugs (`Coverage`, `Regime & Thermometer`, `Value Chain & Shocks`, `Stock Screener`, `Company Workspace`) and add role-filtered nav assertions. |

---

## 7. Verification & Acceptance Criteria

1. **Automated Test Gates:**
   - `pytest tests/` passes 100% (existing 581+ tests + new `tests/test_auth.py` and updated `tests/test_i18n.py`).
   - `ruff check arf/ webapp/ tests/ scripts/` reports 0 errors.
   - `uv lock --check` passes with `Authlib` locked cleanly.
2. **IAM Security Invariants (Verified in `tests/test_auth.py`):**
   - With `DATA_SOURCE=gcs` and missing/broken `secrets.toml`, `get_auth_context().role` is **`guest`** (or `unauthorized` if `ARF_PUBLIC_READ=false`), **never `operator`**.
   - A `guest` session cannot navigate to `book-cn-hk`, `book-us`, `cio-desk`, `lab-mandate-replay`, `lab-audits`, `technical-backtest`, or `system-admin` (neither in sidebar nor via `_page_hash` direct URL).
   - A `viewer` session can read both `Books` and all 3 `Lab` pages, but cannot reach `cio-desk` (`Monday IC`) or `system-admin` (`Pipeline & Governance`), and sees no active mutation/regeneration buttons.
   - Provider validation rejects underscore provider keys and renders login buttons dynamically for `[auth.google]` and `[auth.entra]`.
3. **Performance & Separation Invariant:**
   - Loading `Morning Brief`, `China A+HK Book`, or `US Book` executes **zero** `arf.fund` historical backtest replays (`arf.cio.run_replay` is imported/called only inside `12_lab_mandate_replay.py`).
4. **Demo-Removal Audit:**
   - `rg -n "Backtrader|NetworkX|Ask Gemini|Cockpit|Q1 Flagship" webapp/` returns zero matches inside `st.title`, `st.header`, or `st.subheader`.

---

## 8. Implementation Rollout Plan (3 Clean PRs)

| PR | Title & Scope | Risk & Size |
| :--- | :--- | :--- |
| **PR 1 — IAM Foundation & Provenance Primitives** | Add `streamlit[auth]>=1.68`, `webapp/auth.py`, `tests/test_auth.py`, `cloudbuild.yaml` secret mount support, and `webapp/ui.py` helpers (`render_context_bar`, `badge_computed`, `badge_ai_draft`, `can_operate` gates). Keeps existing pages working unchanged while making OIDC testable immediately. | Low (~350 LOC + tests) |
| **PR 2 — Decompose CIO & Intelligence Desks into Books, Monday IC, Publishing & Lab** | Extract `webapp/book_views.py` and `webapp/diligence_views.py`; create `02_book_cn_hk.py`, `02b_book_us.py`, `12_lab_mandate_replay.py`, `13_lab_audits.py`; slim down `10_cio_desk.py` (`Monday IC`), `11_intelligence_desk.py` (`Publishing`), `07_oneclick_report.py` (`Company Workspace`), `03_bubble_thermometer.py`, and `06_system_admin.py`; wire role-filtered 7-group navigation in `webapp/app.py`. | Medium (view refactor, zero `arf/` changes) |
| **PR 3 — Morning Brief Landing, Instrument Copy Polish & Cloud Run OAuth Cutover** | Upgrade `00_executive_overview.py` into `Morning Brief` (with role-gated Dual-Book MTM & Watchdog/Delta Action Queue), strip remaining demo copy/emojis/vendor headings across all views, update `tests/test_i18n.py`, provision `arf-webapp-auth-secrets` in Secret Manager, and deploy. | Low (~250 LOC + deploy) |

---

## 9. Final Confirmations Before Starting PR 1

1. **`ARF_PUBLIC_READ` default in production (`stock.thekingfilter.com`):**
   - Spec defaults to `ARF_PUBLIC_READ=true` (unauthenticated visitors see public Track A research views — `Coverage`, `Regime & Thermometer`, `Value Chain & Shocks`, `Publishing`, and the public half of `Morning Brief` — while **`Books`**, **`Lab`**, **`Monday IC`**, **`Operations`**, and **all LLM/job buttons** sit strictly behind Google/Entra IAM).
   - Flipping `ARF_PUBLIC_READ=false` gates **100% of the app** behind the Google/Entra sign-in screen. Which default do you want for `cloudbuild.yaml`?
2. **Operator email(s) for `ARF_OPERATOR_EMAILS`:**
   - Should we read operator/viewer allowlists from environment variables (`ARF_OPERATOR_EMAILS`, `ARF_VIEWER_EMAILS`, `ARF_ALLOWED_DOMAINS`) or also include a non-secret `config/iam_policy.yaml` in git (or inside the mounted `secrets.toml` `[auth_policy]` block so email addresses stay private out of git)? *(Recommended: `[auth_policy]` inside `secrets.toml` with env-var override, so personal emails never sit in git history.)*

