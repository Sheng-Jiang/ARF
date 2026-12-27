"""Build the 50/50 quarterly pool universe (100 scored names) from scratch.

Migrations the legacy 86-entry universe.yaml into the quarterly-pool model:

- **US leg (50)**: 45 core (legacy 36 US + 8 Europe ADRs moved in + AMZN) +
  5 newcomers (all listed: CRWV/ALAB/NBIS/OKLO/SERV).
- **China leg (50)**: 45 core (legacy 37 minus Zhipu/MiniMax + 10 new) +
  5 newcomers (9660.HK/2513.HK/0100.HK/9880.HK/2533.HK).
- **Watchlist (pool=null)**: GEV/CRWD/SNOW/UBER — candidates for rotation.
- **Pre-IPO observation (pool=null)**: legacy 5 + SpaceX/CXMT/Unitree — display
  only, no scoring (static valuations live in config/value_chain.yaml).

Idempotent: re-running on an already-migrated file adds no duplicates and only
updates pool/cohort fields. Reuse for the next quarter by passing ``--pool``.

Usage:
    python scripts/build_pool_universe.py                 # pool 2026Q3
    python scripts/build_pool_universe.py --pool 2026Q4   # next quarter
"""
from __future__ import annotations

import argparse
from pathlib import Path

import yaml

POOL_ID = "2027-01"
OFF_BALANCE_SHEET_STRESS_TICKERS = {"CRWV", "NBIS"}
POLICY_PREMIUM_TICKERS = {
    "688825.SH",
    "688795.SH",
    "688802.SH",
    "688801.SH",
    "6082.HK",
}
GRADUATED_PREIPO_STUBS = {"ANTHROPIC", "SPACEX", "CXMT", "UNITREE"}

# ── Existing entries by role ─────────────────────────────────────────────────

# Legacy US 36 → core, pool
US_CORE_LEGACY = {
    "NVDA", "AMD", "INTC", "MSFT", "CRM", "EQIX", "DLR", "ANET", "CSCO",
    "NEE", "WMB", "COHR", "LITE", "AVGO", "MRVL", "PLTR", "TSM", "MU",
    "QCOM", "KLAC", "LRCX", "AMAT", "GOOGL", "META", "AAPL", "TSLA",
    "ORCL", "NOW", "DELL", "VRT", "CEG", "VST", "SMCI", "ADBE", "PANW",
    "SNPS",
}

# Legacy Europe-ref ADRs → moved into the US leg (yfinance-valid tickers).
EUROPE_TO_US = {
    "ASML": ("ASML", "ASML (ADR)"),
    "ARM": ("ARM", "Arm Holdings (ADR)"),
    "SMEGY": ("SMEGF", "Siemens Energy (OTC ADR)"),
    "SBGSF": ("SBGSF", "Schneider Electric (OTC ADR)"),
    "STM": ("STM", "STMicroelectronics (ADR)"),
    "IFNNY": ("IFNNY", "Infineon (ADR)"),
    "SAP": ("SAP", "SAP (ADR)"),
    "ABB": ("ABBNY", "ABB (OTC ADR)"),
}

# Legacy China 37: Zhipu + MiniMax move to newcomer; the rest stay core.
CHINA_NEWCOMER_LEGACY = {"2513.HK", "0100.HK"}
CHINA_CORE_LEGACY = {
    "300308.SZ", "300502.SZ", "300394.SZ", "688498.SH", "002281.SZ",
    "688256.SH", "688981.SH", "000977.SZ", "GDS", "VNET", "300750.SZ",
    "BIDU", "BABA", "0700.HK", "9868.HK", "601138.SH", "002463.SZ",
    "300496.SZ", "002230.SZ", "688111.SH", "1810.HK", "3690.HK",
    "002415.SZ", "300033.SZ", "688787.SH", "603501.SH", "603986.SH",
    "688012.SH", "0981.HK", "1347.HK", "600584.SH", "000063.SZ",
    "300017.SZ", "300151.SZ", "600268.SH",
}

# ── New entries: (name, leg, layer, pure_play, exchange, listed_at, notes) ───
# listed_at: used by the rotation logic for the "listed ≤ 12 months" signal.

US_ADD_CORE = {
    "AMZN": ("Amazon", "US", "L3", 25, "NASDAQ", "1997-05-15",
             "AWS AI 收入占比提升；其余为电商/广告"),
}

