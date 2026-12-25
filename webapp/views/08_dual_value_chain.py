"""双价值链 — 美系 vs 中系 AI 价值链五层市值对比。

数据来源：weekly pipeline 的 value_chain 阶段（见 arf/value_chain.py + config/
value_chain.yaml），公开公司按当周收盘市值实时计算，未上市公司按人工维护的最近
估值静态计入。若数据库里还没有快照（例如全新本地环境、尚未跑过一次 pipeline），
回退展示《全球 AI 双价值链格局下的投资决策参考》（2026-06-07）截至 2026-06-05
收盘的静态参考数据。
"""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from webapp import data
from webapp.mobile import inject_mobile_css, show_plotly
from webapp.ui import get_current_lang, tr

_REPO_ROOT = Path(__file__).resolve().parents[2]

is_en = get_current_lang() == "en"

st.set_page_config(page_title=tr("ARF — 双价值链", "ARF — Dual Value Chain"), layout="wide")
inject_mobile_css()

_LEGEND_BELOW = dict(orientation="h", yanchor="top", y=-0.25, xanchor="left", x=0, font=dict(size=11))

st.title(tr("双价值链市值对比", "Dual Value Chain — Market Cap Comparison"))

# ── 静态回退数据（2026-06-05 收盘，来自原始报告）─────────────────────────────
_FALLBACK_LAYERS = [
    {
        "layer": tr("L1 能源", "L1 Energy"),
        "us": 0.60, "cn": 0.20,
        "us_names": tr(
            "NextEra、Williams、GE Vernova、西门子能源、施耐德",
            "NextEra, Williams, GE Vernova, Siemens Energy, Schneider Electric",
        ),
        "cn_names": tr(
            "宁德时代（A+H）、中恒电气（A股）；国家电网未上市，不计",
            "CATL (A+H), Zhongheng Electric (A-share); State Grid is unlisted and not counted",
        ),
    },
    {
        "layer": tr("L2 芯片与设备", "L2 Chips & Equipment"),
        "us": 9.7, "cn": 0.36,
        "us_names": tr(
            "NVDA 4.97T、TSMC 1.95T、AVGO 1.83T、ASML 4,850亿、AMD 2,800亿、INTC 1,900亿",
            "NVDA $4.97T, TSMC $1.95T, AVGO $1.83T, ASML $485B, AMD $280B, INTC $190B",
        ),
        "cn_names": tr(
            "华为 ~2,000亿（未上市估值）、中芯国际 850亿（A+H）、寒武纪 750亿（A股）；海光（A股）未计",
            "Huawei ~$200B (private valuation), SMIC $85B (A+H), Cambricon $75B (A-share); "
            "Hygon (A-share) not counted",
        ),
    },
    {
        "layer": tr("L3 基础设施", "L3 Infrastructure"),
        "us": 12.31, "cn": 0.90,
        "us_names": tr(
            "GOOGL 4.63T、MSFT 3.11T、AMZN 2.87T、META 1.55T、EQIX+DLR ~1,500亿",
            "GOOGL $4.63T, MSFT $3.11T, AMZN $2.87T, META $1.55T, EQIX+DLR ~$150B",
        ),
        "cn_names": tr(
            "腾讯 5,475亿（港股）、阿里 3,030亿（美+港）、百度 ~370亿（美+港）、万国数据+世纪互联 ~130亿（美股中概）",
            "Tencent $547.5B (HK), Alibaba $303B (US+HK), Baidu ~$37B (US+HK), "
            "GDS+VNET ~$13B (US-listed China ADRs)",
        ),
    },
    {
        "layer": tr("L4 基础模型", "L4 Foundation Models"),
        "us": 1.97, "cn": 0.18,
        "us_names": tr(
            "Anthropic 9,000亿、OpenAI 8,520亿、xAI ~2,000亿、Mistral ~150亿（私募估值）",
            "Anthropic $900B, OpenAI $852B, xAI ~$200B, Mistral ~$15B (private valuations)",
        ),
        "cn_names": tr(
            "智谱 ~800亿（港股）、MiniMax 338亿（港股）、DeepSeek ~450亿、月之暗面 ~180亿（未上市）",
            "Zhipu ~$80B (HK), MiniMax $33.8B (HK), DeepSeek ~$45B, Moonshot AI ~$18B (private)",
        ),
    },
    {
        "layer": tr("L5 应用与物理 AI", "L5 Applications & Physical AI"),
        "us": 5.2, "cn": 0.55,
        "us_names": tr(
            "AAPL 4.53T、SAP ~3,300亿、Salesforce ~2,600亿、ABB+KUKA+UR ~700亿",
            "AAPL $4.53T, SAP ~$330B, Salesforce ~$260B, ABB+KUKA+UR ~$70B",
        ),
        "cn_names": tr(
            "字节跳动 5,500亿（未上市估值）；美团（港股）、小鹏（美+港）、优必选（港股）、宇树未细列",
            "ByteDance $550B (private valuation); Meituan (HK), XPeng (US+HK), UBTech (HK), "
            "Unitree not itemised",
        ),
    },
]

