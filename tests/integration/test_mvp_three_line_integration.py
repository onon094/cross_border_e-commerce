"""周二联演五模块集成测试：统一入口、五页切换、Arrow 展示列与会话隔离。"""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

from ecommerce_agent_platform.interface.streamlit.app import (
    DEFAULT_NAV_PAGE,
    NAV_OPTIONS,
    NAV_SESSION_KEY,
)
from ecommerce_agent_platform.interface.streamlit.pages.product_research_tab import (
    competitor_display_rows,
)

ROOT = Path(__file__).resolve().parents[2]
APP_PATH = str(ROOT / "streamlit_app.py")
PRODUCT_PAGE = str(
    ROOT / "src/ecommerce_agent_platform/interface/streamlit/pages/product_research_tab.py"
)
SUPPLY_PAGE = str(
    ROOT / "src/ecommerce_agent_platform/interface/streamlit/pages/replenishment_tab.py"
)
PROFIT_PAGE = str(
    ROOT / "src/ecommerce_agent_platform/interface/streamlit/pages/profit_reconciliation_tab.py"
)
AD_PAGE = str(
    ROOT / "src/ecommerce_agent_platform/interface/streamlit/pages/advertising_operations_tab.py"
)
CS_PAGE = str(
    ROOT / "src/ecommerce_agent_platform/interface/streamlit/pages/customer_service_tab.py"
)


def _all_text(at: AppTest) -> str:
    chunks: list[str] = []
    for elem in (
        list(at.markdown)
        + list(at.success)
        + list(at.error)
        + list(at.warning)
        + list(at.info)
        + list(at.caption)
        + list(at.title)
        + list(at.header)
        + list(at.subheader)
    ):
        chunks.append(str(getattr(elem, "value", "")))
    for metric in at.metric:
        chunks.append(f"{metric.label}:{metric.value}")
    return "\n".join(chunks)


def _session_keys(at: AppTest) -> list[str]:
    return [str(key) for key in at.session_state]


def test_nav_contract_keeps_demo_order_and_supply_chain_default() -> None:
    assert NAV_OPTIONS == (
        "选品调研",
        "供应链与模拟采购",
        "利润与对账",
        "广告运营",
        "智能客服",
    )
    assert DEFAULT_NAV_PAGE == "供应链与模拟采购"
    source = (ROOT / "src/ecommerce_agent_platform/interface/streamlit/app.py").read_text(
        encoding="utf-8"
    )
    assert "product_research_tab.render()" in source or "render_product_research_tab" in source
    assert "render_replenishment_tab" in source
    assert "render_profit_reconciliation_tab" in source
    assert "render_advertising_operations_tab" in source
    assert "render_customer_service_tab" in source
    assert not (ROOT / "pages").exists()


def test_independent_page_entries_remain_available() -> None:
    product_src = Path(PRODUCT_PAGE).read_text(encoding="utf-8")
    supply_src = Path(SUPPLY_PAGE).read_text(encoding="utf-8")
    profit_src = Path(PROFIT_PAGE).read_text(encoding="utf-8")
    ad_src = Path(AD_PAGE).read_text(encoding="utf-8")
    cs_src = Path(CS_PAGE).read_text(encoding="utf-8")
    assert "def render()" in product_src and 'if __name__ == "__main__"' in product_src
    assert "def render_replenishment_tab()" in supply_src
    assert "def main()" in supply_src and 'if __name__ == "__main__"' in supply_src
    assert "def render()" in profit_src and 'if __name__ == "__main__"' in profit_src
    assert "def render()" in ad_src and 'if __name__ == "__main__"' in ad_src
    assert "def render()" in cs_src and 'if __name__ == "__main__"' in cs_src
    research_src = Path(PRODUCT_PAGE).read_text(encoding="utf-8")
    assert "competitor_display_rows" in research_src
    assert '"评论数": _display_text(c.review_count)' in research_src


def test_unified_entry_loads_default_supply_chain_page() -> None:
    at = AppTest.from_file(APP_PATH, default_timeout=30).run()
    assert not at.exception, [str(e.value) for e in at.exception]
    text = _all_text(at)
    assert "供应链与模拟采购" in text or "补货" in text
    assert at.session_state[NAV_SESSION_KEY] == DEFAULT_NAV_PAGE
    assert len(at.selectbox) == 0
    at.button(key="sc_run_simulation_btn").click().run()
    assert not at.exception
    after = _all_text(at)
    assert "模拟试算，未下单" in after
    assert "store-A" in after or "白色 M 码" in after