US_NEWCOMER = {
    "CRWV": ("CoreWeave", "US", "L3", 90, "NASDAQ", "2025-03-28",
             "AI 算力云新秀（GPU 云）"),
    "ALAB": ("Astera Labs", "US", "L2", 85, "NASDAQ", "2024-03-20",
             "AI 数据中心连接芯片新秀"),
    "NBIS": ("Nebius", "US", "L4", 80, "NASDAQ", "2024-10-21",
             "AI 云基础设施新秀"),
    "OKLO": ("Oklo", "US", "L1", 40, "NYSE", "2024-05-09",
             "先进核能 / AI 供电新秀"),
    "SERV": ("Serve Robotics", "US", "L5", 70, "NASDAQ", "2024-07-19",
             "物理 AI 送餐机器人新秀"),
    "ANT": ("Anthropic", "US", "L4", 100, "NASDAQ", "2026-11-19",
            "纯 AI 前沿大模型龙头（Claude）；2026-11-19 纳斯达克上市"),
    "SPCX": ("SpaceX (incl. xAI)", "US", "L3", 40, "NASDAQ", "2026-06-12",
             "星链太空算力/通信基础设施 + 合并 xAI (Grok)；2026-06-12 上市"),
    "CBRS": ("Cerebras Systems", "US", "L2", 100, "NASDAQ", "2026-05-14",
             "晶圆级 AI 推理/训练芯片新秀；2026-05-14 纳斯达克上市"),
}

US_WATCH = {
    "GEV": ("GE Vernova", "US", "L1", 30, "NYSE", "2024-04-02",
            "轮换候选：能源设备"),
    "CRWD": ("CrowdStrike", "US", "L5", 60, "NASDAQ", "2019-06-12",
             "轮换候选：安全 AI"),
    "SNOW": ("Snowflake", "US", "L4", 50, "NYSE", "2020-09-16",
             "轮换候选：数据云"),
    "UBER": ("Uber", "US", "L5", 30, "NYSE", "2019-05-10",
             "轮换候选：自动驾驶"),
}

# 每条腿都必须有轮换候选：build_rotation_plan 按 1:1 配对换出/换入，
# 候选为空的一条腿产出的永远是空计划，季度轮换对它彻底失效。
CHINA_WATCH = {
    "6682.HK": ("第四范式", "China", "L4", 90, "HKEX", "2023-09-28",
                "轮换候选：企业级 AI 平台（纯 AI 标的）"),
    "300474.SZ": ("景嘉微", "China", "L2", 55, "SZSE", "2016-03-15",
                  "轮换候选：国产 GPU"),
    "688521.SH": ("芯原股份", "China", "L2", 60, "SSE", "2020-08-18",
                  "轮换候选：芯片设计 IP / Chiplet"),
    "0992.HK": ("联想集团", "China", "L3", 30, "HKEX", "1994-02-14",
                "轮换候选：AI 服务器 / AI PC"),
}

CHINA_ADD_CORE = {
    "688041.SH": ("海光信息 Hygon", "China", "L2", 95, "SH", "2022-08-12",
                  "国产 CPU / DCU 加速卡"),
    "002371.SZ": ("北方华创 NAURA", "China", "L2", 70, "SZ", "2010-03-16",
                  "半导体设备龙头"),
    "688008.SH": ("澜起科技 Montage", "China", "L2", 75, "SH", "2019-07-08",
                  "内存接口芯片"),
    "688047.SH": ("龙芯中科 Loongson", "China", "L2", 60, "SH", "2022-06-24",
                  "国产 CPU"),
    "603019.SH": ("中科曙光 Sugon", "China", "L3", 80, "SH", "2014-11-06",
                  "高性能计算 / AI 服务器"),
    "000938.SZ": ("紫光股份 Unisplendour", "China", "L3", 50, "SZ", "1999-11-04",
                  "新华三 / 网络设备"),
    "002594.SZ": ("比亚迪 BYD", "China", "L5", 30, "SZ", "2011-06-30",
                  "新能源车 / 物理 AI"),
    "PDD": ("拼多多 PDD", "China", "L5", 20, "NASDAQ", "2018-07-26",
            "电商 AI 应用（中概 ADR）"),
    "1024.HK": ("快手 Kuaishou", "China", "L5", 40, "HK", "2021-02-05",
                "短视频 AI"),
    "0020.HK": ("商汤 SenseTime", "China", "L4", 70, "HK", "2021-12-30",
                "AI 视觉大模型"),
}

