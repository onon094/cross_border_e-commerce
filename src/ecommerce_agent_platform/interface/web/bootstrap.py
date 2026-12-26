"""集成启动装配：注入 DataService、SQLite 与可选教学 ERP 只读客户端。

密钥只从环境变量读取，不写入代码、日志或前端。未配置 ERP 时仍注册
DataService（无客户端），erp 模式明确失败，绝不自动切换 mock。
HTTPS 证书与主机名校验保持开启。
"""
from __future__ import annotations

import os
import socket
import ssl
import tempfile
import urllib.error
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.infrastructure.database.contracts import make_envelope
from ecommerce_agent_platform.infrastructure.database.service import (
    ERP_CLIENT_UNCONFIGURED_CODE,
    DataService,
)
from ecommerce_agent_platform.infrastructure.database.sqlite_store import SqliteDataStore
from ecommerce_agent_platform.infrastructure.erp.auth_client import (
    ErpAuthConfigError,
    ErpAuthError,
    load_erp_auth_config,
)
from ecommerce_agent_platform.infrastructure.erp.readonly_client import (
    ERP_READ_ENDPOINTS,
    ErpReadOnlyAuthError,
    ErpReadOnlyClient,
    ErpReadOnlyConfigError,
    ErpReadOnlyError,
)
from ecommerce_agent_platform.infrastructure.imports.service import get_import_service
from ecommerce_agent_platform.interface.web.adapters.gateway import reset_gateway
from ecommerce_agent_platform.interface.web.adapters.registry import (
    get_data_service,
    register_data_service,
)

_REQUIRED_ERP_ENV_VARS = ("ERP_BASE_URL", "ERP_APP_ID", "ERP_APP_SECRET")

_BOOTSTRAPPED = False
_DATA_SERVICE: DataService | None = None
_SQLITE: SqliteDataStore | None = None
_ERP_CLIENT: ErpReadOnlyClient | None = None
_ERP_INIT_ERROR: dict[str, Any] | None = None


