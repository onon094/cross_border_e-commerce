"""加载完全离线、脱敏模拟客服数据；金额字符串只在此边界转换为 Decimal。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.context.customer_service.domain.models import (
    FulfillmentEvent,
    KnowledgeDocument,
    RmaEvent,
)


@dataclass(frozen=True)
class CustomerServiceBundle:
    dataset_id: str
    as_of: date
    fulfillments: tuple[FulfillmentEvent, ...]
    rma_events: tuple[RmaEvent, ...]
    tickets: tuple[dict[str, Any], ...]
    knowledge: tuple[KnowledgeDocument, ...]
    settings: dict[str, Any]
    source: str
    is_mock: bool


def project_root() -> Path:
    return Path(__file__).resolve().parents[5]


def fixture_path() -> Path:
    return project_root() / "tests" / "fixtures" / "customer_service" / "demo_dataset.json"


def config_path(name: str) -> Path:
    if name not in {"settings.json", "knowledge_base.json"}:
        raise ValueError("未知客服配置文件")
    return project_root() / "config" / "customer_service" / name


def _required_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须是非空字符串（ID按字符串保留前导零）")
    return value


def _optional_string(value: Any, field: str) -> str | None:
    if value is None:
        return None
    return _required_string(value, field)


def _date(value: Any, field: str, *, optional: bool = False) -> date | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError(f"{field} 必须为 shop-local YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} 不是有效日期") from exc


def _datetime(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是带时区的 ISO 8601 时间")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} 必须是带时区的 ISO 8601 时间") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} 必须包含时区")
    return parsed


def _units(value: Any, field: str, *, optional: bool = False) -> int | None:
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} 必须为非负整数或 null")
    return value


def _amount_boundary(value: Any, field: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, (bool, float)) or not isinstance(value, (str, int, Decimal)):
        raise TypeError(f"{field} 必须使用十进制字符串/整数/Decimal，禁止 float")
    try:
        result = Decimal(value) if not isinstance(value, Decimal) else value
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} 不是有效十进制金额") from exc
    if not result.is_finite():
        raise ValueError(f"{field} 必须为有限金额")
    return result


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        loaded = json.load(handle, parse_float=lambda text: (_ for _ in ()).throw(TypeError(f"JSON金额不能用float: {text}")))
    if not isinstance(loaded, dict):
        raise ValueError(f"{path.name} 根节点必须为对象")
    return loaded


def _parse_fulfillment(raw: dict[str, Any]) -> FulfillmentEvent:
    return FulfillmentEvent(
        event_id=_required_string(raw.get("event_id"), "event_id"),
        store_id=_required_string(raw.get("store_id"), "store_id"),
        sku_key=_required_string(raw.get("sku_key"), "sku_key"),
        fulfilled_date=_date(raw.get("fulfilled_date"), "fulfilled_date"),
        fulfilled_units=_units(raw.get("fulfilled_units"), "fulfilled_units", optional=True),
        product_style=_optional_string(raw.get("product_style"), "product_style"),
        size=_optional_string(raw.get("size"), "size"),
        batch_id=_optional_string(raw.get("batch_id"), "batch_id"),
        source=_required_string(raw.get("source"), "source"),
        is_mock=raw.get("is_mock") is True,
    )


def _parse_rma(raw: dict[str, Any]) -> RmaEvent:
    amount = _amount_boundary(raw.get("refunded_amount"), "refunded_amount")
    currency = _optional_string(raw.get("currency"), "currency")
    if amount is not None and currency is None:
        raise ValueError("已记录退款金额时必须同时记录币种")
    if currency is not None and currency not in {"USD", "CNY"}:
        raise ValueError(f"不支持的客服演示币种: {currency}")
    return RmaEvent(
        event_id=_required_string(raw.get("event_id"), "event_id"),
        store_id=_required_string(raw.get("store_id"), "store_id"),
        sku_key=_required_string(raw.get("sku_key"), "sku_key"),
        event_date=_date(raw.get("event_date"), "event_date"),
        application_units=_units(raw.get("application_units"), "application_units", optional=True),
        returned_units=_units(raw.get("returned_units"), "returned_units", optional=True),
        refunded_amount=amount,
        currency=currency,
        sellable_restocked_units=_units(raw.get("sellable_restocked_units"), "sellable_restocked_units", optional=True),
        reason_code=_optional_string(raw.get("reason_code"), "reason_code"),
        product_style=_optional_string(raw.get("product_style"), "product_style"),
        size=_optional_string(raw.get("size"), "size"),
        batch_id=_optional_string(raw.get("batch_id"), "batch_id"),
        order_id=_optional_string(raw.get("order_id"), "order_id"),
        source=_required_string(raw.get("source"), "source"),
        is_mock=raw.get("is_mock") is True,
    )


def _parse_knowledge(raw: dict[str, Any]) -> KnowledgeDocument:
    required = raw.get("required_evidence", [])
    if not isinstance(required, list):
        raise ValueError("required_evidence 必须为数组")
    evidence_rows: list[dict[str, str]] = []
    for item in required:
        if not isinstance(item, dict):
            raise ValueError("required_evidence 项必须为对象")
        evidence = {
            "type": _required_string(item.get("type"), "required_evidence.type"),
            "label": _required_string(item.get("label"), "required_evidence.label"),
        }
        if item.get("requires_trait") is not None:
            evidence["requires_trait"] = _required_string(item.get("requires_trait"), "required_evidence.requires_trait")
        evidence_rows.append(evidence)
    return KnowledgeDocument(
        doc_id=_required_string(raw.get("doc_id"), "doc_id"),
        source=_required_string(raw.get("source"), "source"),
        section=_required_string(raw.get("section"), "section"),
        version=_required_string(raw.get("version"), "version"),
        status=_optional_string(raw.get("status"), "status"),
        effective_from=_date(raw.get("effective_from"), "effective_from", optional=True),
        effective_to=_date(raw.get("effective_to"), "effective_to", optional=True),
        sites=tuple(str(item) for item in raw.get("sites", [])),
        categories=tuple(str(item) for item in raw.get("categories", [])),
        regions=tuple(str(item) for item in raw.get("regions", [])),
        topic=_required_string(raw.get("topic"), "topic"),
        rule_key=_optional_string(raw.get("rule_key"), "rule_key"),
        rule_value=_optional_string(raw.get("rule_value"), "rule_value"),
        content=_required_string(raw.get("content"), "content"),
        required_evidence=tuple(evidence_rows),
        is_mock=raw.get("is_mock") is True,
    )


def load_bundle() -> CustomerServiceBundle:
    """载入离线样例与知识版本，不访问网络或外部业务系统。"""
    dataset = _load_json(fixture_path())
    settings = _load_json(config_path("settings.json"))
    kb_raw = _load_json(config_path("knowledge_base.json"))
    tickets = dataset.get("tickets", [])
    for ticket in tickets:
        _required_string(ticket.get("ticket_id"), "ticket_id")
        _required_string(ticket.get("store_id"), "ticket.store_id")
        _required_string(ticket.get("sku_key"), "ticket.sku_key")
        _datetime(ticket.get("received_at"), "ticket.received_at")
        if not isinstance(ticket.get("is_mock"), bool):
            raise ValueError("ticket.is_mock 必须保留布尔值")
    return CustomerServiceBundle(
        dataset_id=_required_string(dataset.get("dataset_id"), "dataset_id"),
        as_of=_date(settings.get("as_of"), "settings.as_of"),
        fulfillments=tuple(_parse_fulfillment(row) for row in dataset.get("fulfillments", [])),
        rma_events=tuple(_parse_rma(row) for row in dataset.get("rma_events", [])),
        tickets=tuple(tickets),
        knowledge=tuple(_parse_knowledge(row) for row in kb_raw.get("documents", [])),
        settings=settings,
        source=_required_string(dataset.get("source"), "source"),
        is_mock=dataset.get("is_mock") is True,
    )