CHINA_NEWCOMER = {
    "9660.HK": ("地平线 Horizon Robotics", "China", "L2", 85, "HK", "2024-10-24",
                "智驾芯片新秀"),
    "2513.HK": ("智谱 Zhipu", "China", "L4", 100, "HK", "2026-01-01",
                "大模型新秀"),
    "0100.HK": ("MiniMax", "China", "L4", 100, "HK", "2026-01-01",
                "多模态大模型新秀"),
    "9880.HK": ("优必选 UBTech", "China", "L5", 75, "HK", "2023-12-29",
                "人形机器人新秀"),
    "2533.HK": ("黑芝麻 Black Sesame", "China", "L2", 80, "HK", "2024-08-08",
                "智驾 SoC 新秀"),
    "688825.SH": ("长鑫存储 CXMT", "China", "L2", 80, "SH", "2026-07-27",
                  "国产 DRAM 存储龙头；2026-07-27 科创板上市"),
    "688836.SH": ("宇树科技 Unitree", "China", "L5", 90, "SH", "2026-08-19",
                  "具身智能 / 人形机器人龙头；2026-08-19 科创板上市"),
    "688795.SH": ("摩尔线程 Moore Threads", "China", "L2", 100, "SH", "2025-12-05",
                  "国产全功能 GPU（MUSA 架构）；2025-12-05 科创板上市"),
    "688802.SH": ("沐曦股份 MetaX", "China", "L2", 100, "SH", "2025-12-17",
                  "国产训推一体 AI GPU；2025-12 科创板上市"),
    "688801.SH": ("燧原科技 Enflame", "China", "L2", 100, "SH", "2026-09-11",
                  "云端 AI 训推加速芯片；2026-09-11 科创板上市"),
    "6082.HK": ("壁仞科技 Biren Tech", "China", "L2", 100, "HK", "2026-01-02",
                "港股 18C 国产通用 GPU 首股；2026-01-02 上市"),
}

PREIPO_OBSERVE = {
    "DATABRICKS": ("Databricks", "Pre-IPO", "L4", 0, "", None,
                   "未上市观察（企业级 AI 数据平台）"),
}

# ── ARF v2.0 Thematic Watchlist (32 net-new entries, cohort=watch, pool=null) ─
# Format: (name, leg, layer, pure_play, exchange, listed_at, notes, themes)

