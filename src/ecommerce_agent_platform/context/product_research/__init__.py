"""选品调研 Agent MVP（Dev B 独占模块）。"""
from .money import Money, format_money, format_percent, to_decimal, cents_to_decimal
from .models import Candidate, TrendSeries, TrendPoint, SourceStatus
from .profit import calculate_profit, ProfitResult
from .scoring import score_dimensions, ScoreResult, WEIGHTS
from .providers import AmazonSearchCrawler, GoogleTrendsProvider, collect_sources, ProviderError
from .pipeline import ResearchInput, ResearchResult, run_research, export_markdown, STEP_NAMES

__all__ = ["Money", "format_money", "format_percent", "to_decimal", "cents_to_decimal",
           "Candidate", "TrendSeries", "TrendPoint", "SourceStatus",
           "calculate_profit", "ProfitResult", "score_dimensions", "ScoreResult", "WEIGHTS",
           "AmazonSearchCrawler", "GoogleTrendsProvider", "collect_sources", "ProviderError",
           "ResearchInput", "ResearchResult", "run_research", "export_markdown", "STEP_NAMES"]