def classify_erp_error(exc: BaseException | None) -> dict[str, str]:
    """将 ERP 初始化或调用异常归类为稳定脱敏的 6 类+错误诊断，严禁输出凭据或原始响应。"""
    if exc is None:
        return {
            "category": "配置缺失",
            "reason_code": ERP_CLIENT_UNCONFIGURED_CODE,
            "message": "教学 ERP 客户端未配置（缺少 ERP_BASE_URL / ERP_APP_ID / ERP_APP_SECRET）",
        }

    if isinstance(exc, ErpReadOnlyError):
        detail = getattr(exc, "error_detail_code", exc.reason_code)
        if detail == "erp_tls_hostname_mismatch":
            return {
                "category": "证书地址不匹配",
                "reason_code": "erp_tls_hostname_mismatch",
                "message": "ERP 证书地址与访问主机不匹配，已拦截连接（请核对域名/IP SAN）",
            }
        if detail == "erp_tls_untrusted":
            return {
                "category": "证书不受信任",
                "reason_code": "erp_tls_untrusted",
                "message": "ERP 证书不受信任（自签名或缺少可信 CA，请通过 ERP_CA_BUNDLE 注入已确认证书）",
            }
        if detail == "erp_tls_verification_failed":
            return {
                "category": "证书校验失败",
                "reason_code": "erp_tls_verification_failed",
                "message": "ERP 证书或主机名校验失败（请核对可信 CA 与访问地址）",
            }
        if detail == "erp_timeout":
            return {
                "category": "网络超时",
                "reason_code": "erp_timeout",
                "message": "连接教学 ERP 超时，请检查网络或服务状态（未回退模拟数据）",
            }
        if detail == "erp_permission_denied":
            return {
                "category": "权限不足",
                "reason_code": "erp_permission_denied",
                "message": "教学 ERP 拒绝访问（HTTP 403 权限不足）",
            }
        if detail == "erp_auth_failed" or isinstance(exc, ErpReadOnlyAuthError):
            return {
                "category": "认证失败",
                "reason_code": "erp_auth_failed",
                "message": "教学 ERP 认证失败，请核实授权凭据与 Token 状态",
            }
        if isinstance(exc, ErpReadOnlyConfigError):
            return {
                "category": "配置无效",
                "reason_code": "erp_config_invalid",
                "message": "教学 ERP 客户端配置无效（请检查 HTTPS 地址或 ERP_CA_BUNDLE 文件可读性）",
            }
        return {
            "category": "网络异常",
            "reason_code": exc.reason_code,
            "message": "连接教学 ERP 失败（未回退模拟数据）",
        }

    if isinstance(exc, (ErpAuthConfigError,)):
        return {
            "category": "配置无效",
            "reason_code": "erp_config_invalid",
            "message": "教学 ERP 配置无效（请检查 HTTPS 地址、凭据字段或 ERP_CA_BUNDLE 证书文件）",
        }

    if isinstance(exc, (ssl.SSLCertVerificationError, ssl.SSLError)):
        text = str(exc).lower()
        code = getattr(exc, "verify_code", None)
        if code in (62, 63, 64) or "hostname mismatch" in text or "ip address mismatch" in text or "doesn't match" in text:
            return {
                "category": "证书地址不匹配",
                "reason_code": "erp_tls_hostname_mismatch",
                "message": "ERP 证书地址与访问主机不匹配，已拦截连接（请核对域名/IP SAN）",
            }
        return {
            "category": "证书不受信任",
            "reason_code": "erp_tls_untrusted",
            "message": "ERP 证书不受信任（自签名或缺少可信 CA，请通过 ERP_CA_BUNDLE 注入已确认证书）",
        }

    if isinstance(exc, (TimeoutError, socket.timeout)):
        return {
            "category": "网络超时",
            "reason_code": "erp_timeout",
            "message": "连接教学 ERP 超时，请检查网络或服务状态（未回退模拟数据）",
        }

    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 403:
            return {
                "category": "权限不足",
                "reason_code": "erp_permission_denied",
                "message": "教学 ERP 拒绝访问（HTTP 403 权限不足）",
            }
        if exc.code == 401:
            return {
                "category": "认证失败",
                "reason_code": "erp_auth_failed",
                "message": "教学 ERP 认证失败（HTTP 401）",
            }

    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, (ssl.SSLCertVerificationError, ssl.SSLError, TimeoutError, socket.timeout)):
            return classify_erp_error(exc.reason)
        return {
            "category": "网络异常",
            "reason_code": "erp_network_error",
            "message": "连接教学 ERP 失败（未回退模拟数据）",
        }

    if isinstance(exc, ErpAuthError):
        return {
            "category": "认证失败",
            "reason_code": "erp_auth_failed",
            "message": "教学 ERP 认证失败，请核实授权凭据与服务状态",
        }

    return {
        "category": "配置无效",
        "reason_code": "erp_config_invalid",
        "message": f"教学 ERP 客户端初始化失败（{type(exc).__name__}）",
    }


def _sqlite_path() -> Path:
    raw = (os.environ.get("ERP_DATA_SQLITE_PATH") or "").strip()
    if raw:
        return Path(raw)
    return Path(tempfile.gettempdir()) / "ecommerce_agent_erp_data" / "local_cache.sqlite3"


def _missing_erp_env_vars() -> list[str]:
    return [name for name in _REQUIRED_ERP_ENV_VARS if not (os.environ.get(name) or "").strip()]


def _try_erp_client() -> tuple[ErpReadOnlyClient | None, dict[str, Any] | None]:
    """仅在三项必要环境变量齐全时构造只读客户端；失败时返回精确分类诊断，不关闭证书校验。"""
    missing = _missing_erp_env_vars()
    if missing:
        return None, {
            "category": "配置缺失",
            "reason_code": ERP_CLIENT_UNCONFIGURED_CODE,
            "message": f"教学 ERP 客户端未配置，缺少环境变量：{', '.join(missing)}",
            "missing_env_vars": missing,
        }
    try:
        config = load_erp_auth_config()
        return ErpReadOnlyClient(auth_config=config), None
    except Exception as exc:
        info = classify_erp_error(exc)
        info["missing_env_vars"] = []
        return None, info


