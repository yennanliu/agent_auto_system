"""Frozen contracts for the 利潤健檢 (profit_health_check) automation.

Single source of truth shared across phases:
  - the profit_calc tool output shape → tool + analyzer agent (Phase 3/4)
  - the report JSON shape           → crew final task + validator (Phase 4)

Importing from here keeps field names consistent so later phases don't churn.
See doc/profit-health-check-design.md.
"""

from pydantic import BaseModel, Field

# --- CSV parsing ------------------------------------------------------------

# The ads_discount.csv sample begins with a "## ..." comment row that must be
# skipped before the header row is read.
ADS_COMMENT_PREFIX = "##"

# --- flag labels (Traditional Chinese) -------------------------------------
# Used both as values inside SkuMetrics.flags and as the keys of ProfitFlags.

FLAG_MOST_PROFITABLE = "最賺錢"
FLAG_FAKE_HIT = "假爆品"
FLAG_AD_EATS_PROFIT = "廣告吃利潤"
FLAG_HIGH_RETURN = "退貨異常"

# --- shared per-SKU metrics -------------------------------------------------


class SkuMetrics(BaseModel):
    """One row of computed truth for a single SKU.

    Produced deterministically by the profit_calc tool; quoted (never
    recomputed) by the analyzer agent in the final report.
    """

    sku: str
    name: str = ""
    revenue: float = 0.0       # 銷售額 — 賣家實際入帳 合計
    cost: float = 0.0          # 成本 — 數量 × 單位總成本
    ad_spend: float = 0.0      # 廣告花費
    refunds: float = 0.0       # 退款額
    net_profit: float = 0.0    # 淨利 = revenue − cost − ad_spend − refunds
    margin_pct: float = 0.0    # 淨利率 = net_profit / revenue × 100
    units: int = 0             # 數量 合計
    roas: float | None = None  # 廣告銷售額 / 廣告花費
    return_count: int = 0      # 退貨筆數 (all return records)
    return_rate: float = 0.0   # return_count / 已完成訂單數 × 100
    flags: list[str] = Field(default_factory=list)


class ProfitFlags(BaseModel):
    """SKU lists grouped by signal. Each list holds SKU codes."""

    most_profitable: list[str] = Field(default_factory=list)
    fake_hits: list[str] = Field(default_factory=list)
    ad_eats_profit: list[str] = Field(default_factory=list)
    high_return_rate: list[str] = Field(default_factory=list)


# --- profit_calc tool output (Phase 3) --------------------------------------


class ProfitCalcResult(BaseModel):
    """Deterministic output of the profit_calc tool."""

    skus: list[SkuMetrics] = Field(default_factory=list)
    flags: ProfitFlags = Field(default_factory=ProfitFlags)


# --- report shape (Phase 4) -------------------------------------------------


class Recommendation(BaseModel):
    sku: str
    action: str  # 停賣 / 漲價 / 補貨 / 改圖 / 改組合 ...
    reason: str = ""


class Validation(BaseModel):
    ok: bool = True
    issues: list[str] = Field(default_factory=list)


class ProfitReport(BaseModel):
    """The final JSON report returned by the crew. Traditional Chinese."""

    summary: str = ""
    skus: list[SkuMetrics] = Field(default_factory=list)
    flags: ProfitFlags = Field(default_factory=ProfitFlags)
    recommendations: list[Recommendation] = Field(default_factory=list)
    action_items: list[str] = Field(default_factory=list)
    validation: Validation = Field(default_factory=Validation)
