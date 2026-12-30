from pathlib import Path
import pytest
from streamlit.testing.v1 import AppTest

APP = Path(__file__).resolve().parents[2]/"streamlit_workbench/app.py"


@pytest.mark.parametrize("legacy",[False,True])
def test_single_workbench_navigation(tmp_path,monkeypatch,legacy):
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path))
    app=AppTest.from_file(str(APP),default_timeout=40)
    if legacy:
        app.query_params["store"]="sim"
    app.run()
    assert not app.exception
    assert app.session_state["current_page"]=="home"
    assert len([b for b in app.button if str(b.key).startswith("home_go_")])==6
    assert len(app.metric)==8
    assert any("今天想解决什么问题" in m.value for m in app.markdown)
    assert app.button(key="nav_timeline") and app.button(key="nav_manage")
    app.button(key="home_go_research").click().run()
    assert not app.exception
    assert app.button(key="dir_market") and app.selectbox(key="store_select")
    app.button(key="nav_demo_store").click().run()
    app.button(key="nav_home").click().run()
    assert not app.exception and app.button(key="home_go_research")
    assert "linked_mode" not in app.session_state