_LAYER_EN = {
    "L1": "L1 Energy",
    "L2": "L2 Chips & Equipment",
    "L3": "L3 Infrastructure",
    "L4": "L4 Foundation Models",
    "L5": "L5 Applications & Physical AI",
}


def _layer_label(name: str) -> str:
    """Canonical layer label (L1–L5) in the active language."""
    if not is_en:
        return name
    return _LAYER_EN.get(str(name)[:2], name)


def _fmt_t(v: float) -> str:
    return f"${v:.2f}T" if v < 1 else f"${v:.4g}T"


def _fmt_gap(us: float, cn: float) -> str:
    if not cn:
        return "—"
    return f"{us / cn:.1f}×"


def _names_from_constituents(constituents_json: str) -> str:
    try:
        items = json.loads(constituents_json) if constituents_json else []
    except (TypeError, ValueError):
        return ""
    if not isinstance(items, list):
        return ""
    parts = []
    for c in items:
        if not isinstance(c, dict):
            continue
        cap = c.get("market_cap_usd")
        cap_val = float(cap) if cap is not None and pd.notna(cap) else 0.0
        parts.append(f"{c.get('name', '—')} {_fmt_t(cap_val / 1e12)}")
    return tr("、", ", ").join(parts)


# ── 加载数据：优先用 DB 里 pipeline 算出的快照，没有则回退静态数据 ────────────
vc_df = data.load_value_chain()
using_live = not vc_df.empty

if using_live:
    as_of = pd.Timestamp(vc_df["as_of_date"].iloc[0]).date()
    us_rows = vc_df[vc_df["leg"] == "US"].set_index("layer")
    cn_rows = vc_df[vc_df["leg"] == "China"].set_index("layer")
    layers = []
    for layer_code in ["L1", "L2", "L3", "L4", "L5"]:
        u = us_rows.loc[layer_code] if layer_code in us_rows.index else None
        c = cn_rows.loc[layer_code] if layer_code in cn_rows.index else None
        us_cap = float(u["market_cap_usd"]) if (u is not None and pd.notna(u["market_cap_usd"])) else 0.0
        cn_cap = float(c["market_cap_usd"]) if (c is not None and pd.notna(c["market_cap_usd"])) else 0.0
        raw_name = (u["layer_name"] if u is not None else c["layer_name"]) if (u is not None or c is not None) else layer_code
        layer_name = str(raw_name) if (raw_name is not None and pd.notna(raw_name) and str(raw_name).strip()) else layer_code
        layers.append({
            "layer": layer_name,
            "us": us_cap / 1e12,
            "cn": cn_cap / 1e12,
            "us_names": _names_from_constituents(u["constituents_json"]) if u is not None else "",
            "cn_names": _names_from_constituents(c["constituents_json"]) if c is not None else "",
        })
    total_us = sum(r["us"] for r in layers)
    total_cn = sum(r["cn"] for r in layers)
    total_gap = _fmt_gap(total_us, total_cn)
    for r in layers:
        r["gap"] = _fmt_gap(r["us"], r["cn"])

    # 上一期快照，用于计算周环比
    all_dates = data.list_value_chain_dates(limit=2)
    delta_us = None
    if len(all_dates) == 2:
        prev_df = data.load_value_chain(as_of=all_dates[1])
        prev_us_total = prev_df[prev_df["leg"] == "US"]["market_cap_usd"].sum()
        if prev_us_total:
            delta_us = total_us - prev_us_total / 1e12

    caption = tr(
        f"Line 1（美系）vs Line 2（中系，覆盖 A股 + 港股 + 美股中概 + 未上市估值），按五层架构逐层对比。"
        f"数据截至 {as_of} 收盘，公开公司为当周实时市值，未上市公司为人工维护的最近估值，单位：万亿美元。",
        f"Line 1 (US) vs Line 2 (China — covering A-shares, HK, US-listed China ADRs and private valuations), "
        f"compared layer by layer across the five-layer stack. Data as of {as_of} close; listed companies use "
        f"current-week market caps, private companies use the latest manually maintained valuation. "
        f"Units: US$ trillions.",
    )
