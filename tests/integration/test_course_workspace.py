import json
import subprocess
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager

import pytest

from ecommerce_agent_platform.interface.web.server import make_server


@contextmanager
def server(db, role="reviewer"):
    with make_server("127.0.0.1", 0, course_db=db, course_role=role) as srv:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()

        def request(path, body=None, status=200):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/api/" + path,
                                         None if body is None else json.dumps(body).encode(),
                                         {"Content-Type": "application/json"})
            try:
                response = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=8)
            except urllib.error.HTTPError as e:
                response = e
            with response:
                result = json.load(response)
                assert response.status == status, result
                return result

        try:
            request.port = srv.server_port
            yield request
        finally:
            srv.shutdown()
            thread.join()


def test_role_enforced_and_audit_retained(tmp_path):
    db = tmp_path / "archive.db"
    sc = "supply-chain/"
    with server(db) as call:
        r = call(sc+"replenishment", dict(sku="white", budget_cny="4000"))
        order = call(sc+"purchase-orders", dict(run_id=r["run_id"], supplier_id="SUP-STD-01"))["order"]
        req = dict(approval_id=order["approval_id"], action="approve", note="private-approval-note")
        for extra in (dict(authorized="false"), dict(actor_role="finance"), dict(authorized=False)):
            assert call(sc+"approvals/decide", {**req, **extra}, 403)["error"] == "PermissionDenied"
        assert call(sc+"state")["orders"][0]["state"] == "PENDING"
        assert call(sc+"approvals/decide", req)["order"]["state"] == "APPROVED"
        archive = call("course/archive")
        assert archive["total"] > 0 and req["note"] not in json.dumps(archive)
        call(sc+"reset", {})
        assert call("course/archive") == archive
    with server(db, "viewer") as call:
        assert call("course/archive") == archive
        assert call(sc+"purchase-orders", {"authorized": True}, 403)["error"] == "PermissionDenied"


def test_ad_scope_and_terminal_review(tmp_path):
    db = tmp_path / "archive.db"
    path = "course/experiment"
    params = dict(mode="mock", currency="USD", window=7, action="submit")
    with server(db) as call:
        ad = call("advertising-operations?mode=mock&currency=USD&window=7")
        assert ad["course_sample"] == dict(ctr="2.00%", cpc="0.50", cvr="10.00%", acos="12.50%", roas="8.00")
        assert ad["course_review"]["status"] == "DRAFT"
        row = call(path, params)
        assert row["status"] == "PENDING" and call(path, params) == row
        decision = dict(params, approval_id=row["id"], action="approve")
        call(path, dict(decision, mode="erp"), 400)
        call(path, dict(decision, store_id="wrong"), 400)
        call(path, dict(decision, currency="CNY", window=14), 409)
        assert call(path, decision)["status"] == "APPROVED"
        call(path, dict(decision, action="reject"), 409)
    with server(db, "viewer") as call:
        result = call("advertising-operations?mode=mock&currency=USD&window=7")["course_review"]
        assert not result["executed"] and result["status"] == "APPROVED"
        call(path, dict(params, actor_role="advertising_owner", authorized=True), 403)


def test_snapshot_append_and_reopen(tmp_path):
    db = tmp_path / "archive.db"
    req = dict(mode="mock", ticket_id="CS-0007", action="record")
    path = "course/snapshot"
    with server(db) as call:
        original = call(path, req)
        assert [r["citations"][0]["version"] for r in original["rows"]] == ["v1", "v2"]
        assert call(path, req) == original
        call(path, dict(req, ticket_id="unknown"), 400)
        call(path, dict(req, mode="erp"), 400)
    with server(db, "viewer") as call:
        assert call(path, dict(req, action="read")) == original
        assert call(path, dict(req, action="read", ticket_id="CS-0008"))["rows"] == []
        call(path, req, 403)


def test_course_is_loopback_only(tmp_path):
    with pytest.raises(ValueError):
        make_server("0.0.0.0", 0, course_db=tmp_path / "test.db")


def test_merchant_actions_against_loopback(tmp_path):
    # Run the actual inline controller against a fresh server without opening a browser.
    script = r'''const base="http://127.0.0.1:PORT_HERE";
const document={addEventListener(){},querySelector(){return {value:"4800.00"}}}, window={addEventListener(){}}, location={protocol:"http:",hash:"#supply?tab=cases",origin:base},history={pushState(){}};
(async()=>{
const html=await (await fetch(base)).text();
const src=html.split("<script>")[1].split("</script>")[0];
new (require("vm").Script)(src);
const test=`
(async()=>{
render=()=>{};
LIVE.on=true;
S.dataMode="erp"; LIVE.supply={run_id:"previous"};
applyRouteTarget("#supply?tab=cases&data_mode=mock");
if(LIVE.supply || S.scTab!=="cases" || S.dataMode!=="mock")throw Error("scope");
await loadPage();
await runCourse({dataset:{course:"cases"}});
if(!renderSupply().includes("通过 8 / 8"))throw Error("cases");
console.log("PASS cases");
applyRouteTarget("#supply?tab=policy&data_mode=mock");
await loadPage();
if(!renderSupply().includes("对比全部版本"))throw Error("policy");
console.log("PASS policy");
for(const [target,needle,fn] of [
["ads?tab=exp&data_mode=mock","提交模拟审批",renderAds],
["ads?tab=funnel&data_mode=mock","CTR 2.00%",renderAds],
["cs?tab=kb&ticket=CS-0007&data_mode=mock","保存两次复核",renderCS],
["supply?tab=audit&data_mode=mock","读取存档",renderSupplyAuditTab],
["approvals","reviewer",renderApprovalsPage]]){
 applyRouteTarget("#"+target);await loadPage();
 const html=fn();
 if(!html.includes(needle))throw Error(target+html.slice(-280));
 console.log("PASS",target);
}
toast=m=>{throw Error(m)};
applyRouteTarget("#ads?tab=exp&data_mode=mock");await loadPage();
const click=async work=>workAction({dataset:{work}});
await click("submit");
if(!renderAds().includes("批准实验") || !renderApprovalsPage().includes("查看 AD-1"))throw Error("pending");
await click("approve");
if(!renderAds().includes("已批准") || renderAds().includes("批准实验"))throw Error("review");
applyRouteTarget("#cs?tab=kb&ticket=CS-0007&data_mode=mock");await loadPage();
await click("record");await click("read");
if(!renderCS().includes("KB-RET-001 · v2") || !renderCS().includes("KB-RET-001 · v1"))throw Error("versions");
applyRouteTarget("#supply?tab=audit&data_mode=mock");await loadPage();
await click("archive");if(!archivePanel().includes("累计"))throw Error("archive");
if(LIVE.courseArchive.total!==0)throw Error("audit must not start a replenishment run");
console.log("PASS approval center, experiment, version snapshots, audit");
})();`;
const code=src.slice(0,src.indexOf("(function init(){"))+test+"})();";
new Function("document","window","location","history","fetch",code)(document,window,location,history,(path,opts)=>fetch(base+path,opts));
})();'''
    with server(tmp_path / "merchant.db") as call:
        proc = subprocess.run(["node", "-"], input=script.replace("PORT_HERE", str(call.port)),
                              encoding="utf8", capture_output=True, timeout=20)
        assert proc.returncode == 0, proc.stderr
        assert "PASS approval center, experiment, version snapshots, audit" in proc.stdout
