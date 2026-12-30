import sqlite3
from datetime import date
from pathlib import Path
import sys
import pytest
from streamlit.testing.v1 import AppTest

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT/"streamlit_workbench"),str(ROOT/"src")]
import store_management as mgr
import store_ledger as db
from store_clock import advance
from demo_store import CATALOG,snapshot,SCENES


@pytest.fixture(autouse=True)
def local(tmp_path,monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA",str(tmp_path))


def init():
    return db.initialize(CATALOG,snapshot,date(2026,12,29))


def test_sites_roles_restore():
    sku="SIM-PET01"
    end=init()
    initial=db.read(sku)[1]
    saved=mgr.backup()
    for site in ["UK","CA"]:
        with mgr.profile(site,"管理员"):
            init()
            assert db.read(sku)[1]["orders"]!=initial["orders"]
            with pytest.raises(ValueError):
                mgr.restore(saved)
            db.transact(sku,0,"sell")
    assert db.read(sku)[0]==0
    with mgr.profile("US","查看者"):
        for action in db.ACTIONS:
            with pytest.raises(PermissionError):
                db.transact(sku,0,action)
        for fn,args in [(advance,(end,1,SCENES)),(mgr.backup,()),(mgr.restore,(saved,))]:
            with pytest.raises(PermissionError):
                fn(*args)
    with mgr.profile("US","采购员"):
        ref=db.transact(sku,0,"request",4)
        with pytest.raises(PermissionError):
            db.transact(sku,1,"approve",ref=ref)
    with mgr.profile("US","审批主管"):
        db.transact(sku,1,"approve",ref=ref)
    advanced=advance(end,7,SCENES)
    assert any("推进前" in f.name for f in mgr.backups())
    before=db.read(sku)
    guard=mgr.restore(saved)
    assert init()==end and db.read(sku)[1]==initial and not db.recent(sku)
    with pytest.raises(ValueError):
        db.transact(sku,before[0],"sell")
    mgr.restore(guard)
    assert init()==advanced and before[1]==db.read(sku)[1]
    with mgr.profile("UK","查看者"):
        assert db.read(sku)[0]==1
    saved.write_bytes(b"bad file")
    with pytest.raises(sqlite3.Error):
        mgr.restore(saved)
    assert db.read(sku)[1]==before[1]


def test_management_ui():
    at=AppTest.from_file(str(ROOT/"streamlit_workbench/app.py"),default_timeout=45).run()
    at.selectbox(key="simrole").select("管理员").run()
    at.button(key="nav_demo_store").click().run()
    at.selectbox(key="simsite").select("UK").run()
    at.button(key="nav_manage").click().run()
    at.button(key="backup_UK").click().run()
    assert not at.exception
    with mgr.profile("UK","管理员"):
        selected=mgr.backups()[0]
    at.checkbox(key="confirm_"+selected.stem).check().run()
    at.button(key="restore_"+selected.stem).click().run()
    assert not at.exception and at.success
    at.selectbox(key="simrole").select("查看者").run()
    assert at.button(key="backup_UK").disabled
    at.button(key="nav_supply_chain").click().run()
    assert not at.exception and at.button(key="sim_SIM-PET01_1_request").disabled
    at.selectbox(key="simsite").select("US").run()
    assert not at.exception and at.button(key="sim_SIM-PET01_0_request").disabled
