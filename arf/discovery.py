"""Autonomous 3-market IPO graduation & AI hotspot discovery engine.

Monitors three sources each weekly run (and standalone via ``--mode discovery``):
1. **China A-shares**: AkShare concept boards (人工智能 / 算力概念 / CPO概念 / 人形机器人 / 液冷概念)
2. **Hong Kong (HKEX)**: AkShare spot board filtered to liquid AI/chip/robotics/biopharma equities
3. **US + Pre-IPO graduation**: Gemini Google Search grounding for newly listed
   ``Pre-IPO`` stubs (e.g. ``OPENAI``, ``DATABRICKS``) and recent mega AI/hard-tech IPOs

Every single candidate — whether from AkShare or Gemini — MUST pass
:func:`verify_candidate_ticker` (live equity check, recent non-stale bars, and
per-leg liquidity floor) before entering ``universe_dynamic``.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, timedelta
from math import isfinite
from typing import Any

import pandas as pd

from arf.config import UniverseEntry, active_pool_id
from arf.db import append_pool_changes, expire_stale_hotspots, upsert_universe_dynamic
from arf.fetchers.proxy import use_china_proxy
from arf.pool import MAX_HOTSPOTS_PER_LEG, MAX_NEWCOMERS_PER_LEG

log = logging.getLogger(__name__)

# Per-leg liquidity floors for candidate verification (local currency)
_MIN_DAILY_TURNOVER: dict[str, float] = {
    "US": 20e6,       # $20M/day (or market cap >= $2B)
    "China": 200e6,   # ¥200M/day for A-shares (HK$50M/day for .HK)
}
_MIN_HK_TURNOVER = 50e6
_MIN_US_MCAP = 2e9

_A_SHARE_CONCEPTS = ("人工智能", "算力概念", "CPO概念", "人形机器人", "液冷概念")
_HK_AI_KEYWORDS = (
    "AI", "智", "芯", "半导体", "算力", "云", "机器人", "科技", "模型", "生物",
    "医药", "SEMICON", "TECH", "ROBOT", "CLOUD", "PHARMA", "BIO", "GPU",
)
_DISCOVERY_MODEL = os.getenv("ARF_DISCOVERY_MODEL", "gemini-2.5-flash")


@dataclass
class DiscoveredCandidate:
    ticker: str
    name: str
    leg: str  # "US" | "China"
    cohort: str  # "newcomer" | "hotspot"
    layer: str | None = "L4"
    pure_play_pct: float = 50.0
    primary_exchange: str = ""
    listed_at: date | None = None
    replaces_ticker: str | None = None
    source: str = "market_hotspot"  # "ipo_graduation" | "market_hotspot"
    rationale: str = ""
    market_cap_local: float | None = None
    avg_daily_turnover: float | None = None
    policy_premium: bool = False


def _finite_float(val: object) -> float | None:
    """Convert *val* to a finite float, returning ``None`` for NaN/missing/non-numeric."""
    num = pd.to_numeric(val, errors="coerce")
    if pd.isna(num):
        return None
    f = float(num)
    return f if isfinite(f) else None


def normalize_ticker_for_leg(raw: str, leg: str) -> str:
    """Normalize a raw ticker into ARF's canonical format (.SH / .SZ / 4-digit .HK / US)."""
    t = raw.strip().upper()
    if not t:
        return ""
    if t.endswith(".SS"):
        return t[:-3] + ".SH"
    if leg == "China":
        if t.isdigit() and len(t) == 6:
            return f"{t}.SH" if t.startswith(("6", "9")) else f"{t}.SZ"
        if t.endswith(".HK"):
            code = t[:-3].lstrip("0") or "0"
            return f"{code.zfill(4)}.HK"
        if t.isdigit() and len(t) <= 5:
            code = t.lstrip("0") or "0"
            return f"{code.zfill(4)}.HK"
    return t


def _to_yf_symbol(ticker: str) -> str:
    t = ticker.strip().upper()
    if t.endswith(".SH"):
        return t[:-3] + ".SS"
    return t


