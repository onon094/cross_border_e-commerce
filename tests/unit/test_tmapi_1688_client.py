"""TMAPI 1688 只读客户端、DPAPI 凭据存储与 Web 路由离线单元测试。"""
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
from ecommerce_agent_platform.infrastructure.sourcing.tmapi_1688_client import (
    ERROR_API_ERROR,
    ERROR_AUTH_FAILED,
    ERROR_CONFIG_INVALID,
    ERROR_INVALID_INPUT,
    ERROR_UNCONFIGURED,
    Tmapi1688Client,
    TmapiConfigError,
    clear_tmapi_credentials,
    get_tmapi_status,
    load_tmapi_credentials,
    save_tmapi_credentials,
)
from ecommerce_agent_platform.interface.web import server as web_server

FAKE_KEY = "tmapi_test_secret_KEY_987654"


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


def test_dpapi_store_roundtrip_redaction_and_clear(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TMAPI_API_KEY", raising=False)
    monkeypatch.delenv("TMAPI_BASE_URL", raising=False)
    cred_path = tmp_path / "tmapi.dpapi"

    st_missing = get_tmapi_status(path=cred_path, decrypt_fn=_xor_crypt)
    assert st_missing["configured"] is False and st_missing["source"] == "missing"

    save_tmapi_credentials(FAKE_KEY, path=cred_path, encrypt_fn=_xor_crypt)
    assert FAKE_KEY.encode("utf-8") not in cred_path.read_bytes()

    st_ok = get_tmapi_status(path=cred_path, decrypt_fn=_xor_crypt)
    assert st_ok["configured"] is True and st_ok["source"] == "dpapi_file"
    assert FAKE_KEY not in json.dumps(st_ok)

    key, url, src = load_tmapi_credentials(path=cred_path, decrypt_fn=_xor_crypt)
    assert key == FAKE_KEY and url == "https://api.tmapi.top" and src == "dpapi_file"

    with pytest.raises(TmapiConfigError):
        save_tmapi_credentials(FAKE_KEY, base_url="http://api.tmapi.top", path=cred_path, encrypt_fn=_xor_crypt)
    with pytest.raises(TmapiConfigError):
        save_tmapi_credentials(FAKE_KEY, base_url="https://user:pass@api.tmapi.top", path=cred_path, encrypt_fn=_xor_crypt)

    assert clear_tmapi_credentials(path=cred_path) is True
    assert clear_tmapi_credentials(path=cred_path) is False


def test_search_unconfigured_returns_explicit_error_without_fake_suppliers(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TMAPI_API_KEY", raising=False)
    called = {"n": 0}

    def fail_opener(req, timeout=15.0):
        called["n"] += 1
        raise AssertionError("should not hit network when unconfigured")

    client = Tmapi1688Client(
        credential_path=tmp_path / "absent.dpapi",
        decrypt_fn=_xor_crypt,
        opener=fail_opener,
        cache=OnlineResearchCache(db_path=tmp_path / "c.sqlite3"),
    )
    res = client.search_items("宠物饮水机")
    assert called["n"] == 0
    assert res.status == "error" and res.error_code == ERROR_UNCONFIGURED
    assert res.items == [] and res.is_mock is False


def test_search_items_cache_missing_fields_and_header_auth(tmp_path: Path):
    clock = _FakeClock()
    cache = OnlineResearchCache(db_path=tmp_path / "c.sqlite3", wall_clock=clock)
    limiter = SourceRateLimiter({"tmapi_1688": 0.0}, clock=clock, sleeper=clock.sleep)
    seen = {"calls": 0, "headers": [], "urls": []}

    sample = {
        "code": 200,
        "message": "success",
        "data": {
            "total_results": 2,
            "items": [
                {
                    "item_id": 652702302959,
                    "title": "不锈钢宠物饮水机 2.4L",
                    "price": 23.45,
                    "moq": 10,
                    "sales": 320,
                    "shop": {
                        "member_id": "b2b-demo",
                        "shop_name": "义乌示范宠具厂",
                        "shop_url": "https://shop123.1688.com",
                        "is_factory": True,
                    },
                },
                {
                    "item_id": 684123456789,
                    "title": "静音猫用饮水机",
                    # 缺失 price / moq / shop，必须保持 None 不编造
                },
            ],
        },
    }

    def opener(req, timeout=15.0):
        seen["calls"] += 1
        seen["urls"].append(req.full_url)
        seen["headers"].append(dict(req.header_items()))
        return _FakeResp(json.dumps(sample, ensure_ascii=False), 200)

    client = Tmapi1688Client(api_key=FAKE_KEY, opener=opener, rate_limiter=limiter, cache=cache)
    r1 = client.search_items("宠物饮水机", page=1, page_size=10, language="zh")
    assert r1.status == "ok" and r1.cached is False and r1.error_code == ERROR_OK
    assert r1.total_results == 2 and len(r1.items) == 2
    assert seen["calls"] == 1
    assert "/1688/global/search/items?" in seen["urls"][0]
    assert seen["headers"][0]["Apikey"] == FAKE_KEY

    it0, it1 = r1.items
    assert it0["quote"] == "23.45" and it0["currency"] == "CNY" and it0["moq"] == 10
    assert it0["lead_time_days"] is None and "交期待向供应商核实" in it0["missing_fields"]
    assert it0["is_factory"] is True and it0["is_mock"] is False
    assert it1["quote"] is None and it1["moq"] is None and it1["name"] == "待核实供应商"
    assert {"报价缺失", "MOQ缺失", "供应商名称缺失", "交期待向供应商核实"}.issubset(set(it1["missing_fields"]))

    # 第二次相同请求命中缓存：零新增 HTTP 调用，保留原 collected_at
    r2 = client.search_items("宠物饮水机", page=1, page_size=10, language="zh")
    assert r2.status == "ok" and r2.cached is True and r2.collected_at == r1.collected_at
    assert seen["calls"] == 1
    assert cache.stats()["hits"] == 1


def test_errors_redirect_429_cooldown_and_secret_redaction(tmp_path: Path):
    clock = _FakeClock()
    cache = OnlineResearchCache(db_path=tmp_path / "c.sqlite3", wall_clock=clock)
    limiter = SourceRateLimiter({"tmapi_1688": 0.0}, clock=clock, sleeper=clock.sleep)
    mode = {"v": "401", "calls": 0}

    def opener(req, timeout=15.0):
        mode["calls"] += 1
        if mode["v"] == "401":
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))
        if mode["v"] == "302":
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": "https://evil.invalid"}, io.BytesIO(b""))
        if mode["v"] == "429":
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many", {"Retry-After": "90"}, io.BytesIO(b""))
        if mode["v"] == "badjson":
            return _FakeResp("<html>oops</html>", 200)
        if mode["v"] == "bizerr":
            return _FakeResp(json.dumps({"code": 500, "msg": f"err with {FAKE_KEY}"}), 200)
        if mode["v"] == "empty":
            return _FakeResp(json.dumps({"code": 200, "data": {"items": [], "total_results": 0}}), 200)
        return _FakeResp(json.dumps({"code": 200, "data": {"item_id": 652702302959, "title": "饮水机", "price": "19.80"}}), 200)

    client = Tmapi1688Client(api_key=FAKE_KEY, opener=opener, rate_limiter=limiter, cache=cache)

    r401 = client.search_items("kw1")
    assert r401.error_code == ERROR_AUTH_FAILED and r401.http_status == 401
    mode["v"] = "302"
    r302 = client.search_items("kw2")
    assert r302.error_code == ERROR_HTTP and r302.http_status == 302
    mode["v"] = "badjson"
    assert client.search_items("kw3").error_code == ERROR_PARSE
    mode["v"] = "bizerr"
    rbiz = client.search_items("kw4")
    assert rbiz.error_code == ERROR_API_ERROR and FAKE_KEY not in rbiz.message and "[REDACTED]" in rbiz.message
    mode["v"] = "empty"
    remp = client.search_items("kw5")
    assert remp.status == "pending_verification" and remp.error_code == ERROR_EMPTY and remp.items == []
    mode["v"] = "429"
    r429 = client.search_items("kw6")
    assert r429.error_code == ERROR_RATE_LIMITED and r429.http_status == 429
    calls_at_429 = mode["calls"]
    rcd = client.search_items("kw6")
    assert rcd.error_code == ERROR_COOLDOWN and mode["calls"] == calls_at_429

    # 详情接口非法 ID 拒绝；有效 ID 恢复（冷却过期后）
    assert client.get_item_detail("bad-id").error_code == ERROR_INVALID_INPUT
    clock.now += 95.0
    mode["v"] = "detail"
    rdet = client.get_item_detail("652702302959")
    assert rdet.status == "ok" and rdet.items[0]["quote"] == "19.80" and rdet.cached is False

    # HTTP 配置校验
    c_bad = Tmapi1688Client(api_key=FAKE_KEY, base_url="http://api.tmapi.top", opener=opener, rate_limiter=limiter, cache=cache)
    assert c_bad.search_items("kw").error_code == ERROR_CONFIG_INVALID


