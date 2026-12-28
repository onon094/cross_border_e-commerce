"""04-B-17-1 只验真实 Google Trends CSV（集成）。

替身清单（隔离外部依赖，不调真实接口/付费接口/模型）：
- providers.GoogleTrendsProvider.fetch：替身，仅断言未调用（CSV 分支不请求 Google）。
- providers.AmazonSearchCrawler.search：替身，返回 1 条固定竞品样本。
- research_online._lookup_cached_1688_suppliers：替身，返回 None（1688 无缓存线索）。
模型：本链路不调用大模型，无需替身。
真实 CSV 路径经环境变量 TRENDS_CSV_PATH 传入，未设置时跳过 53 点断言；
禁止硬编码本机路径。趋势值为相对热度指数（0-100），不得当作销量。
"""
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from ecommerce_agent_platform.context.product_research import providers as p
from ecommerce_agent_platform.interface.web import services as svc

SMALL_CSV = (
    "Category: All categories\n\n"
    "Week,pet water fountain: (United States)\n"
    "2026-01-04,20\n2026-01-11,20\n2026-01-18,30\n"
    "2026-01-25,30\n2026-02-01,50\n2026-02-08,50\n"
)
BODY = dict(
    mode="online", keyword="pet water fountain", marketplace="US",
    dimension_scores=dict.fromkeys(("市场需求", "趋势", "竞争", "利润", "供应链"), "80"),
)


def _run(body):
    with patch.object(p.GoogleTrendsProvider, "fetch") as google, patch.object(
        p.AmazonSearchCrawler, "search",
        return_value=[dict(asin="B000TEST01", title="pet water fountain", price="22.00")],
    ) as amazon, patch(
        "ecommerce_agent_platform.interface.web.research_online._lookup_cached_1688_suppliers",
        return_value=None,
    ):
        result = svc.product_research(body)
    return result, google, amazon


def test_small_csv_reaches_step2_and_markdown():
    result, google, amazon = _run(dict(BODY, trends_csv=SMALL_CSV))
    google.assert_not_called()
    amazon.assert_called_once()
    d = result["data"]
    assert 2 in d["executed_steps"]
    trend = d["trend"]
    assert trend["point_count"] == 6
    assert trend["data"][0] == {"date": "2026-01-04", "value": 20}
    assert trend["data"][-1] == {"date": "2026-02-08", "value": 50}
    assert "csv" in trend["source"].lower()
    assert "CSV" in d["steps"][1]["summary"]
    md = svc._render_online_markdown(result, "test")
    assert "CSV" in md
    assert "相对热度指数，非销量" in md


def test_wrong_keyword_rejected_before_amazon():
    with patch.object(p.GoogleTrendsProvider, "fetch") as google, patch.object(
        p.AmazonSearchCrawler, "search", return_value=[]
    ) as amazon:
        with pytest.raises(svc.ApiError):
            svc.product_research(dict(BODY, keyword="other", trends_csv=SMALL_CSV))
    amazon.assert_not_called()
    google.assert_not_called()


@pytest.mark.parametrize("marketplace", ["GB", "DE"])
def test_wrong_marketplace_rejected_before_amazon(marketplace):
    with patch.object(p.GoogleTrendsProvider, "fetch") as google, patch.object(
        p.AmazonSearchCrawler, "search", return_value=[]
    ) as amazon:
        with pytest.raises(svc.ApiError):
            svc.product_research(dict(BODY, marketplace=marketplace, trends_csv=SMALL_CSV))
    amazon.assert_not_called()
    google.assert_not_called()


@pytest.mark.skipif(not os.environ.get("TRENDS_CSV_PATH"),
                    reason="未设置 TRENDS_CSV_PATH，跳过真实 CSV 53 点核对")
def test_real_csv_53_points():
    csv_text = Path(os.environ["TRENDS_CSV_PATH"]).read_text(encoding="utf-8")
    result, google, amazon = _run(dict(BODY, trends_csv=csv_text))
    google.assert_not_called()
    d = result["data"]
    trend = d["trend"]
    assert trend["point_count"] == 53
    assert trend["data"][0] == {"date": "2025-12-28", "value": 20}
    assert trend["data"][-1] == {"date": "2026-12-27", "value": 29}
    assert max(pt["value"] for pt in trend["data"]) == 100
    assert trend["timeframe"] == "2025-12-28..2026-12-27"
    assert trend["source"] == "google_trends_csv"
    assert "非实际销量" in trend["note"]
    assert "53" in d["steps"][1]["summary"] and "CSV" in d["steps"][1]["summary"]
    md = svc._render_online_markdown(result, "test")
    assert "CSV" in md and "相对热度指数，非销量" in md


def test_cross_directory_import_only_src_on_pythonpath(tmp_path):
    """04-B-17-2 跨目录回归：cwd 为临时目录、仅 src 在 PYTHONPATH 时，
    包内 trends_csv 可导入并汇总小样本；Web 文件源码不再引用 scripts.trends_csv。"""
    import subprocess
    import sys

    import ecommerce_agent_platform

    src_dir = Path(ecommerce_agent_platform.__file__).resolve().parents[1]
    web_dir = Path(svc.__file__).resolve().parent
    for name in ("services.py", "server.py"):
        source = (web_dir / name).read_text(encoding="utf-8")
        assert "scripts.trends_csv" not in source, name
        assert "product_research.trends_csv" in source, name

    code = (
        "from ecommerce_agent_platform.context.product_research.trends_csv "
        "import summarize_csv_text, TrendsCsvError\n"
        f"summary = summarize_csv_text({SMALL_CSV!r}, 'pet water fountain')\n"
        "assert summary['point_count'] == 6, summary\n"
        "assert summary['source'] == 'google_trends_csv', summary\n"
        "print('cross-dir ok', summary['point_count'], summary['timeframe'])\n"
    )
    env = dict(os.environ, PYTHONPATH=str(src_dir))
    # 显式 utf-8 解码子进程输出，不依赖全局 PYTHONUTF8（Windows GBK locale 下
    # text=True 默认解码会失败）；errors='replace' 仅防错误日志解码崩溃，
    # stdout 断言内容为 ASCII，不会被吞。
    # 子进程继承父进程的 UTF-8 模式：父进程以 python -X utf8 启动时，
    # 子进程也须带 -X utf8，否则 Windows 下 site.py 读环境 .pth 时
    # 会以 GBK 解码而 UnicodeDecodeError（发生在执行 -c 代码之前）。
    argv = [sys.executable]
    if sys.flags.utf8_mode:
        argv += ["-X", "utf8"]
    argv += ["-c", code]
    proc = subprocess.run(
        argv, cwd=str(tmp_path), env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "cross-dir ok 6" in proc.stdout
