"""ERP 单商品认证与查询只读串联入口（03-H-R5）。

职责与约束：
- 复用已有 ErpAuthClient 获取内存令牌，再传递给 ErpProductClient 查询单个 SKU；
- 共用 ErpAuthConfig 中的 base_url、ca_bundle 与 timeout_seconds；
- 支持注入模拟 http_sender 以便离线验证调用顺序、次数、路径与令牌传递；
- 禁止重复实现认证、字段解析或分页规则；
- 认证失败不发起商品请求，查询失败不重试；
- 禁止记录或持久化任何凭据、令牌或原始响应；
- 返回已有 ErpProductQueryResult，补货就绪状态以顶层 ready_for_replenishment 为准。
"""

from __future__ import annotations

from ecommerce_agent_platform.infrastructure.erp.auth_client import (
    ErpAuthClient,
    ErpAuthConfig,
    ErpAuthConfigError,
    HttpSender,
)
from ecommerce_agent_platform.infrastructure.erp.product_client import (
    DEFAULT_PAGE_LIMIT,
    ErpProductClient,
    ErpProductClientConfig,
    ErpProductConfigError,
    ErpProductQueryResult,
)


def fetch_single_erp_product(
    auth_config: ErpAuthConfig,
    target_sku: str,
    *,
    page_limit: int = DEFAULT_PAGE_LIMIT,
    http_sender: HttpSender | None = None,
) -> ErpProductQueryResult:
    """先执行 OAuth 认证获取内存令牌，再查询指定 SKU 并返回已有结构化结果。"""
    if not isinstance(auth_config, ErpAuthConfig):
        raise ErpAuthConfigError("auth_config 必须为 ErpAuthConfig 实例")
    if type(target_sku) is not str or not target_sku.strip():
        raise ErpProductConfigError("目标 SKU 必须为非空字符串")
    if type(page_limit) is not int or page_limit <= 0:
        raise ErpProductConfigError("配置项 page_limit 必须为正整数")

    auth_client = ErpAuthClient(auth_config, http_sender=http_sender)
    # 认证失败时直接抛出脱敏 ErpAuthError，绝不发起商品查询。
    access_token = auth_client.fetch_access_token()

    product_config = ErpProductClientConfig(
        base_url=auth_config.base_url,
        access_token=access_token,
        ca_bundle=auth_config.ca_bundle,
        timeout_seconds=auth_config.timeout_seconds,
        page_limit=page_limit,
    )
    product_client = ErpProductClient(product_config, http_sender=http_sender)
    # 查询失败时直接向上传播，不在此处静默重试或兜底。
    return product_client.fetch_product(target_sku)