def verify_candidate_ticker(
    ticker: str,
    leg: str,
    as_of: date,
    *,
    min_turnover: float | None = None,
) -> dict[str, Any] | None:
    """Anti-hallucination gate: confirm live equity, fresh bars, and liquidity floor.

    Returns verified metadata dict or ``None`` if the ticker fails any gate.
    """
    canonical = normalize_ticker_for_leg(ticker, leg)
    if not canonical or canonical.startswith(("^", "=")):
        return None

    yf_sym = _to_yf_symbol(canonical)
    try:
        import yfinance as yf

        t = yf.Ticker(yf_sym)
        info = t.info or {}
        quote_type = str(info.get("quoteType") or "").upper()
        if quote_type and quote_type != "EQUITY":
            log.info("Discovery rejected %s: quoteType=%s", canonical, quote_type)
            return None

        start_d = (as_of - timedelta(days=20)).isoformat()
        end_d = (as_of + timedelta(days=1)).isoformat()
        hist = t.history(start=start_d, end=end_d)
        if hist is None or hist.empty:
            log.info("Discovery rejected %s: no recent daily bars", canonical)
            return None

        closes = pd.to_numeric(hist["Close"], errors="coerce").dropna()
        if closes.empty or float(closes.iloc[-1]) <= 0:
            log.info("Discovery rejected %s: invalid close price", canonical)
            return None

        last_dt = pd.Timestamp(hist.index[-1]).date()
        if (as_of - last_dt).days > 10:
            log.info("Discovery rejected %s: stale last bar %s (>10d before %s)", canonical, last_dt, as_of)
            return None

        volumes = pd.to_numeric(hist["Volume"], errors="coerce").fillna(0.0)
        avg_turnover = float((closes * volumes.reindex(closes.index).fillna(0.0)).tail(10).mean())
        mcap = info.get("marketCap")
        mcap_f = float(mcap) if mcap is not None and mcap > 0 else None

        if min_turnover is not None:
            floor = min_turnover
        elif canonical.endswith(".HK"):
            floor = _MIN_HK_TURNOVER
        else:
            floor = _MIN_DAILY_TURNOVER.get(leg, 20e6)

        liquid_enough = avg_turnover >= floor or (
            leg == "US" and mcap_f is not None and mcap_f >= _MIN_US_MCAP
        )
        if not liquid_enough:
            log.info(
                "Discovery rejected %s: turnover=%.0f < floor=%.0f (mcap=%s)",
                canonical, avg_turnover, floor, mcap_f,
            )
            return None

        return {
            "ticker": canonical,
            "name": str(info.get("shortName") or info.get("longName") or canonical),
            "exchange": str(info.get("exchange") or ""),
            "last_close": float(closes.iloc[-1]),
            "last_date": last_dt,
            "avg_daily_turnover": avg_turnover,
            "market_cap": mcap_f,
        }
    except Exception as exc:
        log.info("Discovery verification failed for %s: %s", canonical, exc)
        return None


def discover_a_share_hotspots(
    existing_tickers: set[str],
    as_of: date,
    limit: int = 5,
) -> list[DiscoveredCandidate]:
    """Scan AkShare AI concept boards for liquid, surging A-share breakout names."""
    if limit <= 0:
        return []
    existing_upper = {t.strip().upper() for t in existing_tickers}
    rows: list[dict[str, Any]] = []
    try:
        import akshare as ak

        with use_china_proxy():
            for concept in _A_SHARE_CONCEPTS:
                try:
                    df = ak.stock_board_concept_cons_em(symbol=concept)
                    if df is None or df.empty:
                        continue
                    code_col = "代码" if "代码" in df.columns else None
                    name_col = "名称" if "名称" in df.columns else None
                    amt_col = "成交额" if "成交额" in df.columns else None
                    pct_col = "涨跌幅" if "涨跌幅" in df.columns else None
                    if not (code_col and name_col and amt_col):
                        continue
                    for _, r in df.iterrows():
                        raw_code = str(r[code_col]).strip()
                        if not raw_code.isdigit() or len(raw_code) != 6:
                            continue
                        if raw_code.startswith(("4", "8")):  # skip BSE illiquid microcaps
                            continue
                        tk = normalize_ticker_for_leg(raw_code, "China")
                        if tk in existing_upper:
                            continue
                        amt = _finite_float(r[amt_col])
                        pct = _finite_float(r[pct_col]) if pct_col else 0.0
                        if amt is None or pct is None:
                            continue
                        if amt < 1e9 or pct < 0.0:  # >= ¥1B daily turnover & positive momentum
                            continue
                        rows.append({
                            "ticker": tk,
                            "name": str(r[name_col]).strip(),
                            "concept": concept,
                            "turnover": amt,
                            "pct_chg": pct,
                        })
                except Exception as exc:
                    log.debug("A-share concept scan failed for %s: %s", concept, exc)
    except Exception as exc:
        log.warning("A-share hotspot scanner unavailable: %s", exc)
        return []

    if not rows:
        return []

    # Rank deduplicated candidates by turnover * momentum boost
    best: dict[str, dict[str, Any]] = {}
    for r in rows:
        tk = r["ticker"]
        score = r["turnover"] * (1.0 + max(0.0, r["pct_chg"]) / 10.0)
        if tk not in best or score > best[tk]["score"]:
            best[tk] = {**r, "score": score}

    candidates: list[DiscoveredCandidate] = []
    for item in sorted(best.values(), key=lambda x: x["score"], reverse=True):
        if len(candidates) >= limit:
            break
        verified = verify_candidate_ticker(item["ticker"], "China", as_of)
        if verified is None:
            continue
        tk = verified["ticker"]
        exch = "SH" if tk.endswith(".SH") else "SZ"
        candidates.append(
            DiscoveredCandidate(
                ticker=tk,
                name=item["name"],
                leg="China",
                cohort="hotspot",
                layer="L2" if "算力" in item["concept"] or "CPO" in item["concept"] else "L5",
                pure_play_pct=60.0,
                primary_exchange=exch,
                source="market_hotspot",
                rationale=f"Auto-hotspot ({item['concept']}): ¥{item['turnover']/1e8:.1f}亿 turnover, {item['pct_chg']:+.1f}%",
                market_cap_local=verified.get("market_cap"),
                avg_daily_turnover=verified.get("avg_daily_turnover"),
            )
        )
    return candidates


