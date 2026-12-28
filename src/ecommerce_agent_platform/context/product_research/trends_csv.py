"""严格导入并汇总 Google Trends 官方周度 CSV（支持英文与中文官方格式，仅 US，导入非实时，不写缓存）。

公共实现位于包内，供 Web 服务跨目录导入；scripts/trends_csv.py 保留原 CLI 与导入兼容。
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.context.product_research.providers import GoogleTrendsProvider

EXPECTED_REGION = "United States"
EXPECTED_REGIONS = ("United States", "美国")
EXPECTED_GEO = "US"
EXPECTED_MARKETPLACE = "US"
MIN_WEEKS = 6
IMPORT_SOURCE = "google_trends_csv"

_CATEGORY_PREFIXES = ("Category:", "类别：", "类别:")
_WEEK_HEADERS = ("Week", "周")
_HEADER_COL_RE = re.compile(r"^(.+): \(([^()]+)\)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_INT_RE = re.compile(r"^(?:0|[1-9]\d*)$")


class TrendsCsvError(ValueError):
    """Google Trends 官方 CSV 校验失败。"""


def parse_csv_text(text: str, keyword: str) -> list[dict[str, Any]]:
    """严格解析 Google Trends 官方周度 CSV 文本（不读写磁盘），返回按周连续的 points 列表。

    校验规则：
    - 接受英文与中文官方格式：可选前置 `Category: ...` / `类别：...` 行与空行，随后严格两列表头
      `Week` 与 `<keyword>: (United States)`，或 `周` 与 `<keyword>: (美国)`。
    - 拒绝缺失地区、错地区（非 United States / 美国）、关键词不匹配或多余列。
    - 至少 6 周连续日期（YYYY-MM-DD，相邻两行严格间隔 7 天）。
    - 热度值须为 0-100 整数，拒绝空值、`<1`、小数、负数或越界值。
    """
    expected_keyword = (keyword or "").strip()
    if not expected_keyword:
        raise TrendsCsvError("关键词不能为空")

    if not isinstance(text, str):
        raise TrendsCsvError("CSV 文本内容须为字符串")

    cleaned_text = text.removeprefix("\ufeff")
    try:
        indexed_rows = list(enumerate(csv.reader(io.StringIO(cleaned_text, newline="")), start=1))
    except csv.Error as exc:
        raise TrendsCsvError(f"CSV 格式解析失败：{exc}") from exc

    if not indexed_rows:
        raise TrendsCsvError("CSV 内容为空，缺少 Week/周 表头与数据")

    header_idx: int | None = None
    seen_category = False
    for idx, (line_no, row) in enumerate(indexed_rows):
        if not row or (len(row) == 1 and row[0].strip() == ""):
            continue
        if len(row) == 1 and row[0].startswith(_CATEGORY_PREFIXES):
            if seen_category:
                raise TrendsCsvError(f"第 {line_no} 行出现重复 Category/类别 前置行")
            seen_category = True
            continue
        if row[0] in _WEEK_HEADERS:
            header_idx = idx
            break
        raise TrendsCsvError(
            f"第 {line_no} 行不符合 Google Trends 官方周度 CSV 表头格式（首列须为 Week 或 周），收到 {row!r}"
        )

    if header_idx is None:
        raise TrendsCsvError("未找到 Google Trends 官方表头行（首列须为 Week 或 周）")

    header_line_no, header = indexed_rows[header_idx]
    if len(header) != 2:
        raise TrendsCsvError(
            f"第 {header_line_no} 行表头须严格为 2 列（Week/周 与 <keyword>: (United States)/(美国)），"
            f"实际为 {len(header)} 列：{header!r}"
        )

    col_match = _HEADER_COL_RE.fullmatch(header[1])
    if col_match is None:
        raise TrendsCsvError(
            f"第 {header_line_no} 行第 2 列缺失地区标识或格式非法，"
            f"须为 `<keyword>: (United States)` 或 `<keyword>: (美国)`，收到 {header[1]!r}"
        )

    header_keyword, region = col_match.group(1), col_match.group(2)
    if region not in EXPECTED_REGIONS:
        allowed_regions = " / ".join(EXPECTED_REGIONS)
        raise TrendsCsvError(
            f"地区不匹配（拒绝错地区数据）：仅允许 {allowed_regions}，收到 {region!r}"
        )

    if header_keyword != header_keyword.strip() or header_keyword.lower() != expected_keyword.lower():
        raise TrendsCsvError(
            f"关键词不匹配：期望 {expected_keyword!r}，CSV 列为 {header_keyword!r}"
        )

    data_rows = indexed_rows[header_idx + 1 :]
    while data_rows and not data_rows[-1][1]:
        data_rows.pop()

    points: list[dict[str, Any]] = []
    prev_date: date | None = None
    for line_no, row in data_rows:
        if len(row) != 2:
            raise TrendsCsvError(
                f"第 {line_no} 行列数异常：须严格为 2 列，实际为 {len(row)} 列（{row!r}）"
            )

        raw_date = row[0].strip()
        if not raw_date:
            raise TrendsCsvError(f"第 {line_no} 行缺失日期（Week/周 列为空）")
        if not _DATE_RE.fullmatch(raw_date):
            raise TrendsCsvError(
                f"第 {line_no} 行日期格式非法：须为 ISO 格式 YYYY-MM-DD，收到 {row[0]!r}"
            )
        try:
            current_date = date.fromisoformat(raw_date)
        except ValueError as exc:
            raise TrendsCsvError(f"第 {line_no} 行日期无效：{raw_date!r}") from exc

        if prev_date is not None:
            delta = current_date - prev_date
            if delta != timedelta(days=7):
                raise TrendsCsvError(
                    f"第 {line_no} 行周序列不连续：上一周为 {prev_date.isoformat()}，"
                    f"当前为 {current_date.isoformat()}（间隔 {delta.days} 天，须严格为 7 天）"
                )
        prev_date = current_date

        raw_value = row[1].strip()
        if not raw_value:
            raise TrendsCsvError(f"第 {line_no} 行（{raw_date}）缺失热度值")
        if not _INT_RE.fullmatch(raw_value):
            raise TrendsCsvError(
                f"第 {line_no} 行（{raw_date}）热度值须为 0-100 整数，收到 {row[1]!r}"
            )
        value = int(raw_value)
        if not (0 <= value <= 100):
            raise TrendsCsvError(
                f"第 {line_no} 行（{raw_date}）热度值超出 0-100 范围：{value}"
            )

        points.append({"date": current_date.isoformat(), "value": value})

    if len(points) < MIN_WEEKS:
        raise TrendsCsvError(
            f"有效连续周数据不足：至少需要 {MIN_WEEKS} 周，实际仅 {len(points)} 周"
        )

    return points


def parse_google_trends_csv(csv_path: str | Path, keyword: str) -> list[dict[str, Any]]:
    """严格解析 Google Trends 官方周度 CSV 文件（支持英文与中文官方格式），返回按周连续的 points 列表。"""
    expected_keyword = (keyword or "").strip()
    if not expected_keyword:
        raise TrendsCsvError("关键词不能为空")

    file_path = Path(csv_path)
    if not file_path.exists():
        raise TrendsCsvError(f"CSV 文件不存在：{file_path}")
    if not file_path.is_file():
        raise TrendsCsvError(f"路径不是文件：{file_path}")

    try:
        with file_path.open("r", encoding="utf-8-sig", newline="") as handle:
            text = handle.read()
    except UnicodeDecodeError as exc:
        raise TrendsCsvError(f"CSV 文件编码非法（须为 UTF-8）：{exc}") from exc
    except OSError as exc:
        raise TrendsCsvError(f"无法读取 CSV 文件：{exc}") from exc

    return parse_csv_text(text, expected_keyword)


def _summarize_points(
    points: list[dict[str, Any]],
    keyword: str,
    *,
    source_path: str | None = None,
) -> dict[str, Any]:
    timeframe = f"{points[0]['date']}..{points[-1]['date']}"
    summary = GoogleTrendsProvider()._summarize(
        keyword,
        points,
        source=IMPORT_SOURCE,
        geo=EXPECTED_GEO,
        timeframe=timeframe,
        marketplace=EXPECTED_MARKETPLACE,
    )
    payload: dict[str, Any] = {
        **summary,
        "mode": "导入（非实时）",
        "is_realtime": False,
        "imported": True,
        "simulated": False,
        "cached": False,
        "cache_written": False,
    }
    if source_path is not None:
        payload["source_path"] = source_path
    payload["note"] = (
        "Google Trends 官方 CSV 导入数据（明确为导入非实时，未执行在线请求、未写入缓存）；"
        "数值为相对热度指数 0-100，非实际销量"
    )
    return payload


def summarize_csv_text(text: str, keyword: str) -> dict[str, Any]:
    """解析 CSV 字符串并复用 GoogleTrendsProvider._summarize 生成导入结果（不读写磁盘、不写缓存）。"""
    clean_keyword = (keyword or "").strip()
    points = parse_csv_text(text, clean_keyword)
    return _summarize_points(points, clean_keyword)


def summarize_google_trends_csv(csv_path: str | Path, keyword: str) -> dict[str, Any]:
    """解析 CSV 文件并复用 GoogleTrendsProvider._summarize 生成导入结果（不写缓存）。"""
    clean_keyword = (keyword or "").strip()
    points = parse_google_trends_csv(csv_path, clean_keyword)
    return _summarize_points(points, clean_keyword, source_path=str(Path(csv_path)))


