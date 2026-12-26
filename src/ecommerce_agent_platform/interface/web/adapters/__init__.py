"""SWE 数据适配层：教学 ERP / 导入 / 模拟数据的统一读取入口。"""

__all__ = [
    "DataGateway",
    "get_gateway",
    "reset_gateway",
    "get_data_service",
    "get_erp_read_client",
    "get_knowledge_client",
    "register_data_service",
    "register_erp_read_client",
    "register_knowledge_client",
    "reset_registry",
]


def __getattr__(name: str):
    if name in {"DataGateway", "get_gateway", "reset_gateway"}:
        from . import gateway
        return getattr(gateway, name)
    if name in {
        "get_data_service",
        "get_erp_read_client",
        "get_knowledge_client",
        "register_data_service",
        "register_erp_read_client",
        "register_knowledge_client",
        "reset_registry",
    }:
        from . import registry
        return getattr(registry, name)
    raise AttributeError(name)