else:
    as_of = None
    layers = [dict(r, gap=_fmt_gap(r["us"], r["cn"])) for r in _FALLBACK_LAYERS]
    total_us = sum(r["us"] for r in layers)
    total_cn = sum(r["cn"] for r in layers)
    total_gap = _fmt_gap(total_us, total_cn)
    delta_us = None
    caption = tr(
        "Line 1（美系）vs Line 2（中系，覆盖 A股 + 港股 + 美股中概 + 未上市估值），按五层架构逐层对比。"
        "⚠ 数据库中暂无 pipeline 计算的快照，回退展示 2026-06-05 收盘的静态参考数据（截至下次 pipeline 运行后自动切换为实时计算）。",
        "Line 1 (US) vs Line 2 (China — covering A-shares, HK, US-listed China ADRs and private valuations), "
        "compared layer by layer across the five-layer stack. "
        "⚠ No pipeline-computed snapshot in the database yet — showing static reference data as of the "
        "2026-06-05 close (it switches to live calculation after the next pipeline run).",
    )

for r in layers:
    r["label"] = _layer_label(r["layer"])

st.caption(caption)

# ── 头部指标 ──────────────────────────────────────────────────────────────────
c1, c2, c3 = st.columns(3)
delta_label = tr(f"{delta_us:+.2f}T（周环比）", f"{delta_us:+.2f}T (WoW)") if delta_us is not None else None
c1.metric(
    tr("Line 1 美系合计", "Line 1 US Total"),
    f"${total_us:.2f}T",
    delta=delta_label,
    help=tr("公开公司按当周收盘市值实时计算，未上市公司为静态估值", "Listed companies use current-week closing market caps; private companies use static valuations"),
)
c2.metric(
    tr("Line 2 中系合计", "Line 2 China Total"),
    f"${total_cn:.2f}T",
    help=tr(f"约为 Line 1 的 1/{total_us / total_cn:.1f}", f"About 1/{total_us / total_cn:.1f} of Line 1") if total_cn else None,
)
c3.metric(
    tr("整体差距", "Overall Gap"),
    total_gap,
    help=tr("分布不均：逐层差距倍数见下方图表", "Unevenly distributed — see the layer-by-layer multiples chart below"),
)

st.divider()

# ── 逐层市值对比 ──────────────────────────────────────────────────────────────
rows = list(reversed(layers))
y_labels = [r["label"] for r in rows]

fig = go.Figure()
fig.add_trace(go.Bar(
    y=y_labels, x=[r["cn"] for r in rows],
    name=tr("Line 2 中系", "Line 2 China"), orientation="h",
    marker=dict(color="#e6a817"),
    text=[_fmt_t(r["cn"]) for r in rows], textposition="outside", cliponaxis=False,
    customdata=[r["cn_names"] for r in rows],
    hovertemplate=tr(
        "<b>%{y} · Line 2</b><br>合计 %{text}<br>%{customdata}<extra></extra>",
        "<b>%{y} · Line 2</b><br>Total %{text}<br>%{customdata}<extra></extra>",
    ),
))
fig.add_trace(go.Bar(
    y=y_labels, x=[r["us"] for r in rows],
    name=tr("Line 1 美系", "Line 1 US"), orientation="h",
    marker=dict(color="#d62728"),
    text=[_fmt_t(r["us"]) for r in rows], textposition="outside", cliponaxis=False,
    customdata=[r["us_names"] for r in rows],
    hovertemplate=tr(
        "<b>%{y} · Line 1</b><br>合计 %{text}<br>%{customdata}<extra></extra>",
        "<b>%{y} · Line 1</b><br>Total %{text}<br>%{customdata}<extra></extra>",
    ),
))

