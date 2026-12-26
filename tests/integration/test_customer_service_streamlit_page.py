from pathlib import Path

from streamlit.testing.v1 import AppTest


PAGE = Path(__file__).resolve().parents[2] / "src" / "ecommerce_agent_platform" / "interface" / "streamlit" / "pages" / "customer_service_tab.py"


def test_customer_service_app_test_renders_rma_workspace_and_prefixed_session_keys():
    app = AppTest.from_file(str(PAGE), default_timeout=30).run()
    app.selectbox(key="cs_sku_key").set_value("store-A_PowerBank_10000")
    app.run()
    assert not app.exception
    assert any("智能客服、退货与合规工作台" in item.value for item in app.markdown)
    assert any("100" in metric.label or "实际退回件数" in metric.label for metric in app.metric)
    assert any("实际退回件数（分子）缺失或记录不完整" in item.value for item in app.warning)
    assert not any("已履约分母缺失或为零" in item.value for item in app.warning)
    assert any(key.startswith("cs_") for key in app.session_state)


def test_customer_service_app_test_can_select_safety_ticket_and_switch_draft_language():
    app = AppTest.from_file(str(PAGE), default_timeout=30).run()
    app.selectbox(key="cs_ticket_id").set_value("CS-0008")
    app.radio(key="cs_draft_language").set_value("English")
    app.run()
    assert not app.exception
    assert any("安全升级" in item.value for item in app.error)
    assert any("发热/冒烟/漏液/起火风险" in item.value for item in app.error)


def test_customer_service_draft_preview_key_tracks_ticket_and_language():
    app = AppTest.from_file(str(PAGE), default_timeout=30).run()
    app.selectbox(key="cs_ticket_id").set_value("CS-0007")
    app.radio(key="cs_draft_language").set_value("中文")
    app.run()

    first_key = "cs_draft_preview_CS-0007_中文"
    assert app.text_area(key=first_key)
    app.text_area(key=first_key).set_value("仅用于 CS-0007 中文的编辑稿")
    app.run()
    assert app.session_state[first_key] == "仅用于 CS-0007 中文的编辑稿"

    app.selectbox(key="cs_ticket_id").set_value("CS-0009")
    app.radio(key="cs_draft_language").set_value("English")
    app.run()

    second_key = "cs_draft_preview_CS-0009_English"
    assert first_key != second_key
    assert second_key in app.session_state
    assert app.text_area(key=second_key).value != "仅用于 CS-0007 中文的编辑稿"
