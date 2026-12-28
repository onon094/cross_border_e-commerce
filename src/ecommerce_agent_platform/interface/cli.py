"""跨境电商 Agent 平台 · 选品调研薄层 CLI 入口（ACC-010）。

直接复用与 Web `/api/product-research` 相同的后端服务（services.product_research /
online_controls / tools），不复制任何业务公式或采集逻辑。

示例（Windows PowerShell）：
    $env:PYTHONPATH="src"
    python -X utf8 -m ecommerce_agent_platform.interface.cli ^
        --mode mock --keyword "pet water fountain" --marketplace US ^
        --dataset normal --sale-price 30.00 --fees-total 15.00 ^
        --target-profit 6.00 --actual-quote 8.00 --format json
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable, Sequence

from ecommerce_agent_platform.context.agent_orchestrator.tools import tool_definitions
from ecommerce_agent_platform.context.product_research.online_controls import get_default_cache
from ecommerce_agent_platform.interface.web import services as web_services


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ecommerce_agent_platform.interface.cli",
        description="跨境电商 Agent 平台选品调研 CLI（复用 Web 同一后端服务）",
    )
    parser.add_argument("--mode", choices=("mock", "online"), default="mock")
    parser.add_argument("--keyword", default=None, help="选品关键词（online 模式必填，不允许空值）")
    parser.add_argument("--marketplace", default="US", help="站点代码，如 US")
    parser.add_argument(
        "--dimension",
        choices=("all", "trend", "competitors", "market"),
        default="all",
        help="单工具查询维度（trend / competitors / market）或 all 完整九步",
    )
    parser.add_argument("--dataset", choices=("normal", "missing"), default="normal")
    parser.add_argument("--sale-price", dest="sale_price", default=None, help="售价（mock 缺省 30.00；online 仅显式传入）")
    parser.add_argument("--fees-total", dest="fees_total", default=None, help="非采购费用合计（mock 缺省 15.00；online 仅显式传入）")
    parser.add_argument("--target-profit", dest="target_profit", default=None, help="目标利润（mock 缺省 6.00；online 仅显式传入）")
    parser.add_argument("--actual-quote", dest="actual_quote", default=None, help="实际报价（mock 缺省 8.00；online 仅显式传入）")
    parser.add_argument("--session-id", dest="session_id", default=None)
    parser.add_argument("--format", dest="output_format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--repl", action="store_true", help="启动交互式命令行（支持 /help /tools /clear /cache /exit）")
    return parser


def _render_markdown(payload: dict[str, Any], *, mode: str, dataset: str) -> str:
    if mode == "mock" and (payload.get("dimension") or "all") == "all":
        try:
            return web_services.product_research_markdown(dataset)
        except Exception:
            pass
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    keyword = data.get("keyword") or payload.get("keyword") or ""
    marketplace = data.get("marketplace") or ""
    dimension = data.get("dimension") or payload.get("dimension") or "all"
    overall = data.get("overall_label") or payload.get("overall_label") or "待核实"
    status = payload.get("status") or "pending_verification"
    rec = data.get("recommendation") or payload.get("recommendation") or "待核实"
    sources = data.get("sources") or data.get("statuses") or []
    steps = data.get("steps") or []
    missing = data.get("missing") or data.get("missing_all") or []

    lines = [
        f"# 选品调研 CLI 结果：{keyword}" + (f"（{marketplace} 站）" if marketplace else ""),
        "",
        f"- 模式：{mode}；维度：{dimension}；状态：{status}；总体标注：{overall}",
        "- 分源状态：",
    ]
    if sources:
        for s in sources:
            if not isinstance(s, dict):
                continue
            src = s.get("source") or "unknown"
            st = s.get("status") or "unknown"
            sm = s.get("mode") or "unknown"
            ts = s.get("collected_at") or "待核实"
            reason = s.get("failure_reason") or ""
            tail = f"；原因={reason}" if reason else ""
            lines.append(f"  - {src}：状态={st}；模式={sm}；采集时间={ts}{tail}")
    else:
        lines.append("  - 无")
    if steps:
        lines += ["", "## 执行步骤", ""]
        for step in steps:
            if isinstance(step, dict):
                lines.append(f"### {step.get('index')}. {step.get('name')}（{step.get('status')}）")
                lines.append(str(step.get("summary") or ""))
                lines.append("")
    if missing:
        lines += ["## 缺项与警告", ""]
        lines.extend(f"- {item}" for item in missing)
        lines.append("")
    lines.append(f"## 结论：{rec}")
    return "\n".join(lines) + "\n"


def _run_once(
    args: argparse.Namespace,
    *,
    research_fn: Callable[[dict[str, Any]], dict[str, Any]],
) -> tuple[str, int]:
    keyword = args.keyword
    if args.mode == "online":
        if keyword is None or not str(keyword).strip():
            err = {
                "status": "error",
                "error": "missing_keyword",
                "message": "在线选品必须通过 --keyword 提供非空关键词，未代填演示词。",
            }
            if args.output_format == "json":
                return json.dumps(err, ensure_ascii=False, indent=2) + "\n", 2
            return f"错误（missing_keyword）：{err['message']}\n", 2
    else:
        keyword = "pet water fountain" if keyword is None else str(keyword).strip()
        if not keyword:
            err = {
                "status": "error",
                "error": "missing_keyword",
                "message": "关键词不能为空字符串。",
            }
            if args.output_format == "json":
                return json.dumps(err, ensure_ascii=False, indent=2) + "\n", 2
            return f"错误（missing_keyword）：{err['message']}\n", 2

    body: dict[str, Any] = {
        "mode": args.mode,
        "keyword": keyword,
        "marketplace": args.marketplace,
        "dimension": args.dimension,
    }
    if args.session_id:
        body["session_id"] = args.session_id
    if args.mode == "mock":
        body["dataset"] = args.dataset
        body["sale_price"] = "30.00" if args.sale_price in (None, "") else args.sale_price
        body["fees_total"] = "15.00" if args.fees_total in (None, "") else args.fees_total
        body["target_profit"] = "6.00" if args.target_profit in (None, "") else args.target_profit
        body["actual_quote"] = "8.00" if args.actual_quote in (None, "") else args.actual_quote
    else:
        for key, attr in (
            ("sale_price", "sale_price"),
            ("fees_total", "fees_total"),
            ("target_profit", "target_profit"),
            ("actual_quote", "actual_quote"),
        ):
            val = getattr(args, attr, None)
            if val not in (None, ""):
                body[key] = val

    try:
        payload = research_fn(body)
    except web_services.ApiError as exc:
        err = {"status": "error", "error": exc.code, "message": exc.message}
        if args.output_format == "json":
            return json.dumps(err, ensure_ascii=False, indent=2) + "\n", 2
        return f"错误（{exc.code}）：{exc.message}\n", 2

    if args.output_format == "json":
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    else:
        text = _render_markdown(payload, mode=args.mode, dataset=args.dataset)
    status = payload.get("status")
    exit_code = 1 if status in {"error", "stop"} else 0
    return text, exit_code


def _handle_repl_command(
    line: str,
    history: list[dict[str, str]],
    *,
    mode: str,
    marketplace: str,
    dimension: str,
    dataset: str,
    research_fn: Callable[[dict[str, Any]], dict[str, Any]],
) -> tuple[str | None, bool]:
    cmd = line.strip()
    if cmd in {"/exit", "/quit"}:
        return "已退出。\n", True
    if cmd == "/help":
        return (
            "可用命令：\n"
            "  /help   显示命令帮助\n"
            "  /tools  列出已允许工具与单工具维度\n"
            "  /clear  清空当前会话历史\n"
            "  /cache  查看本地在线缓存统计（不含载荷与凭据）\n"
            "  /exit   退出 CLI\n"
            "直接输入关键词即可按当前模式执行选品查询。\n"
        ), False
    if cmd == "/tools":
        defs = tool_definitions(mode=mode, external_modes=(mode == "online"))
        lines = ["允许的工具清单："]
        for item in defs:
            fn = item.get("function") or {}
            lines.append(f"- {fn.get('name')}：{str(fn.get('description') or '')[:80]}")
        lines.append("单工具维度（agent_product_research.dimension）：all / trend / competitors / market")
        return "\n".join(lines) + "\n", False
    if cmd == "/clear":
        history.clear()
        return "已清空当前 CLI 会话历史。\n", False
    if cmd == "/cache":
        cache = get_default_cache()
        if cache is None:
            return "本地在线缓存已禁用（PR_ONLINE_CACHE_DISABLED）。\n", False
        st = cache.stats()
        return (
            f"缓存文件：{st['db_path']}\n"
            f"文件存在：{st['exists']}；条目数：{st['entry_count']}；命中：{st['hits']}；未命中：{st['misses']}\n"
        ), False
    body: dict[str, Any] = {
        "mode": mode,
        "keyword": cmd,
        "marketplace": marketplace,
        "dimension": dimension,
    }
    if mode == "mock":
        body["dataset"] = dataset
    try:
        payload = research_fn(body)
        out = _render_markdown(payload, mode=mode, dataset=dataset)
    except web_services.ApiError as exc:
        out = f"错误（{exc.code}）：{exc.message}\n"
    history.append({"keyword": cmd, "status": str(out[:60])})
    return out, False


def main(
    argv: Sequence[str] | None = None,
    *,
    research_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    input_fn: Callable[[str], str] = input,
    stdout=None,
) -> int:
    stream = stdout if stdout is not None else sys.stdout
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    fn = research_fn or web_services.product_research

    if args.repl:
        history: list[dict[str, str]] = []
        stream.write("跨境电商 Agent 平台 CLI（输入 /help 查看命令，/exit 退出）\n")
        while True:
            try:
                line = input_fn("> ")
            except EOFError:
                break
            if not line.strip():
                continue
            text, done = _handle_repl_command(
                line,
                history,
                mode=args.mode,
                marketplace=args.marketplace,
                dimension=args.dimension,
                dataset=args.dataset,
                research_fn=fn,
            )
            if text:
                stream.write(text)
            if done:
                break
        return 0

    text, code = _run_once(args, research_fn=fn)
    stream.write(text)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
