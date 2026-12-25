"""Self-contained HTML flagship memo renderer (EN / ZH, print-to-PDF ready)."""

from __future__ import annotations

import contextlib
import math
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal

import pandas as pd
from jinja2 import Environment, FileSystemLoader

from arf.value_chain import simulate_counterfactual

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
DEFAULT_VALUE_CHAIN_PATH = Path(__file__).resolve().parents[1] / "config" / "value_chain.yaml"

_MISSING = "—"


def _to_float(value: object) -> float | None:
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, bool):
        return None
    if hasattr(value, "item") and not isinstance(value, (bytes, bytearray)):
        with contextlib.suppress(ValueError, TypeError):
            value = value.item()
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, (int, float)):
        result = float(value)
        if pd.isna(result) or not math.isfinite(result):
            return None
        return 0.0 if result == 0.0 else result
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            result = float(text)
        except ValueError:
            return None
        if not math.isfinite(result):
            return None
        return 0.0 if result == 0.0 else result
    return None


def _to_bool(value: object) -> bool:
    if value is None or value is pd.NA or value is pd.NaT:
        return False
    if hasattr(value, "item") and not isinstance(value, (bytes, bytearray)):
        with contextlib.suppress(ValueError, TypeError):
            value = value.item()
    if isinstance(value, float) and (pd.isna(value) or not math.isfinite(value)):
        return False
    return bool(value)


def _to_text(value: object) -> str:
    if value is None or value is pd.NA or value is pd.NaT:
        return _MISSING
    if hasattr(value, "item") and not isinstance(value, (bytes, bytearray)):
        with contextlib.suppress(ValueError, TypeError):
            value = value.item()
    if isinstance(value, float) and (pd.isna(value) or not math.isfinite(value)):
        return _MISSING
    if isinstance(value, Decimal) and not value.is_finite():
        return _MISSING
    text = str(value).strip()
    return text if text else _MISSING


def _fmt_num(value: object, decimals: int = 1) -> str:
    num = _to_float(value)
    if num is None:
        return _MISSING
    return f"{num:.{decimals}f}"


def _fmt_int(value: object) -> str:
    num = _to_float(value)
    if num is None:
        return _MISSING
    return f"{int(round(num)):,}"


def _fmt_pct(value: object, decimals: int = 1, *, signed: bool = False) -> str:
    num = _to_float(value)
    if num is None:
        return _MISSING
    pct = num * 100.0
    if signed:
        return f"{pct:+.{decimals}f}%"
    return f"{pct:.{decimals}f}%"


def _fmt_multiple(value: object, decimals: int = 1) -> str:
    num = _to_float(value)
    if num is None:
        return _MISSING
    return f"{num:.{decimals}f}x"


def _fmt_decile(value: object) -> str:
    num = _to_float(value)
    if num is None:
        return _MISSING
    return f"D{int(round(num))}"


def _fmt_usd(value: object) -> str:
    num = _to_float(value)
    if num is None:
        return _MISSING
    sign = "-" if num < 0 else ""
    abs_val = abs(num)
    if abs_val >= 1e12:
        return f"{sign}${abs_val / 1e12:.2f}T"
    if abs_val >= 1e9:
        return f"{sign}${abs_val / 1e9:.2f}B"
    if abs_val >= 1e6:
        return f"{sign}${abs_val / 1e6:.1f}M"
    if abs_val >= 1e3:
        return f"{sign}${abs_val / 1e3:.1f}K"
    return f"{sign}${abs_val:,.0f}"


def _records(frame: pd.DataFrame | None) -> list[dict[str, object]]:
    if frame is None or frame.empty:
        return []
    return [{str(k): v for k, v in rec.items()} for rec in frame.to_dict(orient="records")]


def _safe_sum(frame: pd.DataFrame | None, column: str) -> int:
    if frame is None or frame.empty or column not in frame.columns:
        return 0
    total = 0.0
    for val in frame[column].tolist():
        num = _to_float(val)
        if num is not None:
            total += num
    return int(round(total))


