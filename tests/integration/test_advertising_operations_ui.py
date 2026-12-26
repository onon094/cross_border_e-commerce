"""广告运营独立页 AppTest。"""
from pathlib import Path

from streamlit.testing.v1 import AppTest

from ecommerce_agent_platform.interface.streamlit.pages.advertising_operations_tab import _inventory_mode_advice

PAGE_PATH = str(Path(__file__).resolve().parents[2] / "src/ecommerce_agent_platform/interface/streamlit/pages/advertising_operations_tab.py")


def assert_no_exception(at: AppTest) -> None:
    assert not at.exception, [str(e.value) for e in at.exception]


def text(at: AppTest) -> str:
    parts = []
    for collection in (at.markdown, at.caption, at.info, at.warning, at.error, at.success):
        parts.extend(str(x.value) for x in collection)
    parts.extend(f"{x.label}:{x.value}" for x in at.metric)
    return "\n".join(parts)


def dataframe_records(at: AppTest):
    records = []
    for element in at.dataframe:
        value = getattr(element, "value", None)
        if hasattr(value, "to_dict"):
            records.extend(value.to_dict("records"))
    return records


def diagnostic_records(at: AppTest):
    return [row for row in dataframe_records(at) if "brand_class" in row and "id" in row]


def diagnostic_export(at: AppTest):
    buttons = [button for button in at.download_button if button.label == "导出诊断 CSV"]
    assert len(buttons) == 1
    button = buttons[0]
    # AppTest exposes the generated media URL, while the CSV bytes are not exposed.
    assert button.proto.url.endswith(".csv")
    return button


def test_normal_page_has_weighted_metrics_and_mock_source():
    at = AppTest.from_file(PAGE_PATH, default_timeout=20).run()
    assert_no_exception(at)
    value = text(at)
    assert "广告运营工作台" in value
    assert "CTR" in value and "CPC" in value and "ACOS" in value and "ROAS" in value
    assert "offline_mock" in value and "mock=true" in value
    assert "store-A_T恤_白_M" in value
    assert at.session_state["ad_dataset"] == "normal"


def test_missing_page_has_block_and_zero_denominator_pending():
    at = AppTest.from_file(PAGE_PATH, default_timeout=20).run()
    assert_no_exception(at)
    at.sidebar.radio[0].set_value("缺失/异常演示数据").run()
    assert_no_exception(at)
    at.sidebar.selectbox[0].set_value("7天").run()
    assert_no_exception(at)
    value = text(at)
    assert "缺失/异常" in value or "缺失值不补 0" in value
    assert "待核实" in value
    assert "inf" not in value.lower()
    assert "0.00%" not in value


def test_session_keys_are_ad_prefixed_and_no_side_effect_controls():
    at = AppTest.from_file(PAGE_PATH, default_timeout=20).run()
    assert_no_exception(at)
    keys = list(at.session_state)
    assert all(key.startswith("ad_") for key in keys)
    assert "不执行投放" in text(at)
    assert "L2 变更无授权" in text(at)


def test_l2_proposal_is_simulated_and_blocked():
    at = AppTest.from_file(PAGE_PATH, default_timeout=20).run()
    assert_no_exception(at)
    value = text(at)
    assert "L2 变更无授权" in value
    assert "不执行外部动作" in value
    at.checkbox(key="ad_authorized").set_value(True).run()
    assert_no_exception(at)
    assert "不执行外部动作" in text(at)
    at.selectbox(key="ad_change_type").set_value("negative_keyword").run()
    assert_no_exception(at)
    assert at.selectbox(key="ad_change_type").value == "negative_keyword"


def test_missing_rows_are_visible_without_zero_filling():
    at = AppTest.from_file(PAGE_PATH, default_timeout=20).run()
    assert_no_exception(at)
    at.sidebar.radio[0].set_value("缺失/异常演示数据").run()
    assert_no_exception(at)
    value = text(at)
    assert "缺少窗口/币种行不隐藏" in value
    assert "零分母为待核实" in value


