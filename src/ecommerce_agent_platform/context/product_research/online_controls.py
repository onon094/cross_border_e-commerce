"""在线选品采集的合规控制组件（限频、冷却、本地 SQLite TTL 缓存、错误分类）。

设计原则：
- 仅使用 Python 标准库（sqlite3 / threading / time / email.utils / json）。
- 遵守站点访问规则：不对 403/404/429/验证码做重试或绕过；尊重 Retry-After 并设置冷却期。
- 缓存仅保存成功、非空的真实在线结果（不含 Cookie、Token、响应头或凭据），并保留原始 collected_at。
- 默认缓存文件位于 var/online_research_cache.sqlite3（已加入 .gitignore，不提交 Git）。
"""
from __future__ import annotations

import email.utils
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 允许的在线采集错误码（结构化分类）
ERROR_OK = "ok"
ERROR_RATE_LIMITED = "http_429_rate_limited"
ERROR_SERVICE_UNAVAILABLE = "http_503_service_unavailable"
ERROR_CAPTCHA_OR_BOT = "captcha_or_bot_check"
ERROR_MISSING_DEPENDENCY = "missing_dependency"
ERROR_HTTP = "http_error"
ERROR_TIMEOUT = "timeout"
ERROR_NETWORK = "network_error"
ERROR_PARSE = "parse_error"
ERROR_EMPTY = "empty_result"
ERROR_UNSUPPORTED_MARKETPLACE = "unsupported_marketplace"
ERROR_COOLDOWN = "cooldown_active"

DEFAULT_MIN_INTERVALS: dict[str, float] = {
    "amazon": 2.0,
    "google_trends": 5.0,
}
DEFAULT_CACHE_TTLS: dict[str, int] = {
    "amazon": 3600,
    "google_trends": 21600,
}
DEFAULT_429_COOLDOWN_S = 60.0
MAX_RETRY_AFTER_CAP_S = 3600


@dataclass(frozen=True)
class SourceErrorInfo:
    code: str
    message: str
    http_status: int | None = None
    retry_after_seconds: int | None = None
    dependency_missing: str | None = None
    elapsed_ms: int | None = None


def default_cache_path() -> Path:
    env_path = (os.environ.get("PR_ONLINE_CACHE_PATH") or "").strip()
    if env_path:
        return Path(env_path).expanduser()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent / "var" / "online_research_cache.sqlite3"
    return here.parents[3] / "var" / "online_research_cache.sqlite3"


def cache_enabled_by_env() -> bool:
    flag = (os.environ.get("PR_ONLINE_CACHE_DISABLED") or "").strip().lower()
    return flag not in {"1", "true", "yes", "on"}


def parse_retry_after(headers: Any) -> int | None:
    """解析 HTTP Retry-After（支持秒数或 HTTP-date），上限截断避免异常大值。"""
    if not headers:
        return None
    raw = None
    if hasattr(headers, "get"):
        raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return min(max(0, int(text)), MAX_RETRY_AFTER_CAP_S)
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = int((dt - datetime.now(timezone.utc)).total_seconds())
        return min(max(0, delta), MAX_RETRY_AFTER_CAP_S)
    except Exception:
        return None


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


def get_source_min_interval(source: str) -> float:
    env_map = {
        "amazon": "PR_AMAZON_MIN_INTERVAL_S",
        "google_trends": "PR_TRENDS_MIN_INTERVAL_S",
    }
    base = DEFAULT_MIN_INTERVALS.get(source, 2.0)
    env_name = env_map.get(source)
    return _env_float(env_name, base) if env_name else base


def get_source_cache_ttl(source: str) -> int:
    global_ttl = (os.environ.get("PR_ONLINE_CACHE_TTL_S") or "").strip()
    if global_ttl:
        return _env_int("PR_ONLINE_CACHE_TTL_S", DEFAULT_CACHE_TTLS.get(source, 3600))
    return DEFAULT_CACHE_TTLS.get(source, 3600)


class SourceRateLimiter:
    """线程安全的按源最小间隔限频与 429 冷却控制。"""

    def __init__(
        self,
        min_intervals: dict[str, float] | None = None,
        *,
        clock=time.monotonic,
        sleeper=time.sleep,
    ) -> None:
        self._min_intervals = dict(DEFAULT_MIN_INTERVALS)
        if min_intervals:
            self._min_intervals.update(min_intervals)
        self._clock = clock
        self._sleeper = sleeper
        self._lock = threading.Lock()
        self._last_request_at: dict[str, float] = {}
        self._cooldown_until: dict[str, float] = {}
        self._cooldown_reason: dict[str, str] = {}

    def check_cooldown(self, source: str) -> int | None:
        """若源处于冷却期，返回剩余整秒数；否则返回 None。"""
        with self._lock:
            until = self._cooldown_until.get(source)
            if until is None:
                return None
            remaining = until - self._clock()
            if remaining <= 0:
                self._cooldown_until.pop(source, None)
                self._cooldown_reason.pop(source, None)
                return None
            return max(1, int(remaining + 0.999))

    def set_cooldown(self, source: str, seconds: float, reason: str = "http_429_rate_limited") -> None:
        duration = max(0.0, min(float(seconds), float(MAX_RETRY_AFTER_CAP_S)))
        if duration <= 0:
            return
        with self._lock:
            self._cooldown_until[source] = self._clock() + duration
            self._cooldown_reason[source] = reason

    def wait_turn(self, source: str) -> float:
        """确保距同源上次请求至少间隔 min_interval 秒，返回实际等待秒数。"""
        interval = self._min_intervals.get(source)
        if interval is None:
            interval = get_source_min_interval(source)
        if interval <= 0:
            with self._lock:
                self._last_request_at[source] = self._clock()
            return 0.0
        with self._lock:
            now = self._clock()
            last = self._last_request_at.get(source)
            wait = 0.0 if last is None else max(0.0, interval - (now - last))
            if wait > 0:
                self._sleeper(wait)
                now = self._clock()
            self._last_request_at[source] = now
            return wait


