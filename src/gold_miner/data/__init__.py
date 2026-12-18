"""数据采集层：负责所有数据源的统一抓取.

可选依赖: akshare, yfinance — 缺失时对应模块不可用，但不影响 sentinel 等核心功能.
"""

from __future__ import annotations

try:
    from gold_miner.data.accumulation_gold import (
        AccumulationGoldFetcher as _AccumulationGoldFetcher,
    )
except ImportError:
    AccumulationGoldFetcher: type[_AccumulationGoldFetcher] | None = None
else:
    AccumulationGoldFetcher = _AccumulationGoldFetcher

try:
    from gold_miner.data.central_bank import (
        CentralBankData as _CentralBankData,
    )
    from gold_miner.data.central_bank import (
        CentralBankFetcher as _CentralBankFetcher,
    )
    from gold_miner.data.central_bank import (
        CentralBankHistoryFetcher as _CentralBankHistoryFetcher,
    )
except ImportError:
    CentralBankData: type[_CentralBankData] | None = None
    CentralBankFetcher: type[_CentralBankFetcher] | None = None
    CentralBankHistoryFetcher: type[_CentralBankHistoryFetcher] | None = None
else:
    CentralBankData = _CentralBankData
    CentralBankFetcher = _CentralBankFetcher
    CentralBankHistoryFetcher = _CentralBankHistoryFetcher

try:
    from gold_miner.data.fiscal import FiscalDataFetcher as _FiscalDataFetcher
    from gold_miner.data.fiscal import FiscalSnapshot as _FiscalSnapshot
except ImportError:
    FiscalDataFetcher: type[_FiscalDataFetcher] | None = None
    FiscalSnapshot: type[_FiscalSnapshot] | None = None
else:
    FiscalDataFetcher = _FiscalDataFetcher
    FiscalSnapshot = _FiscalSnapshot

try:
    from gold_miner.data.long_term_aggregator import (
        LongTermDataAggregator as _LongTermDataAggregator,
    )
    from gold_miner.data.long_term_aggregator import LongTermDataBundle as _LongTermDataBundle
except ImportError:
    LongTermDataAggregator: type[_LongTermDataAggregator] | None = None
    LongTermDataBundle: type[_LongTermDataBundle] | None = None
else:
    LongTermDataAggregator = _LongTermDataAggregator
    LongTermDataBundle = _LongTermDataBundle

try:
    from gold_miner.data.macro import MacroDataFetcher as _MacroDataFetcher
except ImportError:
    MacroDataFetcher: type[_MacroDataFetcher] | None = None
else:
    MacroDataFetcher = _MacroDataFetcher

try:
    from gold_miner.data.polymarket import PolymarketFetcher as _PolymarketFetcher
except ImportError:
    PolymarketFetcher: type[_PolymarketFetcher] | None = None
else:
    PolymarketFetcher = _PolymarketFetcher

try:
    from gold_miner.data.spot_gold import SpotGoldFetcher as _SpotGoldFetcher
except ImportError:
    SpotGoldFetcher: type[_SpotGoldFetcher] | None = None
else:
    SpotGoldFetcher = _SpotGoldFetcher

__all__ = [
    "AccumulationGoldFetcher",
    "CentralBankData",
    "CentralBankFetcher",
    "CentralBankHistoryFetcher",
    "FiscalDataFetcher",
    "FiscalSnapshot",
    "LongTermDataAggregator",
    "LongTermDataBundle",
    "MacroDataFetcher",
    "PolymarketFetcher",
    "SpotGoldFetcher",
]
