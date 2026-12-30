from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
import sys
import pytest
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/"streamlit_workbench"), str(ROOT/"src")]
import store_ledger as db
from demo_store import CATALOG, snapshot


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path))
    end = db.initialize(CATALOG, snapshot, date(2026,12,29))
    return "SIM-PET01",end


def test_lifecycle(store):
    sku, end = store
    _, base = db.read(sku)
    ref = db.transact(sku,0,"request",200)
    db.transact(sku,1,"approve",ref=ref)
    _, d = db.read(sku)
    assert d["committed"] == 140000 and d["inbound"] == base["inbound"]+200
    assert d["profit"] == base["profit"]
    db.transact(sku,2,"receive",ref=ref)
    with pytest.raises(ValueError):
        db.transact(sku,3,"receive",ref=ref)
    with pytest.raises(ValueError):
        db.transact(sku,3,"sell",9999)
    batch = db.transact(sku,3,"sell",50)
    for i in range(5):
        db.transact(sku,4+i,"return",ref=f"{batch}-{i+1:03}")
    with pytest.raises(ValueError):
        db.transact(sku,9,"return",ref=batch+"-001")
    assert db.initialize(CATALOG,snapshot,date(2027,1,10))==end
    rev,d = db.read(sku)
    assert rev==9 and d["stock"]==base["stock"]+155 and d["committed"]==0
    assert d["inbound"]==base["inbound"]
    assert d["gross"]-base["gross"]==150000 and d["refunds"]-base["refunds"]==15000
    assert d["profit"]-base["profit"]==45*(3000-450-700)-50*550
    db.transact(sku,9,"scrap",ref=batch+"-006")
    _,d = db.read(sku)
    assert d["stock"]==base["stock"]+155
    history = db.history(sku,end,d,snapshot)
    assert len(history)==730 and history==db.history(sku,end,d,snapshot)
    assert sum(history[k][2] for k in sorted(history)[-30:]) == d["profit"]
    assert db.read("SIM-PET02")[0]==0


def test_double_submit_and_ads(store):
    sku,_ = store
    def go(i):
        try:
            return db.transact(sku,0,"request",10)
        except ValueError:
            return None
    with ThreadPoolExecutor(8) as pool:
        refs = list(filter(None,pool.map(go,range(8))))
    assert len(refs)==1
    db.transact(sku,1,"cancel",ref=refs[0])
    _,d = db.read(sku)
    left = d["cap"]-d["ads"][-1][2]
    with pytest.raises(ValueError):
        db.transact(sku,2,"ad",left+1)
    db.transact(sku,2,"ad",left)
    assert db.read(sku)[1]["profit"]==d["profit"]-left
    assert len(db.recent(sku))==3


def test_buttons(store):
    sku,_ = store
    at=AppTest.from_file(str(ROOT/"streamlit_workbench/app.py"),default_timeout=30).run()
    at.selectbox(key="simrole").select("管理员").run()
    at.button(key="nav_demo_store").click().run()
    for i,action in enumerate(["request","approve","receive","sell","return"]):
        if action=="sell":
            at.radio(key="sim_stage").set_value("销售").run()
        if action=="return":
            at.radio(key="sim_stage").set_value("退货").run()
        at.button(key=f"sim_{sku}_{i}_{action}").click().run()
        assert not at.exception
        assert db.read(sku)[0]==i+1
    for stage in ("操作记录","两年趋势","广告支出"):
        at.radio(key="sim_stage").set_value(stage).run()
        assert not at.exception


def test_linked_workflow(store):
    sku,_ = store
    at=AppTest.from_file(str(ROOT/"streamlit_workbench/app.py"),default_timeout=30).run()
    at.selectbox(key="simrole").select("管理员").run()
    def click(key):
        at.button(key=key).click().run()
        assert not at.exception, at.exception
    click("nav_demo_store")
    click("nav_home")
    original = [m.value for m in at.metric]
    click("nav_supply_chain")
    at.number_input(key=f"sim_{sku}_0_buy").set_value(20).run()
    click(f"sim_{sku}_0_request")
    click("nav_approvals")
    click(f"center_{sku}-PO1_1_approve")
    click("nav_supply_chain")
    click(f"sim_{sku}_2_receive")
    click("nav_profit")
    click(f"sim_{sku}_3_sell")
    click("nav_cs")
    click(f"sim_{sku}_4_return")
    click("nav_ads")
    click(f"sim_{sku}_5_ad")
    click("nav_research")
    assert at.selectbox(key="store_select").value==sku
    click("nav_home")
    after = [m.value for m in at.metric]
    assert int(after[4])==int(original[4])+20
    assert int(after[0])==int(original[0])+1
    assert after[2]!=original[2] and after[3]!=original[3]
    click("nav_audit")
    assert len(at.dataframe[0].value)==6
    click("nav_home")
    assert "linked_mode" not in at.session_state
    assert at.button(key="home_go_research")
    assert at.button(key="nav_manage")