def _import_handler(dataset: str, filters: dict[str, Any]) -> dict[str, Any]:
    return get_import_service().read_dataset(dataset, filters)


def _make_config_error_handler(init_error: dict[str, Any]):
    def _handler(dataset: str, _filters: dict[str, Any]) -> dict[str, Any]:
        return make_envelope(
            status="error",
            data=[],
            mode="erp",
            source=f"erp:{dataset}",
            updated_at=None,
            completeness="missing",
            reason_code=init_error["reason_code"],
            error_detail_code=init_error["reason_code"],
            message=init_error["message"],
        )

    return _handler


def bootstrap_runtime(*, force: bool = False) -> DataService:
    """装配并注册统一数据层。可重复调用；force=True 时重建。"""
    global _BOOTSTRAPPED, _DATA_SERVICE, _SQLITE, _ERP_CLIENT, _ERP_INIT_ERROR
    if _BOOTSTRAPPED and not force and get_data_service() is not None:
        return get_data_service()

    sqlite_store = SqliteDataStore(_sqlite_path())
    erp_client, init_error = _try_erp_client()
    service = DataService(erp_client=erp_client, sqlite_store=sqlite_store)
    service.register_mode_handler("import", _import_handler)
    # 环境变量已填写但地址或 CA 证书文件非法时，显式暴露配置无效原因，不再静默掩盖为未配置
    if erp_client is None and init_error is not None and init_error["reason_code"] != ERP_CLIENT_UNCONFIGURED_CODE:
        error_handler = _make_config_error_handler(init_error)
        for dataset in ERP_READ_ENDPOINTS:
            service.register_adapter(dataset, "erp", error_handler)
    register_data_service(service)
    reset_gateway()
    _DATA_SERVICE = service
    _SQLITE = sqlite_store
    _ERP_CLIENT = erp_client
    _ERP_INIT_ERROR = init_error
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


def erp_bootstrap_status() -> dict[str, Any]:
    """返回脱敏后的 ERP 启动装配诊断（仅包含变量名与布尔状态，绝不含密钥值）。"""
    missing = _missing_erp_env_vars()
    ca_configured = bool((os.environ.get("ERP_CA_BUNDLE") or "").strip())
    if _ERP_CLIENT is not None:
        return {
            "configured": True,
            "category": "已就绪（未代表已联网）",
            "reason_code": None,
            "message": "ERP 只读客户端已按环境变量装配，HTTPS 证书校验保持开启。",
            "missing_env_vars": [],
            "ca_bundle_configured": ca_configured,
        }
    if _ERP_INIT_ERROR is not None:
        return {
            "configured": False,
            "category": _ERP_INIT_ERROR["category"],
            "reason_code": _ERP_INIT_ERROR["reason_code"],
            "message": _ERP_INIT_ERROR["message"],
            "missing_env_vars": list(_ERP_INIT_ERROR.get("missing_env_vars", [])),
            "ca_bundle_configured": ca_configured,
        }
    return {
        "configured": False,
        "category": "配置缺失",
        "reason_code": ERP_CLIENT_UNCONFIGURED_CODE,
        "message": (
            f"教学 ERP 客户端未配置，缺少环境变量：{', '.join(missing)}"
            if missing
            else "教学 ERP 客户端未装配。"
        ),
        "missing_env_vars": missing,
        "ca_bundle_configured": ca_configured,
    }


def reset_bootstrap() -> None:
    global _BOOTSTRAPPED, _DATA_SERVICE, _SQLITE, _ERP_CLIENT, _ERP_INIT_ERROR
    _BOOTSTRAPPED = False
    _DATA_SERVICE = None
    _SQLITE = None
    _ERP_CLIENT = None
    _ERP_INIT_ERROR = None