def test_all_window_currency_groups_and_dynamic_acc034():
    expected = {
        ("7天", "USD"): "14.71%",
        ("14天", "USD"): "20.00%",
        ("7天", "CNY"): "20.00%",
        ("14天", "CNY"): "19.62%",
    }
    for (window, currency), acos in expected.items():
        at = AppTest.from_file(PAGE_PATH, default_timeout=20).run()
        assert_no_exception(at)
        at.sidebar.selectbox[0].set_value(window)
        at.sidebar.selectbox[1].set_value(currency)
        at.run()
        assert_no_exception(at)
        value = text(at)
        assert f"ACC-034 加权 ACOS：{acos}" in value
        assert f"当前 {window.replace('天', '')}天/{currency} 组" in value


def test_brand_filter_export_matches_diagnosis_source_rows():
    at = AppTest.from_file(PAGE_PATH, default_timeout=20).run()
    assert_no_exception(at)
    at.sidebar.selectbox[4].set_value("品牌词").run()
    assert_no_exception(at)
    rows = diagnostic_records(at)
    assert rows
    assert all(row["brand_class"] == "brand" for row in rows)
    assert {row["id"] for row in rows} == {"ACC-034-a"}
    # The page builds the export from exactly this filtered source and appends these provenance fields.
    export = diagnostic_export(at)
    assert export.proto.url.endswith(".csv")
    assert "offline_mock" in text(at) and "mock=true" in text(at)


def test_currency_and_window_filters_export_matching_diagnosis_rows():
    cases = (("USD", "7天", {"ACC-034-a", "ACC-034-b"}), ("CNY", "14天", {"ACC-037"}))
    for currency, window, expected_ids in cases:
        at = AppTest.from_file(PAGE_PATH, default_timeout=20).run()
        assert_no_exception(at)
        at.sidebar.selectbox[0].set_value(window)
        at.sidebar.selectbox[1].set_value(currency)
        at.run()
        assert_no_exception(at)
        rows = diagnostic_records(at)
        assert rows
        assert {row["id"] for row in rows} == expected_ids
        assert all(row["currency"] == currency and row["attribution_window_days"] == int(window[:-1]) for row in rows)
        diagnostic_export(at)
        assert "来源：`offline_mock`" in text(at)


def test_inventory_uses_matching_group_values_and_blocks_incomplete_rows():
    at = AppTest.from_file(PAGE_PATH, default_timeout=20).run()
    assert_no_exception(at)
    inventory = [row for row in dataframe_records(at) if "预算上限" in row]
    assert inventory and all(row["预算上限"] == "USD 68.00" for row in inventory)
    assert {row["仓库"] for row in inventory} == {"US-FBA-01"}
    assert {row["经营模式"] for row in inventory} == {"铺货", "精品", "品牌"}
    expected_advice = {
        "铺货": "铺货：优先推广可售长尾 SKU",
        "精品": "精品：先确认核心款补货 ETA",
        "品牌": "品牌：保护品牌词并控制日预算",
    }
    alternatives = {row["经营模式"]: row["备选动作"] for row in inventory}
    assert all(alternatives[mode].startswith(advice) for mode, advice in expected_advice.items())
    assert len({alternatives[mode].split("；", 1)[0] for mode in expected_advice}) == 3
    at.sidebar.selectbox[0].set_value("14天")
    at.sidebar.selectbox[1].set_value("CNY")
    at.run()
    assert_no_exception(at)
    changed = [row for row in dataframe_records(at) if "预算上限" in row]
    assert changed and all("CNY 1,625.00" in str(row["预算上限"]) for row in changed)
    assert {row["经营模式"] for row in changed} == {"铺货", "精品", "品牌"}
    assert all(row["备选动作"] for row in changed)
    at.sidebar.radio[0].set_value("缺失/异常演示数据").run()
    assert_no_exception(at)
    value = text(at)
    assert "status" in value or "stop" in value
    assert "库存决策阻断" in value


def test_inventory_per_mode_action_fallback_is_used():
    inventory = {"action": {"铺货": "旧字段铺货建议", "精品": "旧字段精品建议", "品牌": "旧字段品牌建议"}}
    assert _inventory_mode_advice(inventory, "铺货") == "旧字段铺货建议"
    assert _inventory_mode_advice(inventory, "精品") == "旧字段精品建议"
    assert _inventory_mode_advice(inventory, "品牌") == "旧字段品牌建议"