THEME_WATCH_V2: dict[str, tuple[str, str, str, float, str, str | None, str, list[str]]] = {
    # Basket A — AI Biopharma, GLP-1 & Wet-Lab Synthesis (15 net-new)
    "LLY": ("Eli Lilly", "US", "L5", 25, "NYSE", "1952-01-01",
            "GLP-1 leader (tirzepatide + oral orforglipron); AI drug discovery",
            ["ai_biopharma"]),
    "NVO": ("Novo Nordisk", "Europe-ref", "L5", 20, "NYSE", "1981-04-30",
            "European metabolic pharma chokepoint (Wegovy / oral semaglutide)",
            ["ai_biopharma", "eu_chokepoint"]),
    "RXRX": ("Recursion Pharmaceuticals", "US", "L4", 90, "NASDAQ", "2021-04-16",
             "Closed-loop automated wet-lab + NVIDIA supercomputer biology moat",
             ["ai_biopharma"]),
    "SDGR": ("Schrödinger", "US", "L4", 75, "NASDAQ", "2020-02-06",
             "Physics-based + ML molecular simulation software + internal pipeline",
             ["ai_biopharma"]),
    "TEM": ("Tempus AI", "US", "L5", 85, "NASDAQ", "2024-06-14",
            "Multimodal clinical/genomic dataset + AI diagnostics platform",
            ["ai_biopharma"]),
    "RLAY": ("Relay Therapeutics", "US", "L4", 80, "NASDAQ", "2020-07-16",
             "Motion-based protein dynamics + ML drug design",
             ["ai_biopharma"]),
    "ABSI": ("Absci", "US", "L4", 90, "NASDAQ", "2021-07-22",
             "Generative AI de novo antibody design + wet-lab validation loop",
             ["ai_biopharma"]),
    "TWST": ("Twist Bioscience", "US", "L3", 40, "NASDAQ", "2018-10-31",
             "Biosecurity & DNA synthesis chokepoint (silicon-based oligo/gene synthesis)",
             ["ai_biopharma"]),
    "TMO": ("Thermo Fisher Scientific", "US", "L3", 15, "NYSE", "1980-03-17",
            "Global wet-lab instruments, reagents & CDMO picks-and-shovels",
            ["ai_biopharma"]),
    "ILMN": ("Illumina", "US", "L3", 25, "NASDAQ", "2000-07-28",
             "Genomic sequencing backbone generating biological foundation-model data",
             ["ai_biopharma"]),
    "2228.HK": ("晶泰科技 XtalPi", "China", "L4", 90, "HKEX", "2024-06-13",
                "HKEX 18C flagship: quantum physics + AI + robotic wet-lab automation",
                ["ai_biopharma"]),
    "2359.HK": ("药明康德 WuXi AppTec", "China", "L3", 20, "HKEX", "2018-12-13",
                "Global small-molecule & peptide CRDMO (monitor BIOSECURE risk)",
                ["ai_biopharma"]),
    "2269.HK": ("药明生物 WuXi Biologics", "China", "L3", 20, "HKEX", "2017-06-13",
                "Biologics CDMO backbone for AI-designed antibody/ADC pipelines",
                ["ai_biopharma"]),
    "3759.HK": ("康龙化成 Pharmaron", "China", "L3", 20, "HKEX", "2019-11-28",
                "Integrated lab chemistry, DMPK/ADMET & clinical services",
                ["ai_biopharma"]),
    "1548.HK": ("金斯瑞生物科技 GenScript", "China", "L3", 25, "HKEX", "2015-12-30",
                "Gene synthesis, biologics & cell-therapy reagents",
                ["ai_biopharma"]),
    # Basket B — European Chokepoints (6 net-new)
    "SIE.DE": ("Siemens AG", "Europe-ref", "L3", 25, "XETRA", None,
               "L3/L5 industrial automation, EDA software, digital twins & grid electrification",
               ["eu_chokepoint"]),
    "SU.PA": ("Schneider Electric", "Europe-ref", "L1", 35, "EURONEXT", None,
              "L1/L3 data-center liquid cooling, power distribution & grid management",
              ["eu_chokepoint"]),
    "ABBN.SW": ("ABB Ltd", "Europe-ref", "L1", 25, "SIX", None,
                "L1/L5 electrification, power switchgear & industrial robotics",
                ["eu_chokepoint"]),
    "IFX.DE": ("Infineon Technologies", "Europe-ref", "L2", 30, "XETRA", None,
               "SiC/GaN power semiconductors for AI server PSUs and robotics",
               ["eu_chokepoint"]),
    "AFX.DE": ("Carl Zeiss Meditec", "Europe-ref", "L5", 15, "XETRA", None,
               "Precision optics & surgical/medical AI workflows",
               ["eu_chokepoint"]),
    "DSM-FIR": ("dsm-firmenich", "Europe-ref", "L5", 10, "EURONEXT", None,
                "Watch reference: biotech/fermentation & precision health supply chain",
                ["eu_chokepoint"]),
    # Basket C — Agentic Governance & AI-Native Cybersecurity (6 public + 5 private)
    "NET": ("Cloudflare", "US", "L5", 60, "NYSE", "2019-09-13",
            "Edge AI gateway & agent firewall",
            ["agentic_cyber"]),
    "DDOG": ("Datadog", "US", "L5", 50, "NASDAQ", "2019-09-19",
             "LLM/agent observability & FinOps telemetry",
             ["agentic_cyber"]),
    "ZS": ("Zscaler", "US", "L5", 55, "NASDAQ", "2018-03-16",
           "Zero-trust access for agent-to-SaaS traffic",
           ["agentic_cyber"]),
    "S": ("SentinelOne", "US", "L5", 75, "NYSE", "2021-06-30",
          "Autonomous AI endpoint defense",
          ["agentic_cyber"]),
    "OKTA": ("Okta", "US", "L5", 40, "NASDAQ", "2017-04-07",
             "Non-human/agent identity & IAM",
             ["agentic_cyber"]),
    "CYBR": ("CyberArk", "US", "L5", 50, "NASDAQ", "2014-09-24",
             "Privileged access & secrets governance for agentic tool calls",
             ["agentic_cyber"]),
    "COGNITION": ("Cognition", "Pre-IPO", "L5", 0, "", None,
                  "Private watch: Devin + autonomous security swarms",
                  ["agentic_cyber", "private_watch"]),
    "METHOD_SEC": ("Method Security", "Pre-IPO", "L5", 0, "", None,
                   "Private watch: AI-native cyber defense",
                   ["agentic_cyber", "private_watch"]),
    "ISOMORPHIC": ("Isomorphic Labs", "Pre-IPO", "L4", 0, "", None,
                   "Private watch: AlphaFold 3 vertical AI pharma",
                   ["ai_biopharma", "private_watch"]),
    "INSILICO": ("Insilico Medicine", "Pre-IPO", "L4", 0, "", None,
                 "Private watch: AI-discovered clinical-stage biotech",
                 ["ai_biopharma", "private_watch"]),
    "BLUENOTE": ("Bluenote", "Pre-IPO", "L5", 0, "", None,
                 "Private watch: AI-native IND & clinical regulatory automation",
                 ["ai_biopharma", "private_watch"]),
}