axis_max = max(max(r["us"] for r in rows), 1.0) * 1.7
for r in rows:
    fig.add_annotation(
        x=axis_max * 0.995, y=r["label"], text=f"<b>{r['gap']}</b>",
        showarrow=False, xanchor="right", font=dict(size=12),
    )
fig.add_annotation(x=axis_max * 0.995, y=1.06, yref="paper", text=tr("倍数", "Multiple"), showarrow=False,
                   xanchor="right", font=dict(size=11, color="gray"))

fig.update_layout(
    barmode="group",
    xaxis=dict(title=tr("市值（万亿美元）", "Market Cap (US$ trillions)"), range=[0, axis_max]),
    height=460,
    margin=dict(t=30, r=10, b=90, l=10),
    legend=dict(traceorder="reversed", **_LEGEND_BELOW),
)
st.subheader(tr("逐层市值对比", "Layer-by-Layer Market Cap Comparison"))
show_plotly(fig)

st.divider()

# ── 成分与口径 ────────────────────────────────────────────────────────────────
st.subheader(tr("成分与口径", "Constituents & Methodology"))
col_layer = tr("层级", "Layer")
col_us = tr("Line 1 美系", "Line 1 US")
col_us_names = tr("成分（美系）", "US Constituents")
col_cn = tr("Line 2 中系", "Line 2 China")
col_cn_names = tr("成分（中系）", "China Constituents")
col_gap = tr("倍数", "Multiple")
total_label = tr("合计", "Total")
table = pd.DataFrame([
    {
        col_layer: r["label"],
        col_us: _fmt_t(r["us"]),
        col_us_names: r["us_names"],
        col_cn: _fmt_t(r["cn"]),
        col_cn_names: r["cn_names"],
        col_gap: r["gap"],
    }
    for r in layers
] + [{
    col_layer: total_label,
    col_us: f"${total_us:.2f}T", col_us_names: "",
    col_cn: f"${total_cn:.2f}T", col_cn_names: "",
    col_gap: total_gap,
}])
st.table(table.set_index(col_layer))

if using_live:
    st.markdown(tr(f"""
**口径与注意事项**
- 数据截至 {as_of} 收盘，全部换算为美元；公开公司市值为当周实时抓取，未上市公司为
  `config/value_chain.yaml` 中人工维护的最近估值（有新一轮融资/二级市场成交时手动更新）。
- Line 2 覆盖 A股 + 港股 + 美股中概；A+H 双重上市（中芯国际）优先取 A 股口径，与 ARF 主
  评分口径一致。
- 部分名称原始报告无法干净估值，本页明确排除而非估算：国家电网、海光（未计入 L2 中系）、
  宇树（未列入 L5 中系）、KUKA/Universal Robots（已私有化/为集团子公司，未单独计入 L5 美系）。
- 层级划分为本页专用口径（按竞争关系分组，如云计算巨头计入 L3 基础设施），与 ARF 主评分
  的 layer 字段是两套独立体系。

*来源：`config/value_chain.yaml`（公开公司）+《全球 AI 双价值链格局下的投资决策参考》
（2026-06-07，`Reference/` 目录，作为未上市公司估值的原始出处）。*
""", f"""
**Methodology & Caveats**
- Data as of the {as_of} close, all converted to USD; listed-company market caps are fetched live
  during the week, private companies use the latest manually maintained valuation in
  `config/value_chain.yaml` (updated by hand when a new funding round or secondary trade occurs).
- Line 2 covers A-shares + HK + US-listed China ADRs; for A+H dual listings (SMIC) the A-share
  basis is preferred, consistent with ARF's main scoring convention.
- Some names could not be cleanly valued in the source report and are explicitly excluded rather
  than estimated: State Grid, Hygon (not counted in L2 China), Unitree (not listed in L5 China),
  and KUKA/Universal Robots (private / group subsidiaries, not counted separately in L5 US).
- The layer taxonomy is bespoke to this page (grouped by competitive overlap, e.g. cloud
  hyperscalers sit in L3 Infrastructure) and is independent of the `layer` field used by ARF's
  main scoring.

*Sources: `config/value_chain.yaml` (listed companies) + "Investment Decision Reference under the
Global AI Dual Value Chain Landscape" (2026-06-07, `Reference/` directory, the original source for
private-company valuations).*
"""))
else:
    st.markdown(tr("""
**口径与注意事项**
- 数据为 2026 年 6 月 5 日收盘（含当周纳指 −4.18% 大跌之后），全部换算为美元；数值与倍数直接取自原报告，为约数。
- Line 2 覆盖 A股 + 港股 + 美股中概：A股（寒武纪、中恒电气、海光），A+H 双重上市（中芯国际、宁德时代），港股（腾讯、美团、智谱、MiniMax、优必选），美股中概（世纪互联；阿里、百度、万国数据、小鹏为美+港双重上市）。
- 未上市公司按最近一轮融资或二级市场交易估值计入：华为、字节跳动、OpenAI、Anthropic、xAI、DeepSeek、月之暗面等；国家电网体量巨大但无市值可比，未计入 L1。
- L2 中系未计海光；L5 两条链均存在口径模糊（不存在纯 AI 应用企业），倍数仅供参考。

*来源：《全球 AI 双价值链格局下的投资决策参考》，2026-06-07（`Reference/` 目录）。*
""", """
**Methodology & Caveats**
- Data is as of the 5 June 2026 close (after that week's −4.18% Nasdaq selloff), all converted to
  USD; figures and multiples are taken directly from the source report and are approximate.
- Line 2 covers A-shares + HK + US-listed China ADRs: A-shares (Cambricon, Zhongheng Electric,
  Hygon), A+H dual listings (SMIC, CATL), HK (Tencent, Meituan, Zhipu, MiniMax, UBTech), and
  US-listed China ADRs (VNET; Alibaba, Baidu, GDS and XPeng are US+HK dual listings).
- Private companies are included at their latest funding-round or secondary-market valuation:
  Huawei, ByteDance, OpenAI, Anthropic, xAI, DeepSeek, Moonshot AI and others; State Grid is
  enormous but has no comparable market cap, so it is not counted in L1.
- Hygon is not counted in L2 China; both L5 chains have definitional ambiguity (no pure-play AI
  application companies), so those multiples are indicative only.

*Source: "Investment Decision Reference under the Global AI Dual Value Chain Landscape",
2026-06-07 (`Reference/` directory).*
"""))

