"""利润对账 Streamlit 页面 AppTest。"""

from __future__ import annotations

from pathlib import Path

from streamlit.testing.v1 import AppTest

PAGE_PATH = str(
    Path(__file__).resolve().parents[2]
    / "src"
    / "ecommerce_agent_platform"
    / "interface"
    / "streamlit"
    / "pages"
    / "profit_reconciliation_tab.py"
)


def _all_text(at: AppTest) -> str:
    chunks: list[str] = []
    for elem in list(at.markdown) + list(at.success) + list(at.error) + list(at.warning) + list(at.info) + list(at.caption):
        chunks.append(str(elem.value))
    for metric in at.metric:
        chunks.append(f"{metric.label}:{metric.value}")
    for item in at.sidebar:
        pass
    return "\n".join(chunks)


def test_profit_page_renders_normal_dashboard() -> None:
    at = AppTest.from_file(PAGE_PATH, default_timeout=20)
    at.run()
    text = _all_text(at)
    assert "利润与对账看板" in text
    assert "订单额" in text
    assert "净实收" in text
    assert "贡献利润" in text
    assert "平台结算" in text
    assert "35.29%" in text
    assert "82.73%" in text
    assert at.session_state["pf_dataset"] == "normal"


def test_profit_page_missing_dataset_shows_block_and_restore() -> None:
    at = AppTest.from_file(PAGE_PATH, default_timeout=20)
    at.run()
    at.sidebar.radio[0].set_value("缺数演示数据").run()
    text = _all_text(at)
    assert "缺失数据阻断" in text or "待核实" in text
    at.sidebar.checkbox[0].check().run()
    restored = _all_text(at)
    assert "待核实" in restored or "贡献利润" in restored
