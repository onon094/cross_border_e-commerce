"""统一数据层服务入口 DataService（三期跨模块契约）。

导入路径：
    from ecommerce_agent_platform.infrastructure.database.service import DataService

核心约束：
1. read(dataset, filters, mode) 严格按用户指定 mode 派发（erp / online / import / mock）；
2. erp、online 或 import 失败时明确返回 status="error"（is_mock=False），绝不自动切换 mock；
3. 不同 mode 数据绝不混存或混算；SQLite 缓存以 (dataset, mode, filter_hash) 严格隔离；
4. SWE 财务/广告/退货及导入适配器通过 register_adapter() 或构造参数 adapters 注册接入。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import os
from typing import Any

from ecommerce_agent_platform.infrastructure.database.contracts import (
    filter_error_detail_code,
    make_envelope,
    normalize_dataset_name,
    normalize_filters,
    validate_envelope,
    validate_mode,
)
from ecommerce_agent_platform.infrastructure.database.sqlite_store import SqliteDataStore
from ecommerce_agent_platform.infrastructure.erp.auth_client import ErpAuthConfig
from ecommerce_agent_platform.infrastructure.erp.readonly_client import (
    ErpReadOnlyClient,
    ErpReadOnlyError,
)

# 与 SWE DataGateway / test_module_data_adapters 对齐的对外标准错误码
ERP_CLIENT_UNCONFIGURED_CODE = "erp_client_unconfigured"

DatasetAdapter = Callable[[str, dict[str, Any]], dict[str, Any]]


class DataService:
    """统一多模式数据读取与 SQLite 缓存/审计门面。"""

    def __init__(
        self,
        *,
        erp_client: ErpReadOnlyClient | None = None,
        sqlite_store: SqliteDataStore | None = None,
        adapters: Mapping[tuple[str, str], DatasetAdapter] | None = None,
        mode_handlers: Mapping[str, DatasetAdapter] | None = None,
    ) -> None:
        self._erp_client = erp_client
        self._sqlite_store = sqlite_store
        self._adapters: dict[tuple[str, str], DatasetAdapter] = {}
        self._mode_handlers: dict[str, DatasetAdapter] = {}

        if adapters:
            for (ds, mode), handler in adapters.items():
                self.register_adapter(ds, mode, handler)
        if mode_handlers:
            for mode, handler in mode_handlers.items():
                self.register_mode_handler(mode, handler)

    def register_adapter(self, dataset: str, mode: str, handler: DatasetAdapter) -> None:
        """注册指定 (dataset, mode) 的读取适配器（供 SWE 财务/广告/退货/导入模块接入）。"""
        if not callable(handler):
            raise TypeError("adapter handler 必须可调用")
        self._adapters[(normalize_dataset_name(dataset), validate_mode(mode))] = handler

    def register_mode_handler(self, mode: str, handler: DatasetAdapter) -> None:
        """注册指定 mode 的通用兜底读取处理器（如 online / import / mock）。"""
        if not callable(handler):
            raise TypeError("mode handler 必须可调用")
        self._mode_handlers[validate_mode(mode)] = handler

    def read(
        self,
        dataset: str,
        filters: Mapping[str, Any] | None = None,
        mode: str = "erp",
        *,
        use_cache: bool = False,
        cache_only: bool = False,
    ) -> dict[str, Any]:
        """按统一信封读取指定 dataset 与 mode 的数据（绝不自动降级到 mock）。"""
        norm_ds = normalize_dataset_name(dataset)
        valid_mode = validate_mode(mode)
        norm_filters = normalize_filters(filters)

        if cache_only:
            if self._sqlite_store is None:
                return self._error_and_audit(
                    dataset=norm_ds,
                    mode=valid_mode,
                    source=f"{valid_mode}:sqlite_cache",
                    reason_code="cache_unavailable",
                    message="未配置 SQLite 缓存存储，无法读取缓存",
                )
            cached = self._sqlite_store.get_cached(norm_ds, valid_mode, norm_filters)
            if cached is None:
                return self._error_and_audit(
                    dataset=norm_ds,
                    mode=valid_mode,
                    source=f"{valid_mode}:sqlite_cache",
                    reason_code="cache_miss",
                    message=f"未命中模式 {valid_mode!r} 下 {norm_ds!r} 的本地缓存（禁止跨模式回退）",
                )
            self._audit_read(norm_ds, valid_mode, cached, action="read_cache")
            return cached

        # 1. 优先命中 SWE 或外部模块显式注册的 (dataset, mode) 适配器
        adapter = self._adapters.get((norm_ds, valid_mode))
        if adapter is not None:
            return self._invoke_and_finalize(
                adapter,
                dataset=norm_ds,
                mode=valid_mode,
                filters=norm_filters,
                source_hint=f"{valid_mode}:adapter:{norm_ds}",
                use_cache=use_cache,
            )

        # 2. ERP 模式默认委托通用只读客户端
        if valid_mode == "erp":
            if self._erp_client is None:
                return self._error_and_audit(
                    dataset=norm_ds,
                    mode="erp",
                    source=f"erp:{norm_ds}",
                    reason_code=ERP_CLIENT_UNCONFIGURED_CODE,
                    message="教学 ERP 客户端未配置（不会自动切换 mock，请检查环境变量与证书）",
                )
            return self._invoke_and_finalize(
                lambda ds, flt: self._erp_client.read_dataset(ds, flt),  # type: ignore[union-attr]
                dataset=norm_ds,
                mode="erp",
                filters=norm_filters,
                source_hint=f"erp:{norm_ds}",
                use_cache=use_cache,
            )

        # 3. 其他模式委托注册的 mode_handler；缺失时显式报错，禁止自动切换 mock
        handler = self._mode_handlers.get(valid_mode)
        if handler is None:
            return self._error_and_audit(
                dataset=norm_ds,
                mode=valid_mode,
                source=f"{valid_mode}:{norm_ds}",
                reason_code=f"{valid_mode}_adapter_missing",
                message=f"未注册 {valid_mode!r} 模式的数据读取器（禁止自动切换 mock）",
            )
        return self._invoke_and_finalize(
            handler,
            dataset=norm_ds,
            mode=valid_mode,
            filters=norm_filters,
            source_hint=f"{valid_mode}:{norm_ds}",
            use_cache=use_cache,
        )

    def _invoke_and_finalize(
        self,
        fn: DatasetAdapter,
        *,
        dataset: str,
        mode: str,
        filters: dict[str, Any],
        source_hint: str,
        use_cache: bool,
    ) -> dict[str, Any]:
        try:
            raw_envelope = fn(dataset, filters)
            envelope = validate_envelope(raw_envelope, expected_mode=mode)
        except ErpReadOnlyError as exc:
            detail_code = filter_error_detail_code(getattr(exc, "error_detail_code", None))
            return self._error_and_audit(
                dataset=dataset,
                mode=mode,
                source=source_hint,
                reason_code=exc.reason_code,
                error_detail_code=detail_code,
                message=str(exc),
            )
        except Exception as exc:
            return self._error_and_audit(
                dataset=dataset,
                mode=mode,
                source=source_hint,
                reason_code="adapter_error",
                message=f"数据读取失败：{type(exc).__name__}：{exc}",
            )

        if use_cache and self._sqlite_store is not None and envelope["status"] in ("ok", "pending_verification"):
            self._sqlite_store.put_cached(dataset, filters, envelope)
        self._audit_read(dataset, mode, envelope, action="read")
        return envelope

    def _error_and_audit(
        self,
        *,
        dataset: str,
        mode: str,
        source: str,
        reason_code: str,
        message: str,
        error_detail_code: str | None = None,
    ) -> dict[str, Any]:
        safe_detail = filter_error_detail_code(error_detail_code)
        env = make_envelope(
            status="error",
            data=[],
            mode=mode,
            source=source,
            updated_at=None,
            completeness="missing",
            reason_code=reason_code,
            error_detail_code=safe_detail,
            message=message,
        )
        self._audit_read(dataset, mode, env, action="read_error")
        return env

    def _audit_read(
        self,
        dataset: str,
        mode: str,
        envelope: Mapping[str, Any],
        *,
        action: str,
    ) -> None:
        if self._sqlite_store is None:
            return
        meta = envelope["meta"]
        detail: dict[str, Any] = {
            "updated_at": meta["updated_at"],
            "from_cache": meta.get("from_cache", False),
        }
        safe_detail = filter_error_detail_code(
            envelope.get("error_detail_code") or meta.get("error_detail_code")
        )
        if safe_detail is not None:
            detail["error_detail_code"] = safe_detail
        self._sqlite_store.append_audit(
            actor="data_service",
            action=action,
            status=envelope["status"],
            dataset=dataset,
            mode=mode,
            source=meta["source"],
            completeness=meta["completeness"],
            is_mock=meta["is_mock"],
            reason_code=envelope["reason_code"],
            detail=detail,
        )


def build_erp_data_service_from_env(
    environ: Mapping[str, str] | None = None,
) -> DataService:
    """按环境变量装配 DataService（仅读配置，导入或未配置时不联网、不回退 mock）。

    环境变量：
    - ERP_BASE_URL / ERP_APP_ID / ERP_APP_SECRET：三项齐全才装配 ErpReadOnlyClient；
      任一缺失时返回 erp_client=None 的 DataService，erp 模式调用返回 erp_client_unconfigured。
    - ERP_CA_BUNDLE（可选）：可信 CA/服务端证书路径（HTTPS 校验始终保持开启）。
    - ERP_DATA_SQLITE_PATH（可选）：本地 SQLite 缓存与审计库路径。
    """
    env = os.environ if environ is None else environ
    sqlite_path = env.get("ERP_DATA_SQLITE_PATH", "").strip()
    sqlite_store = SqliteDataStore(sqlite_path) if sqlite_path else None

    base_url = env.get("ERP_BASE_URL", "").strip()
    app_id = env.get("ERP_APP_ID", "").strip()
    app_secret = env.get("ERP_APP_SECRET", "").strip()
    ca_bundle = env.get("ERP_CA_BUNDLE", "").strip() or None

    if not (base_url and app_id and app_secret):
        return DataService(erp_client=None, sqlite_store=sqlite_store)

    auth_config = ErpAuthConfig(
        base_url=base_url,
        app_id=app_id,
        app_secret=app_secret,
        ca_bundle=ca_bundle,
    )
    erp_client = ErpReadOnlyClient(auth_config=auth_config)
    return DataService(erp_client=erp_client, sqlite_store=sqlite_store)
