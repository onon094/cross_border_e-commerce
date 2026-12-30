from datetime import date
from pathlib import Path
import sys

from streamlit.testing.v1 import AppTest

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root / "streamlit_workbench"))
sys.path.insert(0, str(root / "src"))
from demo_store import CATALOG, snapshot


def test_store_reconciliation():
    for sku in CATALOG:
        end = date(2026, 3, 1)
        d = snapshot(sku, end)
        assert d == snapshot(sku, end)
        assert len(d["ads"]) == 30
        assert all(0 < r[2] <= r[1] for r in d["ads"])
        assert d["attributed"] <= d["gross"]
        assert {o[1]:o[3] for o in d["orders"] if o[3]} == {t[2]:t[4] for t in d["tickets"]}
        assert len(set(o[1] for o in d["orders"])) == len(d["orders"])
        assert d["profit"] == sum(o[2]-o[3]-o[4]-o[5]-o[7] for o in d["orders"]) - sum(a[2] for a in d["ads"])
        assert d["restock"] == max(0,d["need"]-d["stock"]-d["inbound"])


def test_store_navigation():
    at = AppTest.from_file(str(root/"streamlit_workbench/app.py"), default_timeout=30).run()
    at.button(key="nav_demo_store").click().run()
    at.selectbox(key="store_select").select("SIM-OFF01").run()
    assert len(at.get("download_button")) == 4
    for name in ("profit","cs","ads","supply_chain","research","demo_store"):
        at.button(key="nav_"+name).click().run()
        assert not at.exception
        assert at.selectbox(key="store_select").value == "SIM-OFF01"

def test_catalog_profiles():
    from demo_store import comparison
    df = comparison(date(2026, 3, 1))
    assert len(df) == df["模拟SKU"].nunique() == 60
    assert df["品类"].nunique() == 10
    assert (df.loc[df["场景"] == "亏损", "净利 USD"] < 0).all()
    assert (df.loc[df["场景"] == "热销缺货", "现货"] == 0).all()
    assert (df.loc[df["场景"] == "库存充裕", "补货缺口"] == 0).all()
