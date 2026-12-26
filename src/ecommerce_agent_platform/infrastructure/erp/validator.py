"""FR-028 模拟 ERP 采购订单权威校验（只读校验，03-G）。

依据：
- 《00_跨境电商 Agent 平台需求规格说明书》§8.2.10 FR-028：
  - 供应商不在 ERP 主数据 → 拒绝；
  - 采购数量非法（非严格正整数 / ≤ 0）→ 拒绝；
- 工程约定：
  - 注入模拟 ERP 供应商主数据并冻结为不可变 frozenset，按标识精确匹配；
  - 独立接收 supplier_id 与 qty，便于直接验证异常输入，不削弱 03-A 采购单模型；
  - 即使已通过 FR-024 本地合规过滤，仍须执行 ERP 主数据校验；
  - 仅返回只读校验结果（valid / rejected 与原因），绝不写入 ERP、不生成正式 PO 号。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum


class ErpValidationStatus(str, Enum):
    """模拟 ERP 只读权威校验结果状态（03-G 不含 confirmed / PO 号）。"""

    VALID = "valid"
    REJECTED = "rejected"


@dataclass(frozen=True)
class ErpPurchaseValidationResult:
    """单次模拟 ERP 只读权威校验返回值。"""

    valid: bool
    status: ErpValidationStatus
    reason: str
    supplier_id: str | None = None
    qty: int | None = None


class MockErpPurchaseValidator:
    """基于内存冻结供应商主数据的模拟 ERP 只读校验器。"""

    def __init__(self, supplier_master_ids: Iterable[str]) -> None:
        if isinstance(supplier_master_ids, (str, bytes)):
            raise TypeError("supplier_master_ids 必须为供应商标识集合，不能是单个字符串")

        normalized: list[str] = []
        for item in supplier_master_ids:
            if type(item) is not str or not item.strip():
                raise ValueError(f"ERP 供应商主数据条目必须为非空字符串，实际为 {item!r}")
            normalized.append(item)
        self._supplier_ids: frozenset[str] = frozenset(normalized)

    @property
    def supplier_ids(self) -> frozenset[str]:
        """返回只读 ERP 供应商主数据快照。"""
        return self._supplier_ids

    def validate(self, supplier_id: object, qty: object) -> ErpPurchaseValidationResult:
        """执行只读权威校验：供应商须精确命中 ERP 主数据，数量须为严格正整数。"""
        if supplier_id is None or type(supplier_id) is not str or not supplier_id.strip():
            return ErpPurchaseValidationResult(
                valid=False,
                status=ErpValidationStatus.REJECTED,
                reason=f"supplier_id 缺失、为空白或非字符串（实际：{supplier_id!r}），已拒绝",
            )

        if not self._supplier_ids:
            return ErpPurchaseValidationResult(
                valid=False,
                status=ErpValidationStatus.REJECTED,
                reason=f"ERP 供应商主数据为空，供应商 {supplier_id!r} 未登记，已拒绝",
            )

        if supplier_id not in self._supplier_ids:
            return ErpPurchaseValidationResult(
                valid=False,
                status=ErpValidationStatus.REJECTED,
                reason=f"供应商 {supplier_id!r} 不在 ERP 主数据中（须精确匹配），已拒绝",
            )

        if type(qty) is not int or qty <= 0:
            return ErpPurchaseValidationResult(
                valid=False,
                status=ErpValidationStatus.REJECTED,
                reason=f"采购数量 qty 非法，必须为严格正整数（实际：{qty!r}），已拒绝",
            )

        return ErpPurchaseValidationResult(
            valid=True,
            status=ErpValidationStatus.VALID,
            reason="权威校验通过（仅校验结果，未写入 ERP，未生成 PO 号）",
            supplier_id=supplier_id,
            qty=qty,
        )
