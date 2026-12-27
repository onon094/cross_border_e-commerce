"""04-B-3 教学 ERP 全自动接入工程专项离线集成测试（全合成数据，零外网、零真实凭据）。"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ecommerce_agent_platform.context.agent_orchestrator.tools import (
    AgentToolDispatcher,
    tool_definitions,
)
from ecommerce_agent_platform.infrastructure.database.service import (
    DataService,
    build_erp_data_service_from_profile,
)
from ecommerce_agent_platform.infrastructure.database.sqlite_store import (
    SqliteDataStore,
    sanitize_records_for_storage,
)
from ecommerce_agent_platform.infrastructure.erp.auth_client import (
    ErpAuthConfig,
    ErpAuthNetworkError,
)
from ecommerce_agent_platform.infrastructure.erp.credential_store import (
    ErpCredentialStoreError,
    ErpProfile,
    clear_erp_profile,
    dpapi_decrypt,
    dpapi_encrypt,
    load_erp_profile,
    save_erp_profile,
    update_erp_profile_enabled,
)
from ecommerce_agent_platform.infrastructure.erp.product_research_bridge import (
    enrich_product_research_from_erp,
)
from ecommerce_agent_platform.infrastructure.erp.readonly_client import (
    ERP_READ_ENDPOINTS,
    ErpReadOnlyAuthError,
    ErpReadOnlyClient,
    ErpReadOnlyForbiddenError,
    ErpReadOnlyResponseError,
)
from ecommerce_agent_platform.infrastructure.erp.replenishment_bridge import (
    run_single_sku_replenishment_from_data_service,
)
from ecommerce_agent_platform.interface.web import bootstrap, chat_api, module_data
from ecommerce_agent_platform.interface.web import server as web_server
from ecommerce_agent_platform.interface.web import services as web_services
from ecommerce_agent_platform.interface.web.adapters.gateway import DATASET_PATHS, get_gateway, reset_gateway
from ecommerce_agent_platform.interface.web.adapters.normalize import normalize_inventory_rows
from ecommerce_agent_platform.interface.web.adapters.registry import register_data_service, reset_registry

_BASE = "https://erp.example.invalid/lingxing-erp"


def _json_bytes(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _fake_enc(b: bytes) -> bytes:
    return b"SYNTH_ENC:" + base64.b64encode(b)


def _fake_dec(b: bytes) -> bytes:
    assert b.startswith(b"SYNTH_ENC:")
    return base64.b64decode(b[len(b"SYNTH_ENC:"):])


def test_credential_store_lifecycle_isolation_and_no_secret_leak(tmp_path):
    p_file = tmp_path / "erp.dpapi"
    prof_a = ErpProfile(
        base_url=_BASE,
        app_id="APP-A-SECRET",
        app_secret="SEC-A-SECRET",
        tenant_id="tenant-1",
        cache_ttl_seconds=120,
        enabled=True,
    )
    prof_b = ErpProfile(
        base_url=_BASE,
        app_id="APP-B-SECRET",
        app_secret="SEC-B-SECRET",
        tenant_id="tenant-1",
        cache_ttl_seconds=120,
        enabled=True,
    )
    assert prof_a.account_scope_id != prof_b.account_scope_id
    assert "APP-A-SECRET" not in repr(prof_a) and "SEC-A-SECRET" not in repr(prof_a)
    summary = prof_a.sanitized_summary()
    assert "APP-A-SECRET" not in json.dumps(summary) and "SEC-A-SECRET" not in json.dumps(summary)

    save_erp_profile(prof_a, path=p_file, encrypt_fn=_fake_enc)
    raw_disk = p_file.read_bytes()
    assert b"APP-A-SECRET" not in raw_disk and b"SEC-A-SECRET" not in raw_disk

    loaded = load_erp_profile(path=p_file, decrypt_fn=_fake_dec)
    assert loaded is not None and loaded.account_scope_id == prof_a.account_scope_id
    assert loaded.app_id == "APP-A-SECRET"

    disabled = update_erp_profile_enabled(False, path=p_file, encrypt_fn=_fake_enc, decrypt_fn=_fake_dec)
    assert disabled is not None and disabled.enabled is False
    assert load_erp_profile(path=p_file, decrypt_fn=_fake_dec).enabled is False

    # 模拟证书指纹校验拒绝错指纹
    cert_path = tmp_path / "synth.pem"
    der = b"synthetic-cert-der-bytes-04b3"
    cert_path.write_text(
        "-----BEGIN CERTIFICATE-----\n" + base64.b64encode(der).decode("ascii") + "\n-----END CERTIFICATE-----\n",
        encoding="ascii",
    )
    good_fp = hashlib.sha256(der).hexdigest().upper()
    bad_fp = "0" * 64
    with pytest.raises(ErpCredentialStoreError):
        save_erp_profile(
            ErpProfile(
                base_url=_BASE, app_id="a", app_secret="s",
                trust_mode="pinned_cert", ca_bundle=str(cert_path), confirmed_cert_sha256=bad_fp,
            ),
            path=tmp_path / "bad.dpapi",
            encrypt_fn=_fake_enc,
        )
    save_erp_profile(
        ErpProfile(
            base_url=_BASE, app_id="a", app_secret="s",
            trust_mode="pinned_cert", ca_bundle=str(cert_path), confirmed_cert_sha256=good_fp,
        ),
        path=tmp_path / "good.dpapi",
        encrypt_fn=_fake_enc,
    )
    assert (tmp_path / "good.dpapi").is_file()

    assert clear_erp_profile(path=p_file) is True
    assert load_erp_profile(path=p_file, decrypt_fn=_fake_dec) is None

    # 仅在 Windows 下用合成短字节验证真实 DPAPI 内存加解密（不写用户目录）
    if sys.platform == "win32":
        blob = dpapi_encrypt(b'{"synth":"ok"}')
        assert b"synth" not in blob
        assert dpapi_decrypt(blob) == b'{"synth":"ok"}'


def test_token_expiry_coalesced_renewal_401_single_replay_403_and_429():
    now = [100.0]
    auth_calls = 0
    get_calls: list[tuple[str, str]] = []
    lock = threading.Lock()
    state = {"mode": "normal"}

    def sender(req, *, timeout, ssl_context):
        nonlocal auth_calls
        url = req.full_url
        if url.endswith("/api/auth-server/oauth/access-token"):
            with lock:
                auth_calls += 1
                n = auth_calls
            return 200, _json_bytes({"code": 0, "data": {"access_token": f"tok-{n}", "expires_in": 100}})
        auth_hdr = req.headers.get("Authorization", "")
        with lock:
            get_calls.append((url, auth_hdr))
        if state["mode"] == "401_once" and auth_hdr == "Bearer tok-1":
            return 401, b"{}"
        if state["mode"] == "401_always":
            return 401, b"{}"
        if state["mode"] == "403":
            return 403, b"{}"
        if state["mode"] == "429":
            return 429, b"{}"
        return 200, _json_bytes({"code": 0, "data": {"user": "synth"}})

    cfg = ErpAuthConfig(base_url=_BASE, app_id="id", app_secret="sec")
    client = ErpReadOnlyClient(auth_config=cfg, http_sender=sender, clock=lambda: now[0])

    # 1. 16 线程并发冷启动认证：仅触发 1 次 POST 认证
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda _: client.get_me(), range(16)))
    assert len(results) == 16 and auth_calls == 1

    # 2. 令牌到期前主动续期（expires_in=100 -> 提前 10s 即 >= 190s 续期）
    now[0] = 195.0
    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(lambda _: client.get_me(), range(12)))
    assert auth_calls == 2

    # 3. 401 最多重新认证并重放一次（先切到 tok-1 场景验证）
    client2 = ErpReadOnlyClient(auth_config=cfg, http_sender=sender, clock=lambda: now[0])
    auth_calls = 0
    state["mode"] = "401_once"
    assert client2.get_me() == {"user": "synth"}
    assert auth_calls == 2  # tok-1 -> 401 -> tok-2 -> 200

    # 持续 401 仅重放一次后失败
    auth_calls = 0
    state["mode"] = "401_always"
    client3 = ErpReadOnlyClient(auth_config=cfg, http_sender=sender, clock=lambda: now[0])
    with pytest.raises(ErpReadOnlyAuthError) as e401:
        client3.get_me()
    assert e401.value.error_detail_code == "erp_auth_failed"
    assert auth_calls == 2

    # 4. 403 不重新认证、不重试
    auth_calls = 0
    get_calls.clear()
    state["mode"] = "403"
    client4 = ErpReadOnlyClient(auth_config=cfg, http_sender=sender, clock=lambda: now[0])
    with pytest.raises(ErpReadOnlyAuthError) as e403:
        client4.get_me()
    assert e403.value.error_detail_code == "erp_permission_denied"
    assert auth_calls == 1 and len(get_calls) == 1

    # 5. 429 立即停止，不重试
    get_calls.clear()
    state["mode"] = "429"
    with pytest.raises(ErpReadOnlyResponseError) as e429:
        client4.get_me()
    assert e429.value.error_detail_code == "erp_rate_limited"
    assert len(get_calls) == 1


def test_probe_stops_on_tls_without_sending_credentials_and_all_26_endpoints():
    seen: list[str] = []

    def tls_fail_sender(req, *, timeout, ssl_context):
        seen.append(req.full_url)
        raise ErpAuthNetworkError("认证请求 TLS 证书不受信任（自签名或根证书缺失）", detail_code="erp_tls_untrusted")

    cfg = ErpAuthConfig(base_url=_BASE, app_id="id", app_secret="sec")
    c_tls = ErpReadOnlyClient(auth_config=cfg, http_sender=tls_fail_sender)
    probe = c_tls.run_connection_probe(single_sku="SKU-001")
    assert probe["status"] == "error" and probe["credentials_sent"] is False
    assert len(seen) == 1 and seen[0].endswith("/api/health")

    # 全 26 接口（1 POST 认证 + 25 GET）通过白名单；写接口被拒；products 不误接 sales-orders
    hit_paths: list[str] = []

    def all_ok_sender(req, *, timeout, ssl_context):
        parsed = urllib.parse.urlsplit(req.full_url)
        path = parsed.path.replace("/lingxing-erp", "", 1)
        hit_paths.append(f"{req.get_method()} {path}")
        if path == "/api/auth-server/oauth/access-token":
            return 200, _json_bytes({"code": 0, "data": {"access_token": "tok-all", "expires_in": 7200}})
        if path == "/api/v1/me":
            return 200, _json_bytes({"code": 0, "data": {"account": "demo"}})
        spec = next((s for s in ERP_READ_ENDPOINTS.values() if s.path == path), None)
        if spec and spec.paginated:
            return 200, _json_bytes({"items": [{"sku": "SKU-001", "store_id": "S01", "wid": "WH-01", "quantity": 10, "available": 8}], "total": 1, "generated_at": "2026-12-27T10:00:00+08:00"})
        return 200, _json_bytes({"status": "ok", "generated_at": "2026-12-27T10:00:00+08:00"})

    client = ErpReadOnlyClient(auth_config=cfg, http_sender=all_ok_sender)
    assert len(ERP_READ_ENDPOINTS) == 25
    assert DATASET_PATHS["products"] == "/api/v1/products"
    from ecommerce_agent_platform.infrastructure.erp.readonly_client import (
        ErpReadOnlyConfigError,
        HIGH_VOLUME_DATASETS,
    )

    scoped_datasets = HIGH_VOLUME_DATASETS | {"sales_orders"}
    for ds in sorted(HIGH_VOLUME_DATASETS):
        with pytest.raises(ErpReadOnlyConfigError):
            client.read_dataset(ds, {})
    for ds, spec in ERP_READ_ENDPOINTS.items():
        flt = {"sku_key": "SKU-001", "store_id": "S01", "start_date": "2026-12-01", "end_date": "2026-12-10"} if ds in scoped_datasets else {}
        env = client.read_dataset(ds, flt)
        assert env["status"] == "ok" and env["meta"]["source"] == f"erp:{spec.path}"
    assert "POST /api/auth-server/oauth/access-token" in hit_paths
    assert len([p for p in hit_paths if p.startswith("GET ")]) == 25

    with pytest.raises(ErpReadOnlyForbiddenError):
        client.get_json("/api/v1/purchase-orders/create")

    ok_probe = client.run_connection_probe(single_sku="SKU-001")
    assert ok_probe["status"] == "ok"
    assert [s["step"] for s in ok_probe["steps"]] == ["health", "auth", "me", "products", "inventory"]


def test_pagination_521_limit5_duplicate_page_and_inventory_schema():
    # 1. total=521, limit=5, max_pages=1 -> 严禁当作完整全量
    def p521(req, *, timeout, ssl_context):
        if "/oauth/access-token" in req.full_url:
            return 200, _json_bytes({"code": 0, "data": {"access_token": "t"}})
        items = [{"sku": f"S{i}", "wid": "WH-1", "store_id": 0, "store_name": "", "quantity": 10, "available": 7} for i in range(5)]
        return 200, _json_bytes({"items": items, "total": 521})

    c1 = ErpReadOnlyClient(auth_config=ErpAuthConfig(base_url=_BASE, app_id="a", app_secret="b"), http_sender=p521)
    r_part = c1.read_dataset("inventory", {"limit": 5, "offset": 0}, max_pages=1)
    assert r_part["status"] == "pending_verification"
    assert r_part["meta"]["completeness"] == "partial"
    assert r_part["meta"]["total"] == 521 and r_part["meta"]["returned_count"] == 5

    # 2. 重复页检测（服务端忽略 offset）
    def dup_page(req, *, timeout, ssl_context):
        if "/oauth/access-token" in req.full_url:
            return 200, _json_bytes({"code": 0, "data": {"access_token": "t"}})
        return 200, _json_bytes({"items": [{"sku": "SKU-DUP", "quantity": 1, "available": 1}], "total": 10})

    c2 = ErpReadOnlyClient(auth_config=ErpAuthConfig(base_url=_BASE, app_id="a", app_secret="b"), http_sender=dup_page)
    r_dup = c2.read_dataset("inventory", {"limit": 1, "offset": 0}, max_pages=5)
    assert r_dup["meta"]["completeness"] == "partial" and "重复分页" in (r_dup["message"] or "")

    # 3. 合法完整翻页（total=5, limit=2 -> 3 页读全）
    all_rows = [{"sku": f"00{i}", "wid": "W01", "store_id": "S01", "batch_no": f"B{i}", "quantity": 10, "available": 8} for i in range(5)]

    def full_page(req, *, timeout, ssl_context):
        if "/oauth/access-token" in req.full_url:
            return 200, _json_bytes({"code": 0, "data": {"access_token": "t"}})
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
        off = int(qs["offset"][0])
        lim = int(qs["limit"][0])
        return 200, _json_bytes({"items": all_rows[off:off + lim], "total": 5, "generated_at": "2026-12-27T10:00:00+08:00"})

    c3 = ErpReadOnlyClient(auth_config=ErpAuthConfig(base_url=_BASE, app_id="a", app_secret="b"), http_sender=full_page)
    r_ok = c3.read_dataset("inventory", {"limit": 2, "offset": 0}, max_pages=5)
    assert r_ok["status"] == "ok" and r_ok["meta"]["completeness"] == "complete"
    assert len(r_ok["data"]) == 5 and r_ok["meta"]["pages_fetched"] == 3

    # 4. wid->warehouse_id, sku->sku_key, 保留批次/总量/可用量, store_id=0 无店名标待匹配
    norm, missing = normalize_inventory_rows([
        {"sku": "00123", "wid": "WH-99", "store_id": 0, "store_name": "", "batch_no": "LOT-A", "quantity": 20, "available": 15},
        {"sku": "00456", "wid": "WH-99", "store_id": "S01", "store_name": "Main", "batch_no": "LOT-B", "quantity": 10, "available": 10},
    ], source="erp:/api/v1/inventory", is_mock=False)
    assert norm[0]["warehouse_id"] == "WH-99" and norm[0]["sku_key"] == "00123"
    assert norm[0]["reserved"] == 5 and norm[0]["batch_no"] == "LOT-A"
    assert norm[0]["store_match_status"] == "pending_store_match" and "store_id" in missing
    assert norm[1]["store_match_status"] == "matched"


def test_sqlite_isolation_atomic_refresh_pii_strip_and_disabled_mode(tmp_path):
    store = SqliteDataStore(tmp_path / "cache.sqlite3")
    calls = {"n": 0, "mode": "ok"}

    def sender(req, *, timeout, ssl_context):
        if "/oauth/access-token" in req.full_url:
            return 200, _json_bytes({"code": 0, "data": {"access_token": "tok"}})
        calls["n"] += 1
        if calls["mode"] == "fail":
            return 500, b"{}"
        if calls["mode"] == "partial":
            return 200, _json_bytes({"items": [{"sku": "SKU-1", "store_id": "S01", "wid": "W1", "quantity": 10, "available": 8}], "total": 99})
        return 200, _json_bytes({
            "items": [
                {"order_sn": "O1", "sku": "SKU-1", "store_id": "S01", "quantity": 2, "buyer_name": "张三", "buyer_email": "a@example.com", "shipping_address": "秘密地址1号"},
                {"order_sn": "O1", "sku": "SKU-1", "store_id": "S01", "quantity": 2, "buyer_name": "张三", "buyer_email": "a@example.com", "shipping_address": "秘密地址1号"},
                {"order_sn": "O1", "sku": "SKU-2", "store_id": "S01", "quantity": 1},
            ],
            "total": 3,
            "generated_at": "2026-12-27T09:00:00+08:00",
        })

    prof_a = ErpProfile(base_url=_BASE, app_id="acc-a", app_secret="sec-a", tenant_id="t1", cache_ttl_seconds=300)
    prof_b = ErpProfile(base_url=_BASE, app_id="acc-b", app_secret="sec-b", tenant_id="t1", cache_ttl_seconds=300)
    ds_a = build_erp_data_service_from_profile(prof_a, sqlite_store=store, http_sender=sender)
    ds_b = build_erp_data_service_from_profile(prof_b, sqlite_store=store, http_sender=sender)

    flt = {"store_id": "S01", "start_date": "2026-12-01", "end_date": "2026-12-10"}
    first = ds_a.read("sales_orders", flt, "erp", use_cache=True)
    assert first["status"] == "ok" and first["meta"]["from_cache"] is False and first["meta"]["freshness"] == "live"
    assert first["meta"]["dedup_removed"] == 1  # 同单同 SKU 去重，不同 SKU 保留！

    # 缓存命中且保留原 source_updated_at，不冒充实时
    second = ds_a.read("sales_orders", flt, "erp", use_cache=True)
    assert second["meta"]["from_cache"] is True and second["meta"]["freshness"] == "fresh"
    assert second["meta"]["updated_at"] == "2026-12-27T09:00:00+08:00"
    assert len(second["data"]) == 2  # SKU-1 与 SKU-2 均保留，未跨 SKU 拼接
    assert "张三" not in json.dumps(second["data"], ensure_ascii=False)
    assert "a@example.com" not in json.dumps(second["data"], ensure_ascii=False)
    assert "秘密地址1号" not in json.dumps(second["data"], ensure_ascii=False)
    assert calls["n"] == 1

    # 账号隔离：B 不会串读 A 的缓存
    b_cache = ds_b.read("sales_orders", flt, "erp", cache_only=True)
    assert b_cache["status"] == "error" and b_cache["reason_code"] == "cache_miss"

    # 强制刷新遇 partial / 500 绝不覆盖原完整快照，仅标记 stale
    calls["mode"] = "fail"
    fail_res = ds_a.read("sales_orders", flt, "erp", use_cache=True, force_refresh=True)
    assert fail_res["status"] == "error"
    snap = store.get_snapshot(tenant_id="t1", account_id=prof_a.account_scope_id, dataset="sales_orders", mode="erp", filters=flt)
    assert snap is not None and snap["meta"]["sync_state"] == "stale" and snap["meta"]["freshness"] == "stale"
    assert len(snap["data"]) == 2

    # 停用 ERP 不发网络请求且不回退 mock
    ds_a.set_erp_enabled(False)
    prev_calls = calls["n"]
    dis = ds_a.read("sales_orders", flt, "erp", use_cache=True)
    assert dis["status"] == "error" and dis["reason_code"] == "erp_disabled" and calls["n"] == prev_calls
    store.close()


def test_five_modules_erp_paths_normal_and_missing(tmp_path):
    store = SqliteDataStore(tmp_path / "m5.sqlite3")

    def sender(req, *, timeout, ssl_context):
        path = urllib.parse.urlsplit(req.full_url).path.replace("/lingxing-erp", "", 1)
        if path == "/api/auth-server/oauth/access-token":
            return 200, _json_bytes({"code": 0, "data": {"access_token": "tok"}})
        ts = "2026-12-27T08:00:00+08:00"
        if path == "/api/v1/products":
            return 200, _json_bytes({"items": [{"sku": "SKU-001", "product_name": "Demo Mug", "procurement_lead_days": 14, "moq": 50, "default_carton_qty": 10, "cost": 20, "currency": "CNY", "listed_on": "2026-01-01", "safety_days": 7}], "total": 1, "generated_at": ts})
        if path == "/api/v1/inventory":
            return 200, _json_bytes({"items": [{"sku": "SKU-001", "wid": "WH-01", "store_id": "S01", "store_name": "S01", "quantity": 10, "available": 10}], "total": 1, "generated_at": ts})
        if path == "/api/v1/stock/balances":
            return 200, _json_bytes({"items": [{"sku": "SKU-001", "warehouse_name": "WH-01", "defective": 0, "unavailable_other": 0}], "total": 1, "generated_at": ts})
        if path == "/api/v1/shipments":
            return 200, _json_bytes({"items": [], "total": 0, "generated_at": ts})
        if path == "/api/v1/supplier-quotes":
            return 200, _json_bytes({"items": [{"sku": "SKU-001", "enabled": True, "supplier_code": "SUP1", "version": 1, "unit_price": "20.00", "currency": "CNY"}], "total": 1, "generated_at": ts})
        if path == "/api/v1/sales-orders":
            rows = [{"order_sn": f"O{i}", "store_id": "S01", "order_time": f"2026-12-{i:02d}T10:00:00+08:00", "status_text": "completed", "listed_on": "2026-01-01", "is_campaign_peak": False, "is_stockout": False, "currency": "USD", "item_list": [{"sku": "SKU-001", "quantity": 10, "amount": "200.00"}], "buyer_name": "隐私买家"} for i in range(1, 15)]
            return 200, _json_bytes({"items": rows, "total": len(rows), "generated_at": ts})
        if path == "/api/v1/sales-report":
            return 200, _json_bytes({"summary": {"revenue": "2800.00"}, "generated_at": ts})
        if path == "/api/v1/exchange-rates":
            return 200, _json_bytes({"items": [{"from_currency": "USD", "to_currency": "CNY", "fx_rate": "7.20"}], "total": 1, "generated_at": ts})
        if path == "/api/v1/exchange-rates/history":
            return 200, _json_bytes({"items": [{"from_currency": "USD", "to_currency": "CNY", "fx_rate": "7.20", "fx_date": "2026-12-01"}], "total": 1, "generated_at": ts})
        if path in ("/api/v1/commercial-invoices", "/api/v1/accounts-receivable", "/api/v1/accounts-payable"):
            return 200, _json_bytes({"items": [{"id": "F1", "amount": "100.00", "currency": "USD"}], "total": 1, "generated_at": ts})
        if path == "/api/v1/ad-traffic":
            return 200, _json_bytes({"items": [
                {"ad_id": "A1", "store_id": "S01", "sku_key": "SKU-001", "currency": "USD", "attribution_window_days": 7, "impressions": 1000, "clicks": 50, "orders": 5, "spend": "20.00", "revenue": "100.00"},
                {"ad_id": "A2", "store_id": "S01", "sku_key": "SKU-001", "currency": "CNY", "attribution_window_days": 14, "impressions": 500, "clicks": 20, "orders": 2, "spend": "10.00", "revenue": "40.00"},
                {"ad_id": "A3", "store_id": "S01", "sku_key": "SKU-001", "currency": "EUR", "attribution_window_days": 14, "impressions": 300, "clicks": 10, "orders": 1, "spend": "5.00", "revenue": "20.00"},
            ], "total": 3, "generated_at": ts})
        if path == "/api/v1/ad-report":
            return 200, _json_bytes({"summary": {"campaigns": 2}, "generated_at": ts})
        if path == "/api/v1/sales-returns":
            return 200, _json_bytes({"items": [{"event_id": "R1", "store_id": "S01", "sku": "SKU-001", "event_date": "2026-12-05", "refunded_amount": "20.00", "currency": "USD", "returned_units": 1, "application_units": 1}], "total": 1, "generated_at": ts})
        return 200, _json_bytes({"status": "ok"})

    prof = ErpProfile(base_url=_BASE, app_id="a", app_secret="b")
    ds = build_erp_data_service_from_profile(prof, sqlite_store=store, http_sender=sender)
    register_data_service(ds)
    reset_gateway()
    try:
        # 1. 选品：仅显式映射查内部商品，不把 ASIN 当 SKU
        enr = enrich_product_research_from_erp(ds, asins=["B0MAPPED01", "B0UNMAPPED"], sku_mapping={"B0MAPPED01": "SKU-001"})
        assert enr["items"]["B0MAPPED01"]["status"] == "ok" and enr["items"]["B0MAPPED01"]["unit_cost"] == "20"
        assert enr["items"]["B0UNMAPPED"]["reason_code"] == "unmapped_asin_no_internal_sku"

        # 2. 供应链：完整单 SKU 补货计算成功
        repl = run_single_sku_replenishment_from_data_service(
            ds, sku_key="SKU-001", store_id="S01", warehouse_id="WH-01",
            as_of=date(2026, 12, 14), start_date="2026-12-01", end_date="2026-12-14",
            safety_days=7, budget_cny=Decimal("10000.00"), mode="erp", use_cache=True,
        )
        assert repl["status"] == "ok" and repl["calculation"] is not None

        # 3. 利润：已读取汇率/发票/应收应付，但缺结算明细/成本费用时严禁称已对账
        pf = module_data.profit_from_mode({"mode": "erp", "store_id": "S01", "currency": "USD", "start_date": "2026-12-01", "end_date": "2026-12-14"}, lambda _: {})
        assert pf["reconciled"] is False and pf["status"] in {"pending_verification", "stop"}
        assert "settlements" in pf["meta"]["missing_fields"]
        assert pf["finance_records"]["commercial_invoices_count"] == 1
        assert pf["finance_records"]["accounts_receivable_count"] == 1
        assert pf["finance_records"]["accounts_payable_count"] == 1

        # 4. 广告：币种与归因窗口严格分组不混算；不支持币种 EUR 被显式拒绝不混算
        ad = module_data.advertising_operations({"mode": "erp", "store_id": "S01", "currency": "USD", "window": "7"})
        groups = {(g["currency"], g["attribution_window_days"]) for g in ad["funnel"]["groups"]}
        assert ("USD", 7) in groups and ("CNY", 14) in groups
        assert any(r["currency"] == "EUR" for r in ad["funnel"]["rejected_records"])

        # 5. 客服：脱敏订单/退货可用，无客户消息接口不虚构
        cs = module_data.customer_service_workbench({"mode": "erp", "store_id": "S01", "sku_key": "SKU-001", "start_date": "2026-12-01", "end_date": "2026-12-14"})
        assert cs["status"] == "pending_verification" and "customer_messages" in cs["meta"]["missing_fields"]
        assert "隐私买家" not in json.dumps(cs, ensure_ascii=False)
    finally:
        store.close()
        reset_registry()
        reset_gateway()


def test_http_erp_chat_flow_status_endpoints_and_static_checks(tmp_path, monkeypatch):
    monkeypatch.setenv("ERP_CREDENTIAL_PROFILE_PATH", str(tmp_path / "erp.dpapi"))
    monkeypatch.setenv("ERP_DATA_SQLITE_PATH", str(tmp_path / "srv.sqlite3"))

    # 先验证工具描述按 erp 模式授权且不含离线模拟诱导
    erp_defs = {t["function"]["name"]: t["function"]["description"] for t in tool_definitions(mode="erp", external_modes=True)}
    assert "list_replenishment_candidates" in erp_defs["agent_supply_chain"]
    assert "无需 simulation_selected" in erp_defs["agent_supply_chain"]

    # 注入合成 ERP DataService 走独立本地端口 HTTP 对话（首问→限定店仓查库存→追问单 SKU）
    store = SqliteDataStore(tmp_path / "srv.sqlite3")

    def sender(req, *, timeout, ssl_context):
        path = urllib.parse.urlsplit(req.full_url).path.replace("/lingxing-erp", "", 1)
        if path == "/api/auth-server/oauth/access-token":
            return 200, _json_bytes({"code": 0, "data": {"access_token": "tok"}})
        if path == "/api/v1/inventory":
            return 200, _json_bytes({"items": [{"sku": "SKU-001", "wid": "WH-01", "store_id": "S01", "store_name": "S01", "batch_no": "B1", "quantity": 12, "available": 9}], "total": 1, "generated_at": "2026-12-27T10:00:00+08:00"})
        if path == "/api/v1/products":
            return 200, _json_bytes({"items": [{"sku": "SKU-001", "procurement_lead_days": 10, "moq": 20, "default_carton_qty": 10, "cost": 15, "safety_days": 7}], "total": 1, "generated_at": "2026-12-27T10:00:00+08:00"})
        return 200, _json_bytes({"items": [], "total": 0, "generated_at": "2026-12-27T10:00:00+08:00"})

    prof = ErpProfile(base_url=_BASE, app_id="a", app_secret="b")
    ds = build_erp_data_service_from_profile(prof, sqlite_store=store, http_sender=sender)

    class _ErpChatLLM:
        model = "deepseek-chat"

        def __init__(self):
            self.step = 0

        def complete(self, messages, *, tools, tool_choice="auto"):
            self.step += 1
            if self.step == 1:
                return {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "agent_supply_chain", "arguments": '{"operation":"list_replenishment_candidates"}'}}]}
            if self.step == 2:
                return {"role": "assistant", "content": "已发现 S01/WH-01 的 SKU-001，请限定店仓和预算。"}
            if self.step == 3:
                return {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "agent_supply_chain", "arguments": '{"operation":"inventory_preview","store_id":"S01","warehouse_id":"WH-01"}'}}]}
            if self.step == 4:
                return {"role": "assistant", "content": "SKU-001 总量 12，可用 9，批次 B1。"}
            if self.step == 5:
                return {"role": "assistant", "content": None, "tool_calls": [{"id": "c3", "type": "function", "function": {"name": "agent_supply_chain", "arguments": '{"operation":"replenishment_preview","sku_key":"SKU-001","store_id":"S01","warehouse_id":"WH-01","budget_cny":"5000"}'}}]}
            return {"role": "assistant", "content": "已返回缺失字段待核实说明，未补默认值。"}

    chat_api.set_chat_client(_ErpChatLLM())
    srv = web_server.make_server("127.0.0.1", 0)
    register_data_service(ds)
    reset_gateway()
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request(method, path, json.dumps(body) if body is not None else None, {"Content-Type": "application/json"})
            r = conn.getresponse()
            data = json.loads(r.read().decode("utf-8"))
            conn.close()
            return r.status, data

        st1, j1 = call("POST", "/api/chat", {"mode": "erp", "message": "有哪些商品需要补货"})
        assert st1 == 200 and j1["status"] == "pending_verification" and j1["is_mock"] is False
        assert j1["tool_calls"][0]["result"]["candidates"][0]["sku_key"] == "SKU-001"

        st2, j2 = call("POST", "/api/chat", {"mode": "erp", "conversation_id": j1["conversation_id"], "message": "限定 S01 和 WH-01 查库存"})
        assert st2 == 200 and j2["tool_calls"][0]["result"]["items"][0]["available"] == 9

        st3, j3 = call("POST", "/api/chat", {"mode": "erp", "conversation_id": j1["conversation_id"], "message": "追问 SKU-001 的补货计算依据"})
        assert st3 == 200 and j3["status"] == "pending_verification"
        assert "products.unit_cost 币种不明确" in json.dumps(j3["tool_calls"][0]["result"], ensure_ascii=False)

        # 控制接口不返回任何密钥
        st_s, js = call("GET", "/api/erp/status")
        assert st_s == 200 and js["endpoint_count"] == 26 and "app_secret" not in json.dumps(js)
        st_t, jt = call("POST", "/api/erp/toggle", {"enabled": False})
        assert st_t == 200 and jt["enabled"] is False
        st_c, jc = call("POST", "/api/erp/clear", {})
        assert st_c == 200 and jc["configured"] is False

        # 前端 JS 语法校验且页面无密钥输入框
        static_root = Path(__file__).resolve().parents[2] / "src/ecommerce_agent_platform/interface/web/static"
        html = (static_root / "index.html").read_text(encoding="utf-8")
        assert "erpStatusBar" in html and "appSecret" not in html
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S | re.I)
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(scripts[0])
            p_js = Path(tf.name)
        try:
            assert subprocess.run(["node", "--check", str(p_js)], capture_output=True, text=True).returncode == 0
            assert subprocess.run(["node", "--check", str(static_root / "chat/chat.js")], capture_output=True, text=True).returncode == 0
        finally:
            p_js.unlink(missing_ok=True)
    finally:
        chat_api.reset_chat_runtime()
        store.close()
        srv.shutdown()
        srv.server_close()
        bootstrap.reset_bootstrap()
        reset_registry()
        reset_gateway()


def test_windows_dpapi_restart_config_reuse_across_subprocesses(tmp_path):
    """验证本机 DPAPI 保存的合成配置在独立新进程重启后自动复用且不泄露凭据。"""
    if sys.platform != "win32":
        pytest.skip("仅 Windows 支持真实 DPAPI")
    profile_file = tmp_path / "restart_profile.dpapi"
    sqlite_file = tmp_path / "restart_cache.sqlite3"
    synth_id = "SYNTH-RESTART-ID-04B3"
    synth_secret = "SYNTH-RESTART-SECRET-04B3"
    prof = ErpProfile(
        base_url=_BASE,
        app_id=synth_id,
        app_secret=synth_secret,
        tenant_id="tenant-restart",
        cache_ttl_seconds=180,
        enabled=True,
    )
    save_erp_profile(prof, path=profile_file)
    assert synth_id.encode("utf-8") not in profile_file.read_bytes()
    assert synth_secret.encode("utf-8") not in profile_file.read_bytes()

    import os
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
    env["ERP_CREDENTIAL_PROFILE_PATH"] = str(profile_file)
    env["ERP_DATA_SQLITE_PATH"] = str(sqlite_file)
    env["DEEPSEEK_API_KEY"] = "synth-deepseek-kept-separate"
    for k in ("ERP_BASE_URL", "ERP_APP_ID", "ERP_APP_SECRET", "ERP_CA_BUNDLE"):
        env.pop(k, None)

    code = (
        "import json, os; "
        "from ecommerce_agent_platform.interface.web import bootstrap; "
        "bootstrap.bootstrap_runtime(force=True); "
        "st = bootstrap.erp_bootstrap_status(); "
        "print(json.dumps({'status': st, 'deepseek_kept': os.environ.get('DEEPSEEK_API_KEY') == 'synth-deepseek-kept-separate'}, ensure_ascii=False))"
    )
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    combined = proc.stdout + proc.stderr
    assert synth_id not in combined and synth_secret not in combined and "synth-deepseek-kept-separate" not in combined
    parsed = json.loads(proc.stdout.strip())
    assert parsed["deepseek_kept"] is True
    st = parsed["status"]
    assert st["configured"] is True and st["enabled"] is True
    assert st["tenant_id"] == "tenant-restart"
    assert st["account_id"] == prof.account_scope_id
    assert st["storage_backend"] == "windows_dpapi"


def test_env_direct_scope_isolation_and_unconfirmed_legacy_cache_guard(tmp_path, monkeypatch):
    """04-B-3-1：统一 DPAPI/env/直连客户端作用域隔离；禁读旧无归属 ERP 缓存；覆盖重启/不同地址/不同租户/停用/清除/强刷。"""
    import socket
    from unittest.mock import patch

    from ecommerce_agent_platform.infrastructure.database.contracts import make_envelope
    from ecommerce_agent_platform.infrastructure.erp.credential_store import compute_account_scope_id

    db_path = tmp_path / "env_scope.sqlite3"
    # 预先写入旧无归属 ERP 缓存（dataset_cache 与 sync_snapshots default/default）
    seed_store = SqliteDataStore(db_path)
    legacy_env = make_envelope(
        status="ok",
        mode="erp",
        source="erp:/api/v1/inventory",
        data=[{"sku": "LEGACY-LEAK", "sku_key": "LEGACY-LEAK", "store_id": "1", "warehouse_id": "2", "quantity": 99}],
    )
    seed_store.put_cached("inventory", {"limit": 5}, legacy_env)
    seed_store.upsert_snapshot(
        tenant_id="default",
        account_id="default",
        dataset="inventory",
        filters={"limit": 5},
        envelope=legacy_env,
        ttl_seconds=300,
    )
    seed_store.close()

    monkeypatch.setenv("ERP_DATA_SQLITE_PATH", str(db_path))
    monkeypatch.setenv("ERP_BASE_URL", "https://erp-one.example.invalid/lingxing-erp")
    monkeypatch.setenv("ERP_APP_SECRET", "synth-secret-only")
    monkeypatch.setenv("ERP_TENANT_ID", "t-main")
    monkeypatch.delenv("ERP_CA_BUNDLE", raising=False)
    monkeypatch.delenv("ERP_CREDENTIAL_PROFILE_PATH", raising=False)

    try:
        with patch.object(bootstrap, "load_erp_profile", return_value=None):
            # 1. A 首次拉取 -> A 重启命中自己有效缓存 -> B 不串读 A 缓存（均走 DataService 与 DataGateway）
            for label, app_id, expected_calls in [("A", "test-A", ["A"]), ("A", "test-A", []), ("B", "test-B", ["B"])]:
                monkeypatch.setenv("ERP_APP_ID", app_id)
                svc = bootstrap.bootstrap_runtime(force=True)
                expected_scope = compute_account_scope_id("t-main", "https://erp-one.example.invalid/lingxing-erp", app_id)
                assert svc.account_id == expected_scope
                assert bootstrap.erp_bootstrap_status()["account_id"] == expected_scope
                calls: list[str] = []

                def fake_read(ds, flt, _label=label, _calls=calls):
                    _calls.append(_label)
                    return make_envelope(
                        status="ok",
                        mode="erp",
                        source="erp:/api/v1/inventory",
                        data=[{"sku": f"item-{_label}", "sku_key": f"item-{_label}", "store_id": "1", "warehouse_id": "2", "quantity": 10}],
                    )

                with patch.object(bootstrap._ERP_CLIENT, "read_dataset", side_effect=fake_read):
                    res = svc.read("inventory", {"limit": 5, "offset": 0}, mode="erp", use_cache=True)
                    gw_res = get_gateway().read("inventory", {"limit": 5, "offset": 0}, mode="erp")
                assert calls == expected_calls
                assert res["data"][0]["sku_key"] == f"item-{label}"
                assert gw_res["data"][0]["sku_key"] == f"item-{label}"
                bootstrap._SQLITE.close()

            # 2. 同 app_id 不同服务地址 -> 不同作用域，不串读
            monkeypatch.setenv("ERP_APP_ID", "test-A")
            monkeypatch.setenv("ERP_BASE_URL", "https://erp-two.example.invalid/lingxing-erp")
            svc_url2 = bootstrap.bootstrap_runtime(force=True)
            assert svc_url2.account_id != compute_account_scope_id("t-main", "https://erp-one.example.invalid/lingxing-erp", "test-A")
            assert svc_url2.read("inventory", {"limit": 5, "offset": 0}, mode="erp", cache_only=True)["reason_code"] == "cache_miss"
            bootstrap._SQLITE.close()

            # 3. 同 app_id 同服务地址不同租户 -> 不同作用域，不串读
            monkeypatch.setenv("ERP_BASE_URL", "https://erp-one.example.invalid/lingxing-erp")
            monkeypatch.setenv("ERP_TENANT_ID", "t-other")
            svc_t2 = bootstrap.bootstrap_runtime(force=True)
            assert svc_t2.account_id != compute_account_scope_id("t-main", "https://erp-one.example.invalid/lingxing-erp", "test-A")
            assert svc_t2.read("inventory", {"limit": 5, "offset": 0}, mode="erp", cache_only=True)["reason_code"] == "cache_miss"
            bootstrap._SQLITE.close()

            # 4. 强制刷新遇失败标记 stale 且不覆盖原有效数据；停用不发请求不回退 mock
            monkeypatch.setenv("ERP_TENANT_ID", "t-main")
            svc_a = bootstrap.bootstrap_runtime(force=True)
            with patch.object(bootstrap._ERP_CLIENT, "read_dataset", return_value=make_envelope(status="error", mode="erp", source="erp:/api/v1/inventory", data=[], reason_code="erp_network_error", message="down")):
                fr = svc_a.read("inventory", {"limit": 5, "offset": 0}, mode="erp", use_cache=True, force_refresh=True)
            assert fr["status"] == "error"
            snap_a = bootstrap._SQLITE.get_snapshot(tenant_id="t-main", account_id=svc_a.account_id or "", dataset="inventory", mode="erp", filters={"limit": 5, "offset": 0})
            assert snap_a is not None and snap_a["meta"]["sync_state"] == "stale" and snap_a["data"][0]["sku_key"] == "item-A"

            svc_a.set_erp_enabled(False)
            dis = svc_a.read("inventory", {"limit": 5, "offset": 0}, mode="erp", use_cache=True)
            assert dis["status"] == "error" and dis["reason_code"] == "erp_disabled" and dis["meta"]["is_mock"] is False
            bootstrap._SQLITE.close()

            # 5. 凭据缺失 / 清除后不可读取任何旧缓存或他号缓存
            monkeypatch.delenv("ERP_APP_ID", raising=False)
            monkeypatch.delenv("ERP_APP_SECRET", raising=False)
            svc_miss = bootstrap.bootstrap_runtime(force=True)
            assert svc_miss.account_id is None and svc_miss.sync_status_summary() == []
            assert svc_miss.read("inventory", {"limit": 5}, mode="erp", cache_only=True)["reason_code"] == "cache_miss"
            assert svc_miss.read("inventory", {"limit": 5}, mode="erp")["reason_code"] == "erp_client_unconfigured"
            bootstrap._SQLITE.close()

        # 6. 直连客户端（auth_config 自动派生；仅 access_token 视为未确认身份不读不写共享 ERP 缓存）
        st = SqliteDataStore(db_path)
        try:
            c_dir_a = ErpReadOnlyClient(auth_config=ErpAuthConfig(base_url="https://erp-dir.example.invalid/lingxing-erp", app_id="dir-A", app_secret="sec"))
            c_dir_b = ErpReadOnlyClient(auth_config=ErpAuthConfig(base_url="https://erp-dir.example.invalid/lingxing-erp", app_id="dir-B", app_secret="sec"))
            assert c_dir_a.account_id != c_dir_b.account_id
            ds_dir_a = DataService(erp_client=c_dir_a, sqlite_store=st)
            ds_dir_b = DataService(erp_client=c_dir_b, sqlite_store=st)
            assert ds_dir_a.account_id == c_dir_a.account_id
            assert ds_dir_b.account_id == c_dir_b.account_id
            with patch.object(c_dir_a, "read_dataset", return_value=make_envelope(status="ok", mode="erp", source="erp:/api/v1/inventory", data=[{"sku_key": "DIR-A"}])):
                assert ds_dir_a.read("inventory", {"limit": 5}, mode="erp", use_cache=True)["data"][0]["sku_key"] == "DIR-A"
            assert ds_dir_b.read("inventory", {"limit": 5}, mode="erp", cache_only=True)["reason_code"] == "cache_miss"

            c_tok = ErpReadOnlyClient(base_url="https://erp-dir.example.invalid/lingxing-erp", access_token="synth-tok-only")
            assert c_tok.account_id is None and c_tok.has_confirmed_account_scope is False
            ds_tok = DataService(erp_client=c_tok, sqlite_store=st)
            assert ds_tok.has_confirmed_erp_scope is False
            assert ds_tok.sync_status_summary() == []
            assert ds_tok.read("inventory", {"limit": 5}, mode="erp", cache_only=True)["reason_code"] == "cache_miss"
            with patch.object(c_tok, "read_dataset", return_value=make_envelope(status="ok", mode="erp", source="erp:/api/v1/inventory", data=[{"sku_key": "TOK-LIVE"}])):
                tok_res = ds_tok.read("inventory", {"limit": 5}, mode="erp", use_cache=True)
            assert tok_res["data"][0]["sku_key"] == "TOK-LIVE"
            # 未确认身份不得再次命中缓存或写入默认归属快照
            assert ds_tok.read("inventory", {"limit": 5}, mode="erp", cache_only=True)["reason_code"] == "cache_miss"
        finally:
            st.close()

        # 7. 清除凭据后禁止继续读原账号快照
        prof_file = tmp_path / "clear_me.dpapi"
        monkeypatch.setenv("ERP_CREDENTIAL_PROFILE_PATH", str(prof_file))
        monkeypatch.delenv("ERP_APP_ID", raising=False)
        monkeypatch.delenv("ERP_APP_SECRET", raising=False)
        prof_c = ErpProfile(base_url="https://erp-clear.example.invalid/lingxing-erp", app_id="clear-id", app_secret="clear-sec", tenant_id="t-clr")
        save_erp_profile(prof_c, path=prof_file)
        svc_clr = bootstrap.bootstrap_runtime(force=True)
        with patch.object(bootstrap._ERP_CLIENT, "read_dataset", return_value=make_envelope(status="ok", mode="erp", source="erp:/api/v1/inventory", data=[{"sku_key": "CLR-ITEM"}])):
            assert svc_clr.read("inventory", {"limit": 5}, mode="erp", use_cache=True)["status"] == "ok"
        bootstrap._SQLITE.close()
        cleared = bootstrap.clear_erp_credentials()
        assert cleared["configured"] is False and cleared["account_id"] is None and cleared["credentials_cleared"] is True
        assert bootstrap.current_data_service().read("inventory", {"limit": 5}, mode="erp", cache_only=True)["reason_code"] == "cache_miss"
        bootstrap._SQLITE.close()

        # 8. Windows PowerShell 5.1 启动器 UTF-8 BOM 解析、默认端口 8519、端口冲突拦截与既有 DeepSeek 加密文件检测（全合成路径）
        if sys.platform == "win32":
            launcher = Path(__file__).resolve().parents[2] / "scripts" / "erp_auto_launcher.ps1"
            assert launcher.read_bytes().startswith(b"\xef\xbb\xbf")
            nonexist_prof = tmp_path / "no_erp.dpapi"
            synth_ds = tmp_path / "synth_deepseek.dpapi"
            fake_ds_key = "sk-synth-only-04b31-do-not-print"
            enc_proc = subprocess.run(
                [
                    "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                    f"$s = ConvertTo-SecureString '{fake_ds_key}' -AsPlainText -Force; "
                    f"$s | ConvertFrom-SecureString | Set-Content -LiteralPath '{synth_ds}' -Encoding ascii -NoNewline",
                ],
                capture_output=True, text=True, check=True, timeout=15,
            )
            assert enc_proc.returncode == 0
            st_proc = subprocess.run(
                [
                    "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(launcher), "-Action", "status",
                    "-ProfilePath", str(nonexist_prof), "-DeepSeekKeyPath", str(synth_ds),
                ],
                capture_output=True, text=True, encoding="utf-8", check=True, timeout=20,
            )
            assert fake_ds_key not in (st_proc.stdout + st_proc.stderr)
            st_json = json.loads(st_proc.stdout.strip())
            assert st_json["configured"] is False
            assert st_json["default_port"] == 8519
            assert st_json["deepseek_key_source"] == "dpapi_file"
            assert st_json["deepseek_key_available"] is True

            # 占用一个临时空闲端口验证冲突提示，绝不终止现有服务
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            busy_port = sock.getsockname()[1]
            try:
                cf_proc = subprocess.run(
                    [
                        "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(launcher), "-Action", "start", "-Port", str(busy_port),
                        "-ProfilePath", str(nonexist_prof), "-DeepSeekKeyPath", str(synth_ds),
                    ],
                    capture_output=True, text=True, encoding="utf-8", timeout=20,
                )
                assert cf_proc.returncode != 0
                assert "已被占用" in (cf_proc.stdout + cf_proc.stderr)
                assert fake_ds_key not in (cf_proc.stdout + cf_proc.stderr)
            finally:
                sock.close()
    finally:
        if bootstrap._SQLITE is not None:
            try:
                bootstrap._SQLITE.close()
            except Exception:
                pass
        bootstrap.reset_bootstrap()
        reset_registry()
        reset_gateway()
