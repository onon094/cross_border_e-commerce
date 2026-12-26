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

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY = 1_000_000


class Handler(BaseHTTPRequestHandler):
    server_version = "RouteAWebDemo/1.0"

    def log_message(self, fmt: str, *args) -> None:  # 简洁日志
        sys.stderr.write("[web] " + (fmt % args) + "\n")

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
                        "advertising_operations": "phase2_spec_mock",
                        "customer_service": "phase2_spec_mock",
                    },
                    "supply_generation": svc.SUPPLY.generation,
                })
            elif path == "/api/product-research":
                self._json(svc.product_research(params))
            elif path == "/api/product-research/export-markdown":
                ds = params.get("dataset") or "normal"
                if ds not in ("normal", "missing"):
                    raise svc.ApiError("dataset 只能是 normal 或 missing")
                md = svc.product_research_markdown(ds).encode("utf-8")
                self._send(200, md, "text/markdown; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="product_research_{ds}.md"'})
            elif path == "/api/supply-chain/state":
                self._json(svc.SUPPLY.state())
            elif path == "/api/supply-chain/audit":
                self._json(svc.SUPPLY.audit(params.get("run_id") or None))
            elif path == "/api/profit-reconciliation":
                self._json(svc.profit_reconciliation(params))
            elif path == "/api/profit-reconciliation/export.csv":
                data = svc.profit_csv(params)
                ds = params.get("dataset") or "normal"
                cur = (params.get("currency") or "USD").upper()
                self._send(200, data, "text/csv; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="profit_reconciliation_differences_{ds}_{cur}.csv"'})
            elif path.startswith("/api/"):
                self._json({"status": "error", "message": f"未知接口 {path}"}, 404)
            else:
                self._static(path)
        except svc.ApiError as exc:
            self._error(exc)
        except Exception as exc:  # 运行异常显式返回 error，不吞掉
            self._json({"status": "error", "error": "runtime_error", "message": f"{type(exc).__name__}: {exc}"}, 500)

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)
        try:
            body = self._body()
            if path == "/api/product-research":
                self._json(svc.product_research(body))
            elif path == "/api/supply-chain/replenishment":
                self._json(svc.SUPPLY.replenishment(body))
            elif path == "/api/supply-chain/suppliers":
                self._json(svc.SUPPLY.suppliers(str(body.get("sku_key") or "store-A_T恤_白_M")))
            elif path in ("/api/supply-chain/purchase-orders", "/api/supply-chain/drafts"):
                self._json(svc.SUPPLY.build_and_submit(body))
            elif path == "/api/supply-chain/approvals/decide":
                self._json(svc.SUPPLY.decide(body))
            elif path == "/api/supply-chain/erp/execute":
                self._json(svc.SUPPLY.execute_erp(body))
            elif path == "/api/supply-chain/reset":
                with svc.SUPPLY.lock:
                    svc.SUPPLY.reset()
                self._json({"status": "ok", "message": "供应链演示状态已重置（内存草稿、审批单、模拟 ERP、审计已清空）",
                            "generation": svc.SUPPLY.generation})
            elif path == "/api/profit-reconciliation":
                self._json(svc.profit_reconciliation({k: str(v) for k, v in body.items() if v is not None}))
            else:
                self._json({"status": "error", "message": f"未知接口 {path}"}, 404)
        except svc.ApiError as exc:
            self._error(exc)
        except Exception as exc:
            self._json({"status": "error", "error": "runtime_error", "message": f"{type(exc).__name__}: {exc}"}, 500)


ALLOWED_HOSTS = ("127.0.0.1", "localhost", "0.0.0.0")


def make_server(host: str = "127.0.0.1", port: int = 8508) -> ThreadingHTTPServer:
    if host not in ALLOWED_HOSTS:
        raise ValueError("仅允许监听 127.0.0.1、localhost 或 0.0.0.0")
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    return httpd


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="跨境电商 Agent 平台 · 路线 A 本地 Web 演示（离线）")
    parser.add_argument("--port", type=int, default=8508)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args(argv)
    httpd = make_server(args.host, args.port)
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