def default_shock_scenarios(
    value_chain_path: Path = DEFAULT_VALUE_CHAIN_PATH,
) -> list[dict[str, object]]:
    """Compute default deterministic 3-pole causal shock scenarios (18m horizon).

    Returns an empty list cleanly if the value-chain YAML file does not exist.
    """

    if not value_chain_path.exists():
        return []

    specs: list[dict[str, object]] = [
        {
            "id": "eu_l2_euv_bottleneck",
            "source": "EU:L2",
            "magnitude": -0.40,
            "direction": "downstream",
            "horizon_months": 18,
            "title_en": "EU:L2 -40% Downstream EUV Bottleneck",
            "title_zh": "EU:L2 -40% 下游 EUV 光刻瓶颈传导",
            "description_en": (
                "18-month downstream shock propagation from an EU lithography "
                "supply disruption (-40%) across US and China chips, cloud, "
                "foundation models, and application layers."
            ),
            "description_zh": (
                "欧盟光刻设备（EU:L2）供给受限 -40%，在 18 个月内向美中芯片、"
                "云基础设施、基础模型及应用层的下游确定性传导。"
            ),
        },
        {
            "id": "us_l3_credit_squeeze",
            "source": "US:L3",
            "magnitude": -0.25,
            "direction": "upstream",
            "horizon_months": 18,
            "title_en": "US:L3 -25% Upstream Credit Squeeze",
            "title_zh": "US:L3 -25% 上游算力信贷紧缩传导",
            "description_en": (
                "18-month upstream shock propagation from a US hyperscaler/cloud "
                "capex contraction (-25%) back into power, HBM, optics, and "
                "EU lithography chokepoints."
            ),
            "description_zh": (
                "美国云基础设施（US:L3）资本开支收缩 -25%，在 18 个月内向上游"
                "电力、HBM、光模块及欧盟光刻瓶颈的反向传导。"
            ),
        },
    ]

    scenarios: list[dict[str, object]] = []
    for spec in specs:
        timeline = simulate_counterfactual(
            str(spec["source"]),
            float(spec["magnitude"]),
            value_chain_path,
            horizon_months=int(spec["horizon_months"]),
            direction=spec["direction"],  # type: ignore[arg-type]
        )
        rows: list[dict[str, object]] = []
        affected: set[str] = set()
        for month in sorted(timeline):
            for node, impact in sorted(timeline[month].items()):
                affected.add(node)
                rows.append({"month": int(month), "node": node, "impact": float(impact)})
        scenarios.append(
            {
                **spec,
                "timeline": timeline,
                "rows": rows,
                "affected_nodes": len(affected),
            }
        )
    return scenarios


