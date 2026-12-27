"""ERP/导入供应链目录选择：唯一选项、级联组合、模式切换与预算重算。"""
from __future__ import annotations

import json
import subprocess
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ecommerce_agent_platform.infrastructure.imports.service import get_import_service, reset_import_service
from ecommerce_agent_platform.interface.web.adapters.doubles import FakeDataService
from ecommerce_agent_platform.interface.web.adapters.gateway import reset_gateway
from ecommerce_agent_platform.interface.web.adapters.registry import register_data_service, reset_registry
from ecommerce_agent_platform.interface.web.bootstrap import bootstrap_runtime, reset_bootstrap
from ecommerce_agent_platform.interface.web.server import make_server

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "src/ecommerce_agent_platform/interface/web/static/index.html"
BASE = ""

UNIQUE_ERP = {
    "inventory": {
        "updated_at": "2026-12-26T16:00:00+08:00",
        "items": [
            {"store_id": "store-B", "warehouse_id": "EU-FBA-02", "sku_key": "SKU-THIRD-01", "sku": "SKU-THIRD-01", "quantity": 12},
        ],
    }
}
MULTI_ERP = {
    "inventory": {
        "updated_at": "2026-12-26T16:00:00+08:00",
        "items": [
            {"store_id": "store-B", "warehouse_id": "EU-FBA-02", "sku_key": "SKU-THIRD-01", "sku": "SKU-THIRD-01", "quantity": 12},
            {"store_id": "store-C", "warehouse_id": "WH-09", "sku_key": "SKU-009", "sku": "SKU-009", "quantity": 4},
        ],
    }
}