class OnlineResearchCache:
    """本地 SQLite TTL 缓存（仅保存脱敏后的真实在线结果，绝不存凭据或 Cookie）。"""

    def __init__(
        self,
        db_path: Path | str | None = None,
        ttls: dict[str, int] | None = None,
        *,
        wall_clock=time.time,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_cache_path()
        self._ttls = dict(DEFAULT_CACHE_TTLS)
        if ttls:
            self._ttls.update(ttls)
        self._wall_clock = wall_clock
        self._lock = threading.Lock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._initialized:
            return
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS online_research_cache (
                source TEXT NOT NULL,
                marketplace TEXT NOT NULL,
                keyword_norm TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                collected_at TEXT NOT NULL,
                stored_at REAL NOT NULL,
                ttl_seconds INTEGER NOT NULL,
                PRIMARY KEY (source, marketplace, keyword_norm, timeframe)
            )
            """
        )
        conn.commit()
        self._initialized = True

    @staticmethod
    def normalize_key(source: str, marketplace: str, keyword: str, timeframe: str = "") -> tuple[str, str, str, str]:
        return (
            (source or "").strip().lower(),
            (marketplace or "").strip().upper(),
            " ".join((keyword or "").strip().lower().split()),
            (timeframe or "").strip().lower(),
        )

    def get(self, source: str, marketplace: str, keyword: str, timeframe: str = "") -> tuple[Any, str] | None:
        """命中未过期缓存时返回 (payload, original_collected_at)；未命中/损坏/过期返回 None。"""
        key = self.normalize_key(source, marketplace, keyword, timeframe)
        try:
            with self._lock:
                if not self.db_path.is_file():
                    return None
                conn = self._connect()
                try:
                    self._ensure_schema(conn)
                    row = conn.execute(
                        """
                        SELECT payload_json, collected_at, stored_at, ttl_seconds
                        FROM online_research_cache
                        WHERE source = ? AND marketplace = ? AND keyword_norm = ? AND timeframe = ?
                        """,
                        key,
                    ).fetchone()
                finally:
                    conn.close()
            if not row:
                return None
            payload_json, collected_at, stored_at, ttl_seconds = row
            if self._wall_clock() - float(stored_at) > float(ttl_seconds):
                return None
            payload = json.loads(payload_json)
            if not payload:
                return None
            return payload, str(collected_at)
        except Exception:
            return None

    def set(
        self,
        source: str,
        marketplace: str,
        keyword: str,
        payload: Any,
        collected_at: str,
        *,
        timeframe: str = "",
        ttl_seconds: int | None = None,
    ) -> None:
        """仅缓存非空真实在线结果；写失败不影响主查询流程。"""
        if not payload:
            return
        key = self.normalize_key(source, marketplace, keyword, timeframe)
        ttl = int(ttl_seconds if ttl_seconds is not None else self._ttls.get(key[0], get_source_cache_ttl(key[0])))
        if ttl <= 0:
            return
        try:
            serialized = json.dumps(payload, ensure_ascii=False)
            with self._lock:
                conn = self._connect()
                try:
                    self._ensure_schema(conn)
                    conn.execute(
                        """
                        INSERT INTO online_research_cache
                            (source, marketplace, keyword_norm, timeframe, payload_json, collected_at, stored_at, ttl_seconds)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source, marketplace, keyword_norm, timeframe) DO UPDATE SET
                            payload_json = excluded.payload_json,
                            collected_at = excluded.collected_at,
                            stored_at = excluded.stored_at,
                            ttl_seconds = excluded.ttl_seconds
                        """,
                        (*key, serialized, str(collected_at), float(self._wall_clock()), ttl),
                    )
                    conn.commit()
                finally:
                    conn.close()
        except Exception:
            return


_DEFAULT_RATE_LIMITER = SourceRateLimiter()
_DEFAULT_CACHE_LOCK = threading.Lock()
_DEFAULT_CACHE: OnlineResearchCache | None = None


def get_default_rate_limiter() -> SourceRateLimiter:
    return _DEFAULT_RATE_LIMITER


def get_default_cache() -> OnlineResearchCache | None:
    if not cache_enabled_by_env():
        return None
    global _DEFAULT_CACHE
    with _DEFAULT_CACHE_LOCK:
        if _DEFAULT_CACHE is None:
            _DEFAULT_CACHE = OnlineResearchCache()
        return _DEFAULT_CACHE


def reset_default_controls() -> None:
    """仅供测试重置默认限频器/缓存句柄。"""
    global _DEFAULT_RATE_LIMITER, _DEFAULT_CACHE
    with _DEFAULT_CACHE_LOCK:
        _DEFAULT_RATE_LIMITER = SourceRateLimiter()
        _DEFAULT_CACHE = None