def test_http_sourcing_routes_unconfigured_and_validation(tmp_path: Path, monkeypatch):
    from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import (
        ERROR_UNCONFIGURED as APIFY_ERROR_UNCONFIGURED,
    )

    monkeypatch.delenv("TMAPI_API_KEY", raising=False)
    monkeypatch.setenv("TMAPI_CREDENTIAL_PATH", str(tmp_path / "missing.dpapi"))
    monkeypatch.delenv("APIFY_API_TOKEN", raising=False)
    monkeypatch.setenv("APIFY_CREDENTIAL_PATH", str(tmp_path / "missing_apify.dpapi"))
    with _loopback_server() as req:
        st, body = req("GET", "/api/sourcing/1688/status")
        assert st == 200 and body["configured"] is False and body["source"] == "missing"

        st_bad, body_bad = req("POST", "/api/sourcing/1688/search", {"keyword": "   "})
        assert st_bad == 400 and body_bad["error_code"] == ERROR_INVALID_INPUT

        st_un, body_un = req("POST", "/api/sourcing/1688/search", {"keyword": "宠物饮水机"})
        assert st_un == 200 and body_un["error_code"] == APIFY_ERROR_UNCONFIGURED and body_un["items"] == []

        st_det, body_det = req("POST", "/api/sourcing/1688/item-detail", {"item_id": "abc"})
        assert st_det == 400 and body_det["error_code"] == ERROR_INVALID_INPUT
