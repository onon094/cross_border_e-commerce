"""Codex 三期复验回归：competitor_display_rows 不得被覆盖丢失。

原集成测试 tests/integration/test_mvp_three_line_integration.py 第 14 行导入
competitor_display_rows 并断言竞品表全字符串、评论数保留「待核实」与数字字符串。
本文件在选品独立包内复刻同等断言（不删除/放宽原测试），原文件全量复跑
需在集成环境执行。
"""
from pathlib import Path

from streamlit.testing.v1 import AppTest

from ecommerce_agent_platform.interface.streamlit.pages.product_research_tab import (
    _display_text,
    competitor_display_rows,
)

PAGE = (
    Path(__file__).resolve().parents[2]
    / "src/ecommerce_agent_platform/interface/streamlit/pages/product_research_tab.py"
)


def test_display_text_pending_label():
    assert _display_text(None) == "待核实"
    assert _display_text("") == "待核实"
    assert _display_text(12840) == "12840"


def test_competitor_display_rows_are_all_strings_and_keep_pending_label():
    at = AppTest.from_file(str(PAGE), default_timeout=40).run()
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


def test_page_source_keeps_competitor_rows_call():
    source = PAGE.read_text(encoding="utf-8")
    assert "competitor_display_rows" in source
    assert '"评论数": _display_text(c.review_count)' in source
    assert "st.dataframe(competitor_display_rows(result.candidates)" in source