def _labels(lang: Literal["en", "zh"]) -> dict[str, str]:
    if lang == "zh":
        return {
            "eyebrow": "ARF 2.0 · 确定性量化与供应链研究简报",
            "snapshot_date": "快照日期",
            "doc_title": "ARF 2.0 季度研究简报 — AI 供应链、偿付能力与垂直 S 曲线",
            "doc_subtitle": (
                "覆盖美、中、欧三极 AI 产业链估值泡沫（★ Froth）与资产负债表偿付压力"
                "（⚠ S-Flag）的确定性横截面快照、主题分层及 18 个月因果冲击推演。"
            ),
            "kpi_covered": "覆盖公司数",
            "kpi_froth": "★ 泡沫警示 (Froth)",
            "kpi_sflag": "⚠ 偿付预警 (S-Flag)",
            "kpi_themes": "活跃主题数",
            "s1_title": "三极横向对比（美 / 中 / 欧）",
            "s1_note": "各市场按独立分位池打分，不跨市场混排；展示各分组中位 ARF、估值/暴露得分及风险标志计数。",
            "s2_title": "★ Froth 与 ⚠ S-Flag 风险矩阵及预警名单",
            "s2_note": "★ Froth 衡量估值过度拉伸（D1 且 ROE < CoE 且 P/S > 25）；⚠ S-Flag 衡量 Eco-Mesh 2/3 项偿付压力触发；汇总范围涵盖核心池（Core）+ 新秀池（Newcomer）已评分标的。",
            "s2_matrix_title": "泡沫 × 偿付压力分布矩阵（核心池 + 新秀池）",
            "s2_flagged_title": "当期触发预警标的清单",
            "s3_title": "主题分层与五层垂直 S 曲线",
            "s3_note": "自由现金流（FCF）已统一按报表币种汇率折算为美元中位数，避免 ADR 跨币种失真。",
            "s3_themes_title": "主题分层汇总",
            "s3_scurves_title": "五层垂直 S 曲线（美元 FCF 与三年营收复合增速）",
            "s3_vc_title": "双价值链层级总市值快照（USD）",
            "s4_title": "确定性三极因果冲击推演（18 个月）",
            "s4_note": "基于 config/value_chain.yaml 中的有向无环图（DAG）、传导弹性与替代滞后月数执行零随机性推演。",
            "s5_eyebrow": "ARF 2.0 · 机构顾问与技术尽调服务单页",
            "s5_title": "一页式顾问与技术尽调 Tear-Sheet",
            "s5_subtitle": "面向家族办公室（SFO）、产业资本与早期风投的 Layer 1 确定性技术与财务尽调产品。",
            "gov_title": "确定性治理声明（Zero LLM Discretion on Gates）",
            "gov_body_1": (
                "ARF 所有评分阈值、泡沫标志（★ Froth）、偿付压力标志（⚠ S-Flag）及尽调否决门禁"
                "（GO / CONDITIONAL / NO_GO）均由确定性 Python / Pydantic 规则计算产出。"
            ),
            "gov_body_2": (
                "大语言模型（LLM）仅用于辅助文字摘要与结构化材料梳理，严禁修改定量得分、"
                "绕过关键否决项（Critical Veto）或替代人工投委会决策。"
            ),
            "gate_table_title": "核心确定性门禁与风控规则",
            "col_leg": "市场极",
            "col_cohort": "分组",
            "col_count": "公司数",
            "col_median_arf": "ARF 中位数",
            "col_median_v": "V 分中位数",
            "col_median_e": "E 分中位数",
            "col_froth_count": "★ Froth 数",
            "col_sflag_count": "⚠ S-Flag 数",
            "col_ticker": "代码",
            "col_name": "公司名称",
            "col_layer": "层级",
            "col_layer_name": "层级名称",
            "col_arf": "ARF",
            "col_decile": "分位档",
            "col_flags": "风险标志",
            "col_roe": "ROE",
            "col_ps": "P/S",
            "col_nd_ebitda": "净债/EBITDA",
            "col_icov": "利息覆盖",
            "col_theme": "主题",
            "col_rev_cagr": "3年营收 CAGR",
            "col_fcf_usd": "中位 FCF (USD)",
            "col_mcap_usd": "总市值 (USD)",
            "col_month": "时点",
            "col_node": "节点",
            "col_impact": "冲击幅度",
            "col_magnitude": "相对强度",
            "col_gate": "门禁项",
            "col_rule": "确定性规则",
            "col_action": "输出动作",
            "badge_froth": "★ Froth",
            "badge_sflag": "⚠ S-Flag",
            "yes": "是",
            "no": "否",
            "empty_rows": "当前快照暂无数据。",
            "empty_flagged": "当期无标的触发 ★ Froth 或 ⚠ S-Flag。",
            "empty_themes": "当前快照暂无主题标签匹配记录。",
            "empty_shocks": "未找到可用的价值链拓扑配置，跳过冲击推演。",
            "months_unit": " 个月",
            "affected_nodes": "受波及节点",
            "dir_downstream": "下游传导",
            "dir_upstream": "上游传导",
            "footer_left": "ARF 2.0 离线自包含简报 · 由 arf.memo_render 确定性生成 · 零外部 CDN 依赖",
            "footer_right": "仅供内部研究与尽调参考，不构成任何投资建议或要约。",
        }
    return {
        "eyebrow": "ARF 2.0 · Deterministic Quant & Supply-Chain Research",
        "snapshot_date": "Snapshot Date",
        "doc_title": "ARF 2.0 Quarterly Intelligence Briefing — AI Supply Chain, Solvency & Vertical S-Curves",
        "doc_subtitle": (
            "Cross-sectional valuation froth (★ Froth) and balance-sheet solvency stress "
            "(⚠ S-Flag) across the US, China, and Europe AI value chains, paired with theme "
            "cohorts and deterministic 18-month causal shock propagation."
        ),
        "kpi_covered": "Companies Covered",
        "kpi_froth": "Froth Count",
        "kpi_sflag": "S-Flag Count",
        "kpi_themes": "Active Themes",
        "s1_title": "3-Pole Comparison (US / China / Europe)",
        "s1_note": (
            "Each leg is percentile-ranked independently within its own peer pool; "
            "medians summarize AI exposure (E), valuation stretch (V), and active risk flags."
        ),
        "s2_title": "Froth vs. S-Flag Risk Matrix & Active Flagged Names",
        "s2_note": (
            "★ Froth identifies extreme valuation stretch (D1 with ROE < CoE and P/S > 25); "
            "⚠ S-Flag marks Eco-Mesh 2-of-3 solvency stress triggers. "
            "Includes both Core + Newcomer scored cohorts."
        ),
        "s2_matrix_title": "Risk Matrix (Core + Newcomer Cohorts)",
        "s2_flagged_title": "Active Flagged Names",
        "s3_title": "Theme Cohorts & 5-Layer Vertical S-Curves",
        "s3_note": (
            "Median free cash flow is normalized to USD using reporting-currency FX "
            "(financial_fx_usd) so ADR issuers are never distorted by trading currency."
        ),
        "s3_themes_title": "Theme Cohort Summary",
        "s3_scurves_title": "5-Layer Vertical S-Curves (USD FCF & 3yr Revenue CAGR)",
        "s3_vc_title": "Value-Chain Market-Cap Snapshot (USD)",
        "s4_title": "Deterministic 3-Pole Causal Shock Scenarios (18m Horizon)",
        "s4_note": (
            "Zero-randomness propagation over the versioned DAG in config/value_chain.yaml, "
            "applying signed elasticities and substitution lag months."
        ),
        "s5_eyebrow": "ARF 2.0 · Institutional Advisory & Technical DD",
        "s5_title": "1-Page Advisory & Technical DD Tear-Sheet",
        "s5_subtitle": (
            "Layer 1 deterministic diligence and advisory offerings tailored for "
            "Single-Family Offices (SFOs), corporate venture, and early-stage investors."
        ),
        "gov_title": "Deterministic Governance Guarantee (No LLM Discretion on Gates)",
        "gov_body_1": (
            "Every ARF score threshold, froth trigger (★ Froth), solvency flag (⚠ S-Flag), "
            "and diligence verdict gate (GO / CONDITIONAL / NO_GO) is computed strictly by "
            "deterministic Python / Pydantic logic."
        ),
        "gov_body_2": (
            "No LLM holds discretion over numeric gates, critical veto overrides, or "
            "investment-committee sign-offs. Model assistance is strictly bounded to "
            "read-only prose synthesis."
        ),
        "gate_table_title": "Core Deterministic Risk & Diligence Gates",
        "col_leg": "Leg",
        "col_cohort": "Cohort",
        "col_count": "Count",
        "col_median_arf": "Median ARF",
        "col_median_v": "Median V",
        "col_median_e": "Median E",
        "col_froth_count": "★ Froth",
        "col_sflag_count": "⚠ S-Flag",
        "col_ticker": "Ticker",
        "col_name": "Name",
        "col_layer": "Layer",
        "col_layer_name": "Layer Name",
        "col_arf": "ARF",
        "col_decile": "Decile",
        "col_flags": "Flags",
        "col_roe": "ROE",
        "col_ps": "P/S",
        "col_nd_ebitda": "Net Debt/EBITDA",
        "col_icov": "Int. Cov.",
        "col_theme": "Theme",
        "col_rev_cagr": "3yr Rev CAGR",
        "col_fcf_usd": "Median FCF (USD)",
        "col_mcap_usd": "Market Cap (USD)",
        "col_month": "Horizon",
        "col_node": "Node",
        "col_impact": "Impact",
        "col_magnitude": "Magnitude",
        "col_gate": "Gate",
        "col_rule": "Deterministic Rule",
        "col_action": "Output Action",
        "badge_froth": "★ Froth",
        "badge_sflag": "⚠ S-Flag",
        "yes": "Yes",
        "no": "No",
        "empty_rows": "No rows available for this snapshot.",
        "empty_flagged": "No US/China names carry active ★ Froth or ⚠ S-Flag triggers on this date.",
        "empty_themes": "No theme-cohort matches for this snapshot.",
        "empty_shocks": "No shock scenarios available (value-chain config missing or empty).",
        "months_unit": "m",
        "affected_nodes": "Affected nodes",
        "dir_downstream": "Downstream",
        "dir_upstream": "Upstream",
        "footer_left": "ARF 2.0 Self-Contained Briefing · Generated deterministically via arf.memo_render · Zero external CDNs",
        "footer_right": "For institutional research and diligence only. Not investment advice.",
    }