# ── 3-Pole Causal Shock Simulator (networkx DAG) ─────────────────────────────
st.divider()
st.subheader(tr("🌐 三极因果冲击模拟器 (NetworkX DAG)", "🌐 3-Pole Causal Shock Simulator (NetworkX DAG)"))
st.caption(
    tr(
        "基于 config/value_chain.yaml 中的有向无环图（无 OWL / 无外部图库），确定性模拟美/中/欧五层供应链的滞后冲击传导。",
        "Deterministic multi-hop shock propagation across US/China/EU 5-layer nodes loaded from "
        "config/value_chain.yaml (in-memory NetworkX DAG, zero LLM guesswork).",
    )
)

from arf.value_chain import load_value_chain_graph, propagate_shock  # noqa: E402

try:
    vc_graph = load_value_chain_graph(_REPO_ROOT / "config" / "value_chain.yaml")
except Exception as exc:  # noqa: BLE001 — keep Dual Value Chain view usable if YAML is malformed
    st.warning(tr(f"无法加载因果价值网：{exc}", f"Unable to load causal value-chain graph: {exc}"))
    vc_graph = None

if vc_graph is not None:
    nodes_sorted = sorted(vc_graph.nodes)
    default_idx = nodes_sorted.index("EU:L2") if "EU:L2" in nodes_sorted else 0

    st.session_state.setdefault("vc_sim_source", nodes_sorted[default_idx])
    st.session_state.setdefault("vc_sim_direction", "downstream")
    st.session_state.setdefault("vc_sim_shock_pct", -40)
    st.session_state.setdefault("vc_sim_horizon", 18)

    def _apply_vc_preset(source: str, direction: str, shock_pct: int, horizon: int = 18) -> None:
        st.session_state["vc_sim_source"] = source
        st.session_state["vc_sim_direction"] = direction
        st.session_state["vc_sim_shock_pct"] = shock_pct
        st.session_state["vc_sim_horizon"] = horizon

    p1, p2, p3 = st.columns(3)
    p1.button(
        tr("🇪🇺 EUV / 光刻瓶颈 (EU:L2 −40%)", "🇪🇺 EUV / Lithography Bottleneck (EU:L2 −40%)"),
        use_container_width=True,
        on_click=_apply_vc_preset,
        args=("EU:L2", "downstream", -40, 18),
    )
    p2.button(
        tr("🇺🇸 L3 信用挤压 (US:L3 ↑ −25%)", "🇺🇸 L3 Credit Squeeze (US:L3 ↑ −25%)"),
        use_container_width=True,
        on_click=_apply_vc_preset,
        args=("US:L3", "upstream", -25, 18),
    )
    p3.button(
        tr("🇨🇳 光通信断供冲击 (China:L2 −30%)", "🇨🇳 China Optics Shock (China:L2 −30%)"),
        use_container_width=True,
        on_click=_apply_vc_preset,
        args=("China:L2", "downstream", -30, 18),
    )

    c1, c2, c3, c4 = st.columns([1.4, 1.2, 1.6, 1.4])
    with c1:
        sim_source = st.selectbox(
            tr("源节点", "Source Node"),
            nodes_sorted,
            key="vc_sim_source",
        )
    with c2:
        sim_direction = st.selectbox(
            tr("传导方向", "Direction"),
            ["downstream", "upstream"],
            key="vc_sim_direction",
        )
    with c3:
        sim_shock_pct = st.slider(
            tr("初始冲击 (%)", "Initial Shock (%)"),
            min_value=-60,
            max_value=60,
            step=5,
            key="vc_sim_shock_pct",
        )
    with c4:
        sim_horizon = st.slider(
            tr("传导视野（月）", "Horizon (months)"),
            min_value=6,
            max_value=24,
            step=1,
            key="vc_sim_horizon",
        )

    impacts = propagate_shock(
        vc_graph,
        {sim_source: sim_shock_pct / 100.0},
        horizon_months=sim_horizon,
        direction=sim_direction,
    )
    shock_rows = [
        {"month": month, "node": node, "impact_pct": round(val * 100.0, 2)}
        for month, node_map in impacts.items()
        for node, val in node_map.items()
        if abs(val) > 1e-6
    ]
    if len(shock_rows) > 1:
        shock_df = pd.DataFrame(shock_rows).sort_values(["month", "impact_pct"])
        pivot = shock_df.pivot_table(
            index="node", columns="month", values="impact_pct", aggfunc="sum", fill_value=np.nan
        )
        text_matrix = [
            [f"{v:+.1f}%" if pd.notna(v) else "" for v in row]
            for row in pivot.values
        ]
        heat_fig = go.Figure(
            data=go.Heatmap(
                z=pivot.values,
                x=[f"M{m}" for m in pivot.columns],
                y=list(pivot.index),
                colorscale="RdBu",
                zmid=0.0,
                text=text_matrix,
                texttemplate="%{text}",
                hoverongaps=False,
                colorbar=dict(title=tr("冲击 %", "Impact %")),
            )
        )
        heat_fig.update_layout(
            height=max(260, 42 * len(pivot.index)),
            margin=dict(l=10, r=20, t=20, b=30),
        )
        show_plotly(heat_fig)
        st.dataframe(shock_df, use_container_width=True, hide_index=True)
    elif sim_shock_pct == 0:
        st.info(tr("当前初始冲击为 0%，未触发传导。", "Initial shock is 0% — no propagation triggered."))
    else:
        st.info(
            tr(
                f"节点 `{sim_source}` 在 `{sim_direction}` 方向（{sim_horizon} 个月视野内）无下游/上游传导边。",
                f"Node `{sim_source}` has no `{sim_direction}` propagation edges within the {sim_horizon}m horizon.",
            )
        )

    edge_count = vc_graph.number_of_edges()
    with st.expander(
        tr(f"查看因果边拓扑（共 {edge_count} 条）", f"Inspect Causal Edge Topology ({edge_count} edges)"),
        expanded=False,
    ):
        edge_rows = [
            {
                "source": u,
                "target": v,
                "elasticity": attrs.get("elasticity"),
                "substitution_lag_m": attrs.get("substitution_lag"),
                "region": attrs.get("region"),
                "chokepoint": attrs.get("chokepoint"),
            }
            for u, v, attrs in sorted(vc_graph.edges(data=True))
        ]
        st.dataframe(pd.DataFrame(edge_rows), use_container_width=True, hide_index=True)
