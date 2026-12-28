"""Apify 1688 只读客户端、DPAPI 凭据存储与 Web 路由离线单元测试。"""
from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest

from ecommerce_agent_platform.context.product_research.online_controls import (
    ERROR_COOLDOWN,
    ERROR_EMPTY,
    ERROR_HTTP,
    ERROR_OK,
    ERROR_PARSE,
    ERROR_RATE_LIMITED,
    OnlineResearchCache,
    SourceRateLimiter,
)
from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import (
    APIFY_SOURCE,
    DEFAULT_APIFY_ACTOR_ID,
    ERROR_AUTH_FAILED,
    ERROR_CONFIG_INVALID,
    ERROR_INVALID_INPUT,
    ERROR_QUOTA_EXCEEDED,
    ERROR_UNCONFIGURED,
    Apify1688Client,
    ApifyConfigError,
    clear_apify_credentials,
    get_apify_status,
    load_apify_credentials,
    save_apify_credentials,
)
from ecommerce_agent_platform.interface.web import server as web_server

FAKE_TOKEN = "apify_api_test_secret_TOKEN_123456"


class _FakeClock:
    def __init__(self, start: float = 1_760_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.now += secs


class _FakeResp:
    def __init__(self, body: str, status: int = 200) -> None:
        self._body = body.encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _xor_crypt(data: bytes) -> bytes:
    return bytes(b ^ 0x5A for b in data)


@contextmanager
def _loopback_server():
    with web_server.make_server("127.0.0.1", 0) as srv:
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def req(method: str, path: str, body: dict | None = None):
            data = None if body is None else json.dumps(body).encode("utf-8")
            r = urllib.request.Request(
                f"http://127.0.0.1:{srv.server_port}{path}",
                data=data,
                headers={"Content-Type": "application/json"},
                method=method,
            )
            try:
                resp = opener.open(r, timeout=10)
            except urllib.error.HTTPError as exc:
                resp = exc
            with resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        try:
            yield req
        finally:
            srv.shutdown()
            th.join()


def test_apify_dpapi_store_roundtrip_redaction_and_clear(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("APIFY_API_TOKEN", raising=False)
    monkeypatch.delenv("APIFY_1688_ACTOR_ID", raising=False)
    cred_path = tmp_path / "apify.dpapi"

    st0 = get_apify_status(path=cred_path, decrypt_fn=_xor_crypt)
    assert st0["provider"] == "apify" and st0["configured"] is False and st0["source"] == "missing"

    save_apify_credentials(FAKE_TOKEN, actor_id="zen-studio/1688-wholesale-scraper", path=cred_path, encrypt_fn=_xor_crypt)
    assert FAKE_TOKEN.encode("utf-8") not in cred_path.read_bytes()

    st1 = get_apify_status(path=cred_path, decrypt_fn=_xor_crypt)
    assert st1["configured"] is True and st1["source"] == "dpapi_file"
    assert st1["actor_id"] == "zen-studio~1688-wholesale-scraper"
    assert FAKE_TOKEN not in json.dumps(st1)

    tok, actor, url, src = load_apify_credentials(path=cred_path, decrypt_fn=_xor_crypt)
    assert tok == FAKE_TOKEN and actor == DEFAULT_APIFY_ACTOR_ID and url == "https://api.apify.com" and src == "dpapi_file"

    with pytest.raises(ApifyConfigError):
        save_apify_credentials(FAKE_TOKEN, actor_id="bad actor id!", path=cred_path, encrypt_fn=_xor_crypt)
    with pytest.raises(ApifyConfigError):
        save_apify_credentials(FAKE_TOKEN, base_url="http://api.apify.com", path=cred_path, encrypt_fn=_xor_crypt)

    assert clear_apify_credentials(path=cred_path) is True
    assert clear_apify_credentials(path=cred_path) is False


def test_apify_search_header_auth_cache_and_missing_fields(tmp_path: Path):
    clock = _FakeClock()
    cache = OnlineResearchCache(db_path=tmp_path / "c.sqlite3", wall_clock=clock)
    limiter = SourceRateLimiter({APIFY_SOURCE: 0.0}, clock=clock, sleeper=clock.sleep)
    seen = {"calls": 0, "urls": [], "headers": [], "bodies": []}

    sample = [
        {
            "offerId": "684123456789",
            "title": "不锈钢宠物饮水机 2.4L",
            "priceTiers": [
                {"minQuantity": 2, "price": 25.5},
                {"minQuantity": 50, "price": 21.0},
            ],
            "soldCount": 1200,
            "supplierName": "义乌示范宠具厂",
            "supplierUrl": "https://shop123.1688.com",
            "supplierLocation": "浙江 金华",
            "isFactory": True,
        },
        {
            "offerId": "700000000001",
            "title": "静音猫饮水机",
        },
    ]

    def opener(req, timeout=60.0):
        seen["calls"] += 1
        seen["urls"].append(req.full_url)
        seen["headers"].append(dict(req.header_items()))
        seen["bodies"].append(json.loads(req.data.decode("utf-8")))
        return _FakeResp(json.dumps(sample, ensure_ascii=False), 200)

    client = Apify1688Client(api_token=FAKE_TOKEN, opener=opener, rate_limiter=limiter, cache=cache)
    r1 = client.search_items("宠物饮水机", max_results=5)
    assert r1.status == "ok" and r1.cached is False and r1.error_code == ERROR_OK
    assert seen["calls"] == 1
    assert "token=" not in seen["urls"][0] and FAKE_TOKEN not in seen["urls"][0]
    assert seen["headers"][0]["Authorization"] == f"Bearer {FAKE_TOKEN}"
    assert seen["bodies"][0] == {"keywords": ["宠物饮水机"], "maxResults": 5}

    it0, it1 = r1.items
    assert it0["quote"] is None and it0["quote_is_independent"] is False and it0["moq"] == 2 and it0["is_factory"] is True
    assert it0["price_tiers"] == [{"min_qty": 2, "price": "25.50"}, {"min_qty": 50, "price": "21.00"}]
    assert "报价缺失" in it0["missing_fields"]
    assert it0["lead_time_days"] is None and it0["is_mock"] is False
    assert it1["quote"] is None and it1["moq"] is None and it1["name"] == "待核实供应商"
    assert {"报价缺失", "MOQ缺失", "供应商名称缺失", "交期待向供应商核实"}.issubset(set(it1["missing_fields"]))

    r2 = client.search_items("宠物饮水机", max_results=5)
    assert r2.status == "ok" and r2.cached is True and r2.collected_at == r1.collected_at
    assert seen["calls"] == 1 and cache.stats()["hits"] == 1


def test_apify_errors_quota_cooldown_and_offer_detail(tmp_path: Path):
    clock = _FakeClock()
    cache = OnlineResearchCache(db_path=tmp_path / "c.sqlite3", wall_clock=clock)
    limiter = SourceRateLimiter({APIFY_SOURCE: 0.0}, clock=clock, sleeper=clock.sleep)
    mode = {"v": "401", "calls": 0}

    def opener(req, timeout=60.0):
        mode["calls"] += 1
        if mode["v"] == "401":
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))
        if mode["v"] == "402":
            raise urllib.error.HTTPError(req.full_url, 402, "Payment Required", {}, io.BytesIO(b""))
        if mode["v"] == "302":
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": "https://evil.invalid"}, io.BytesIO(b""))
        if mode["v"] == "429":
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many", {"Retry-After": "90"}, io.BytesIO(b""))
        if mode["v"] == "bad":
            return _FakeResp('{"not": "list"}', 200)
        if mode["v"] == "empty":
            return _FakeResp("[]", 200)
        return _FakeResp(json.dumps([{"offerId": "684123456789", "title": "饮水机", "price": "19.90"}]), 200)

    client = Apify1688Client(api_token=FAKE_TOKEN, opener=opener, rate_limiter=limiter, cache=cache)
    assert client.search_items("k1").error_code == ERROR_AUTH_FAILED
    mode["v"] = "402"
    assert client.search_items("k2").error_code == ERROR_QUOTA_EXCEEDED
    mode["v"] = "302"
    assert client.search_items("k3").error_code == ERROR_HTTP
    mode["v"] = "bad"
    assert client.search_items("k4").error_code == ERROR_PARSE
    mode["v"] = "empty"
    remp = client.search_items("k5")
    assert remp.status == "pending_verification" and remp.error_code == ERROR_EMPTY
    mode["v"] = "429"
    assert client.search_items("k6").error_code == ERROR_RATE_LIMITED
    c_now = mode["calls"]
    assert client.search_items("k6").error_code == ERROR_COOLDOWN and mode["calls"] == c_now

    assert client.get_item_detail("bad-id").error_code == ERROR_INVALID_INPUT
    clock.now += 95.0
    mode["v"] = "detail"
    rdet = client.get_item_detail("684123456789")
    assert rdet.status == "ok" and rdet.items[0]["quote"] == "19.90"

    c_http = Apify1688Client(api_token=FAKE_TOKEN, base_url="http://api.apify.com", opener=opener, rate_limiter=limiter, cache=cache)
    assert c_http.search_items("k").error_code == ERROR_CONFIG_INVALID