def call(method: str, path: str, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class SupplyCatalogSelectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global BASE
        cls.httpd = make_server("127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        BASE = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        reset_registry()
        reset_gateway()
        reset_bootstrap()
        reset_import_service()
        bootstrap_runtime(force=True)

    def tearDown(self):
        reset_registry()
        reset_gateway()
        reset_bootstrap()
        reset_import_service()

    def _import_inventory(self, rows: list[str]) -> None:
        text = "store_id,warehouse_id,sku_key,quantity,available,batch_no\n" + "\n".join(rows) + "\n"
        get_import_service().import_bytes("inventory", "inventory.csv", text.encode("utf-8"))

    def test_erp_unique_and_invalid_combination(self):
        register_data_service(FakeDataService(UNIQUE_ERP))
        reset_gateway()
        status, catalog = call("GET", "/api/supply-chain/catalog?mode=erp")
        self.assertEqual(status, 200)
        self.assertEqual(catalog["status"], "ok")
        self.assertEqual(catalog["meta"]["completeness"], "complete")
        self.assertEqual(catalog["stores"], ["store-B"])
        status, ok = call("POST", "/api/supply-chain/replenishment", {
            "mode": "erp", "store_id": "store-B", "warehouse_id": "EU-FBA-02",
            "sku_key": "SKU-THIRD-01", "budget_cny": "2500.00", "safety_days": 5,
        })
        self.assertEqual(status, 200)
        self.assertEqual(ok.get("sku_key"), "SKU-THIRD-01")
        self.assertNotEqual(ok.get("reason_code"), "invalid_combination")
        status, bad = call("POST", "/api/supply-chain/replenishment", {
            "mode": "erp", "store_id": "003", "warehouse_id": "WH-04",
            "sku_key": "SKU-003", "budget_cny": "2500.00", "safety_days": 5,
        })
        self.assertEqual(bad["status"], "error")
        self.assertEqual(bad["reason_code"], "invalid_combination")
        self.assertTrue(bad["recommendations_blocked"])
        self.assertIsNone(bad.get("draft"))

    def test_import_unique_and_invalid_combination(self):
        self._import_inventory(["store-B,EU-FBA-02,SKU-THIRD-01,12,10,B-1"])
        status, catalog = call("GET", "/api/supply-chain/catalog?mode=import")
        self.assertEqual(catalog["status"], "ok")
        self.assertEqual(catalog["stores"], ["store-B"])
        status, ok = call("POST", "/api/supply-chain/replenishment", {
            "mode": "import", "store_id": "store-B", "warehouse_id": "EU-FBA-02",
            "sku_key": "SKU-THIRD-01", "budget_cny": "1800.00",
        })
        self.assertEqual(ok.get("sku_key"), "SKU-THIRD-01")
        self.assertNotEqual(ok.get("reason_code"), "invalid_combination")
        status, bad = call("POST", "/api/supply-chain/replenishment", {
            "mode": "import", "store_id": "003", "warehouse_id": "WH-04",
            "sku_key": "SKU-003", "budget_cny": "1800.00",
        })
        self.assertEqual(bad["reason_code"], "invalid_combination")
        self.assertTrue(bad["recommendations_blocked"])

    def test_partial_catalog_is_not_treated_as_complete(self):
        items = [
            {"store_id": "store-B", "warehouse_id": "EU-FBA-02", "sku_key": f"SKU-{i:03d}", "sku": f"SKU-{i:03d}", "quantity": 1}
            for i in range(201)
        ]
        register_data_service(FakeDataService({"inventory": {"updated_at": "2026-12-26T16:00:00+08:00", "items": items}}))
        reset_gateway()
        status, catalog = call("GET", "/api/supply-chain/catalog?mode=erp")
        self.assertEqual(catalog["status"], "error")
        self.assertEqual(catalog["reason_code"], "catalog_incomplete")
        self.assertEqual(catalog["skus"], [])

    def test_page_functions_unique_multi_switch_and_budget(self):
        script = r"""
const fs = require('fs');
const html = fs.readFileSync(process.argv[1], 'utf8');
const start = html.indexOf('async function loadSupplyCatalog()');
const end = html.indexOf('async function loadScState()');
if (start < 0 || end < 0) throw new Error('supply functions missing');
const source = html.slice(start, end);
const S = { dataMode:'erp', store:'', scWarehouse:'', scSkuKey:'', scBudget:'10000.00', scSafetyDays:'', ds:'normal', scSku:'white' };
const REQ_SEQ = { supply:0 };
const LIVE = { supplyCatalog:null, supply:null, supplyErr:null };
const posts = [];
async function api(path){
  if (path.indexOf('mode=import') >= 0) return global.__catalogImport;
  return global.__catalogErp;
}
async function apiPost(path, body){ posts.push({path, body}); return { status:'ok', is_mock:false, sku_key: body.sku_key, calculation:{}, snapshot:{} }; }
async function loadScState(){}
function esc(v){ return String(v == null ? "" : v); }
eval(source);
(async () => {
  const unique = { status:'ok', stores:['store-B'], warehouses:['EU-FBA-02'], skus:[{store_id:'store-B', warehouse_id:'EU-FBA-02', sku_key:'SKU-THIRD-01'}], meta:{completeness:'complete'} };
  const multi = { status:'ok', stores:['store-B','store-C'], warehouses:['EU-FBA-02','WH-09'], skus:[
    {store_id:'store-B', warehouse_id:'EU-FBA-02', sku_key:'SKU-THIRD-01'},
    {store_id:'store-C', warehouse_id:'WH-09', sku_key:'SKU-009'}
  ], meta:{completeness:'complete'} };
  global.__catalogErp = unique;
  global.__catalogImport = unique;
  S.dataMode = 'erp'; S.store=''; S.scWarehouse=''; S.scSkuKey='';
  posts.length = 0;
  await loadSupply();
  const erpUniquePosts = posts.length;
  const erpUniqueBody = posts[0] && posts[0].body;
  const htmlUnique = supplySelectorsHtml();
  S.dataMode = 'import'; S.store=''; S.scWarehouse=''; S.scSkuKey='';
  posts.length = 0;
  await loadSupply();
  const importUniquePosts = posts.length;
  global.__catalogErp = multi;
  S.dataMode = 'erp'; S.store=''; S.scWarehouse=''; S.scSkuKey='';
  posts.length = 0;
  await loadSupply();
  const multiEmptyPosts = posts.length;
  S.store = 'store-C'; S.scWarehouse=''; S.scSkuKey='';
  syncSupplySelection();
  const cascadedWarehouse = S.scWarehouse;
  const cascadedSku = S.scSkuKey;
  posts.length = 0;
  await loadSupply();
  const multiValidPosts = posts.length;
  const multiValidBody = posts[0] && posts[0].body;
  S.store = '003'; S.scWarehouse = 'WH-04'; S.scSkuKey = 'SKU-003';
  posts.length = 0;
  await loadSupply();
  const invalidPosts = posts.length;
  S.dataMode = 'erp'; S.store='store-B'; S.scWarehouse='EU-FBA-02'; S.scSkuKey='SKU-THIRD-01'; S.scBudget='3333.00';
  global.__catalogErp = unique;
  posts.length = 0;
  await loadSupply();
  const budgetBody = posts[0] && posts[0].body;
  S.dataMode = 'mock';
  posts.length = 0;
  await loadSupply();
  const mockBody = posts[0] && posts[0].body;
  console.log(JSON.stringify({
    erpUniquePosts, erpUniqueBody, htmlUnique, importUniquePosts, multiEmptyPosts,
    cascadedWarehouse, cascadedSku, multiValidPosts, multiValidBody, invalidPosts, budgetBody, mockBody
  }));
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", script, str(INDEX)],
            check=True,
            capture_output=True,
            text=True,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["erpUniquePosts"], 1)
        self.assertEqual(payload["erpUniqueBody"]["store_id"], "store-B")
        self.assertEqual(payload["erpUniqueBody"]["warehouse_id"], "EU-FBA-02")
        self.assertEqual(payload["erpUniqueBody"]["sku_key"], "SKU-THIRD-01")
        self.assertIn("请选择", payload["htmlUnique"])
        self.assertIn('value="store-B" selected', payload["htmlUnique"])
        self.assertEqual(payload["importUniquePosts"], 1)
        self.assertEqual(payload["multiEmptyPosts"], 0)
        self.assertEqual(payload["cascadedWarehouse"], "WH-09")
        self.assertEqual(payload["cascadedSku"], "SKU-009")
        self.assertEqual(payload["multiValidPosts"], 1)
        self.assertEqual(payload["multiValidBody"]["store_id"], "store-C")
        self.assertEqual(payload["invalidPosts"], 0)
        self.assertEqual(payload["budgetBody"]["budget_cny"], "3333.00")
        self.assertEqual(payload["mockBody"]["mode"], "mock")
        self.assertEqual(payload["mockBody"]["sku"], "white")


if __name__ == "__main__":
    unittest.main()
