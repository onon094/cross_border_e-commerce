from datetime import date,timedelta
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import sys

import pytest
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/"streamlit_workbench"), str(ROOT/"src")]
import store_ledger as db
from store_clock import advance
from demo_store import SCENES,CATALOG,snapshot


@pytest.fixture
def start(tmp_path,monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path))
    return db.initialize(CATALOG,snapshot,date(2026,12,29))


def test_year(start):
    sku="SIM-PET01"
    baseline=db.read(sku)[1]
    ref=db.transact(sku,0,"request",100)
    db.transact(sku,1,"approve",ref=ref)
    db.transact(sku,2,"request",15)
    hist=db.history(sku,start,baseline,snapshot)
    end=advance(start,365,SCENES)
    assert db.initialize(CATALOG,snapshot,start)==end
    with sqlite3.connect(db.path()) as con:
        assert con.execute("SELECT count(*) FROM sim_days").fetchone()[0]==365*60
        assert con.execute("SELECT count(*) FROM sim_days WHERE stock<0 OR attributed>sold").fetchone()[0]==0
        assert con.execute("SELECT day FROM sim_days WHERE sku=? AND arrivals=?",(sku,ref)).fetchone()[0]==str(start+timedelta(days=22))
        for code in CATALOG:
            _,d=db.read(code)
            assert len(d["ads"])==30 and d["ads"][-1][0]==str(end)
            a,b,c=con.execute("SELECT sum(received),sum(sold),sum(restocked) FROM sim_days WHERE sku=?",(code,)).fetchone()
            assert d["stock"]==CATALOG[code][4]+a-b+c
            assert d["attributed"]==sum(row[3] for row in d["ads"])
            assert d["inbound"]==d["committed"]==0
    d=db.read(sku)[1]
    assert d["po"][ref][1]=="已入库" and d["po"][sku+"-PO3"][1]=="待审批"
    h=db.history(sku,end,d,snapshot)
    assert len(h)==730 and h[str(start-timedelta(days=1))]==hist[str(start-timedelta(days=1))]
    assert sum(h[k][2] for k in sorted(h)[-30:])==d["profit"]
    assert not d["orders"]
    at=AppTest.from_file(str(ROOT/"streamlit_workbench/app.py"),default_timeout=40).run()
    at.selectbox(key="simrole").select("管理员").run()
    for page in ("demo_store","home","supply_chain","research","profit","ads","cs","timeline"):
        at.button(key="nav_"+page).click().run()
        assert not at.exception


def test_rollback_and_repeat(start):
    with pytest.raises(KeyError):
        advance(start,3,{"SIM-PET01":"常规"})
    assert db.read("SIM-PET01")[0]==0
    def run(i):
        try:
            return advance(start,1,SCENES)
        except ValueError:
            return None
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(run,range(2))).count(None)==1
    assert db.read("SIM-PET01")[0]==1


def test_button(start):
    at=AppTest.from_file(str(ROOT/"streamlit_workbench/app.py"),default_timeout=30).run()
    at.selectbox(key="simrole").select("管理员").run()
    for page in ("demo_store","timeline"):
        at.button(key="nav_"+page).click().run()
    at.checkbox(key=f"ok_{start}_1").check().run()
    at.button(key=f"go_{start}_1").click().run()
    assert not at.exception and db.read("SIM-PET01")[0]==1
    at.run()
    assert db.read("SIM-PET01")[0]==1
