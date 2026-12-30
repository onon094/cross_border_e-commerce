from datetime import date
from pathlib import Path
import sys
import pytest
from streamlit.testing.v1 import AppTest

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT/"streamlit_workbench"),str(ROOT/"src")]
import store_ledger as db
import store_management as mgr
import store_workflows as flow
from store_clock import advance
from demo_store import CATALOG, SCENES, snapshot


@pytest.fixture
def store(tmp_path,monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path))
    return db.initialize(CATALOG,snapshot,date(2026,12,29))


def test_supplier_fifo_and_ticket(store):
    sku="SIM-PET01"
    _,base=db.read(sku)
    ref=db.transact(sku,0,"request",20,"加急供货商")
    db.transact(sku,1,"approve",ref=ref)
    assert db.read(sku)[1]["committed"]==20*784
    db.transact(sku,2,"receive",ref=ref)
    batch=db.transact(sku,3,"sell",base["stock"]+1)
    _,d=db.read(sku)
    assert d["orders"][-2][7]==700 and d["orders"][-1][7]==784
    assert flow.stock_value(d)==19*784 and d["committed"]==0
    oid=d["orders"][-1][1]
    db.transact(sku,4,"return",ref=oid,reason="质量问题")
    _,d=db.read(sku)
    tid="T-"+oid
    assert flow.stock_value(d)==20*784 and d["cases"][tid]["source"]==ref
    with pytest.raises(ValueError):
        db.transact(sku,5,"close",ref=tid)
    with mgr.profile("US","客服"):
        for i,action in enumerate(["claim","escalate","resolve","close"]):
            db.transact(sku,5+i,action,ref=tid,reason="已核查")
    _,after=db.read(sku)
    assert after["profit"]==d["profit"] and after["stock"]==d["stock"]
    advance(store,32,SCENES)
    assert db.read(sku)[1]["cases"][tid]["state"]=="已关闭"


def test_campaign(store):
    sku="SIM-OFF01"
    with mgr.profile("US","广告运营"):
        db.transact(sku,0,"budget",1800)
    with pytest.raises(ValueError):
        db.transact(sku,1,"budget",1300)
    end=advance(store,7,SCENES)
    rev,d=db.read(sku)
    exp=d["experiments"][0]
    assert len(exp["before"])==len(exp["after"])==7
    assert all(r[1]==1800 and r[2]<=1800 for r in exp["after"])
    assert exp["after"]==d["ads"][-7:]
    db.transact(sku,rev,"budget",3000)
    advance(end,31,SCENES)
    _,d=db.read(sku)
    assert d["experiments"][0]==exp and d["cap"]==3000


def test_controls(store):
    at=AppTest.from_file(str(ROOT/"streamlit_workbench/app.py"),default_timeout=40).run()
    at.selectbox(key="simrole").select("管理员").run()
    def go(key):
        at.button(key=key).click().run()
        assert not at.exception
    go("nav_demo_store")
    go("nav_supply_chain")
    at.selectbox(key="sim_SIM-PET01_0_vendor").select("经济供货商").run()
    go("sim_SIM-PET01_0_request")
    go("nav_approvals")
    assert at.dataframe[0].value.iloc[0]["金额 USD"]>0
    go("nav_ads")
    at.number_input(key="sim_SIM-PET01_1_cap").set_value(18.).run()
    go("sim_SIM-PET01_1_budget")
    go("nav_cs")
    at.text_input[0].set_value("核对退回商品").run()
    go("sim_SIM-PET01_2_claim")
    assert db.read("SIM-PET01")[0]==3