def _tearsheet_offers(lang: Literal["en", "zh"]) -> list[dict[str, object]]:
    if lang == "zh":
        return [
            {
                "tier": "LAYER 1 · OFFER 01",
                "name": "48 小时红旗套壳审计 (48-Hr Red-Flag Wrapper Audit)",
                "price": "HK$25k–40k",
                "featured": False,
                "bullets": [
                    "核查基础模型 API 套壳比例与真实自研技术壁垒。",
                    "识别数据闭环缺失、评测口径污染及单位经济性风险。",
                    "交付标准化红旗清单与是否进入深度尽调的门禁建议。",
                ],
                "sla": "交付周期：48 小时 · 固定费用",
            },
            {
                "tier": "LAYER 1 · OFFER 02",
                "name": "深度技术与评测尽调 (Deep Technical & Eval DD)",
                "price": "HK$80k–150k",
                "featured": True,
                "bullets": [
                    "执行 10 维权重计分卡（含湿实验/评测基准复核）。",
                    "验证算力成本曲线、毛利结构与供应链上游 chokepoint 暴露。",
                    "产出附带 Critical Veto 审计轨迹的投委会级尽调报告。",
                ],
                "sla": "交付周期：10–14 个工作日 · 固定费用",
            },
            {
                "tier": "LAYER 1 · OFFER 03",
                "name": "常年家办/风投顾问 (Retained SFO/Venture Advisor)",
                "price": "HK$40k–60k/mo + carry/co-invest",
                "featured": False,
                "bullets": [
                    "每周交付 ARF 2.0 三极增量异动简报（含 Froth/S-Flag 切换）。",
                    "持续追踪组合标的偿付指标、估值拉伸度与因果冲击传导。",
                    "按需介入项目筛选、技术复核与投后里程碑审计。",
                ],
                "sla": "合作模式：月度顾问费 + 跟投/Carry 机制",
            },
        ]
    return [
        {
            "tier": "LAYER 1 · OFFER 01",
            "name": "48-Hr Red-Flag Wrapper Audit",
            "price": "HK$25k–40k",
            "featured": False,
            "bullets": [
                "Rapid architectural check separating thin API wrappers from durable IP.",
                "Flags benchmark leakage, missing proprietary data loops, and unit-cost gaps.",
                "Produces a binary proceed / pause red-flag memo for deal leads.",
            ],
            "sla": "Turnaround: 48 hours · Fixed fee",
        },
        {
            "tier": "LAYER 1 · OFFER 02",
            "name": "Deep Technical & Eval DD",
            "price": "HK$80k–150k",
            "featured": True,
            "bullets": [
                "Full 10-criterion weighted scorecard including wet-lab / eval reproducibility.",
                "Unit-economics, compute-cost curve, and upstream chokepoint stress test.",
                "IC-ready dossier with auditable Critical Veto and scoring provenance.",
            ],
            "sla": "Turnaround: 10–14 business days · Fixed fee",
        },
        {
            "tier": "LAYER 1 · OFFER 03",
            "name": "Retained SFO/Venture Advisor",
            "price": "HK$40k–60k/mo + carry/co-invest",
            "featured": False,
            "bullets": [
                "Weekly ARF 2.0 delta briefings tracking ★ Froth and ⚠ S-Flag transitions.",
                "Ongoing portfolio monitoring across leverage, valuation, and shock scenarios.",
                "On-call technical screening and post-investment milestone verification.",
            ],
            "sla": "Engagement: Monthly retainer + carry/co-invest option",
        },
    ]