def discover_hk_hotspots(
    existing_tickers: set[str],
    as_of: date,
    limit: int = 3,
) -> list[DiscoveredCandidate]:
    """Scan AkShare HKEX spot board for liquid AI/tech/robotics/biopharma movers."""
    if limit <= 0:
        return []
    existing_upper = {t.strip().upper() for t in existing_tickers}
    rows: list[dict[str, Any]] = []
    try:
        import akshare as ak

        with use_china_proxy():
            df = ak.stock_hk_spot_em()
            if df is None or df.empty:
                return []
            for _, r in df.iterrows():
                code = str(r.get("代码", "")).strip()
                name = str(r.get("名称", "")).strip()
                if not code.isdigit():
                    continue
                tk = normalize_ticker_for_leg(code, "China")
                if tk in existing_upper:
                    continue
                if not any(kw in name.upper() for kw in _HK_AI_KEYWORDS):
                    continue
                amt = _finite_float(r.get("成交额"))
                price = _finite_float(r.get("最新价"))
                pct = _finite_float(r.get("涨跌幅"))
                if amt is None or price is None or pct is None:
                    continue
                if amt < 2e8 or price < 1.0 or pct < 0.0:  # >= HK$200M turnover
                    continue
                rows.append({
                    "ticker": tk,
                    "name": name,
                    "turnover": amt,
                    "pct_chg": pct,
                })
    except Exception as exc:
        log.warning("HK hotspot scanner unavailable: %s", exc)
        return []

    candidates: list[DiscoveredCandidate] = []
    for item in sorted(rows, key=lambda x: x["turnover"], reverse=True):
        if len(candidates) >= limit:
            break
        verified = verify_candidate_ticker(item["ticker"], "China", as_of)
        if verified is None:
            continue
        candidates.append(
            DiscoveredCandidate(
                ticker=verified["ticker"],
                name=item["name"],
                leg="China",
                cohort="hotspot",
                layer="L4",
                pure_play_pct=60.0,
                primary_exchange="HK",
                source="market_hotspot",
                rationale=f"Auto-hotspot (HKEX): HK${item['turnover']/1e8:.1f}亿 turnover, {item['pct_chg']:+.1f}%",
                market_cap_local=verified.get("market_cap"),
                avg_daily_turnover=verified.get("avg_daily_turnover"),
            )
        )
    return candidates


def _extract_json_array(text: str) -> list[dict[str, Any]]:
    """Extract the first JSON array from a Gemini response safely."""
    if not text:
        return []
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", cleaned, flags=re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    else:
        arr = re.search(r"(\[.*\])", cleaned, flags=re.DOTALL)
        if arr:
            cleaned = arr.group(1)
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        log.warning("Discovery Gemini response was not valid JSON")
        return []