# Cross-tags applied idempotently to existing entries.
CROSS_THEMES: dict[str, list[str]] = {
    **{t: ["agentic_cyber"] for t in ("CRWD", "PANW", "PLTR")},
    **{
        t: ["eu_chokepoint"]
        for t in ("ASML", "SAP", "ARM", "SMEGF", "SBGSF", "STM", "IFNNY", "ABBNY")
    },
}

HEADER = """# ARF Seed Universe — monthly dynamic pool (core 45/leg + mega-IPOs + hotspots)
# Generated by scripts/build_pool_universe.py — edit that script for seed updates,
# then re-run it. Live auto-discovered IPO graduations and 3-market hotspots are
# stored in DuckDB `universe_dynamic` and merged automatically at load time.
#
# universe_version: "2027-01" — graduated ANT/SPCX/688825.SH/688836.SH out of
#   Pre-IPO and added CBRS/688795.SH/688802.SH/688801.SH/6082.HK + DATABRICKS.
#
# Fields:
#   ticker: exchange ticker (use primary listing)
#   name: display name (English + Chinese where applicable)
#   leg: US | China | Europe-ref | Pre-IPO
#   layer: L1 (Energy) | L2 (Chips) | L3 (Infra) | L4 (Models) | L5 (Apps)
#   pure_play_pct: estimated % of revenue tied to AI workloads (0-100)
#   primary_exchange: exchange code for fetcher routing
#   policy_premium: true if state-directed valuation premium applies
#   cohort: core (45/leg) | newcomer (dynamic cap 15/leg) | hotspot (TTL dynamic) | watch
#   pool: active monthly pool id (e.g. "2027-01") or null (watchlist / observation)
#   listed_at: first public listing date (rotation's "new listing" signal)
#   themes: list of thematic tags (ai_biopharma | eu_chokepoint | agentic_cyber | private_watch)
#   off_balance_sheet_stress: manual S-Flag input for material SPV/RVG guarantees
#   notes: free-text context
"""


def _base_entry(ticker: str, data: tuple, themes: list[str] | None = None) -> dict:
    name, leg, layer, pure_play, exchange, listed_at, notes = data
    entry = {
        "ticker": ticker,
        "name": name,
        "leg": leg,
        "layer": layer,
        "pure_play_pct": pure_play,
        "primary_exchange": exchange,
        "policy_premium": ticker in POLICY_PREMIUM_TICKERS,
        "cohort": "watch",
        "pool": None,
        "listed_at": listed_at,
        "themes": list(themes or []),
        "notes": notes,
    }
    if ticker in OFF_BALANCE_SHEET_STRESS_TICKERS:
        entry["off_balance_sheet_stress"] = True
    return entry


def _merge_themes(existing: list[str] | None, extra: list[str]) -> list[str]:
    out = list(existing or [])
    for tag in extra:
        if tag not in out:
            out.append(tag)
    return out


# Every ticker that should be in the pool (legacy + new) — used for idempotent
# re-runs, where already-appended entries appear in the input file.
# Note: EUROPE_TO_US entries can appear under either the legacy ticker
# (SMEGY/ABB) or the yfinance-valid replacement (SMEGF/ABBNY) on re-runs.
_EUROPE_TICKERS = set(EUROPE_TO_US) | {v[0] for v in EUROPE_TO_US.values()}
POOL_CORE_TICKERS = (
    US_CORE_LEGACY | CHINA_CORE_LEGACY
    | set(US_ADD_CORE) | set(CHINA_ADD_CORE) | _EUROPE_TICKERS
)
POOL_NEWCOMER_TICKERS = (
    CHINA_NEWCOMER_LEGACY | set(US_NEWCOMER) | set(CHINA_NEWCOMER)
)
POOL_TICKERS = POOL_CORE_TICKERS | POOL_NEWCOMER_TICKERS


