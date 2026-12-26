from pathlib import Path

from streamlit.testing.v1 import AppTest


PAGE = Path(__file__).resolve().parents[2] / "src" / "ecommerce_agent_platform" / "interface" / "streamlit" / "pages" / "customer_service_tab.py"


def test_customer_service_app_test_renders_rma_workspace_and_prefixed_session_keys():
    app = AppTest.from_file(str(PAGE), default_timeout=30).run()
    assert not app.exception
    assert any("智能客服、退货与合规工作台" in item.value for item in app.markdown)
    assert any("100" in metric.label or "实际退回件数" in metric.label for metric in app.metric)
    assert any(key.startswith("cs_") for key in app.session_state)


def test_customer_service_app_test_can_select_safety_ticket_and_switch_draft_language():
    app = AppTest.from_file(str(PAGE), default_timeout=30).run()
    app.selectbox(key="cs_ticket_id").set_value("CS-0008")
    app.radio(key="cs_draft_language").set_value("English")
    app.run()
    assert not app.exception
    assert any("安全升级" in item.value for item in app.error)
    assert any("发热/冒烟/漏液/起火风险" in item.value for item in app.error)
