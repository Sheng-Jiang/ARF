"""Vendored pure-quant fund kernel carved out from `ai-hedge-fund` (MIT, 0b0f366).

Provides mandate loading, alpha signals (`ARFModel`, `ARFForecastModel`),
deterministic portfolio blending and risk limits, simulated backtesting, and
scorecard attribution without any LLM or `langchain*` dependencies.
"""

from arf.fund.backtest import FundBacktestMetrics, FundBacktestResult, backtest_fund
from arf.fund.models import Price, PriceClient, PriceSnapshot, Signal
from arf.fund.pipeline import (
    CycleRecord,
    DecisionRecord,
    FundState,
    SessionRecord,
    StrategyRecord,
    TickerSkip,
)
from arf.fund.portfolio import blend_signals, validate_targets
from arf.fund.risk import ClampEvent, RiskLimits, apply_limits
from arf.fund.scorecard import Scorecard, score
from arf.fund.signals import (
    ALPHA_MODEL_REGISTRY,
    AlphaModel,
    ARFForecastModel,
    ARFModel,
    QuantModel,
)
from arf.fund.spec import (
    BlendPolicy,
    Cadence,
    Fund,
    FundSpec,
    ModelSpec,
    PortfolioMode,
    StrategySpec,
    TradingWindow,
    load_spec,
    normalize_universe,
)

__all__ = [
    "ALPHA_MODEL_REGISTRY",
    "ARFModel",
    "ARFForecastModel",
    "AlphaModel",
    "BlendPolicy",
    "Cadence",
    "ClampEvent",
    "CycleRecord",
    "DecisionRecord",
    "Fund",
    "FundBacktestMetrics",
    "FundBacktestResult",
    "FundSpec",
    "FundState",
    "ModelSpec",
    "PortfolioMode",
    "Price",
    "PriceClient",
    "PriceSnapshot",
    "QuantModel",
    "RiskLimits",
    "Scorecard",
    "SessionRecord",
    "Signal",
    "StrategyRecord",
    "StrategySpec",
    "TickerSkip",
    "TradingWindow",
    "apply_limits",
    "backtest_fund",
    "blend_signals",
    "load_spec",
    "normalize_universe",
    "score",
    "validate_targets",
]
