"""数据服务 / 只读 ERP 客户端 / 知识库客户端注册表。

集成时由启动代码调用：

    from ecommerce_agent_platform.interface.web.adapters.registry import (
        register_data_service,
        register_erp_read_client,
        register_knowledge_client,
    )

    register_data_service(antigravity_data_service)   # DataService.read(dataset, filters, mode)
    register_erp_read_client(antigravity_generic_client)  # client.get(path, params) 只读
    register_knowledge_client(knowledge_client)

未注册时：mock 模式仍可用；erp 模式返回明确错误，绝不自动切到 mock。
"""

from __future__ import annotations

from typing import Any, Protocol


class DataServiceProtocol(Protocol):
    def read(self, dataset: str, filters: dict[str, Any] | None, mode: str) -> dict[str, Any]:
        ...


class ErpReadClientProtocol(Protocol):
    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        ...


class KnowledgeClientProtocol(Protocol):
    def search(self, query: str, limit: int) -> dict[str, Any]:
        ...

    def status(self) -> dict[str, Any]:
        ...


_DATA_SERVICE: Any = None
_ERP_CLIENT: Any = None
_KNOWLEDGE_CLIENT: Any = None


def register_data_service(service: Any) -> None:
    """注册统一数据层。service 必须提供 read(dataset, filters, mode)。"""
    global _DATA_SERVICE
    if service is not None and not hasattr(service, "read"):
        raise TypeError("DataService 必须提供 read(dataset, filters, mode)")
    _DATA_SERVICE = service


def register_erp_read_client(client: Any) -> None:
    """注册只读 ERP 客户端。client 必须提供 get(path, params)。禁止写入方法。"""
    global _ERP_CLIENT
    if client is not None and not hasattr(client, "get"):
        raise TypeError("ERP 只读客户端必须提供 get(path, params)")
    _ERP_CLIENT = client


def register_knowledge_client(client: Any) -> None:
    global _KNOWLEDGE_CLIENT
    _KNOWLEDGE_CLIENT = client


def get_data_service() -> Any:
    if _DATA_SERVICE is not None:
        return _DATA_SERVICE
    try:
        from ecommerce_agent_platform.infrastructure.database.service import DataService  # type: ignore
    except Exception:
        return None
    try:
        return DataService()
    except Exception:
        return None


def get_erp_read_client() -> Any:
    return _ERP_CLIENT


def get_knowledge_client() -> Any:
    return _KNOWLEDGE_CLIENT


def reset_registry() -> None:
    global _DATA_SERVICE, _ERP_CLIENT, _KNOWLEDGE_CLIENT
    _DATA_SERVICE = None
    _ERP_CLIENT = None
    _KNOWLEDGE_CLIENT = None