def _governance_gates(lang: Literal["en", "zh"]) -> list[dict[str, str]]:
    if lang == "zh":
        return [
            {
                "name": "★ Froth Flag",
                "rule": "Decile = D1 AND ROE < Cost of Equity AND P/S > 25",
                "action": "标记估值泡沫警示，严禁脱离盈利质量追高。",
            },
            {
                "name": "⚠ S-Flag (Eco-Mesh)",
                "rule": "3 项偿付压力指标中触发 ≥ 2 项（高杠杆/低利息覆盖/负 FCF）",
                "action": "触发资产负债表警示，纳入每周异动追踪。",
            },
            {
                "name": "Critical Veto Gate",
                "rule": "10 维尽调计分卡任一关键否决项不达标",
                "action": "确定性输出 NO_GO，LLM 无权覆写或豁免。",
            },
        ]
    return [
        {
            "name": "★ Froth Flag",
            "rule": "Decile = D1 AND ROE < Cost of Equity AND P/S > 25",
            "action": "Applies valuation-stretch warning; blocks unadjusted momentum framing.",
        },
        {
            "name": "⚠ S-Flag (Eco-Mesh)",
            "rule": "2-of-3 solvency stress triggers (leverage, interest coverage, FCF burn)",
            "action": "Raises balance-sheet stress alert and enrolls ticker in weekly delta log.",
        },
        {
            "name": "Critical Veto Gate",
            "rule": "Any critical diligence criterion below mandatory pass threshold",
            "action": "Deterministically emits NO_GO; zero LLM override or discretion permitted.",
        },
    ]


