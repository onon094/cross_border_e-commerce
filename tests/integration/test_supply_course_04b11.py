"""Mock-only course endpoints and merchant rendering."""
import json
import subprocess
import threading
import urllib.request
from datetime import date, timedelta
from pathlib import Path

import pytest

from ecommerce_agent_platform.interface.web import services
from ecommerce_agent_platform.interface.web.server import make_server


@pytest.fixture
def runtime():
    return services.SupplyChainRuntime()


def test_cases_over_http_isolated(runtime, monkeypatch):
    monkeypatch.setattr(services, "SUPPLY", runtime)
    before = runtime.state()
    with make_server("127.0.0.1", 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/api/supply-chain/cases"
            req = urllib.request.Request(url, b'{"mode":"mock"}', {"Content-Type": "application/json"})
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as resp:
                data = json.load(resp)
        finally:
            server.shutdown()
            thread.join()
    assert data["passed"] == len(data["rows"]) == 8
    assert [r["id"] for r in data["rows"]] == [
        "normal_tx_base", "duplicate_shipment", "late_shipment", "missing_sales",
        "negative_inventory", "zero_carton", "budget_conflict", "idempotency_conflict",
    ]
    assert runtime.state() == before


def test_compare_register_rollback(runtime):
    def run(**kw):
        body = dict(mode="mock", generation=runtime.generation, amount="4800.00", action="compare")
        return runtime.course("policy", {**body, **kw})

    assert [r["risk"] for r in run()["rows"]] == ["low", "low", "medium"]
    first = runtime.state()["audit"]
    new = dict(action="register", version="v3", low="100", high="200")
    assert run(**new)["active"] == "v3"
    for amount, risk in [("99.99", "low"), ("100", "medium"), ("200", "medium"), ("200.01", "high")]:
        assert run(amount=amount)["rows"][-1]["risk"] == risk
    assert run(action="switch", version="demo-v1")["active"] == "demo-v1"
    assert runtime.state()["audit"][:3] == first
    assert first[-1]["policy_version"] == "demo-v2"
    before = runtime.state()
    for bad in [new, dict(new, version="v4", low="200"), dict(action="switch", version="unknown"),
                dict(amount="NaN"), dict(amount="0"), dict(amount="1.005"), dict(amount="-1")]:
        with pytest.raises(services.ApiError):
            run(**bad)
    assert before == runtime.state()


def test_reject_wrong_scope_and_reset(runtime):
    gen = runtime.generation
    runtime.reset()
    for action in ("policy", "arrival", "cases"):
        for mode in ("erp", "import", None):
            with pytest.raises(services.ApiError):
                runtime.course(action, dict(mode=mode, generation=runtime.generation))
    for action in ("policy", "arrival"):
        with pytest.raises(services.ApiError, match="重置"):
            runtime.course(action, dict(mode="mock", generation=gen, action="compare", amount="4800"))


def submit(runtime):
    r = runtime.replenishment(dict(dataset="normal", sku="white", budget_cny="4900.00"))
    o = runtime.build_and_submit(dict(run_id=r["run_id"], supplier_id="SUP-FAST-02"))["order"]
    return r, dict(approval_id=o["approval_id"])


def test_arrival_bound_to_receipt(runtime):
    r, ref = submit(runtime)
    payload = dict(**ref, run_id=r["run_id"], generation=runtime.generation, mode="mock")
    with pytest.raises(services.ApiError):
        runtime.course("arrival", payload)
    runtime.decide(dict(**ref, action="approve", note="test"))
    receipt = runtime.execute_erp(ref)["erp_receipt"]
    a = runtime.state()["orders"][0]["arrival"]
    eta = date.fromisoformat(a["eta"])
    assert eta == date.fromisoformat(a["ordered_on"]) + timedelta(days=14)
    payload.update(po_id=receipt["po_id"], observed_on=a["eta"])
    for k in ("po_id", "approval_id", "run_id", "observed_on"):
        with pytest.raises(services.ApiError):
            runtime.course("arrival", {**payload, k: "wrong"})
    before = dict(payload, observed_on=str(eta - timedelta(days=1)))
    assert runtime.course("arrival", before)["status"] == "scheduled"
    assert runtime.course("arrival", payload)["status"] == "arrived"
    runtime.course("arrival", payload)
    with pytest.raises(services.ApiError):
        runtime.course("arrival", before)
    runtime.execute_erp(ref)
    assert runtime.state()["orders"][0]["arrival"]["status"] == "arrived"
    assert len([x for x in runtime.state()["audit"] if x["action_type"] == "mock_arrival"]) == 2


def test_render_real_payload(runtime):
    r, ref = submit(runtime)
    runtime.decide(dict(**ref, action="approve", note="test"))
    runtime.execute_erp(ref)
    body = dict(mode="mock", generation=runtime.generation, action="compare", amount="4800")
    data = dict(state=runtime.state(), supply=r, cases=runtime.course("cases", body),
                result=dict(runtime.course("policy", body), generation=runtime.generation))
    js = Path(services.__file__).with_name("static").joinpath("index.html").read_text(encoding="utf8")
    code = "const data=" + json.dumps(data) + ";\n" + """
const S={dataMode:"mock"}, LIVE={on:true,scState:data.state,supply:data.supply};
const esc=String, stag=String, aprStateTag=String, thousands=String, fmtTime=String, roleLabel=String;
""" + js[js.index("function buildSupplyE2EModel("):js.index("function filterAndAggregateAudit(")] + """
course.cases=data.cases; course.result=data.result;
const current=renderSupplyE2ETab();
S.scE2eId=data.state.orders[0].approval_id; LIVE.supply=null;
console.log(JSON.stringify([current,renderSupplyE2ETab(),renderCourseCases(),renderSupplyPolicyTab()]));
"""
    out = subprocess.run(["node", "-"], input=code, text=True, encoding="utf8", capture_output=True)
    assert out.returncode == 0, out.stderr
    current, history, cases, policy = json.loads(out.stdout)
    assert "推进模拟日期" in current and "模拟在途" in current
    assert "推进模拟日期" not in history and "历史单据" in history
    assert "通过 8 / 8" in cases
    assert "中风险" in policy and "低风险" in policy
