import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import pytest

PAGE = ROOT / "src/ecommerce_agent_platform/interface/streamlit/pages/product_research_tab.py"


def test_page_syntax_and_pr_prefix():
    src = PAGE.read_text(encoding="utf-8")
    compile(src, str(PAGE), "exec")
    assert "def render()" in src and 'if __name__ == "__main__"' in src
    assert "pr_keyword" in src and "pr_online" in src and "pr_result" in src
    assert not (ROOT / "pages").exists()  # 不创建根 pages/


def test_streamlit_apptest_offline_demo():
    st_testing = pytest.importorskip("streamlit.testing.v1")
    at = st_testing.AppTest.from_file(str(PAGE), default_timeout=60).run()
    assert not at.exception, [str(e.value) for e in at.exception]
    texts = " ".join([str(getattr(e, "value", "")) for e in at.markdown] +
                     [str(getattr(e, "value", "")) for e in at.caption] +
                     [str(getattr(e, "value", "")) for e in at.warning])
    assert "含模拟" in texts
    # 会话键 pr_ 前缀
    assert "pr_result" in at.session_state
    result = at.session_state["pr_result"]
    assert len(result.steps) == 9
    assert result.profit.max_purchase_price.display() == "9.00 USD"