def discover_us_hotspots_and_ipos(
    preipo_entries: list[UniverseEntry],
    existing_tickers: set[str],
    as_of: date,
    limit: int = 5,
) -> list[DiscoveredCandidate]:
    """Use Gemini Search grounding to detect Pre-IPO graduations & hot US/global AI IPOs.

    Returns ``[]`` cleanly if ``GEMINI_API_KEY`` is unset or the API fails.
    Every returned ticker is gated by :func:`verify_candidate_ticker`.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        log.info("GEMINI_API_KEY not set — skipping Gemini IPO/hotspot discovery")
        return []

    preipo_list = ", ".join(f"{e.ticker} ({e.name})" for e in preipo_entries) or "none"
    existing_upper = {t.strip().upper() for t in existing_tickers}

    prompt = (
        f"As of {as_of.isoformat()}, search the web for:\n"
        f"1. Any of these currently-private companies that have completed an IPO and now trade on a public exchange: {preipo_list}.\n"
        f"2. Up to {limit} major recent AI / semiconductor / robotics / cloud IPOs or hottest surging AI breakout stocks "
        "on NASDAQ, NYSE, SSE STAR Market (688xxx.SH), SZSE, or HKEX (xxxx.HK) NOT already widely covered legacy mega-caps.\n\n"
        "Return ONLY a JSON array (no prose) where each element has:\n"
        '{"ticker": "EXACT_SYMBOL", "name": "Company Name", "leg": "US" or "China", '
        '"cohort": "newcomer" or "hotspot", "layer": "L1"|"L2"|"L3"|"L4"|"L5", '
        '"pure_play_pct": 0-100, "listed_at": "YYYY-MM-DD" or null, '
        '"replaces_ticker": "PREIPO_STUB" or null, "source": "ipo_graduation" or "market_hotspot", '
        '"rationale": "short 1-line reason"}'
    )
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=_DISCOVERY_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.1,
            ),
        )
        raw_items = _extract_json_array(getattr(response, "text", "") or "")
    except Exception as exc:
        log.warning("Gemini IPO/hotspot discovery failed: %s", exc)
        return []

    valid_preipo_stubs = {e.ticker.strip().upper() for e in preipo_entries}
    candidates: list[DiscoveredCandidate] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        leg = str(item.get("leg") or "US").strip()
        if leg not in ("US", "China"):
            continue
        tk = normalize_ticker_for_leg(str(item.get("ticker") or ""), leg)
        if not tk or tk in seen or tk in existing_upper:
            continue
        seen.add(tk)

        verified = verify_candidate_ticker(tk, leg, as_of)
        if verified is None:
            continue

        replaces = item.get("replaces_ticker")
        raw_replaces = str(replaces).strip().upper() if replaces else None
        if raw_replaces and raw_replaces not in valid_preipo_stubs:
            log.warning(
                "Discovery ignoring invalid replaces_ticker=%r for %s (not a current Pre-IPO stub)",
                raw_replaces,
                tk,
            )
            replaces_val = None
        else:
            replaces_val = raw_replaces
        source_val = (
            "ipo_graduation"
            if replaces_val or item.get("source") == "ipo_graduation"
            else "market_hotspot"
        )
        if source_val != "ipo_graduation":
            replaces_val = None
        cohort_val = "newcomer" if source_val == "ipo_graduation" else str(item.get("cohort") or "hotspot")
        if cohort_val not in ("newcomer", "hotspot"):
            cohort_val = "hotspot"

        listed_at_val: date | None = None
        if item.get("listed_at"):
            try:
                listed_at_val = date.fromisoformat(str(item["listed_at"])[:10])
            except ValueError:
                listed_at_val = None

        layer_val = str(item.get("layer") or "L4").strip().upper()
        if layer_val not in ("L1", "L2", "L3", "L4", "L5"):
            layer_val = "L4"

        pp_raw = item.get("pure_play_pct", 60.0)
        try:
            pp_val = max(0.0, min(100.0, float(pp_raw)))
        except (TypeError, ValueError):
            pp_val = 60.0

        exch = verified.get("exchange") or (
            "SH" if tk.endswith(".SH") else ("SZ" if tk.endswith(".SZ") else ("HK" if tk.endswith(".HK") else ""))
        )
        candidates.append(
            DiscoveredCandidate(
                ticker=verified["ticker"],
                name=str(item.get("name") or verified["name"]),
                leg=leg,
                cohort=cohort_val,
                layer=layer_val,
                pure_play_pct=pp_val,
                primary_exchange=exch,
                listed_at=listed_at_val,
                replaces_ticker=replaces_val,
                source=source_val,
                rationale=str(item.get("rationale") or f"Auto-discovered ({source_val})"),
                market_cap_local=verified.get("market_cap"),
                avg_daily_turnover=verified.get("avg_daily_turnover"),
            )
        )
        if len(candidates) >= limit + len(preipo_entries):
            break
    return candidates


def run_auto_discovery(
    conn,
    universe: list[UniverseEntry],
    as_of: date,
    *,
    hotspot_ttl_days: int = 60,
    max_hotspots_per_leg: int = MAX_HOTSPOTS_PER_LEG,
    max_newcomers_per_leg: int = MAX_NEWCOMERS_PER_LEG,
) -> dict[str, Any]:
    """Expire stale hotspots, scan all 3 markets, verify live bars, and persist additions."""
    expired = expire_stale_hotspots(conn, as_of)
    pool_id = active_pool_id(universe) or f"{as_of.year}-{as_of.month:02d}"

    # Dedupe against ALL existing US/China universe entries (including watch)
    # so scanners never hijack watchlist names into the hotspot lane.
    existing_public_tickers = {
        e.ticker.strip().upper()
        for e in universe
        if e.leg in ("US", "China")
    }
    preipo_entries = [e for e in universe if e.leg == "Pre-IPO"]
    newcomer_counts = {
        leg: sum(1 for e in universe if e.leg == leg and e.cohort == "newcomer")
        for leg in ("US", "China")
    }
    hotspot_counts = {
        leg: sum(1 for e in universe if e.leg == leg and e.cohort == "hotspot")
        for leg in ("US", "China")
    }

    all_candidates: list[DiscoveredCandidate] = []
    all_candidates.extend(discover_us_hotspots_and_ipos(preipo_entries, existing_public_tickers, as_of))
    all_candidates.extend(discover_a_share_hotspots(existing_public_tickers, as_of))
    all_candidates.extend(discover_hk_hotspots(existing_public_tickers, as_of))

    to_persist: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []
    added: list[str] = []
    graduations: list[str] = []
    hotspots: list[str] = []
    seen_new: set[str] = set()

    for cand in all_candidates:
        tk = cand.ticker.strip().upper()
        if not tk or tk in existing_public_tickers or tk in seen_new:
            continue
        if cand.leg not in ("US", "China"):
            continue

        if cand.cohort == "newcomer":
            if newcomer_counts[cand.leg] >= max_newcomers_per_leg:
                log.info("Skipping newcomer %s: %s newcomer cap %d reached", tk, cand.leg, max_newcomers_per_leg)
                continue
            newcomer_counts[cand.leg] += 1
            expires_at = None
            graduations.append(tk)
        else:
            if hotspot_counts[cand.leg] >= max_hotspots_per_leg:
                log.info("Skipping hotspot %s: %s hotspot cap %d reached", tk, cand.leg, max_hotspots_per_leg)
                continue
            hotspot_counts[cand.leg] += 1
            expires_at = as_of + timedelta(days=hotspot_ttl_days)
            hotspots.append(tk)

        seen_new.add(tk)
        to_persist.append({
            "ticker": tk,
            "name": cand.name,
            "leg": cand.leg,
            "layer": cand.layer,
            "pure_play_pct": cand.pure_play_pct,
            "primary_exchange": cand.primary_exchange,
            "policy_premium": cand.policy_premium,
            "cohort": cand.cohort,
            "pool": pool_id,
            "listed_at": cand.listed_at,
            "replaces_ticker": cand.replaces_ticker,
            "source": cand.source,
            "rationale": cand.rationale,
            "expires_at": expires_at,
            "active": True,
        })
        changes.append({
            "ticker": tk,
            "direction": "in",
            "cohort": cand.cohort,
            "reason": cand.rationale or cand.source,
        })
        added.append(tk)

    if to_persist:
        upsert_universe_dynamic(conn, to_persist)
        append_pool_changes(conn, pool_id, changes)
        log.info(
            "Auto-discovery persisted %d entries (%d graduations, %d hotspots); expired %d",
            len(to_persist), len(graduations), len(hotspots), expired,
        )

    return {
        "pool": pool_id,
        "expired": expired,
        "added": added,
        "graduations": graduations,
        "hotspots": hotspots,
    }

