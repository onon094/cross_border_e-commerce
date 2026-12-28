"""04-B-15-1 专项集成测试：1688 真实货源接入选品第 8 步（全程离线，零 Apify 额度消耗）。"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from ecommerce_agent_platform.context.product_research import Money, ResearchInput, export_markdown, run_research
from ecommerce_agent_platform.context.product_research.online_controls import OnlineResearchCache
from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import (
    APIFY_SOURCE,
    DEFAULT_APIFY_ACTOR_ID,
    ERROR_CACHE_MISS,
    Apify1688Client,
    normalize_apify_1688_item,
)
from ecommerce_agent_platform.interface.web import research_online as ro_mod
from ecommerce_agent_platform.interface.web import services as svc_mod
from ecommerce_agent_platform.interface.web.research_online import handle_online_research
from ecommerce_agent_platform.interface.web.server import make_server


REAL_ZEN_STUDIO_SAMPLE = {
    "offerId": "1045324744662",
    "title": "跨境智能宠物饮水机自动循环活水猫咪狗喝水器工厂直供",
    "detailUrl": "https://detail.1688.com/offer/1045324744662.html",
    "images": ["https://cbu01.alicdn.com/img/ibank/sample_fountain.jpg"],
    "price": {"min": 99, "max": 120, "currency": "CNY", "priceType": "NORMAL", "basis": "variant"},
    "quantityPrices": [
        {"minQuantity": 200, "price": 99},
        {"minQuantity": 500, "price": 92},
    ],
    "minOrderQuantity": 200,
    "unit": "个",
    "stock": 5000,
    "province": "浙江",
    "city": "宁波",
    "saledCount": 320,
    "soldDisplay": "300+件",
    "repurchaseRate": 0.4125,
    "shipping": {
        "deliveryDays": 3,
        "deliveryHours": 72,
        "logisticsText": "承诺72小时发货",
        "postFee": 9,
        "location": "浙江宁波",
    },
    "supplier": {
        "companyName": "宁波美艾斯宠物用品有限公司",
        "shopUrl": "https://shop123.1688.com",
        "bizType": "生产加工",
        "tpYear": 12,
        "isFactoryInspected": True,
        "flags": {"isFactory": True},
        "certification": {"type": "深度认证·sgs"},
    },
    "productFlags": {"isCrossBorder": True},
}


class _OKAmazon:
    last_error = None

    def search(self, keyword, marketplace="US", limit=10):
        return [
            {
                "asin": "B0REAL0001",
                "title": "Real Pet Water Fountain",
                "brand": "PetFlow",
                "price_cents": 2999,
                "currency": "USD",
                "rating": "4.5",
                "review_count": 120,
                "rank": 1,
                "url": "https://www.amazon.com/dp/B0REAL0001",
                "collected_at": "2026-12-28T14:00:00+08:00",
                "sku_key": None,
            }
        ]


class _OKTrends:
    last_error = None

    def fetch(self, keyword, marketplace="US", timeframe="12m"):
        return {
            "keyword": keyword,
            "direction": "平稳",
            "growth": "0.02",
            "data": [{"date": f"2026-{m:02d}-01", "value": 55} for m in range(1, 13)],
            "peak_months": [{"month": "2026-07", "value": 65}],
            "collected_at": "2026-12-28T14:00:00+08:00",
        }


def _seed_cache(cache_path: Path, kw: str, items: list[dict], *, limit: int = 3, clock: list[float] | None = None):
    cache = OnlineResearchCache(cache_path, wall_clock=(lambda: clock[0])) if clock is not None else OnlineResearchCache(cache_path)
    tf = json.dumps({"actor": DEFAULT_APIFY_ACTOR_ID, "limit": limit}, sort_keys=True)
    cache.set(
        APIFY_SOURCE,
        "CN",
        kw,
        {"items": items, "total_results": len(items)},
        "2026-12-28T14:00:00+08:00",
        ttl_seconds=3600,
        timeframe=tf,
    )
    return cache


def test_cache_only_miss_cross_limit_hit_and_ttl_expiry(tmp_path: Path):
    clock = [1_700_000_000.0]
    cache_path = tmp_path / "online_cache.sqlite3"
    cache = OnlineResearchCache(cache_path, wall_clock=lambda: clock[0])
    calls = {"n": 0}

    def forbid_opener(*args, **kwargs):
        calls["n"] += 1
        raise AssertionError("cache_only 不允许发起任何外部网络请求")

    client = Apify1688Client(
        api_token=None,
        actor_id=DEFAULT_APIFY_ACTOR_ID,
        credential_path=tmp_path / "missing.dpapi",
        cache=cache,
        opener=forbid_opener,
    )

    # 1. 空缓存 -> cache_miss，零网络调用
    miss = client.search_items("宠物饮水机", max_results=5, cache_only=True)
    assert miss.status == "pending_verification"
    assert miss.error_code == ERROR_CACHE_MISS
    assert miss.items == []
    assert miss.cached is False
    assert calls["n"] == 0

    # 2. 写入 limit=3 真实缓存，按 max_results=10 与 2 均能复用并遵守切片
    norm = normalize_apify_1688_item(REAL_ZEN_STUDIO_SAMPLE, collected_at="2026-12-28T14:00:00+08:00")
    norm2 = dict(norm, item_id="1045324744663", name="第二家工厂")
    norm3 = dict(norm, item_id="1045324744664", name="第三家工厂")
    _seed_cache(cache_path, "宠物饮水机", [norm, norm2, norm3], limit=3, clock=clock)

    hit10 = client.search_items("宠物饮水机", max_results=10, cache_only=True)
    assert hit10.status == "ok" and hit10.cached is True and len(hit10.items) == 3
    hit2 = client.search_items("宠物饮水机", max_results=2, cache_only=True)
    assert hit2.status == "ok" and hit2.cached is True and len(hit2.items) == 2
    assert calls["n"] == 0

    # 3. 超过 TTL -> 忽略过期缓存，返回 cache_miss
    clock[0] += 3601.0
    expired = client.search_items("宠物饮水机", max_results=3, cache_only=True)
    assert expired.status == "pending_verification"
    assert expired.error_code == ERROR_CACHE_MISS
    assert expired.items == []
    assert calls["n"] == 0


def test_step8_integrates_cached_real_1688_with_honest_lead_time_and_currency(tmp_path: Path):
    cache_path = tmp_path / "online_cache.sqlite3"
    norm = normalize_apify_1688_item(REAL_ZEN_STUDIO_SAMPLE, collected_at="2026-12-28T14:00:00+08:00")
    cache = _seed_cache(cache_path, "宠物饮水机", [norm], limit=3)

    def forbid_opener(*args, **kwargs):
        raise AssertionError("在线选品第 8 步不得自动触发付费 Apify 请求")

    client = Apify1688Client(
        api_token="unused-token",
        actor_id=DEFAULT_APIFY_ACTOR_ID,
        cache=cache,
        opener=forbid_opener,
    )
    res = handle_online_research(
        {
            "keyword": "pet water fountain",
            "sourcing_keyword": "宠物饮水机",
            "sourcing_max_results": 3,
            "marketplace": "US",
            "mode": "online",
        },
        amazon_crawler=_OKAmazon(),
        trends_provider=_OKTrends(),
        sourcing_client=client,
    )

    data = res["data"]
    assert data["contains_simulated"] is False
    assert data["overall_label"] == "实时"

    leads = data["supplier_leads"]
    assert leads["source"] == "apify_1688"
    assert leads["sourcing_keyword"] == "宠物饮水机"
    assert leads["cached"] is True
    assert leads["is_mock"] is False
    assert leads["price_currency"] == "CNY"
    assert leads["sale_currency"] == "USD"
    assert leads["status"] == "pending_verification"
    assert len(leads["items"]) == 1

    item = leads["items"][0]
    assert item["name"] == "宁波美艾斯宠物用品有限公司"
    assert item["img_url"] == "https://cbu01.alicdn.com/img/ibank/sample_fountain.jpg"
    assert item["quote"] == "99.00" and item["price_max"] == "120.00" and item["currency"] == "CNY"
    assert item["moq"] == 200 and item["unit"] == "个"
    assert item["is_factory"] is True and item["is_factory_inspected"] is True
    assert item["biz_type"] == "生产加工" and item["tp_year"] == 12
    assert item["cert_type"] == "深度认证·sgs"
    assert item["dispatch_days"] == 3 and item["logistics_text"] == "承诺72小时发货"
    assert item["lead_time_days"] is None  # 严禁将发货天数当作采购总交期
    assert item["post_fee"] == "9.00"
    assert item["product_url"] == "https://detail.1688.com/offer/1045324744662.html"

    step8 = next(s for s in data["steps"] if s["index"] == 8)
    assert step8["status"] == "pending_verification"
    assert "99.00–120.00 CNY" in step8["summary"]
    assert "MOQ 200 个" in step8["summary"]
    assert "采购交期待核实（仅标发货：承诺72小时发货）" in step8["summary"]
    assert "运费 9.00 CNY" in step8["summary"]
    assert "99.00 CNY × MOQ 200 = 19800.00 CNY" in step8["summary"]
    assert leads["capital_note"] == step8["details"]["capital_note"]
    assert "99.00 CNY × MOQ 200 = 19800.00 CNY" in leads["capital_note"]

    warnings = res["meta"]["warnings"]
    assert not any("1688/Alibaba 供应商数据缺失" in w for w in warnings)
    assert any("评论正文数据缺失" in w for w in warnings)
    assert any("未审核真实缓存线索" in w for w in warnings)


def test_step8_without_1688_cache_has_zero_mock_fallback(tmp_path: Path):
    cache = OnlineResearchCache(tmp_path / "empty_cache.sqlite3")
    client = Apify1688Client(
        api_token=None,
        actor_id=DEFAULT_APIFY_ACTOR_ID,
        credential_path=tmp_path / "missing.dpapi",
        cache=cache,
        opener=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("禁止外网请求")),
    )
    res = handle_online_research(
        {"keyword": "pet water fountain", "sourcing_keyword": "宠物饮水机", "mode": "online"},
        amazon_crawler=_OKAmazon(),
        trends_provider=_OKTrends(),
        sourcing_client=client,
    )
    leads = res["data"]["supplier_leads"]
    assert leads["source"] is None
    assert leads["items"] == []
    assert leads["error_code"] == ERROR_CACHE_MISS
    assert leads["is_mock"] is False
    assert leads["price_currency"] is None
    assert leads["sale_currency"] == "USD"
    assert res["data"]["contains_simulated"] is False

    step8 = next(s for s in res["data"]["steps"] if s["index"] == 8)
    assert step8["status"] == "pending_verification"
    assert step8["details"]["suppliers"] is None
    assert any("1688/Alibaba 供应商数据缺失" in w for w in res["meta"]["warnings"])


def test_missing_fields_stay_none_and_reported_honestly():
    item = normalize_apify_1688_item({"offerId": "99887766", "title": "无报价测试"}, collected_at="2026-12-28T14:00:00+08:00")
    assert item["quote"] is None
    assert item["price_max"] is None
    assert item["moq"] is None
    assert item["post_fee"] is None
    assert item["lead_time_days"] is None
    assert item["img_url"] is None
    assert "报价缺失" in item["missing_fields"]
    assert "MOQ缺失" in item["missing_fields"]
    assert "供应商名称缺失" in item["missing_fields"]
    assert "交期待向供应商核实" in item["missing_fields"]


def test_services_forwards_sourcing_keyword_and_max_results(monkeypatch: pytest.MonkeyPatch):
    captured = {}

    def fake_handle(payload):
        captured.update(payload)
        return {
            "status": "pending_verification",
            "data": {"keyword": payload["keyword"], "marketplace": "US", "candidates": [], "steps": [], "sources": []},
            "meta": {"mode": "online", "source": "online:test", "updated_at": "2026-12-28T14:00:00+08:00", "completeness": "missing", "warnings": []},
        }

    monkeypatch.setattr(ro_mod, "handle_online_research", fake_handle)
    svc_mod.product_research(
        {
            "mode": "online",
            "keyword": "pet water fountain",
            "marketplace": "US",
            "sourcing_keyword": "宠物饮水机",
            "sourcing_max_results": 5,
            "session_id": "s-04b15-test",
        }
    )
    assert captured["sourcing_keyword"] == "宠物饮水机"
    assert captured["sourcing_max_results"] == 5


def test_http_sourcing_1688_cache_only_returns_cache_miss_without_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PR_ONLINE_CACHE_PATH", str(tmp_path / "http_cache.sqlite3"))
    monkeypatch.setenv("APIFY_CREDENTIAL_PATH", str(tmp_path / "no_apify.dpapi"))
    monkeypatch.delenv("APIFY_API_TOKEN", raising=False)

    def forbid_open(*args, **kwargs):
        raise AssertionError("HTTP cache_only 不应发起 Apify 请求")

    monkeypatch.setattr(Apify1688Client, "_run_actor_sync", forbid_open)

    srv = make_server("127.0.0.1", 0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/sourcing/1688/search",
            data=json.dumps({"keyword": "宠物饮水机", "max_results": 3, "cache_only": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
        assert body["status"] == "pending_verification"
        assert body["error_code"] == ERROR_CACHE_MISS
        assert body["items"] == []
        assert body["is_mock"] is False
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def test_index_html_1688_step8_syntax_and_contracts(tmp_path: Path):
    html_path = REPO_ROOT / "src" / "ecommerce_agent_platform" / "interface" / "web" / "static" / "index.html"
    html = html_path.read_text(encoding="utf-8")

    # 关键 UI 契约
    for needle in (
        "renderSourcing1688Panel",
        "rSourcingKwInput",
        "rSourcingCacheBtn",
        "rSourcingLiveBtn",
        "cache_only",
        "safeHttpUrl",
        "CNY",
        "USD",
        "币种待核实",
        "币种冲突·待核实",
        "≠ 采购总交期",
        "未审核 · 不可直接转采购",
        "未填模拟供应商",
    ):
        assert needle in html, f"index.html 缺少 {needle}"

    panel_match = re.search(r"function renderSourcing1688Panel\(onlineData\)\{(.*?)\n\}\r?\nfunction ", html, re.S)
    assert panel_match, "未找到 renderSourcing1688Panel 函数体"
    assert 's.currency || "CNY"' not in panel_match.group(1), "renderSourcing1688Panel 不得在币种缺失时默认兜底 CNY"

    # 内联 JS 语法校验（若系统有 node）
    m = re.search(r"<script>\s*(.*)\s*</script>", html, re.S)
    assert m, "未找到内联 script"
    node_bin = shutil.which("node")
    assert node_bin, "未找到 node 可执行文件"
    js_file = tmp_path / "index_inline.js"
    js_file.write_text(m.group(1), encoding="utf-8")
    proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
    assert proc.returncode == 0, f"node --check 失败: {proc.stderr}"


def test_04b15_1a_moq_tier_pricing_range_only_and_currency_guards(tmp_path: Path):
    def _run_with_raw(raw_sample: dict, sub: str):
        cache_path = tmp_path / f"{sub}.sqlite3"
        norm = normalize_apify_1688_item(raw_sample, collected_at="2026-12-28T14:00:00+08:00")
        cache = _seed_cache(cache_path, "宠物饮水机", [norm], limit=3)
        client = Apify1688Client(
            api_token="unused-token",
            actor_id=DEFAULT_APIFY_ACTOR_ID,
            cache=cache,
            opener=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("禁止外网请求")),
        )
        res = handle_online_research(
            {"keyword": "pet water fountain", "sourcing_keyword": "宠物饮水机", "mode": "online"},
            amazon_crawler=_OKAmazon(),
            trends_provider=_OKTrends(),
            sourcing_client=client,
        )
        return norm, res

    # 1. 复现反例：price.min=92, max=99，MOQ=200，阶梯 200->99 / 500->92 => 19800（非 18400）
    raw_200 = json.loads(json.dumps(REAL_ZEN_STUDIO_SAMPLE))
    raw_200["price"] = {"min": 92, "max": 99, "currency": "CNY", "priceType": "NORMAL", "basis": "variant"}
    norm200, res200 = _run_with_raw(raw_200, "moq200")
    assert norm200["quote"] == "92.00" and norm200["price_max"] == "99.00"
    leads200 = res200["data"]["supplier_leads"]
    step8_200 = next(s for s in res200["data"]["steps"] if s["index"] == 8)
    assert "19800.00 CNY" in leads200["capital_note"]
    assert "18400" not in leads200["capital_note"]
    assert leads200["capital_note"] == step8_200["details"]["capital_note"]
    assert "19800.00 CNY" in step8_200["summary"]
    # 验证 Markdown 导出与页面/步骤一致
    r_md = run_research(
        ResearchInput(keyword="pet water fountain", marketplace="US", currency="USD", mode="online"),
        amazon_crawler=_OKAmazon(),
        trends_provider=_OKTrends(),
        extras={"simulated": False, "suppliers": [norm200]},
    )
    assert "19800.00 CNY" in export_markdown(r_md)

    # 2. MOQ=500 => 适用最高有效门槛 500，单价 92，总额 46000.00 CNY
    raw_500 = json.loads(json.dumps(raw_200))
    raw_500["minOrderQuantity"] = 500
    _norm500, res500 = _run_with_raw(raw_500, "moq500")
    leads500 = res500["data"]["supplier_leads"]
    assert "92.00 CNY × MOQ 500 = 46000.00 CNY" in leads500["capital_note"]

    # 3. 无适用阶梯且仅有区间价（tiers 为空，以及门槛均 > MOQ）=> 待核实，不写确定起订价
    for tag, tiers in (("no_tiers", []), ("high_tier", [{"minQuantity": 300, "price": 95}])):
        raw_rng = json.loads(json.dumps(raw_200))
        raw_rng["quantityPrices"] = tiers
        _norm_r, res_r = _run_with_raw(raw_rng, tag)
        leads_r = res_r["data"]["supplier_leads"]
        assert leads_r["status"] == "pending_verification"
        assert "待核实" in leads_r["capital_note"]
        assert "92.00–99.00 CNY" in leads_r["capital_note"]
        assert "18400" not in leads_r["capital_note"]
        assert "19800" not in leads_r["capital_note"]

    # 4. 删除币种 => 不补造 CNY，不落入 USD 利润，标待核实
    raw_no_cur = json.loads(json.dumps(raw_200))
    raw_no_cur.pop("currency", None)
    raw_no_cur["price"].pop("currency", None)
    norm_nc, res_nc = _run_with_raw(raw_no_cur, "no_cur")
    assert norm_nc["currency"] is None
    assert "币种缺失，待核实" in norm_nc["missing_fields"]
    leads_nc = res_nc["data"]["supplier_leads"]
    step8_nc = next(s for s in res_nc["data"]["steps"] if s["index"] == 8)
    assert leads_nc["price_currency"] is None
    assert leads_nc["status"] == "pending_verification"
    assert "币种缺失" in leads_nc["capital_note"]
    assert "19800" not in leads_nc["capital_note"] and "18400" not in leads_nc["capital_note"]
    assert "报价币种 CNY" not in step8_nc["summary"]
    assert res_nc["data"]["profit"]["status"] == "pending_verification"
    assert res_nc["data"]["profit"]["net_profit"] is None
    assert not any("报价 CNY" in w for w in res_nc["meta"]["warnings"])

    # 5. 币种冲突 => 不取任意币种，不落入 USD 利润，标待核实
    raw_conf = json.loads(json.dumps(raw_200))
    raw_conf["currency"] = "USD"
    norm_cf, res_cf = _run_with_raw(raw_conf, "cur_conflict")
    assert norm_cf["currency"] is None and norm_cf["currency_conflict"] is True
    assert "币种冲突，待核实" in norm_cf["missing_fields"]
    leads_cf = res_cf["data"]["supplier_leads"]
    assert leads_cf["price_currency"] is None
    assert leads_cf["status"] == "pending_verification"
    assert "币种冲突" in leads_cf["capital_note"]
    assert "19800" not in leads_cf["capital_note"] and "18400" not in leads_cf["capital_note"]
    assert res_cf["data"]["profit"]["status"] == "pending_verification"
    assert res_cf["data"]["profit"]["net_profit"] is None

    # 6. 同门槛单价冲突 => 待核实
    raw_tier_cf = json.loads(json.dumps(raw_200))
    raw_tier_cf["quantityPrices"] = [
        {"minQuantity": 200, "price": 99},
        {"minQuantity": 200, "price": 95},
    ]
    _norm_tc, res_tc = _run_with_raw(raw_tier_cf, "tier_conflict")
    leads_tc = res_tc["data"]["supplier_leads"]
    assert leads_tc["status"] == "pending_verification"
    assert "冲突" in leads_tc["capital_note"]
    assert "19800" not in leads_tc["capital_note"] and "19000" not in leads_tc["capital_note"]


def test_04b15_1b_unmet_tier_threshold_and_legacy_cache_blocked(tmp_path: Path):
    def _run_raw(moq: int, sub: str):
        raw = json.loads(json.dumps(REAL_ZEN_STUDIO_SAMPLE))
        raw["price"] = {"currency": "CNY"}
        raw["quantityPrices"] = [{"minQuantity": 500, "price": 92}]
        raw["minOrderQuantity"] = moq
        norm = normalize_apify_1688_item(raw, collected_at="2026-12-28T14:00:00+08:00")
        cache = _seed_cache(tmp_path / f"{sub}.sqlite3", "宠物饮水机", [norm], limit=3)
        client = Apify1688Client(
            api_token="unused-token",
            actor_id=DEFAULT_APIFY_ACTOR_ID,
            cache=cache,
            opener=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("禁止外网请求")),
        )
        res = handle_online_research(
            {"keyword": "pet water fountain", "sourcing_keyword": "宠物饮水机", "mode": "online"},
            amazon_crawler=_OKAmazon(),
            trends_provider=_OKTrends(),
            sourcing_client=client,
        )
        r_md = run_research(
            ResearchInput(keyword="pet water fountain", marketplace="US", currency="USD", mode="online"),
            amazon_crawler=_OKAmazon(),
            trends_provider=_OKTrends(),
            extras={"simulated": False, "suppliers": [norm]},
        )
        return norm, res, export_markdown(r_md)

    # 1. MOQ=200 与 MOQ=499 均未达 500 件门槛 => 待核实，绝不输出 18400 / 45908
    for moq, forbidden in ((200, "18400"), (499, "45908")):
        norm, res, md = _run_raw(moq, f"unmet_{moq}")
        assert norm["quote"] is None and norm["quote_is_independent"] is False
        leads = res["data"]["supplier_leads"]
        step8 = next(s for s in res["data"]["steps"] if s["index"] == 8)
        assert leads["status"] == "pending_verification"
        assert leads["items"][0]["quote"] is None
        assert "待核实" in leads["capital_note"]
        assert forbidden not in leads["capital_note"]
        assert forbidden not in step8["summary"]
        assert "待核实" in md and forbidden not in md

    # 2. MOQ=500 => 满足门槛，46000.00 CNY
    norm500, res500, md500 = _run_raw(500, "met_500")
    assert norm500["quote"] is None
    assert "92.00 CNY × MOQ 500 = 46000.00 CNY" in res500["data"]["supplier_leads"]["capital_note"]
    assert "46000.00 CNY" in md500

    # 3. 绕过防御验证：旧缓存（无 quote_is_independent 且 quote=92.00）无论是经缓存读取还是直接喂入 pipeline，均不得输出 18400.00 CNY
    legacy_item = {
        "item_id": "1045324744662",
        "name": "旧缓存工厂",
        "quote": "92.00",
        "price_max": None,
        "currency": "CNY",
        "moq": 200,
        "price_tiers": [{"min_qty": 500, "price": "92.00"}],
        "missing_fields": [],
    }
    legacy_cache = _seed_cache(tmp_path / "legacy_bypass.sqlite3", "宠物饮水机", [legacy_item], limit=3)
    legacy_client = Apify1688Client(
        api_token="unused-token",
        actor_id=DEFAULT_APIFY_ACTOR_ID,
        cache=legacy_cache,
        opener=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("禁止外网请求")),
    )
    res_leg = handle_online_research(
        {"keyword": "pet water fountain", "sourcing_keyword": "宠物饮水机", "mode": "online"},
        amazon_crawler=_OKAmazon(),
        trends_provider=_OKTrends(),
        sourcing_client=legacy_client,
    )
    assert res_leg["data"]["supplier_leads"]["items"][0]["quote"] is None
    assert "18400" not in res_leg["data"]["supplier_leads"]["capital_note"]
    assert "待核实" in res_leg["data"]["supplier_leads"]["capital_note"]

    r_direct = run_research(
        ResearchInput(keyword="pet water fountain", marketplace="US", currency="USD", mode="online"),
        amazon_crawler=_OKAmazon(),
        trends_provider=_OKTrends(),
        extras={"simulated": False, "suppliers": [legacy_item]},
    )
    s8_direct = next(s for s in r_direct.steps if s.index == 8)
    assert "18400" not in s8_direct.details["capital_note"]
    assert "待核实" in s8_direct.details["capital_note"]
    assert "18400" not in export_markdown(r_direct)


def test_04b15_1c_legacy_null_min_qty_and_unsorted_tiers(tmp_path: Path):
    # 1. price_tiers=[{min_qty: None, price: "92.00"}], quote="92.00", 无 quote_is_independent
    legacy_null = {
        "item_id": "1045324744662",
        "name": "旧缓存缺门槛工厂",
        "quote": "92.00",
        "price_max": None,
        "currency": "CNY",
        "moq": 200,
        "price_tiers": [{"min_qty": None, "price": "92.00"}],
        "missing_fields": [],
    }
    null_cache = _seed_cache(tmp_path / "legacy_null.sqlite3", "宠物饮水机", [legacy_null], limit=3)
    null_client = Apify1688Client(
        api_token="unused-token",
        actor_id=DEFAULT_APIFY_ACTOR_ID,
        cache=null_cache,
        opener=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("禁止外网请求")),
    )
    res_null = handle_online_research(
        {"keyword": "pet water fountain", "sourcing_keyword": "宠物饮水机", "mode": "online"},
        amazon_crawler=_OKAmazon(),
        trends_provider=_OKTrends(),
        sourcing_client=null_client,
    )
    assert res_null["data"]["supplier_leads"]["items"][0]["quote"] is None
    assert res_null["data"]["supplier_leads"]["items"][0]["price_tiers"] == [{"min_qty": None, "price": "92.00"}]
    assert "18400" not in res_null["data"]["supplier_leads"]["capital_note"]
    assert "待核实" in res_null["data"]["supplier_leads"]["capital_note"]

    # 直喂 pipeline（绕过 _sanitize_cached_item）同样拦截 18400
    r_null_direct = run_research(
        ResearchInput(keyword="pet water fountain", marketplace="US", currency="USD", mode="online"),
        amazon_crawler=_OKAmazon(),
        trends_provider=_OKTrends(),
        extras={"simulated": False, "suppliers": [legacy_null]},
    )
    s8_null = next(s for s in r_null_direct.steps if s.index == 8)
    assert s8_null.status == "pending_verification"
    assert "18400" not in s8_null.details["capital_note"]
    assert "待核实" in s8_null.details["capital_note"]
    assert "18400" not in export_markdown(r_null_direct)

    # 2. 乱序阶梯（500在前/200在后 及 正序对照）：清空来源不明 quote=92.00，仍按适用门槛 >=200 计算 19800.00 CNY
    for idx, tiers in enumerate((
        [{"min_qty": 500, "price": "92.00"}, {"min_qty": 200, "price": "99.00"}],
        [{"min_qty": 200, "price": "99.00"}, {"min_qty": 500, "price": "92.00"}],
    )):
        legacy_unsorted = {
            "item_id": "1045324744662",
            "name": "旧缓存乱序工厂",
            "quote": "92.00",
            "price_max": None,
            "currency": "CNY",
            "moq": 200,
            "price_tiers": tiers,
            "missing_fields": [],
        }
        uc = _seed_cache(tmp_path / f"legacy_unsorted_{idx}.sqlite3", "宠物饮水机", [legacy_unsorted], limit=3)
        uclient = Apify1688Client(
            api_token="unused-token",
            actor_id=DEFAULT_APIFY_ACTOR_ID,
            cache=uc,
            opener=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("禁止外网请求")),
        )
        res_u = handle_online_research(
            {"keyword": "pet water fountain", "sourcing_keyword": "宠物饮水机", "mode": "online"},
            amazon_crawler=_OKAmazon(),
            trends_provider=_OKTrends(),
            sourcing_client=uclient,
        )
        item_u = res_u["data"]["supplier_leads"]["items"][0]
        assert item_u["quote"] is None and item_u["quote_is_independent"] is False
        assert item_u["price_tiers"] == tiers
        assert "99.00 CNY × MOQ 200 = 19800.00 CNY" in res_u["data"]["supplier_leads"]["capital_note"]
        assert "18400" not in res_u["data"]["supplier_leads"]["capital_note"]

        # 直喂 pipeline 时同样不把 92.00 当独立单价写入摘要，仍算出 19800.00 CNY
        r_u_direct = run_research(
            ResearchInput(keyword="pet water fountain", marketplace="US", currency="USD", mode="online"),
            amazon_crawler=_OKAmazon(),
            trends_provider=_OKTrends(),
            extras={"simulated": False, "suppliers": [legacy_unsorted]},
        )
        s8_u = next(s for s in r_u_direct.steps if s.index == 8)
        assert "独立报价待核实（仅含阶梯价）" in s8_u.summary
        assert "19800.00 CNY" in s8_u.details["capital_note"]
        assert "18400" not in s8_u.summary

    # 3. 明确标记为独立报价的合法条目不受拦截
    valid_indep = {
        "item_id": "1045324744662",
        "name": "合法独立报价工厂",
        "quote": "95.00",
        "quote_is_independent": True,
        "price_max": None,
        "currency": "CNY",
        "moq": 200,
        "price_tiers": [{"min_qty": None, "price": "92.00"}],
        "missing_fields": [],
    }
    vc = _seed_cache(tmp_path / "valid_indep.sqlite3", "宠物饮水机", [valid_indep], limit=3)
    vclient = Apify1688Client(
        api_token="unused-token",
        actor_id=DEFAULT_APIFY_ACTOR_ID,
        cache=vc,
        opener=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("禁止外网请求")),
    )
    res_v = handle_online_research(
        {"keyword": "pet water fountain", "sourcing_keyword": "宠物饮水机", "mode": "online"},
        amazon_crawler=_OKAmazon(),
        trends_provider=_OKTrends(),
        sourcing_client=vclient,
    )
    assert res_v["data"]["supplier_leads"]["items"][0]["quote"] == "95.00"
    assert "95.00 CNY × MOQ 200 = 19000.00 CNY" in res_v["data"]["supplier_leads"]["capital_note"]


def test_04b15_2_structured_moq_cost_on_step8_details():
    def _run_step8(suppliers: list[dict]):
        r = run_research(
            ResearchInput(keyword="pet water fountain", marketplace="US", currency="USD", mode="online"),
            amazon_crawler=_OKAmazon(),
            trends_provider=_OKTrends(),
            extras={"simulated": False, "suppliers": suppliers},
        )
        return next(s for s in r.steps if s.index == 8)

    # 1. 200 × 99 = 19800（阶梯价，item_id 回退为 supplier_id）
    s8_200 = _run_step8([
        {
            "item_id": "1045324744662",
            "name": "宁波工厂",
            "quote": "92.00",
            "price_max": "99.00",
            "currency": "CNY",
            "moq": 200,
            "price_tiers": [{"min_qty": 200, "price": "99.00"}, {"min_qty": 500, "price": "92.00"}],
            "missing_fields": [],
        }
    ])
    assert s8_200.details["moq_cost"] == {
        "supplier_id": "1045324744662",
        "currency": "CNY",
        "moq": 200,
        "unit_price": "99.00",
        "goods_total": "19800.00",
        "price_source": "tier",
        "tier_min_qty": 200,
    }

    # 2. 500 × 92 = 46000（阶梯价，显式 supplier_id 优先）
    s8_500 = _run_step8([
        {
            "supplier_id": "SUP-NB-500",
            "item_id": "1045324744662",
            "name": "宁波工厂",
            "quote": None,
            "price_max": None,
            "currency": "CNY",
            "moq": 500,
            "price_tiers": [{"min_qty": 200, "price": "99.00"}, {"min_qty": 500, "price": "92.00"}],
            "missing_fields": [],
        }
    ])
    assert s8_500.details["moq_cost"] == {
        "supplier_id": "SUP-NB-500",
        "currency": "CNY",
        "moq": 500,
        "unit_price": "92.00",
        "goods_total": "46000.00",
        "price_source": "tier",
        "tier_min_qty": 500,
    }

    # 3. 独立价（tier_min_qty 为 None；无标识时 supplier_id 为 None）
    s8_ind = _run_step8([
        {
            "name": "独立价工厂",
            "quote": "95.00",
            "quote_is_independent": True,
            "price_max": None,
            "currency": "CNY",
            "moq": 200,
            "price_tiers": [{"min_qty": 500, "price": "90.00"}],
            "missing_fields": [],
        }
    ])
    assert s8_ind.details["moq_cost"] == {
        "supplier_id": None,
        "currency": "CNY",
        "moq": 200,
        "unit_price": "95.00",
        "goods_total": "19000.00",
        "price_source": "independent",
        "tier_min_qty": None,
    }

    # 4. 仅区间价 => moq_cost=None
    s8_rng = _run_step8([
        {
            "item_id": "RNG-1",
            "name": "区间厂",
            "quote": "92.00",
            "price_max": "99.00",
            "currency": "CNY",
            "moq": 200,
            "price_tiers": [],
            "missing_fields": [],
        }
    ])
    assert s8_rng.details["moq_cost"] is None

    # 5. 冲突币种 => moq_cost=None
    s8_cf = _run_step8([
        {
            "item_id": "CF-1",
            "name": "冲突厂",
            "quote": "95.00",
            "quote_is_independent": True,
            "price_max": None,
            "currency": "CNY",
            "currency_conflict": True,
            "moq": 200,
            "price_tiers": [],
            "missing_fields": [],
        }
    ])
    assert s8_cf.details["moq_cost"] is None

    # 6. 旧缓存缺门槛（min_qty=None，无 quote_is_independent）=> moq_cost=None
    s8_leg = _run_step8([
        {
            "item_id": "LEG-1",
            "name": "旧缓存厂",
            "quote": "92.00",
            "price_max": None,
            "currency": "CNY",
            "moq": 200,
            "price_tiers": [{"min_qty": None, "price": "92.00"}],
            "missing_fields": [],
        }
    ])
    assert s8_leg.details["moq_cost"] is None

    # 7. 第一家待核实而第二家有效 => 不跳到第二家，moq_cost 恒为 None（覆盖缺 MOQ 与仅区间两种首家不确定场景）
    valid_second = {
        "item_id": "VALID-2",
        "name": "有效第二家",
        "quote": "50.00",
        "quote_is_independent": True,
        "price_max": None,
        "currency": "CNY",
        "moq": 100,
        "price_tiers": [],
        "missing_fields": [],
    }
    for first in (
        {"item_id": "MISS-MOQ-1", "name": "首家缺MOQ", "quote": "99.00", "quote_is_independent": True, "currency": "CNY", "moq": None, "price_tiers": []},
        {"item_id": "RNG-1", "name": "首家仅区间", "quote": "92.00", "price_max": "99.00", "currency": "CNY", "moq": 200, "price_tiers": []},
        {"item_id": "CF-1", "name": "首家币种冲突", "quote": "95.00", "currency": "CNY", "currency_conflict": True, "moq": 200, "price_tiers": []},
    ):
        s8_pair = _run_step8([first, valid_second])
        assert s8_pair.details["moq_cost"] is None
        assert s8_pair.details["capital_note"] is None or "5000.00" not in s8_pair.details["capital_note"]