def _format_shock_scenarios(
    scenarios: list[dict[str, object]],
    lang: Literal["en", "zh"],
    labels: dict[str, str],
) -> list[dict[str, object]]:
    formatted: list[dict[str, object]] = []
    for sc in scenarios:
        direction = str(sc.get("direction", "downstream"))
        direction_label = (
            labels["dir_upstream"] if direction == "upstream" else labels["dir_downstream"]
        )
        title = str(
            sc.get("title_zh" if lang == "zh" else "title_en")
            or sc.get("title")
            or f"{sc.get('source', _MISSING)}"
        )
        description = str(
            sc.get("description_zh" if lang == "zh" else "description_en")
            or sc.get("description")
            or ""
        )
        raw_rows = sc.get("rows")
        if not isinstance(raw_rows, list) and isinstance(sc.get("timeline"), dict):
            raw_rows = [
                {"month": month, "node": node, "impact": impact}
                for month, nodes in sorted(sc["timeline"].items())
                for node, impact in sorted(nodes.items())
            ]
        formatted_rows: list[dict[str, object]] = []
        for entry in raw_rows or []:
            impact = _to_float(entry.get("impact"))
            month_val = _to_float(entry.get("month"))
            if impact is None:
                impact_fmt = _MISSING
                width = 0.0
                impact_class = "impact-neutral"
                bar_class = "neutral"
            elif impact == 0.0:
                impact_fmt = f"{impact * 100:+.1f}%"
                width = 0.0
                impact_class = "impact-neutral"
                bar_class = "neutral"
            elif impact < 0.0:
                impact_fmt = f"{impact * 100:+.1f}%"
                width = min(100.0, max(4.0, abs(impact) * 100.0))
                impact_class = "impact-neg"
                bar_class = "neg"
            else:
                impact_fmt = f"{impact * 100:+.1f}%"
                width = min(100.0, max(4.0, abs(impact) * 100.0))
                impact_class = "impact-pos"
                bar_class = "pos"
            formatted_rows.append(
                {
                    "month_fmt": f"M+{int(round(month_val))}" if month_val is not None else _MISSING,
                    "node": _to_text(entry.get("node")),
                    "impact_fmt": impact_fmt,
                    "bar_width_pct": f"{width:.1f}",
                    "impact_class": impact_class,
                    "bar_class": bar_class,
                }
            )
        mag = _to_float(sc.get("magnitude"))
        mag_fmt = f"{mag * 100:+.0f}%" if mag is not None else _MISSING
        horizon = _to_float(sc.get("horizon_months"))
        affected = _to_float(sc.get("affected_nodes"))
        formatted.append(
            {
                "id": _to_text(sc.get("id")),
                "source": _to_text(sc.get("source")),
                "magnitude_fmt": mag_fmt,
                "direction_label": direction_label,
                "horizon_months": int(round(horizon)) if horizon is not None else _MISSING,
                "affected_nodes": int(round(affected)) if affected is not None else 0,
                "title": title,
                "description": description,
                "rows": formatted_rows,
            }
        )
    return formatted


