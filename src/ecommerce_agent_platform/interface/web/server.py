"""薄层本地 HTTP 服务（仅 Python 标准库）：同一进程托管静态前端与 /api/... 接口。

默认监听 127.0.0.1；可通过 --host 0.0.0.0 做可选服务器部署。零第三方依赖，断网可运行。
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import services as svc
from .bootstrap import bootstrap_runtime

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY = 8_000_000
MAX_TRENDS_CSV_BYTES = 256 * 1024


def _safe_trends_error_message(exc: Exception, csv_text: str) -> str:
    msg = str(exc).strip()
    if not msg or len(msg) > 200 or "\n" in msg or "\r" in msg:
        return "Trends CSV 内容无效"
    raw_csv = csv_text.strip()
    if raw_csv and raw_csv in msg:
        return "Trends CSV 内容无效"
    for line in csv_text.splitlines():
        s_line = line.strip()
        if len(s_line) >= 4 and s_line in msg:
            return "Trends CSV 内容无效"
        for cell in line.split(","):
            s_cell = cell.strip().strip('"').strip("'")
            if not s_cell:
                continue
            if (len(s_cell) >= 6 and s_cell in msg) or f"'{s_cell}'" in msg or f'"{s_cell}"' in msg:
                return "Trends CSV 内容无效"
    return msg


class Handler(BaseHTTPRequestHandler):
    @property
    def workspace(self):
        return getattr(self.server, "workspace", None)

    @property
    def supply(self):
        return self.workspace.supply if self.workspace else svc.SUPPLY

    server_version = "RouteAWebDemo/1.0"

    def log_message(self, fmt: str, *args) -> None:  # 简洁日志（剥离查询串，防泄露 result_id / session_id）
        msg = fmt % args
        msg = msg.replace(self.path, urlparse(self.path).path) if getattr(self, "path", None) else msg
        sys.stderr.write("[web] " + msg + "\n")

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        safe_path = urlparse(getattr(self, "path", "") or "").path
        self.log_message('"%s %s %s" %s %s', self.command, safe_path, self.request_version, str(code), str(size))

    # ---------- helpers ----------
    def _send(self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, exc: svc.ApiError) -> None:
        self._json({"status": "error", "error": exc.code, "message": exc.message}, exc.status)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise svc.ApiError("请求体过大", 413, "payload_too_large")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise svc.ApiError("请求体须为 JSON")
        if not isinstance(data, dict):
            raise svc.ApiError("请求体须为 JSON 对象")
        return data

    def _static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
        if rel.startswith("static/"):
            rel = rel[len("static/"):]
        target = (STATIC_DIR / rel).resolve()
        if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
            self._json({"status": "error", "message": "非法路径"}, 403)
            return
        if target.is_dir():
            index = target / "index.html"
            if index.is_file():
                target = index
            else:
                self._json({"status": "error", "message": "未找到静态文件"}, 404)
                return
        if not target.is_file():
            self._json({"status": "error", "message": "未找到静态文件"}, 404)
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)

    # ---------- routes ----------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        params = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        try:
            if path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            elif path == "/api/health":
                self._json({
                    "status": "ok",
                    "backend": "python",
                    "offline_simulation": True,
                    "is_mock": True,
                    "repo_root": str(svc.REPO_ROOT),
                    "modules": {
                        "product_research": "connected",
                        "supply_chain": "connected",
                        "profit_reconciliation": "connected",
                        "advertising_operations": "connected",
                        "customer_service": "connected",
                        "agent_chat": "connected",
                    },
                    "data_modes": ["mock", "erp", "import", "online"],
                    "default_data_mode": "mock",
                    "erp_label": "教学 ERP",
                    "supply_generation": self.supply.generation,
                    "course_auth_enforced": bool(self.workspace),
                    "course_role": self.workspace.role if self.workspace else None,
                    "auth_mode": "course_fixed_role" if self.workspace else "demo_unauthenticated_memory",
                })
            elif path == "/api/product-research":
                self._json(svc.product_research(params))
            elif path == "/api/product-research/online":
                body = dict(params)
                body.setdefault("mode", "online")
                self._json(svc.product_research(body))
            elif path == "/api/product-research/proxy-status":
                self._json(svc.product_research_proxy_status())
            elif path == "/api/sourcing/1688/status":
                from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import get_apify_status
                self._json(get_apify_status())
            elif path == "/api/product-research/export-markdown":
                ds = params.get("dataset") or "normal"
                if ds not in ("normal", "missing", "online"):
                    raise svc.ApiError("dataset 只能是 normal、missing 或 online")
                sid = params.get("session_id") or self.headers.get("X-Research-Session")
                md = svc.product_research_markdown(ds, result_id=params.get("result_id"), session_id=sid).encode("utf-8")
                self._send(200, md, "text/markdown; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="product_research_{ds}.md"'})
            elif path == "/api/supply-chain/catalog":
                self._json(self.supply.catalog(params))
            elif path == "/api/supply-chain/inventory":
                self._json(self.supply.inventory_preview(params))
            elif path == "/api/supply-chain/candidates":
                self._json(self.supply.replenishment_candidates(params))
            elif path == "/api/erp/status":
                from .bootstrap import erp_bootstrap_status
                self._json(erp_bootstrap_status())
            elif path == "/api/supply-chain/state":
                if self.workspace:
                    self.workspace.sync_supply()
                data = self.supply.state()
                data["course_auth_enforced"] = bool(self.workspace)
                data["auth_mode"] = "course_fixed_role" if self.workspace else "demo_unauthenticated_memory"
                if self.workspace:
                    data["course_role"] = self.workspace.role
                    data["ad_reviews"] = self.workspace.reviews()
                self._json(data)
            elif path == "/api/course/archive" and self.workspace:
                self._json(self.workspace.history())
            elif path == "/api/supply-chain/audit":
                if self.workspace:
                    self.workspace.sync_supply()
                self._json(self.supply.audit(params.get("run_id") or None))
            elif path == "/api/profit-reconciliation":
                self._json(svc.profit_reconciliation(params))
            elif path == "/api/advertising-operations":
                from . import module_data
                data = module_data.advertising_operations(params)
                self._json(self.workspace.ads(data, params) if self.workspace else data)
            elif path == "/api/customer-service":
                from . import module_data
                self._json(module_data.customer_service_workbench(params))
            elif path == "/api/module-data/read":
                from . import module_data
                dataset = params.get("dataset") or ""
                self._json(module_data.read_dataset(dataset, params))
            elif path == "/api/module-data/import/status":
                from ecommerce_agent_platform.infrastructure.imports.service import get_import_service
                self._json({"status": "ok", "stored": get_import_service().snapshot()})
            elif path == "/api/module-data/import/template":
                from ecommerce_agent_platform.infrastructure.imports.service import get_import_service
                kind = params.get("kind") or "orders"
                fmt = params.get("format") or "csv"
                try:
                    data, filename, ctype = get_import_service().template(kind, fmt)
                except ValueError as exc:
                    raise svc.ApiError(str(exc))
                self._send(200, data, ctype, {"Content-Disposition": f'attachment; filename="{filename}"'})
            elif path in ("/api/knowledge/status", "/data-lab/knowledge/status"):
                from . import module_data
                payload = module_data.knowledge_status_api(params)
                status = int(payload.pop("http_status", 200) or 200)
                retry = payload.pop("retry_after", None)
                headers = {"Retry-After": str(retry)} if retry else None
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send(status if payload.get("status") == "error" and status != 200 else 200, body, "application/json; charset=utf-8", headers)
            elif path.startswith("/api/v1/"):
                self._json(self._erp_proxy(path, params))
            elif path == "/api/profit-reconciliation/export.csv":
                data = svc.profit_csv(params)
                ds = params.get("dataset") or "normal"
                cur = (params.get("currency") or "USD").upper()
                self._send(200, data, "text/csv; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="profit_reconciliation_differences_{ds}_{cur}.csv"'})
            elif path in ("/chat", "/chat/"):
                self._static("/chat/index.html")
            elif path.startswith("/api/"):
                self._json({"status": "error", "message": f"未知接口 {path}"}, 404)
            else:
                self._static(path)
        except svc.ApiError as exc:
            self._error(exc)
        except Exception as exc:  # 运行异常显式返回 error，不吞掉
            self._json({"status": "error", "error": "runtime_error", "message": f"{type(exc).__name__}: {exc}"}, 500)

    def _erp_proxy(self, path: str, params: dict) -> dict:
        from . import module_data
        mapping = {
            "/api/v1/sales-report": "sales_report",
            "/api/v1/exchange-rates": "exchange_rates",
            "/api/v1/exchange-rates/history": "exchange_rates_history",
            "/api/v1/commercial-invoices": "commercial_invoices",
            "/api/v1/accounts-receivable": "accounts_receivable",
            "/api/v1/accounts-payable": "accounts_payable",
            "/api/v1/ad-traffic": "ad_traffic",
            "/api/v1/ad-report": "ad_report",
            "/api/v1/sales-returns": "sales_returns",
            "/api/v1/sales-orders": "sales_orders",
        }
        dataset = mapping.get(path)
        if dataset is None:
            raise svc.ApiError(f"未知接口 {path}", 404, "not_found")
        query = dict(params)
        if "sku" in query and "sku_key" not in query:
            query["sku_key"] = query["sku"]
        if "date_from" in query and "start_date" not in query:
            query["start_date"] = query["date_from"]
        if "date_to" in query and "end_date" not in query:
            query["end_date"] = query["date_to"]
        query.setdefault("mode", params.get("mode") or "mock")
        return module_data.read_dataset(dataset, query)

    def _import_upload(self, body: dict) -> dict:
        import base64
        from ecommerce_agent_platform.infrastructure.imports.service import get_import_service
        kind = str(body.get("kind") or "")
        filename = str(body.get("filename") or "upload.csv")
        content_b64 = body.get("content_base64")
        text = body.get("content_text")
        if content_b64:
            try:
                content = base64.b64decode(content_b64)
            except Exception:
                raise svc.ApiError("content_base64 无法解码")
        elif isinstance(text, str):
            content = text.encode("utf-8")
        else:
            raise svc.ApiError("请提供 content_base64 或 content_text")
        try:
            return get_import_service().import_bytes(kind, filename, content)
        except ValueError as exc:
            raise svc.ApiError(str(exc))

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)
        try:
            body = self._body()
            if self.workspace:
                if path.startswith(("/api/course/", "/api/supply-chain/")):
                    if self.headers.get_content_type() != "application/json":
                        raise svc.ApiError("课程操作要求 JSON", 415)
                    if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                        raise svc.ApiError("请从本机工作台操作", 403, "PermissionDenied")
                if path.startswith("/api/course/"):
                    if body.get("mode") != "mock":
                        raise svc.ApiError("仅支持课程样例")
                    if path == "/api/course/snapshot":
                        return self._json(self.workspace.snapshot(body))
                    if path == "/api/course/experiment":
                        from . import module_data
                        if body.get("action") not in ("submit", "approve", "reject"):
                            raise svc.ApiError("请选择有效操作")
                        args = {k: body.get(k) for k in ("currency", "window", "mode")}
                        data = self.workspace.ads(module_data.advertising_operations(args), body, body["action"])
                        return self._json(data["course_review"])
                if path.startswith("/api/supply-chain/"):
                    with self.workspace.cross_process_lock(), self.supply.lock:
                        self.workspace.sync_supply()
                        self.workspace.authorize(path, body)
                        if path == "/api/supply-chain/replenishment":
                            res = self.supply.replenishment(body)
                            mode = str(body.get("mode") or body.get("data_mode") or "mock").strip().lower()
                            if mode == "mock":
                                self.workspace.record_supply("replenishment", body)
                            return self._json(res)
                        if path in ("/api/supply-chain/purchase-orders", "/api/supply-chain/drafts"):
                            res = self.supply.build_and_submit(body)
                            self.workspace.record_supply("build_and_submit", body)
                            return self._json(res)
                        if path == "/api/supply-chain/approvals/decide":
                            res = self.supply.decide(body)
                            self.workspace.record_supply("decide", body)
                            return self._json(res)
                        if path == "/api/supply-chain/erp/execute":
                            res = self.supply.execute_erp(body)
                            self.workspace.record_supply("execute_erp", body, result=res)
                            return self._json(res)
                        if path == "/api/supply-chain/arrival":
                            res = self.supply.course("arrival", body)
                            self.workspace.record_supply("arrival", body)
                            return self._json(res)
                        if path == "/api/supply-chain/reset":
                            self.supply.reset()
                            self.workspace.record_supply("reset", {})
                            return self._json({
                                "status": "ok",
                                "message": "供应链演示状态已重置（内存草稿、审批单、模拟 ERP、审计已清空）",
                                "generation": self.supply.generation,
                            })
            if path == "/api/product-research":
                self._json(svc.product_research(body))
            elif path == "/api/product-research/online":
                payload = dict(body)
                payload.setdefault("mode", "online")
                self._json(svc.product_research(payload))
            elif path == "/api/product-research/detail":
                sid = self.headers.get("X-Research-Session")
                self._json(svc.product_research_detail(body, session_id=sid))
            elif path == "/api/product-research/analyze":
                sid = self.headers.get("X-Research-Session")
                self._json(svc.product_research_analyze(body, session_id=sid))
            elif path == "/api/product-research/sourcing-fx":
                from . import sourcing_fx
                from .bootstrap import current_data_service
                try:
                    if body == {"action": "read_rate"}:
                        return self._json(sourcing_fx.budget_rate(current_data_service()))
                    return self._json(sourcing_fx.estimate(body))
                except ValueError as exc:
                    raise svc.ApiError(str(exc), 400) from None
            elif path == "/api/product-research/trends-csv":
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype in ("multipart/form-data", "text/csv"):
                    raise svc.ApiError("仅支持 JSON 请求")
                keyword = body.get("keyword")
                csv_text = body.get("csv_text")
                if not isinstance(keyword, str) or not keyword.strip():
                    raise svc.ApiError("keyword 须为非空字符串")
                if not isinstance(csv_text, str) or not csv_text.strip():
                    raise svc.ApiError("csv_text 须为非空字符串")
                if len(keyword.encode("utf-8")) > MAX_TRENDS_CSV_BYTES or len(csv_text.encode("utf-8")) > MAX_TRENDS_CSV_BYTES:
                    raise svc.ApiError("请求内容不能超过 256 KiB")
                from ecommerce_agent_platform.context.product_research.trends_csv import summarize_csv_text, TrendsCsvError
                try:
                    return self._json(summarize_csv_text(body["csv_text"], body["keyword"]))
                except (TrendsCsvError, ValueError) as exc:
                    raise svc.ApiError(_safe_trends_error_message(exc, csv_text), 400)
            elif path == "/api/sourcing/1688/search":
                from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import Apify1688Client
                res = Apify1688Client().search_items(
                    str(body.get("keyword") or ""),
                    max_results=int(body.get("max_results") or body.get("page_size") or 3),
                    cache_only=bool(body.get("cache_only", False)),
                )
                http_code = 400 if res.error_code == "invalid_input" else 200
                self._json(res.to_dict(), http_code)
            elif path == "/api/sourcing/1688/item-detail":
                from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import Apify1688Client
                res = Apify1688Client().get_item_detail(body.get("item_id") or "")
                http_code = 400 if res.error_code == "invalid_input" else 200
                self._json(res.to_dict(), http_code)
            elif path == "/api/chat":
                from .chat_api import handle_chat
                payload, status = handle_chat(body)
                self._json(payload, status)
            elif path == "/api/erp/probe":
                from .bootstrap import probe_erp_connection
                sku = str(body.get("sku_key") or "").strip() or None
                self._json(probe_erp_connection(single_sku=sku))
            elif path == "/api/erp/refresh":
                from .adapters.gateway import get_gateway
                ds = str(body.get("dataset") or "inventory").strip()
                flt = dict(body.get("filters") or {}) if isinstance(body.get("filters"), dict) else {}
                flt["force_refresh"] = True
                self._json(get_gateway().read(ds, flt, "erp"))
            elif path == "/api/erp/toggle":
                from .bootstrap import set_erp_enabled
                if not isinstance(body.get("enabled"), bool):
                    raise svc.ApiError("enabled 必须为布尔值")
                self._json(set_erp_enabled(body["enabled"]))
            elif path == "/api/erp/clear":
                from .bootstrap import clear_erp_credentials
                self._json(clear_erp_credentials())
            elif path == "/api/supply-chain/replenishment":
                self._json(self.supply.replenishment(body))
            elif path == "/api/supply-chain/suppliers":
                self._json(self.supply.suppliers(str(body.get("sku_key") or "store-A_T恤_白_M")))
            elif path in ("/api/supply-chain/purchase-orders", "/api/supply-chain/drafts"):
                self._json(self.supply.build_and_submit(body))
            elif path == "/api/supply-chain/approvals/decide":
                self._json(self.supply.decide(body))
            elif path == "/api/supply-chain/erp/execute":
                self._json(self.supply.execute_erp(body))
            elif path in ("/api/supply-chain/cases", "/api/supply-chain/policy", "/api/supply-chain/arrival"):
                self._json(self.supply.course(path.rsplit("/", 1)[1], body))
            elif path == "/api/supply-chain/reset":
                with self.supply.lock:
                    self.supply.reset()
                self._json({"status": "ok", "message": "供应链演示状态已重置（内存草稿、审批单、模拟 ERP、审计已清空）",
                            "generation": self.supply.generation})
            elif path == "/api/profit-reconciliation":
                self._json(svc.profit_reconciliation({k: str(v) for k, v in body.items() if v is not None}))
            elif path == "/api/advertising-operations":
                from . import module_data
                self._json(module_data.advertising_operations(body))
            elif path == "/api/customer-service":
                from . import module_data
                self._json(module_data.customer_service_workbench(body))
            elif path == "/api/module-data/import":
                self._json(self._import_upload(body))
            elif path in ("/api/knowledge/search", "/data-lab/knowledge/search"):
                from . import module_data
                payload = module_data.knowledge_search_api(body)
                http_status = int(payload.pop("http_status", 200) or 200)
                retry = payload.pop("retry_after", None)
                if payload.get("reason_code") == "knowledge_rate_limited":
                    http_status = 429
                headers = {"Retry-After": str(retry)} if retry else None
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send(http_status, raw, "application/json; charset=utf-8", headers)
            else:
                self._json({"status": "error", "message": f"未知接口 {path}"}, 404)
        except svc.ApiError as exc:
            self._error(exc)
        except Exception as exc:
            self._json({"status": "error", "error": "runtime_error", "message": f"{type(exc).__name__}: {exc}"}, 500)


ALLOWED_HOSTS = ("127.0.0.1", "localhost", "0.0.0.0")


def make_server(host: str = "127.0.0.1", port: int = 8508, *, course_db=None, course_role="viewer") -> ThreadingHTTPServer:
    if host not in ALLOWED_HOSTS:
        raise ValueError("仅允许监听 127.0.0.1、localhost 或 0.0.0.0")
    workspace = None
    if course_db:
        if host not in ("localhost", "127.0.0.1"):
            raise ValueError("课程存档服务只允许本机访问")
        from .course_workspace import Workspace
        workspace = Workspace(course_db, course_role)
    bootstrap_runtime()
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.workspace = workspace
    httpd.daemon_threads = True
    return httpd


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="跨境电商 Agent 平台 · 路线 A 本地 Web 演示（离线）")
    parser.add_argument("--port", type=int, default=8508)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--course-db", help="本机模拟课程 SQLite 存档路径")
    parser.add_argument("--course-role", default=None, help="服务端固定课程角色（需同时指定 --course-db，默认 viewer）")
    args = parser.parse_args(argv)
    if args.course_role is not None and not args.course_db:
        raise ValueError("指定 --course-role 时必须同时指定 --course-db，避免无存档模式下忽略角色权限")
    role = args.course_role if args.course_role is not None else "viewer"
    httpd = make_server(args.host, args.port, course_db=args.course_db, course_role=role)
    display_host = "127.0.0.1" if args.host in ("127.0.0.1", "localhost", "0.0.0.0") else args.host
    scope = "可选全网卡访问" if args.host == "0.0.0.0" else "仅本机访问"
    print(
        f"路线 A 本地 Web 应用已启动：http://{display_host}:{args.port}/  （{scope} · 离线模拟 · 后端仓库 {svc.REPO_ROOT}）",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
