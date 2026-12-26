"""客服知识库客户端：X-API-Key 与 ERP Bearer 分离。密钥只从环境变量读取。"""

from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urljoin

from .envelope import envelope, error_envelope, now_iso

SEARCH_PATH = "/data-lab/knowledge/search"
STATUS_PATH = "/data-lab/knowledge/status"


class KnowledgeHttpError(RuntimeError):
    def __init__(self, message: str, status: int, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class HttpKnowledgeClient:
    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 10.0,
        ca_bundle: str | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("KNOWLEDGE_BASE_URL") or "").rstrip("/")
        self.api_key = api_key if api_key is not None else (
            os.environ.get("KNOWLEDGE_API_KEY") or os.environ.get("DATA_LAB_API_KEY") or ""
        )
        self.timeout = timeout
        self.ca_bundle = ca_bundle or os.environ.get("KNOWLEDGE_CA_BUNDLE") or os.environ.get("ERP_CA_BUNDLE")

    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def search(self, query: str, limit: int) -> dict[str, Any]:
        return self._request("POST", SEARCH_PATH, {"query": query, "limit": limit})

    def status(self) -> dict[str, Any]:
        return self._request("GET", STATUS_PATH, None)

    def _request(self, method: str, path: str, body: dict[str, Any] | None) -> dict[str, Any]:
        if not self.configured():
            raise KnowledgeHttpError("知识库未配置 KNOWLEDGE_BASE_URL 或 KNOWLEDGE_API_KEY", 503)
        url = urljoin(self.base_url + "/", path.lstrip("/"))
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-API-Key", self.api_key)
        req.add_header("Accept", "application/json")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        context = ssl.create_default_context()
        if self.ca_bundle:
            context.load_verify_locations(self.ca_bundle)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=context) as resp:
                raw = resp.read()
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                return payload if isinstance(payload, dict) else {"data": payload}
        except urllib.error.HTTPError as exc:
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            if exc.code == 429:
                raise KnowledgeHttpError("知识库繁忙，请稍后重试", 429, retry_after) from None
            raise KnowledgeHttpError(f"知识库请求失败 HTTP {exc.code}", exc.code, retry_after) from None
        except urllib.error.URLError as exc:
            raise KnowledgeHttpError("知识库网络请求失败", 503) from exc


def search_knowledge(query: str, limit: int = 5, *, mode: str = "mock", client: Any = None) -> dict[str, Any]:
    if mode == "mock":
        hits = _local_hits(query, limit)
        return envelope(
            status="ok",
            data=hits,
            mode="mock",
            source="local:config/customer_service/knowledge_base.json",
            updated_at=now_iso(),
            completeness="complete",
            is_mock=True,
            extra_meta={"hits": hits},
        )
    active = client
    if active is None:
        active = HttpKnowledgeClient()
        if not getattr(active, "configured", lambda: True)():
            return error_envelope(
                mode=mode if mode in {"erp", "online", "import"} else "erp",
                source="knowledge:/data-lab/knowledge/search",
                message="知识库 X-API-Key 未配置，无法检索线上知识库",
                reason_code="knowledge_unconfigured",
            )
    try:
        payload = active.search(query, limit)
    except KnowledgeHttpError as exc:
        result = error_envelope(
            mode=mode if mode in {"erp", "online", "import", "mock"} else "erp",
            source="knowledge:/data-lab/knowledge/search",
            message=str(exc),
            reason_code="knowledge_rate_limited" if exc.status == 429 else "knowledge_error",
        )
        result["http_status"] = exc.status
        result["retry_after"] = exc.retry_after
        return result
    hits = _normalize_hits(payload)
    return envelope(
        status="ok",
        data=hits,
        mode=mode if mode in {"erp", "online", "import", "mock"} else "erp",
        source="knowledge:/data-lab/knowledge/search",
        updated_at=now_iso(),
        completeness="complete",
        is_mock=False,
        extra_meta={"raw_keys": sorted(payload.keys()) if isinstance(payload, dict) else []},
    )


def knowledge_status(*, mode: str = "mock", client: Any = None) -> dict[str, Any]:
    if mode == "mock":
        return envelope(
            status="ok",
            data={"index": "local", "source_count": 1, "chunk_count": None},
            mode="mock",
            source="local:config/customer_service/knowledge_base.json",
            updated_at=now_iso(),
            completeness="complete",
            is_mock=True,
        )
    active = client or HttpKnowledgeClient()
    if hasattr(active, "configured") and not active.configured():
        return error_envelope(
            mode=mode if mode in {"erp", "online", "import"} else "erp",
            source="knowledge:/data-lab/knowledge/status",
            message="知识库未配置",
            reason_code="knowledge_unconfigured",
        )
    try:
        payload = active.status()
    except KnowledgeHttpError as exc:
        result = error_envelope(
            mode=mode if mode in {"erp", "online", "import", "mock"} else "erp",
            source="knowledge:/data-lab/knowledge/status",
            message=str(exc),
            reason_code="knowledge_error",
        )
        result["http_status"] = exc.status
        result["retry_after"] = exc.retry_after
        return result
    return envelope(
        status="ok",
        data=payload,
        mode=mode if mode in {"erp", "online", "import", "mock"} else "erp",
        source="knowledge:/data-lab/knowledge/status",
        updated_at=now_iso(),
        completeness="complete",
        is_mock=False,
    )


def _normalize_hits(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw_hits = payload.get("hits") or payload.get("data") or []
    hits = []
    for item in raw_hits:
        if not isinstance(item, dict):
            continue
        hits.append({
            "id": item.get("id"),
            "score": None if item.get("score") is None else str(item.get("score")),
            "source": item.get("source"),
            "title": item.get("title"),
            "section": item.get("section"),
            "text": item.get("text"),
            "role": item.get("role"),
            "sha256": item.get("sha256"),
            "version": item.get("version"),
        })
    return hits


def _local_hits(query: str, limit: int) -> list[dict[str, Any]]:
    from pathlib import Path

    root = Path(__file__).resolve().parents[5]
    path = root / "config" / "customer_service" / "knowledge_base.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    docs = payload.get("documents") or []
    q = (query or "").strip().lower()
    scored = []
    for doc in docs:
        text = " ".join(str(doc.get(k) or "") for k in ("doc_id", "topic", "content", "section"))
        score = "1.00" if q and q in text.lower() else "0.10"
        if q and q not in text.lower() and not any(token in text.lower() for token in q.split() if token):
            continue
        scored.append({
            "id": doc.get("doc_id"),
            "score": score,
            "source": doc.get("source"),
            "title": doc.get("topic"),
            "section": doc.get("section"),
            "text": doc.get("content"),
            "role": "student",
            "sha256": None,
            "version": doc.get("version"),
        })
    if not scored:
        scored = [{
            "id": doc.get("doc_id"),
            "score": "0.01",
            "source": doc.get("source"),
            "title": doc.get("topic"),
            "section": doc.get("section"),
            "text": doc.get("content"),
            "role": "student",
            "sha256": None,
            "version": doc.get("version"),
        } for doc in docs[:limit]]
    return scored[: max(1, min(int(limit or 5), 20))]
