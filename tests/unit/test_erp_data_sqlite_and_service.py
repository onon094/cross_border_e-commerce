"""三期 erp_data 契约信封、SQLite 存储及 DataService 单元测试。"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from ecommerce_agent_platform.infrastructure.database.contracts import (
    compute_filter_hash,
    make_envelope,
    normalize_filters,
    validate_envelope,
)
from ecommerce_agent_platform.infrastructure.database.service import (
    ERP_CLIENT_UNCONFIGURED_CODE,
    DataService,
    build_erp_data_service_from_env,
)
from ecommerce_agent_platform.infrastructure.database.sqlite_store import SqliteDataStore
from ecommerce_agent_platform.infrastructure.erp.readonly_client import (
    ErpReadOnlyClient,
    ErpReadOnlyNetworkError,
)


def test_contracts_forbid_float_and_naive_ts_and_preserve_identifiers() -> None:
    flt = normalize_filters({"store_id": "001", "sku_key": "00AbC", "warehouse_id": "00WH"})
    assert flt == {"store_id": "001", "sku_key": "00AbC", "warehouse_id": "00WH"}
    assert compute_filter_hash({"store_id": "001"}) != compute_filter_hash({"store_id": "1"})

    with pytest.raises(ValueError, match="float"):
        make_envelope(
            status="ok",
            data=[{"unit_price": 12.34}],
            mode="erp",
            source="erp:/api/v1/products",
        )

    with pytest.raises(ValueError, match="时区"):
        make_envelope(
            status="ok",
            data=[],
            mode="erp",
            source="erp:/api/v1/products",
            updated_at="2026-09-30T10:00:00",
        )

    env = make_envelope(
        status="ok",
        data=[{"unit_price": Decimal("19.95")}],
        mode="erp",
        source="erp:/api/v1/products",
        updated_at="2026-09-30T10:00:00+08:00",
    )
    assert env["data"][0]["unit_price"] == "19.95"
    assert env["meta"]["is_mock"] is False
    validate_envelope(env, expected_mode="erp")

    with pytest.raises(ValueError, match="禁止混用模式"):
        validate_envelope(env, expected_mode="mock")


def test_sqlite_store_isolation_preserves_source_updated_at_and_dedups_imports(tmp_path: Path) -> None:
    db_file = tmp_path / "erp_data_test.sqlite3"
    store = SqliteDataStore(db_file)
    try:
        erp_env = make_envelope(
            status="ok",
            data=[{"sku": "SKU-001", "cost": Decimal("20.00")}],
            mode="erp",
            source="erp:/api/v1/products",
            updated_at="2026-09-01T08:00:00+08:00",
        )
        mock_env = make_envelope(
            status="ok",
            data=[{"sku": "SKU-001", "cost": Decimal("99.99")}],
            mode="mock",
            source="mock:products",
            updated_at="2026-12-01T08:00:00+08:00",
        )
        store.put_cached("products", {"sku_key": "SKU-001"}, erp_env)
        store.put_cached("products", {"sku_key": "SKU-001"}, mock_env)

        created1, id1 = store.record_import(
            dataset="sales_orders",
            file_name="orders_sep.csv",
            file_sha256="ABCDEF0123",
            row_count=120,
            source_updated_at="2026-09-30T23:59:59+08:00",
        )
        created2, id2 = store.record_import(
            dataset="sales_orders",
            file_name="orders_sep_copy.csv",
            file_sha256="abcdef0123",
            row_count=120,
        )
        assert created1 is True
        assert created2 is False
        assert id2 == id1
        assert len(store.list_imports("sales_orders")) == 1

        audit_id = store.append_audit(
            actor="tester",
            action="manual_check",
            status="ok",
            dataset="products",
            mode="erp",
            source="erp:/api/v1/products",
            completeness="complete",
            is_mock=False,
        )
        assert audit_id >= 1
    finally:
        store.close()

    # 重新打开数据库验证持久化、模式隔离及 source_updated_at 不被 cached_at 替换
    reopened = SqliteDataStore(db_file)
    try:
        cached_erp = reopened.get_cached("products", "erp", {"sku_key": "SKU-001"})
        cached_mock = reopened.get_cached("products", "mock", {"sku_key": "SKU-001"})
        cached_online = reopened.get_cached("products", "online", {"sku_key": "SKU-001"})
        cached_other_flt = reopened.get_cached("products", "erp", {"sku_key": "SKU-002"})

        assert cached_erp is not None
        assert cached_erp["data"][0]["cost"] == "20.00"
        assert cached_erp["meta"]["is_mock"] is False
        assert cached_erp["meta"]["from_cache"] is True
        assert cached_erp["meta"]["updated_at"] == "2026-09-01T08:00:00+08:00"
        assert cached_erp["meta"]["cached_at"] != cached_erp["meta"]["updated_at"]

        assert cached_mock is not None
        assert cached_mock["data"][0]["cost"] == "99.99"
        assert cached_mock["meta"]["is_mock"] is True

        assert cached_online is None
        assert cached_other_flt is None
        assert len(reopened.list_audit(dataset="products", mode="erp")) == 1
        assert not hasattr(reopened, "delete_audit")
        assert not hasattr(reopened, "update_audit")
    finally:
        reopened.close()


def test_data_service_never_falls_back_to_mock_and_supports_swe_adapters(tmp_path: Path) -> None:
    store = SqliteDataStore(tmp_path / "svc.sqlite3")
    try:
        def failing_sender(req: Any, *, timeout: float, ssl_context: Any) -> tuple[int, bytes]:
            raise ErpReadOnlyNetworkError("TLS 证书验证失败")

        erp_client = ErpReadOnlyClient(
            base_url="https://erp.example.invalid/lingxing-erp",
            access_token="fake-token",
            http_sender=failing_sender,
        )
        svc = DataService(erp_client=erp_client, sqlite_store=store)
        svc.register_mode_handler(
            "mock",
            lambda ds, flt: make_envelope(
                status="ok",
                data=[{"sku": "MOCK-ONLY"}],
                mode="mock",
                source=f"mock:{ds}",
            ),
        )
        # SWE 模块可通过 register_adapter 注册财务/广告/退货接口
        svc.register_adapter(
            "exchange_rates",
            "online",
            lambda ds, flt: make_envelope(
                status="ok",
                data=[{"pair": "USD/CNY", "rate": "7.1200"}],
                mode="online",
                source="online:fx",
                updated_at="2026-12-26T00:00:00+00:00",
            ),
        )

        # ERP 失败时严禁回退 mock
        erp_res = svc.read("products", {"sku_key": "DEMO-01"}, mode="erp", use_cache=True)
        assert erp_res["status"] == "error"
        assert erp_res["meta"]["mode"] == "erp"
        assert erp_res["meta"]["is_mock"] is False
        assert erp_res["reason_code"] == "erp_network_error"

        # 未注册 import 处理器时严禁回退 mock
        imp_res = svc.read("sales_orders", {"sku_key": "DEMO-01"}, mode="import")
        assert imp_res["status"] == "error"
        assert imp_res["meta"]["is_mock"] is False
        assert imp_res["reason_code"] == "import_adapter_missing"

        # 显式 mock 模式正常工作并标记 is_mock=True
        mock_res = svc.read("products", {"sku_key": "DEMO-01"}, mode="mock", use_cache=True)
        assert mock_res["status"] == "ok"
        assert mock_res["meta"]["is_mock"] is True

        # cache_only 下 erp 不能误命中 mock 缓存
        erp_cache_only = svc.read("products", {"sku_key": "DEMO-01"}, mode="erp", cache_only=True)
        assert erp_cache_only["status"] == "error"
        assert erp_cache_only["reason_code"] == "cache_miss"
        assert erp_cache_only["meta"]["is_mock"] is False

        # SWE 适配器正常返回且写入 SQLite 缓存与审计
        fx_res = svc.read("exchange_rates", {"pair": "USD/CNY"}, mode="online", use_cache=True)
        assert fx_res["status"] == "ok"
        assert fx_res["data"][0]["rate"] == "7.1200"
        fx_cached = svc.read("exchange_rates", {"pair": "USD/CNY"}, mode="online", cache_only=True)
        assert fx_cached["meta"]["from_cache"] is True
        assert fx_cached["meta"]["updated_at"] == "2026-12-26T00:00:00+00:00"

        # 适配器伪造错误 mode 必须被拦截
        svc.register_adapter(
            "ad_report",
            "online",
            lambda ds, flt: make_envelope(
                status="ok",
                data=[],
                mode="mock",  # 越权冒充 mock
                source="mock:ad_report",
            ),
        )
        bad_mode_res = svc.read("ad_report", {}, mode="online")
        assert bad_mode_res["status"] == "error"
        assert bad_mode_res["reason_code"] == "adapter_error"

        assert len(store.list_audit()) >= 6
    finally:
        store.close()


def test_unconfigured_data_service_returns_unified_error_code(tmp_path: Path) -> None:
    svc = DataService()
    res = svc.read("sales_report", {"limit": 10, "offset": 0}, mode="erp")
    assert res["status"] == "error"
    assert res["reason_code"] == ERP_CLIENT_UNCONFIGURED_CODE == "erp_client_unconfigured"
    assert res["meta"]["mode"] == "erp"
    assert res["meta"]["is_mock"] is False
    assert res["data"] == []

    # 仅设置部分凭据 + SQLite 路径时，不装配 ERP 客户端且不回退 mock
    db_file = tmp_path / "env_cache.sqlite3"
    partial_svc = build_erp_data_service_from_env(
        {
            "ERP_BASE_URL": "https://erp.example.invalid/lingxing-erp",
            "ERP_DATA_SQLITE_PATH": str(db_file),
        }
    )
    try:
        partial_res = partial_svc.read("products", {"sku_key": "DEMO-01"}, mode="erp")
        assert partial_res["status"] == "error"
        assert partial_res["reason_code"] == "erp_client_unconfigured"
        assert partial_res["meta"]["is_mock"] is False
    finally:
        if partial_svc._sqlite_store is not None:
            partial_svc._sqlite_store.close()

    # 完整环境变量（使用虚假占位值，不发送网络请求）可装配 ErpReadOnlyClient
    configured_svc = build_erp_data_service_from_env(
        {
            "ERP_BASE_URL": "https://erp.example.invalid/lingxing-erp",
            "ERP_APP_ID": "fake-id",
            "ERP_APP_SECRET": "fake-secret",
        }
    )
    assert configured_svc._erp_client is not None
    assert configured_svc._erp_client.base_url == "https://erp.example.invalid/lingxing-erp"
