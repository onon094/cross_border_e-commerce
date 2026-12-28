"""严格导入并汇总 Google Trends 官方周度 CSV（支持英文与中文官方格式，仅 US，导入非实时，不写缓存）。

用法示例：
    python -X utf8 scripts/trends_csv.py path/to/multiTimeline.csv "pet water fountain"
    python -X utf8 scripts/trends_csv.py --csv path/to/multiTimeline.csv --keyword "pet water fountain"

公共实现已移入 ecommerce_agent_platform.context.product_research.trends_csv，
本文件保留原 CLI，并 re-export 公共名称以兼容既有导入。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from ecommerce_agent_platform.context.product_research.trends_csv import (  # noqa: E402,F401
    EXPECTED_GEO,
    EXPECTED_MARKETPLACE,
    EXPECTED_REGION,
    EXPECTED_REGIONS,
    IMPORT_SOURCE,
    MIN_WEEKS,
    TrendsCsvError,
    parse_csv_text,
    parse_google_trends_csv,
    summarize_csv_text,
    summarize_google_trends_csv,
)

__all__ = [
    "EXPECTED_GEO",
    "EXPECTED_MARKETPLACE",
    "EXPECTED_REGION",
    "EXPECTED_REGIONS",
    "IMPORT_SOURCE",
    "MIN_WEEKS",
    "TrendsCsvError",
    "parse_csv_text",
    "parse_google_trends_csv",
    "summarize_csv_text",
    "summarize_google_trends_csv",
    "main",
]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "严格读取 Google Trends 官方周度 CSV（支持英文 Week/<keyword>: (United States) "
            "与中文 周/<keyword>: (美国) 两列），输出汇总 JSON（导入非实时，不写缓存）。"
        )
    )
    parser.add_argument("csv_path", nargs="?", help="Google Trends 官方 CSV 文件路径")
    parser.add_argument("keyword", nargs="?", help="目标关键词（对应列 <keyword>: (United States) 或 <keyword>: (美国)）")
    parser.add_argument("--csv", "--path", dest="csv_opt", help="Google Trends 官方 CSV 文件路径")
    parser.add_argument("--keyword", "-k", dest="keyword_opt", help="目标关键词")
    return parser


def _resolve_cli_args(parser: argparse.ArgumentParser, argv: list[str] | None) -> tuple[str, str]:
    args = parser.parse_args(argv)
    positionals = [p for p in (args.csv_path, args.keyword) if p is not None]

    csv_path: str | None = args.csv_opt
    keyword: str | None = args.keyword_opt

    if csv_path is not None and keyword is not None:
        if positionals:
            parser.error("已通过 --csv/--keyword 指定参数，请勿再传入位置参数")
    elif csv_path is not None:
        if len(positionals) > 1:
            parser.error("已通过 --csv 指定路径，最多只能再传入 1 个关键词位置参数")
        if len(positionals) == 1:
            keyword = positionals[0]
    elif keyword is not None:
        if len(positionals) > 1:
            parser.error("已通过 --keyword 指定关键词，最多只能再传入 1 个路径位置参数")
        if len(positionals) == 1:
            csv_path = positionals[0]
    else:
        if len(positionals) == 2:
            csv_path, keyword = positionals
        elif len(positionals) == 1:
            csv_path = positionals[0]

    if not csv_path or not csv_path.strip():
        parser.error("缺少 CSV 文件路径参数（位置参数 csv_path 或 --csv/--path）")
    if not keyword or not keyword.strip():
        parser.error("缺少关键词参数（位置参数 keyword 或 --keyword/-k）")

    return csv_path, keyword.strip()


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = _build_parser()
    csv_path, keyword = _resolve_cli_args(parser, argv)
    try:
        payload = summarize_google_trends_csv(csv_path, keyword)
    except TrendsCsvError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