def test_apify_http_routes_unconfigured_and_validation(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("APIFY_API_TOKEN", raising=False)
    monkeypatch.setenv("APIFY_CREDENTIAL_PATH", str(tmp_path / "missing.dpapi"))
    with _loopback_server() as req:
        st, body = req("GET", "/api/sourcing/1688/status")
        assert st == 200 and body["provider"] == "apify" and body["configured"] is False

        st_bad, body_bad = req("POST", "/api/sourcing/1688/search", {"keyword": "   "})
        assert st_bad == 400 and body_bad["error_code"] == ERROR_INVALID_INPUT

        st_un, body_un = req("POST", "/api/sourcing/1688/search", {"keyword": "宠物饮水机"})
        assert st_un == 200 and body_un["error_code"] == ERROR_UNCONFIGURED and body_un["items"] == []

        st_det, body_det = req("POST", "/api/sourcing/1688/item-detail", {"item_id": "abc"})
        assert st_det == 400 and body_det["error_code"] == ERROR_INVALID_INPUT


def test_apify_zen_studio_real_nested_schema_mapping(tmp_path: Path):
    """按 zen-studio~1688-wholesale-scraper 实测返回结构校验嵌套 price/supplier/shipping 映射。"""
    from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import normalize_apify_1688_item

    raw = {
        "offerId": "1045324744662",
        "title": "宠物智能饮水机5L大容量家用全自动饮水机",
        "detailUrl": "https://detail.1688.com/offer/1045324744662.html",
        "price": {"min": 99, "max": 120, "currency": "CNY", "priceType": "NORMAL", "basis": "variant"},
        "quantityPrices": [],
        "minOrderQuantity": 200,
        "unit": "个",
        "stock": 207769,
        "saledCount": 2261,
        "soldDisplay": "已售2200+件",
        "repurchaseRate": 0.58,
        "province": "浙江",
        "city": "余姚市",
        "images": ["https://cbu01.alicdn.com/img/ibank/sample.jpg"],
        "supplier": {
            "companyName": "宁波美艾斯宠物用品有限公司",
            "shopUrl": "http://measepet.1688.com",
            "bizType": "生产加工",
            "tpYear": 12,
            "isFactoryInspected": True,
            "flags": {"isFactory": True},
            "certification": {"type": "深度认证·sgs"},
        },
        "shipping": {
            "deliveryDays": 3,
            "logisticsText": "承诺72小时发货",
            "postFee": 9,
            "location": "浙江宁波",
        },
        "productFlags": {"isCrossBorder": True},
    }
    norm = normalize_apify_1688_item(raw, collected_at="2026-12-28T14:33:41+08:00")
    assert norm["quote"] == "99.00" and norm["price_max"] == "120.00" and norm["currency"] == "CNY"
    assert norm["moq"] == 200 and norm["unit"] == "个" and norm["stock"] == 207769
    assert norm["name"] == "宁波美艾斯宠物用品有限公司"
    assert norm["shop_url"] == "http://measepet.1688.com"
    assert norm["supplier_location"] == "浙江宁波"
    assert norm["img_url"] == "https://cbu01.alicdn.com/img/ibank/sample.jpg"
    assert norm["sales"] == 2261 and norm["sold_display"] == "已售2200+件"
    assert norm["repurchase_rate"] == "0.5800"
    assert norm["is_factory"] is True and norm["is_factory_inspected"] is True
    assert norm["biz_type"] == "生产加工" and norm["tp_year"] == 12
    assert norm["cert_type"] == "深度认证·sgs" and norm["is_cross_border"] is True
    assert norm["dispatch_days"] == 3 and norm["logistics_text"] == "承诺72小时发货" and norm["post_fee"] == "9.00"
    assert norm["lead_time_days"] is None
    assert "采购交期待向供应商核实" in norm["missing_fields"][0]


def test_apify_currency_missing_and_conflict_not_defaulted_to_cny():
    from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import normalize_apify_1688_item

    raw_missing = {
        "offerId": "1045324744662",
        "title": "无币种测试",
        "price": {"min": 92, "max": 99},
        "quantityPrices": [{"minQuantity": 200, "price": 99}, {"minQuantity": 500, "price": 92}],
        "minOrderQuantity": 200,
    }
    nm = normalize_apify_1688_item(raw_missing, collected_at="2026-12-28T14:00:00+08:00")
    assert nm["currency"] is None and nm["currency_conflict"] is False
    assert nm["quote"] == "92.00" and nm["price_max"] == "99.00"
    assert nm["price_tiers"] == [{"min_qty": 200, "price": "99.00"}, {"min_qty": 500, "price": "92.00"}]
    assert "币种缺失，待核实" in nm["missing_fields"]

    raw_conflict = {
        "offerId": "1045324744662",
        "title": "币种冲突测试",
        "currency": "USD",
        "price": {"min": 92, "max": 99, "currency": "CNY"},
        "minOrderQuantity": 200,
    }
    nc = normalize_apify_1688_item(raw_conflict, collected_at="2026-12-28T14:00:00+08:00")
    assert nc["currency"] is None and nc["currency_conflict"] is True
    assert "币种冲突，待核实" in nc["missing_fields"]


def test_apify_unmet_tier_not_promoted_to_quote_and_legacy_cache_sanitized(tmp_path: Path):
    from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import normalize_apify_1688_item

    raw_unmet = {
        "offerId": "1045324744662",
        "title": "未达阶梯门槛测试",
        "price": {"currency": "CNY"},
        "quantityPrices": [{"minQuantity": 500, "price": 92}],
        "minOrderQuantity": 200,
    }
    nu = normalize_apify_1688_item(raw_unmet, collected_at="2026-12-28T14:00:00+08:00")
    assert nu["quote"] is None and nu["quote_is_independent"] is False
    assert nu["currency"] == "CNY" and nu["moq"] == 200
    assert nu["price_tiers"] == [{"min_qty": 500, "price": "92.00"}]
    assert "报价缺失" in nu["missing_fields"]

    # 模拟旧版写入的缓存（无 quote_is_independent，且把 500 件阶梯价 92.00 填进了 quote）
    cache = OnlineResearchCache(db_path=tmp_path / "legacy.sqlite3")
    tf = json.dumps({"actor": DEFAULT_APIFY_ACTOR_ID, "limit": 3}, sort_keys=True)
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
    cache.set(
        APIFY_SOURCE,
        "CN",
        "宠物饮水机",
        {"items": [legacy_item], "total_results": 1},
        "2026-12-28T14:00:00+08:00",
        ttl_seconds=3600,
        timeframe=tf,
    )
    client = Apify1688Client(
        api_token=None,
        actor_id=DEFAULT_APIFY_ACTOR_ID,
        credential_path=tmp_path / "missing.dpapi",
        cache=cache,
        opener=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("禁止外网请求")),
    )
    res = client.search_items("宠物饮水机", max_results=3, cache_only=True)
    assert res.status == "ok" and res.cached is True
    assert res.items[0]["quote"] is None and res.items[0]["quote_is_independent"] is False
    assert res.items[0]["price_tiers"] == [{"min_qty": 500, "price": "92.00"}]
    assert any("未达 MOQ 门槛" in m for m in res.items[0]["missing_fields"])
    # 确认原缓存未被删除（仍可再次读取）
    res2 = client.search_items("宠物饮水机", max_results=10, cache_only=True)
    assert res2.cached is True and res2.items[0]["quote"] is None

    # 04-B-15-1C 1) min_qty=null 的旧缓存来源不明报价必须清空且保留阶梯明细
    from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import _sanitize_cached_item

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
    sn = _sanitize_cached_item(legacy_null)
    assert sn["quote"] is None and sn["quote_is_independent"] is False
    assert sn["price_tiers"] == [{"min_qty": None, "price": "92.00"}]
    assert legacy_null["quote"] == "92.00"  # 不原地改写输入

    # 04-B-15-1C 2) 乱序阶梯（500在前、200在后）且 quote=92.00 来源不明：读取时清空 quote，无论正反序结果一致
    for tiers in (
        [{"min_qty": 500, "price": "92.00"}, {"min_qty": 200, "price": "99.00"}],
        [{"min_qty": 200, "price": "99.00"}, {"min_qty": 500, "price": "92.00"}],
    ):
        legacy_mixed = {
            "item_id": "1045324744662",
            "name": "旧缓存乱序工厂",
            "quote": "92.00",
            "price_max": None,
            "currency": "CNY",
            "moq": 200,
            "price_tiers": tiers,
            "missing_fields": [],
        }
        sm = _sanitize_cached_item(legacy_mixed)
        assert sm["quote"] is None and sm["quote_is_independent"] is False
        assert sm["price_tiers"] == tiers

    # 明确标记为独立报价的合法条目不受清洗影响
    valid_indep = {
        "item_id": "1045324744662",
        "name": "合法独立报价工厂",
        "quote": "92.00",
        "quote_is_independent": True,
        "price_max": None,
        "currency": "CNY",
        "moq": 200,
        "price_tiers": [{"min_qty": None, "price": "92.00"}],
        "missing_fields": [],
    }
    sv = _sanitize_cached_item(valid_indep)
    assert sv["quote"] == "92.00" and sv["quote_is_independent"] is True
