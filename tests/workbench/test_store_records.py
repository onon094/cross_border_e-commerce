from datetime import date
from decimal import Decimal
from pathlib import Path
import sys
import pytest
from streamlit.testing.v1 import AppTest

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT/"streamlit_workbench"),str(ROOT/"src")]
import store_management as mgr
import store_records as records
import store_ledger as db
from store_clock import advance
from demo_store import CATALOG, SCENES, snapshot, comparison

SKU="USR-A1"
ITEM=dict(name="样品杯",price=2100,cost=700,fee=300,listed=True,category="水具")


@pytest.fixture
def store(tmp_path,monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path))
    return db.initialize(CATALOG,snapshot,date(2026,12,29))


def test_order_summary(store):
    records.create(SKU,ITEM,10,store)
    ref=db.transact(SKU,1,"reserve",3)
    assert records.sales_rows(db.read(SKU)[1])[0][0][4:]==[6300,0,0,0]
    db.transact(SKU,2,"dispatch",ref=ref)
    db.transact(SKU,3,"return",ref=ref+"-001")
    d=db.read(SKU)[1]
    rows,lines=records.sales_rows(d,ref+"-001")
    assert records.order_count(d)==len(rows)==1 and len(lines)==3
    assert rows[0][2:]==["部分退款",3,6300,6300,2100,4200]
    db.transact(SKU,4,"sell",2)
    assert records.order_count(db.read(SKU)[1])==3
    archived=d.pop("orders")
    d["orders"]=[]
    assert records.sales_rows(d)==([],[])
    assert records.sales_rows(d,ref,archived=archived)==(rows,lines)


def test_archived_full_refund(store):
    records.create(SKU,ITEM,10,store)
    ref=db.transact(SKU,1,"reserve",3)
    db.transact(SKU,2,"dispatch",ref=ref)
    for i in range(3):
        db.transact(SKU,3+i,"return",ref=f"{ref}-{i+1:03}")
    for rev in range(6,18,2):
        other=db.transact(SKU,rev,"reserve",1)
        db.transact(SKU,rev+1,"void",ref=other)
    db.transact(SKU,18,"sell",1)
    similar=db.transact(SKU,19,"reserve",1)
    assert similar==ref+"0"
    before=records.search_sales(SKU,db.read(SKU)[1],ref)
    assert len(before[0])==1 and len(before[1])==3
    assert before[0][0][2:]==["全额退款",3,6300,6300,6300,0]
    advance(store,30,SCENES)
    d=db.read(SKU)[1]
    assert ref not in {row[1] for row in records.search_sales(SKU,d)[0]}
    assert records.search_sales(SKU,d,ref)==before
    assert records.search_sales(SKU,d,ref+"-002","全额退款")==before
    assert records.search_sales(SKU,d,ref,"待发货")==([],[])
    assert similar in {row[1] for row in records.search_sales(SKU,d,SKU+"-D")[0]}


def test_order(store):
    saved=mgr.backup()
    records.create(SKU,ITEM,10,store)
    assert len(comparison(store))==61
    ref=db.transact(SKU,1,"reserve",7)
    with pytest.raises(ValueError):
        db.transact(SKU,2,"sell",4)
    other=db.transact(SKU,2,"reserve",3)
    db.transact(SKU,3,"void",ref=other)
    assert records.sales_rows(db.read(SKU)[1],other)[0][0][5:]==[0,0,0]
    db.transact(SKU,4,"edit",fields=dict(ITEM,price=3000,listed=False))
    with pytest.raises(ValueError):
        db.transact(SKU,5,"reserve")
    end=advance(store,31,SCENES)
    rev,d=db.read(SKU)
    assert not d["orders"] and not d["spend"] and records.available(d)==3
    db.transact(SKU,rev,"dispatch",ref=ref)
    with pytest.raises(ValueError):
        db.transact(SKU,rev+1,"dispatch",ref=ref)
    _,d=db.read(SKU)
    assert d["gross"]==7*2100 and d["stock"]==3 and not records.held(d)
    db.transact(SKU,rev+1,"return",ref=ref+"-001")
    _,d=db.read(SKU)
    assert d["stock"]==4 and d["refunds"]==2100
    guard=mgr.restore(saved)
    assert SKU not in records.names()
    mgr.restore(guard)
    assert db.read(SKU)[1]==d
    with mgr.profile("CA","管理员"):
        db.initialize(CATALOG,snapshot,store)
        assert SKU not in records.names()


def test_supplier_and_fx(store):
    sku="SIM-PET01"
    v=dict(name="工厂A",price=455,lead=5,active=True)
    db.transact(sku,0,"vendor",fields=v)
    po=db.transact(sku,1,"request",10,ref="工厂A")
    db.transact(sku,2,"vendor",fields=dict(v,price=599,update=True))
    db.transact(sku,3,"approve",ref=po)
    assert db.read(sku)[1]["committed"]==4550
    assert records.convert(750,"6.69")==Decimal("50.18")
    with pytest.raises(ValueError):
        records.convert(750,0)
    with mgr.profile("US","查看者"):
        with pytest.raises(PermissionError):
            records.create(SKU,ITEM,10,store)


def test_ui(store):
    at=AppTest.from_file(str(ROOT/"streamlit_workbench/app.py"), default_timeout=35).run()
    at.selectbox(key="simrole").select("管理员").run()
    at.button(key="nav_products").click().run()
    at.radio[0].set_value("新增商品").run()
    at.text_input[0].set_value("A1")
    at.text_input[2].set_value("样品杯")
    at.number_input[0].set_value(12)
    next(b for b in at.button if b.label=="保存商品").click().run()
    assert not at.exception and SKU in records.names()
    at.button(key="nav_sales").click().run()
    assert at.selectbox(key="store_select").value==SKU
    at.button(key="sales_US_USR-A1_1_reserve").click().run()
    at.button(key="sales_US_USR-A1_2_dispatch").click().run()
    for page in ("suppliers","demo_store","supply_chain","profit","research","ads","cs"):
        at.button(key="nav_"+page).click().run()
        assert not at.exception
        assert at.selectbox(key="store_select").value==SKU
    at.selectbox(key="currency_US").select("CNY").run()
    at.button(key="nav_home").click().run()
    assert not at.exception and at.metric[1].value.startswith("CNY")
