"""敏感性分析单元测试。"""

from __future__ import annotations

from decimal import Decimal

from ecommerce_agent_platform.context.profit_reconciliation.domain.profit_bridge import (
    classroom_sample_bridge,
)
from ecommerce_agent_platform.context.profit_reconciliation.domain.sensitivity import (
    analyze_sensitivity,
)


def test_sample_4_sensitivity_profit_drops_to_250() -> None:
    cases = analyze_sensitivity(classroom_sample_bridge())
    by_factor = {item.factor: item for item in cases}
    assert by_factor["refund"].resulting_profit == Decimal("250")
    assert by_factor["ad_fee"].resulting_profit == Decimal("250")
    assert by_factor["cogs"].resulting_profit == Decimal("250")
    assert by_factor["refund"].responsible_action == "查退货"
    assert by_factor["ad_fee"].responsible_action == "查投放"
    assert by_factor["cogs"].responsible_action == "查采购"
    assert by_factor["refund"].base_profit == Decimal("300")
