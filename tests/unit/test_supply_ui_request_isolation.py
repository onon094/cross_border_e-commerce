import subprocess
from pathlib import Path

HTML = Path(__file__).resolve().parents[2] / "src/ecommerce_agent_platform/interface/web/static/index.html"


def test_supply_out_of_order_and_failure_isolation():
    html = HTML.read_text(encoding="utf-8")
    source = html[html.index("async function loadSupplyCatalog()"):html.index("function dataModeQs(")]
    source += html[html.index("function buildSupplyViewData()"):html.index("function computeSupplierBudgetPreview(")]
    harness = """
const assert = require("node:assert/strict");
const S = {dataMode:"mock", scSku:"white", ds:"normal", scBudget:"4900", scInvQuery:"A"};
const LIVE = {on:true};
const REQ_SEQ = {supply:0,inventory:0,scState:0};
const pending = [];
function defer(){ return new Promise((resolve,reject)=>pending.push({resolve,reject})); }
const apiPost = defer;
let delayState = false;
const api = path => !delayState && path.endsWith("/state") ? Promise.resolve({orders:[]}) : defer();
async function check(){
  for (const fail of [false,true]){
    S.scSku="white";
    const old=loadSupply();
    S.scSku="red";
    const fresh=loadSupply();
    pending[1].resolve({run_id:"red",status:"ok"});
    await fresh;
    if(fail) pending[0].reject(new Error("old failure"));
    else pending[0].resolve({run_id:"white",status:"ok"});
    await old;
    assert.equal(LIVE.supply?.run_id,"red");
    assert.equal(LIVE.supplyErr,null);
    pending.length=0;
  }
  const a=loadSupplyInventory();
  S.scInvQuery="B";
  const b=loadSupplyInventory();
  pending[1].resolve({sku:"B"});
  await b;
  pending[0].resolve({sku:"A"});
  await a;
  assert.equal(LIVE.supplyInv.sku,"B");
  pending.length=0;
  S.dataMode="import";
  const before=loadSupply();
  S.dataMode="mock";
  const after=loadSupply();
  pending[1].resolve({run_id:"mock",status:"ok"});
  await after;
  pending[0].resolve({status:"error",message:"expired"});
  await before;
  assert.equal(LIVE.supply.run_id,"mock");
  assert.equal(LIVE.supplyCatalog,null);
  pending.length=0;
  const failed=loadSupply();
  pending[0].reject(new Error("network failure"));
  await failed;
  assert.equal(buildSupplyViewData().error,true);
  assert.equal(LIVE.supplyErr,"network failure");
  delayState=true;
  pending.length=0;
  const staleState=loadScState();
  const freshState=loadScState();
  pending[1].resolve({orders:[{run_id:"latest"}]});
  await freshState;
  pending[0].reject(new Error("stale state"));
  await staleState;
  assert.equal(LIVE.scState.orders[0].run_id,"latest");
  assert.equal(LIVE.scStateErr,null);
  const badState=loadScState();
  pending[2].reject(new Error("failed state"));
  await badState;
  assert.equal(LIVE.scState,null);
  assert.equal(LIVE.scStateErr,"failed state");
}
check().catch(err=>{console.error(err);process.exitCode=1});
"""
    subprocess.run(["node", "-"], input=source + harness, text=True, encoding="utf-8", check=True, timeout=10)
