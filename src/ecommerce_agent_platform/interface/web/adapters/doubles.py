"""离线测试替身：模拟 DataService / 只读 ERP 客户端 / 知识库，不访问外网。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .envelope import envelope, error_envelope, now_iso


def _fixture_dir() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "tests" / "fixtures" / "module_data"
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError("tests/fixtures/module_data 不存在")


def load_fixture(name: str) -> Any:
    path = _fixture_dir() / name
    return json.loads(path.read_text(encoding="utf-8"))


class FakeDataService:
    """按共享合同实现 read(dataset, filters, mode)。"""

    def __init__(self, fixtures: dict[str, Any] | None = None, *, fail: bool = False) -> None:
        self.fail = fail
        self.fixtures = fixtures or {}
        self.calls: list[tuple[str, dict[str, Any], str]] = []

    def read(self, dataset: str, filters: dict[str, Any] | None, mode: str, **_kwargs: Any) -> dict[str, Any]:
        filters = dict(filters or {})
        self.calls.append((dataset, filters, mode))
        if self.fail:
            return error_envelope(
                mode=mode,
                source=f"{mode}:/{dataset}",
                message="测试替身模拟读取失败",
                reason_code="forced_failure",
            )
        payload = self.fixtures.get(dataset)
        if payload is None:
            try:
                payload = load_fixture(f"{dataset}.json")
            except FileNotFoundError:
                return error_envelope(
                    mode=mode,
                    source=f"{mode}:/{dataset}",
                    message=f"测试夹具缺少 {dataset}",
                    reason_code="fixture_missing",
                )
        rows = payload.get("items") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            rows = [payload]
        filtered = _filter_rows(rows, filters)
        limit = int(filters.get("limit") or 100)
        offset = int(filters.get("offset") or 0)
        page = filtered[offset: offset + limit]
        completeness = "complete" if offset + len(page) >= len(filtered) else "partial"
        source_prefix = "erp:/api/v1/" if mode == "erp" else f"{mode}:"
        path = dataset.replace("_", "-")
        if dataset == "exchange_rates_history":
            path = "exchange-rates/history"
        elif dataset == "stock_balances":
            path = "stock/balances"
        return envelope(
            status="ok",
            data=page,
            mode=mode,
            source=f"{source_prefix}{path}" if mode == "erp" else f"{mode}:{dataset}",
            updated_at=payload.get("updated_at") if isinstance(payload, dict) else now_iso(),
            completeness=completeness,
            is_mock=mode == "mock",
            extra_meta={"total": len(filtered), "limit": limit, "offset": offset},
        )


class FakeErpReadClient:
    """只读 GET 客户端。任何写入路径都会失败。"""

    WRITE_MARKERS = ("purchase", "place-order", "submit", "create")

    def __init__(self, fixtures: dict[str, Any] | None = None, *, fail: bool = False) -> None:
        self.fail = fail
        self.fixtures = fixtures or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        params = dict(params or {})
        self.calls.append((path, params))
        lowered = path.lower()
        if any(marker in lowered for marker in self.WRITE_MARKERS) and "purchase-orders" not in lowered:
            raise RuntimeError("ERP 只读客户端拒绝写接口")
        if self.fail:
            raise RuntimeError("教学 ERP 读取失败")
        dataset = path.rstrip("/").split("/")[-1].replace("-", "_")
        if path.rstrip("/").endswith("/exchange-rates/history"):
            dataset = "exchange_rates_history"
        elif path.rstrip("/").endswith("/stock/balances"):
            dataset = "stock_balances"
        payload = self.fixtures.get(dataset)
        if payload is None:
            payload = load_fixture(f"{dataset}.json")
        return payload

    def post(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("ERP 只读：禁止 POST")


class FakeKnowledgeClient:
    def __init__(self, *, fail_429: bool = False, fail: bool = False) -> None:
        self.fail_429 = fail_429
        self.fail = fail

    def configured(self) -> bool:
        return True

    def search(self, query: str, limit: int) -> dict[str, Any]:
        if self.fail_429:
            from .knowledge import KnowledgeHttpError
            raise KnowledgeHttpError("知识库繁忙，请稍后重试", 429, "5")
        if self.fail:
            from .knowledge import KnowledgeHttpError
            raise KnowledgeHttpError("知识库请求失败", 503)
        return {
            "hits": [{
                "id": "KB-RET-001",
                "score": "0.91",
                "source": "policy/returns.md",
                "title": "退货政策",
                "section": "§2",
                "text": f"与查询 {query} 相关的退货说明",
                "role": "student",
                "sha256": "abc",
                "version": "v2",
            }][:limit]
        }

    def status(self) -> dict[str, Any]:
        if self.fail:
            from .knowledge import KnowledgeHttpError
            raise KnowledgeHttpError("知识库请求失败", 503)
        return {"model": "demo", "dimension": 8, "source_count": 1, "chunk_count": 3}


def _filter_rows(rows: list[Any], filters: dict[str, Any]) -> list[dict[str, Any]]:
    result = [row for row in rows if isinstance(row, dict)]
    store = filters.get("store_id")
    sku = filters.get("sku_key")
    warehouse = filters.get("warehouse_id")
    if store not in (None, ""):
        result = [
            row for row in result
            if str(row.get("store_id") or "") == str(store) or str(row.get("store_name") or "") == str(store) or not (row.get("store_id") or row.get("store_name"))
        ]
    if sku not in (None, ""):
        def _sku_match(row: dict[str, Any]) -> bool:
            if str(row.get("sku_key") or row.get("sku") or "") == str(sku):
                return True
            for item in row.get("item_list") or []:
                if isinstance(item, dict) and str(item.get("sku_key") or item.get("sku") or "") == str(sku):
                    return True
            return not (row.get("sku_key") or row.get("sku") or row.get("item_list"))
        result = [row for row in result if _sku_match(row)]
    if warehouse not in (None, ""):
        result = [
            row for row in result
            if str(row.get("warehouse_id") or row.get("wid") or "") == str(warehouse) or not (row.get("warehouse_id") or row.get("wid"))
        ]
    return result