def render_flagship_memo_html(
    as_of: date,
    three_pole: pd.DataFrame,
    froth_solvency: pd.DataFrame,
    themes: pd.DataFrame,
    vertical_scurves: pd.DataFrame,
    value_chain: pd.DataFrame,
    flagged_names: pd.DataFrame,
    *,
    lang: Literal["en", "zh"] = "en",
    include_tearsheet: bool = True,
    shock_scenarios: list[dict[str, object]] | None = None,
) -> str:
    """Render the self-contained ARF 2.0 HTML flagship memo (strictly XSS-escaped)."""

    if lang not in ("en", "zh"):
        raise ValueError(f"Unsupported lang {lang!r}; expected 'en' or 'zh'")

    labels = _labels(lang)
    scenarios = default_shock_scenarios() if shock_scenarios is None else shock_scenarios

    three_pole_rows = [
        {
            "leg": _to_text(r.get("leg")),
            "cohort": _to_text(r.get("cohort")),
            "company_count": _fmt_int(r.get("company_count")),
            "median_arf": _fmt_num(r.get("median_arf"), 1),
            "median_v_score": _fmt_num(r.get("median_v_score"), 1),
            "median_e_score": _fmt_num(r.get("median_e_score"), 1),
            "froth_count": _fmt_int(r.get("froth_count")),
            "s_flag_count": _fmt_int(r.get("s_flag_count")),
        }
        for r in _records(three_pole)
    ]

    froth_solvency_rows = [
        {
            "leg": _to_text(r.get("leg")),
            "froth": _to_bool(r.get("froth")),
            "solvency_stress": _to_bool(r.get("solvency_stress")),
            "company_count": _fmt_int(r.get("company_count")),
            "median_arf": _fmt_num(r.get("median_arf"), 1),
        }
        for r in _records(froth_solvency)
    ]

    flagged_rows = [
        {
            "ticker": _to_text(r.get("ticker")),
            "name": _to_text(r.get("name")),
            "leg": _to_text(r.get("leg")),
            "cohort": _to_text(r.get("cohort")),
            "layer": _to_text(r.get("layer")),
            "arf": _fmt_num(r.get("arf"), 1),
            "decile": _fmt_decile(r.get("decile")),
            "froth_flag": _to_bool(r.get("froth_flag")),
            "solvency_stress_flag": _to_bool(r.get("solvency_stress_flag")),
            "roe": _fmt_pct(r.get("roe"), 1),
            "ps_ratio": _fmt_multiple(r.get("ps_ratio"), 1),
            "net_debt_to_ebitda": _fmt_multiple(r.get("net_debt_to_ebitda"), 2),
            "interest_coverage": _fmt_multiple(r.get("interest_coverage"), 1),
        }
        for r in _records(flagged_names)
    ]

    theme_rows = [
        {
            "theme": _to_text(r.get("theme")),
            "leg": _to_text(r.get("leg")),
            "company_count": _fmt_int(r.get("company_count")),
            "median_arf": _fmt_num(r.get("median_arf"), 1),
            "s_flag_count": _fmt_int(r.get("s_flag_count")),
        }
        for r in _records(themes)
    ]

    scurve_rows = [
        {
            "leg": _to_text(r.get("leg")),
            "layer": _to_text(r.get("layer")),
            "company_count": _fmt_int(r.get("company_count")),
            "median_arf": _fmt_num(r.get("median_arf"), 1),
            "median_revenue_3yr_cagr": _fmt_pct(r.get("median_revenue_3yr_cagr"), 1, signed=True),
            "median_free_cash_flow_usd": _fmt_usd(r.get("median_free_cash_flow_usd")),
            "froth_count": _fmt_int(r.get("froth_count")),
            "s_flag_count": _fmt_int(r.get("s_flag_count")),
        }
        for r in _records(vertical_scurves)
    ]

    value_chain_rows = [
        {
            "leg": _to_text(r.get("leg")),
            "layer": _to_text(r.get("layer")),
            "layer_name": _to_text(r.get("layer_name")),
            "market_cap_usd": _fmt_usd(r.get("market_cap_usd")),
        }
        for r in _records(value_chain)
    ]

    companies_covered = _safe_sum(three_pole, "company_count")
    if three_pole is not None and not three_pole.empty and "froth_count" in three_pole.columns:
        froth_count = _safe_sum(three_pole, "froth_count")
    else:
        froth_count = sum(1 for row in flagged_rows if row["froth_flag"])
    if three_pole is not None and not three_pole.empty and "s_flag_count" in three_pole.columns:
        s_flag_count = _safe_sum(three_pole, "s_flag_count")
    else:
        s_flag_count = sum(1 for row in flagged_rows if row["solvency_stress_flag"])

    if themes is not None and not themes.empty and "theme" in themes.columns:
        active_themes = int(
            themes["theme"].dropna().astype(str).str.strip().replace("", pd.NA).dropna().nunique()
        )
    else:
        active_themes = 0

    kpis = [
        {"label": labels["kpi_covered"], "value": f"{companies_covered:,}", "tone": "navy"},
        {"label": labels["kpi_froth"], "value": f"{froth_count:,}", "tone": "froth"},
        {"label": labels["kpi_sflag"], "value": f"{s_flag_count:,}", "tone": "sflag"},
        {"label": labels["kpi_themes"], "value": f"{active_themes:,}", "tone": "navy"},
    ]

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template("flagship_memo.html")
    return template.render(
        lang=lang,
        html_lang="zh-Hans" if lang == "zh" else "en",
        as_of=as_of.isoformat(),
        labels=labels,
        kpis=kpis,
        three_pole_rows=three_pole_rows,
        froth_solvency_rows=froth_solvency_rows,
        flagged_rows=flagged_rows,
        theme_rows=theme_rows,
        scurve_rows=scurve_rows,
        value_chain_rows=value_chain_rows,
        shock_scenarios=_format_shock_scenarios(scenarios, lang, labels),
        include_tearsheet=include_tearsheet,
        tearsheet_offers=_tearsheet_offers(lang),
        governance_gates=_governance_gates(lang),
    )