def test_unified_entry_switches_three_pages_without_exception() -> None:
    at = AppTest.from_file(APP_PATH, default_timeout=40).run()
    assert not at.exception

    at.radio(key=NAV_SESSION_KEY).set_value("选品调研").run()
    assert not at.exception, [str(e.value) for e in at.exception]
    research_text = _all_text(at)
    assert "选品调研 Agent" in research_text
    assert "含模拟" in research_text
    assert "pr_result" in at.session_state
    result = at.session_state["pr_result"]
    assert len(result.steps) == 9
    assert result.profit.max_purchase_price.display() == "9.00 USD"
    assert at.dataframe
    review_values = [str(v) for v in at.dataframe[0].value["评论数"].tolist()]
    assert "待核实" in review_values
    assert all(isinstance(v, str) for v in at.dataframe[0].value["评论数"].tolist())

    at.radio(key=NAV_SESSION_KEY).set_value("利润与对账").run()
    assert not at.exception, [str(e.value) for e in at.exception]
    profit_text = _all_text(at)
    assert "利润与对账看板" in profit_text
    assert "订单额" in profit_text
    assert "净实收" in profit_text
    assert "贡献利润" in profit_text
    assert "平台结算" in profit_text
    assert "35.29%" in profit_text
    assert at.session_state["pf_dataset"] == "normal"
    assert at.session_state["pf_store_id"] == "store-A"

    at.radio(key=NAV_SESSION_KEY).set_value("供应链与模拟采购").run()
    assert not at.exception, [str(e.value) for e in at.exception]
    assert at.button(key="sc_run_simulation_btn")
    assert len(at.selectbox) == 0

    at.radio(key=NAV_SESSION_KEY).set_value("广告运营").run()
    assert not at.exception, [str(e.value) for e in at.exception]
    ad_text = _all_text(at)
    assert "广告运营工作台" in ad_text
    assert "offline_mock" in ad_text
    assert at.session_state["ad_dataset"] == "normal"

    at.radio(key=NAV_SESSION_KEY).set_value("智能客服").run()
    assert not at.exception, [str(e.value) for e in at.exception]
    cs_text = _all_text(at)
    assert "智能客服、退货与合规工作台" in cs_text
    assert any(str(key).startswith("cs_") for key in at.session_state)


def test_session_prefixes_do_not_collide_across_pages() -> None:
    at = AppTest.from_file(APP_PATH, default_timeout=40).run()
    at.radio(key=NAV_SESSION_KEY).set_value("选品调研").run()
    at.radio(key=NAV_SESSION_KEY).set_value("供应链与模拟采购").run()
    at.button(key="sc_run_simulation_btn").click().run()
    at.radio(key=NAV_SESSION_KEY).set_value("利润与对账").run()
    at.radio(key=NAV_SESSION_KEY).set_value("广告运营").run()
    at.radio(key=NAV_SESSION_KEY).set_value("智能客服").run()
    assert not at.exception

    keys = _session_keys(at)
    prefixes = {
        "pr_": [k for k in keys if k.startswith("pr_")],
        "sc_": [k for k in keys if k.startswith("sc_")],
        "pf_": [k for k in keys if k.startswith("pf_")],
        "ad_": [k for k in keys if k.startswith("ad_")],
        "cs_": [k for k in keys if k.startswith("cs_")],
    }
    assert prefixes["pr_"], keys
    assert prefixes["sc_"], keys
    assert prefixes["pf_"], keys
    assert prefixes["ad_"], keys
    assert prefixes["cs_"], keys
    owned = set(
        prefixes["pr_"] + prefixes["sc_"] + prefixes["pf_"] + prefixes["ad_"] + prefixes["cs_"]
    )
    assert len(owned) == sum(len(group) for group in prefixes.values())
    assert "pr_result" in at.session_state
    assert "sc_last_result" in at.session_state
    assert at.session_state["pf_store_id"] == "store-A"
    assert at.session_state["ad_store"] == "store-A"