def _role_for(ticker: str) -> str:
    if ticker in POOL_NEWCOMER_TICKERS:
        return "newcomer"
    return "core"


def build_universe(pool_id: str, path: Path = Path("config/universe.yaml")) -> list[dict]:
    raw = yaml.safe_load(path.open())
    entries: list[dict] = []
    seen: set[str] = set()

    for item in raw:
        ticker = str(item["ticker"])
        if ticker in GRADUATED_PREIPO_STUBS:
            continue
        seen.add(ticker)
        e = dict(item)
        e["listed_at"] = e.get("listed_at")
        if ticker in POLICY_PREMIUM_TICKERS:
            e["policy_premium"] = True
        if ticker in OFF_BALANCE_SHEET_STRESS_TICKERS:
            e["off_balance_sheet_stress"] = True
        else:
            e.pop("off_balance_sheet_stress", None)

        if ticker in POOL_TICKERS:
            e["cohort"] = _role_for(ticker)
            e["pool"] = pool_id
        else:
            e["cohort"] = "watch"
            e["pool"] = None

        if ticker in CHINA_NEWCOMER_LEGACY and e["listed_at"] is None:
            # Zhipu / MiniMax listed in HK in 2026 (approx. per registry).
            e["listed_at"] = "2026-01-01"
        if ticker in EUROPE_TO_US:
            new_ticker, note_suffix = EUROPE_TO_US[ticker]
            e["ticker"] = new_ticker
            e["name"] = note_suffix
            e["leg"] = "US"
            e["cohort"] = "core"
            e["pool"] = pool_id
            # Append once — the script is meant to be re-runnable against its
            # own output, and an unconditional append grows the note on every
            # pass until the entry is a wall of repeated suffixes.
            marker = "（原 Europe-ref，已并入 US 池）"
            notes = e.get("notes", "") or ""
            e["notes"] = notes if marker in notes else f"{notes}{marker}"
        # Pre-IPO legacy entries stay leg=Pre-IPO, cohort=watch, pool=null.
        e["themes"] = _merge_themes(e.get("themes"), CROSS_THEMES.get(e["ticker"], []))
        entries.append(e)

    # Append new entries (skip any that already exist — idempotent).
    new_sets = {
        **{t: ("core", d, []) for t, d in US_ADD_CORE.items()},
        **{t: ("core", d, []) for t, d in CHINA_ADD_CORE.items()},
        **{t: ("newcomer", d, []) for t, d in US_NEWCOMER.items()},
        **{t: ("newcomer", d, []) for t, d in CHINA_NEWCOMER.items()},
        **{t: ("watch", d, []) for t, d in US_WATCH.items()},
        **{t: ("watch", d, []) for t, d in CHINA_WATCH.items()},
        **{t: ("watch", d, []) for t, d in PREIPO_OBSERVE.items()},
        **{t: ("watch", d[:7], d[7]) for t, d in THEME_WATCH_V2.items()},
    }
    for ticker, (cohort, data, themes) in new_sets.items():
        if ticker in seen:
            continue
        merged_themes = _merge_themes(themes, CROSS_THEMES.get(ticker, []))
        e = _base_entry(ticker, data, merged_themes)
        e["cohort"] = cohort
        if cohort != "watch":
            e["pool"] = pool_id
        entries.append(e)

    return entries


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the quarterly 50/50 pool universe")
    parser.add_argument("--pool", default=POOL_ID, help="Quarter id, e.g. 2026Q3")
    parser.add_argument("--universe", type=Path, default=Path("config/universe.yaml"))
    args = parser.parse_args()

    entries = build_universe(args.pool, args.universe)
    payload = HEADER + "\n" + yaml.safe_dump(
        entries, sort_keys=False, allow_unicode=True, default_flow_style=False
    )
    args.universe.write_text(payload, encoding="utf-8")

    from collections import Counter

    counts = Counter((e["leg"], e.get("cohort"), e.get("pool")) for e in entries)
    print(f"Wrote {len(entries)} entries to {args.universe} (pool={args.pool})")
    for key in sorted(counts):
        print(f"  {key[0]:10} cohort={str(key[1]):9} pool={str(key[2]):7} n={counts[key]}")


if __name__ == "__main__":
    main()
