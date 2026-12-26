"""Excel/CSV 报表导入：校验、幂等入库、模板下载。"""

__all__ = ["ImportService", "get_import_service", "reset_import_service"]


def __getattr__(name: str):
    if name in {"ImportService", "get_import_service", "reset_import_service"}:
        from . import service
        return getattr(service, name)
    raise AttributeError(name)