def test_competitor_display_rows_are_all_strings_and_keep_pending_label() -> None:
    at = AppTest.from_file(PRODUCT_PAGE, default_timeout=40).run()
    assert not at.exception
    rows = competitor_display_rows(at.session_state["pr_result"].candidates)
    assert rows
    for row in rows:
        assert all(isinstance(value, str) for value in row.values())
    review_counts = [row["评论数"] for row in rows]
    assert "待核实" in review_counts
    assert any(value.isdigit() for value in review_counts)
    df = at.dataframe[0].value
    assert all(isinstance(v, str) for v in df["评论数"].tolist())


def test_product_research_page_has_no_arrow_mixed_type_warning(capsys) -> None:
    at = AppTest.from_file(PRODUCT_PAGE, default_timeout=40).run()
    assert not at.exception
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "Arrow-incompatible" not in combined
    assert "Conversion failed for column 评论数" not in combined
    assert "tried to convert to int64" not in combined


def test_offline_demo_identifiers_and_mock_labels() -> None:
    supply = AppTest.from_file(APP_PATH, default_timeout=30).run()
    supply.button(key="sc_run_simulation_btn").click().run()
    supply_text = _all_text(supply)
    snapshot = supply.session_state["sc_snapshot_repo"]
    current = snapshot.get_by_id(supply.session_state["sc_selected_snapshot_id"])
    assert current.store_id == "store-A"
    assert current.sku_key == "store-A_T恤_白_M"
    assert current.warehouse_id == "US-FBA-01"
    assert "模拟试算，未下单" in supply_text
    assert "不付款" in supply_text or "未下单" in supply_text

    profit = AppTest.from_file(PROFIT_PAGE, default_timeout=30).run()
    profit_text = _all_text(profit)
    assert "store-A" in profit_text or profit.session_state["pf_store_id"] == "store-A"
    assert "is_mock" in profit_text
    assert "true" in profit_text.lower()
    profit.sidebar.selectbox(key="pf_sku_select").set_value("store-A_T恤_白_M").run()
    sku_text = _all_text(profit)
    assert "35.29%" in sku_text
    assert "850" in sku_text or "300" in sku_text

    research = AppTest.from_file(PRODUCT_PAGE, default_timeout=40).run()
    research_text = _all_text(research)
    assert "含模拟" in research_text
    result = research.session_state["pr_result"]
    assert result.contains_simulated
    assert all(status.simulated or status.mode == "模拟" for status in result.statuses)


def test_independent_pages_still_render() -> None:
    supply = AppTest.from_file(SUPPLY_PAGE, default_timeout=30).run()
    assert not supply.exception, [str(e.value) for e in supply.exception]
    assert supply.button(key="sc_run_simulation_btn")

    research = AppTest.from_file(PRODUCT_PAGE, default_timeout=40).run()
    assert not research.exception
    assert "选品调研 Agent" in _all_text(research)

    profit = AppTest.from_file(PROFIT_PAGE, default_timeout=30).run()
    assert not profit.exception
    assert "利润与对账看板" in _all_text(profit)

    advertising = AppTest.from_file(AD_PAGE, default_timeout=30).run()
    assert not advertising.exception, [str(e.value) for e in advertising.exception]
    assert "广告运营工作台" in _all_text(advertising)

    customer = AppTest.from_file(CS_PAGE, default_timeout=30).run()
    assert not customer.exception, [str(e.value) for e in customer.exception]
    assert "智能客服、退货与合规工作台" in _all_text(customer)


def test_five_module_unified_smoke_has_no_runtime_or_arrow_warnings(capsys) -> None:
    at = AppTest.from_file(APP_PATH, default_timeout=40).run()
    assert not at.exception, [str(e.value) for e in at.exception]
    pages = (
        ("选品调研", "选品调研 Agent"),
        ("供应链与模拟采购", "试算补货"),
        ("利润与对账", "利润与对账看板"),
        ("广告运营", "广告运营工作台"),
        ("智能客服", "智能客服、退货与合规工作台"),
    )
    for nav_label, marker in pages:
        at.radio(key=NAV_SESSION_KEY).set_value(nav_label).run()
        assert not at.exception, [str(e.value) for e in at.exception]
        assert marker in _all_text(at) or any(
            marker in str(getattr(button, "label", "")) for button in at.button
        )
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "Arrow-incompatible" not in combined
    assert "Conversion failed for column 评论数" not in combined
    assert "tried to convert to int64" not in combined
