"""集成启动装配：注入 DataService、SQLite 与可选教学 ERP 只读客户端。

密钥只从环境变量读取，不写入代码、日志或前端。未配置 ERP 时仍注册
DataService（无客户端），erp 模式明确失败，绝不自动切换 mock。
HTTPS 证书与主机名校验保持开启。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.infrastructure.database.service import DataService
from ecommerce_agent_platform.infrastructure.database.sqlite_store import SqliteDataStore
from ecommerce_agent_platform.infrastructure.erp.auth_client import load_erp_auth_config
from ecommerce_agent_platform.infrastructure.erp.readonly_client import ErpReadOnlyClient
from ecommerce_agent_platform.infrastructure.imports.service import get_import_service
from ecommerce_agent_platform.interface.web.adapters.gateway import reset_gateway
from ecommerce_agent_platform.interface.web.adapters.registry import (
    get_data_service,
    register_data_service,
)

_BOOTSTRAPPED = False
_DATA_SERVICE: DataService | None = None
_SQLITE: SqliteDataStore | None = None
_ERP_CLIENT: ErpReadOnlyClient | None = None


def _sqlite_path() -> Path:
    raw = (os.environ.get("ERP_DATA_SQLITE_PATH") or "").strip()
    if raw:
        return Path(raw)
    return Path(tempfile.gettempdir()) / "ecommerce_agent_erp_data" / "local_cache.sqlite3"


def _try_erp_client() -> ErpReadOnlyClient | None:
    """仅在三项必要环境变量齐全时构造只读客户端；失败时返回 None，不关闭证书校验。"""
    if not (
        (os.environ.get("ERP_BASE_URL") or "").strip()
        and (os.environ.get("ERP_APP_ID") or "").strip()
        and (os.environ.get("ERP_APP_SECRET") or "").strip()
    ):
        return None
    try:
        config = load_erp_auth_config()
        return ErpReadOnlyClient(auth_config=config)
    except Exception:
        return None


def _import_handler(dataset: str, filters: dict[str, Any]) -> dict[str, Any]:
    return get_import_service().read_dataset(dataset, filters)


def bootstrap_runtime(*, force: bool = False) -> DataService:
    """装配并注册统一数据层。可重复调用；force=True 时重建。"""
    global _BOOTSTRAPPED, _DATA_SERVICE, _SQLITE, _ERP_CLIENT
    if _BOOTSTRAPPED and not force and get_data_service() is not None:
        return get_data_service()

    sqlite_store = SqliteDataStore(_sqlite_path())
    erp_client = _try_erp_client()
    service = DataService(erp_client=erp_client, sqlite_store=sqlite_store)
    service.register_mode_handler("import", _import_handler)
    register_data_service(service)
    reset_gateway()
    _DATA_SERVICE = service
    _SQLITE = sqlite_store
    _ERP_CLIENT = erp_client
    _BOOTSTRAPPED = True
    return service


def current_data_service() -> DataService | None:
    service = get_data_service()
    return service if isinstance(service, DataService) or service is not None else None


def erp_client_configured() -> bool:
    service = current_data_service()
    if service is None:
        return False
    return getattr(service, "_erp_client", None) is not None


def reset_bootstrap() -> None:
    global _BOOTSTRAPPED, _DATA_SERVICE, _SQLITE, _ERP_CLIENT
    _BOOTSTRAPPED = False
    _DATA_SERVICE = None
    _SQLITE = None
    _ERP_CLIENT = None
