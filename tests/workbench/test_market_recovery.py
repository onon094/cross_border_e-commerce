import json
from urllib import request, error
from unittest.mock import Mock

import pytest
from ecommerce_agent_platform.context.product_research import online_controls as controls, providers
from ecommerce_agent_platform.infrastructure.sourcing import apify_1688_client as apify


@pytest.mark.parametrize("mode,system,expected", [
    ("auto", "127.0.0.1", True), ("env", "127.0.0.1", False), ("auto", "remote.invalid", False)
])
def test_local_proxy_recovery(monkeypatch, mode, system, expected):
    monkeypatch.setattr(controls, "get_env_proxies", lambda: {"https": "http://127.0.0.1:8001"})
    monkeypatch.setattr(controls, "get_system_proxies", lambda: {"https": f"http://{system}:8002"})
    refused = Mock(side_effect=error.URLError(ConnectionRefusedError()))
    fallback = Mock(return_value="ok")
    monkeypatch.setattr(providers, "build_proxy_opener", lambda m: (fallback if m == "system" else refused, {}))
    crawler = providers.AmazonSearchCrawler(proxy_mode=mode)
    req = request.Request("https://www.amazon.com/s?k=test")
    if expected:
        assert crawler._urlopen(req) == "ok"
    else:
        with pytest.raises(error.URLError):
            crawler._urlopen(req)
        fallback.assert_not_called()


def test_expired_history_only(tmp_path, monkeypatch):
    from adapters.research_adapter import run_real_research, sourcing_term
    assert sourcing_term("phone", "手机壳") == "手机壳"
    now = [1000]
    cache = controls.OnlineResearchCache(tmp_path / "cache.db", wall_clock=lambda: now[0])
    actor = apify.DEFAULT_APIFY_ACTOR_ID
    cache.set(apify.APIFY_SOURCE, "CN", "手机", {"items": [
        {"name": "test", "quote": "12.00", "currency": "CNY", "moq": 10}]},
        "2026-01-01T01:00:00+08:00", ttl_seconds=60,
        timeframe=json.dumps({"actor": actor, "limit": 3}, sort_keys=True))
    client = apify.Apify1688Client(actor_id=actor, cache=cache, opener=Mock(side_effect=AssertionError))
    monkeypatch.setattr(apify, "Apify1688Client", lambda: client)
    assert not client.lookup_cached_items("手机", history_only=True).items
    now[0] += 61
    assert not client.lookup_cached_items("手机").items
    assert not client.lookup_cached_items("手机壳", history_only=True).items
    payload = run_real_research("phone", "US", ["supplier"])
    assert not payload["suppliers"]
    assert payload["supplier_history"]["rows"][0]["name"] == "test"
    assert payload["supplier_history"]["at"].startswith("2026-01")
    client._opener.assert_not_called()


def test_apify_chooses_proxy_before_single_post(monkeypatch):
    import socket
    monkeypatch.setattr(controls, "get_env_proxies", lambda: {"https": "http://127.0.0.1:8001"})
    monkeypatch.setattr(controls, "get_system_proxies", lambda: {"https": "http://127.0.0.1:8002"})
    monkeypatch.setenv("PR_PROXY_MODE", "auto")
    monkeypatch.setattr(socket, "create_connection", Mock(side_effect=ConnectionRefusedError))
    build = Mock()
    monkeypatch.setattr(request, "build_opener", build)
    req = request.Request("https://example.invalid/", data=b"{}")
    apify.Apify1688Client()._open_url(req, 10)
    assert build.call_args.args[0].proxies["https"].endswith(":8002")
    build.return_value.open.assert_called_once_with(req, timeout=10)


def test_online_handoff_panel():
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_string("""from ui_components import render_online_handoff
render_online_handoff()
""")
    at.session_state["handoff_research"] = dict(
        mode="real", keyword="phone", marketplace="US", sale_price_usd="30",
        confirmed_cost_usd="7", ref_price_usd="7.50", net_profit_usd="8",
        supplier_name="old", supplier_at="2020-01-01T10:00:00+08:00")
    at.run(timeout=10)
    assert not at.exception and at.metric[-1].value == "$8"
    assert "过期" in at.warning[0].value
