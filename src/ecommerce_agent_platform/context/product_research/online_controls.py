"""在线选品采集的合规控制组件（限频、冷却、本地 SQLite TTL 缓存、代理诊断、错误分类）。

设计原则：
- 仅使用 Python 标准库（sqlite3 / threading / time / email.utils / json / urllib）。
- 遵守站点访问规则：不对 403/404/429/验证码做重试或绕过；尊重 Retry-After 并设置冷却期。
- 支持进程级代理模式 PR_PROXY_MODE（auto / system / env / direct），不修改系统代理、不静默绕过、不关闭 TLS。
- 缓存仅保存成功、非空的真实在线结果（不含 Cookie、Token、响应头或凭据），并保留原始 collected_at。
- 默认缓存文件位于 var/online_research_cache.sqlite3（已加入 .gitignore，不提交 Git）。
"""
from __future__ import annotations

import email.utils
import errno
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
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
ERROR_CONNECTION_REFUSED = "connection_refused"
ERROR_NETWORK = "network_error"
ERROR_PARSE = "parse_error"
ERROR_EMPTY = "empty_result"
ERROR_UNSUPPORTED_MARKETPLACE = "unsupported_marketplace"
ERROR_COOLDOWN = "cooldown_active"
ERROR_INVALID_ASIN = "invalid_asin"
ERROR_ASIN_MISMATCH = "asin_mismatch"

VALID_PROXY_MODES = frozenset({"auto", "system", "env", "direct"})

DEFAULT_MIN_INTERVALS: dict[str, float] = {
    "amazon": 2.0,
    "amazon_detail": 3.0,
    "google_trends": 5.0,
}
DEFAULT_CACHE_TTLS: dict[str, int] = {
    "amazon": 3600,
    "amazon_detail": 3600,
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


def sanitize_proxy_url(raw: str | None) -> str | None:
    """脱敏代理 URL：剥离 user:pass@ 凭据，仅保留 scheme://host[:port]。"""
    text = (raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "http://" + text
    try:
        parsed = urllib.parse.urlsplit(text)
    except Exception:
        return "<invalid-proxy>"
    host = parsed.hostname
    if not host:
        return "<invalid-proxy>"
    scheme = (parsed.scheme or "http").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        return f"{scheme}://{host}:<invalid-port>"
    return f"{scheme}://{host}:{port}" if port is not None else f"{scheme}://{host}"


def _proxy_endpoint(raw: str | None) -> tuple[str, str, int | None] | None:
    safe = sanitize_proxy_url(raw)
    if not safe or safe.startswith("<") or "<invalid-port>" in safe:
        return None
    parsed = urllib.parse.urlsplit(safe)
    return (parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port)


def get_proxy_mode(override: str | None = None) -> str:
    raw = (override if override is not None else os.environ.get("PR_PROXY_MODE")) or "auto"
    mode = raw.strip().lower()
    if mode not in VALID_PROXY_MODES:
        return "auto"
    return mode


def get_env_proxies() -> dict[str, str]:
    """读取进程环境变量中的代理（HTTPS_PROXY / HTTP_PROXY / ALL_PROXY），保留原值供请求使用。"""
    out: dict[str, str] = {}
    for scheme, keys in (
        ("https", ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")),
        ("http", ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")),
    ):
        for key in keys:
            val = (os.environ.get(key) or "").strip()
            if val:
                out[scheme] = val
                break
    return out


def get_system_proxies() -> dict[str, str]:
    """读取操作系统代理设置（不修改系统设置、不优先读取环境变量）。"""
    proxies: dict[str, str] = {}
    try:
        if sys.platform == "win32" and hasattr(urllib.request, "getproxies_registry"):
            proxies = dict(urllib.request.getproxies_registry())
        elif sys.platform == "darwin" and hasattr(urllib.request, "getproxies_macosx_sysconf"):
            proxies = dict(urllib.request.getproxies_macosx_sysconf())
    except Exception:
        proxies = {}
    out: dict[str, str] = {}
    for scheme in ("https", "http"):
        val = (proxies.get(scheme) or "").strip()
        if val:
            if "://" not in val:
                val = "http://" + val
            out[scheme] = val
    return out


def resolve_proxies(proxy_mode: str | None = None) -> tuple[str, str, dict[str, str]]:
    """按进程级代理模式解析生效代理：(selected_mode, effective_source, proxies_dict)。"""
    mode = get_proxy_mode(proxy_mode)
    if mode == "direct":
        return mode, "direct", {}
    env_p = get_env_proxies()
    sys_p = get_system_proxies()
    if mode == "system":
        return mode, ("system" if sys_p else "none"), sys_p
    if mode == "env":
        return mode, ("env" if env_p else "none"), env_p
    # auto: 与 Python urllib/requests 默认优先级一致（环境变量优先，其次系统代理）
    if env_p:
        return mode, "env", env_p
    if sys_p:
        return mode, "system", sys_p
    return mode, "none", {}


def diagnose_proxy_config(proxy_mode: str | None = None) -> dict[str, Any]:
    """生成脱敏代理诊断信息，自动检测环境变量代理与系统代理冲突（不写死端口）。"""
    selected_mode, effective_source, effective = resolve_proxies(proxy_mode)
    env_p = get_env_proxies()
    sys_p = get_system_proxies()
    env_url = env_p.get("https") or env_p.get("http")
    sys_url = sys_p.get("https") or sys_p.get("http")
    eff_url = effective.get("https") or effective.get("http")
    env_ep = _proxy_endpoint(env_url)
    sys_ep = _proxy_endpoint(sys_url)
    conflict = bool(env_ep and sys_ep and env_ep != sys_ep)
    hint = None
    if conflict:
        hint = (
            f"检测到代理冲突：环境变量代理为 {sanitize_proxy_url(env_url)}，"
            f"系统代理为 {sanitize_proxy_url(sys_url)}。"
            "若当前请求报连接拒绝，请在启动时显式指定 --proxy-mode system 或 PR_PROXY_MODE=system，"
            "或更正当前进程 HTTP_PROXY/HTTPS_PROXY 环境变量。"
        )
    elif selected_mode == "env" and not env_p:
        hint = "当前指定 PR_PROXY_MODE=env，但进程未设置 HTTP_PROXY/HTTPS_PROXY。"
    elif selected_mode == "system" and not sys_p:
        hint = "当前指定 PR_PROXY_MODE=system，但未检测到操作系统代理。"
    return {
        "selected_mode": selected_mode,
        "effective_source": effective_source,
        "effective_proxy": sanitize_proxy_url(eff_url),
        "env_proxy": sanitize_proxy_url(env_url),
        "system_proxy": sanitize_proxy_url(sys_url),
        "conflict_detected": conflict,
        "hint": hint,
    }


def build_proxy_opener(proxy_mode: str | None = None):
    """构造遵守所选代理配置且保持默认 TLS 校验的 urllib opener 与 proxies 字典。"""
    _mode, source, proxies = resolve_proxies(proxy_mode)
    if source == "direct":
        handler = urllib.request.ProxyHandler({})
    elif proxies:
        handler = urllib.request.ProxyHandler(proxies)
    else:
        # 未配置代理时也明确传递空映射，避免隐式读取意外状态；TLS 校验始终保持默认开启
        handler = urllib.request.ProxyHandler({})
    director = urllib.request.build_opener(handler)

    def _open(req: urllib.request.Request, timeout: float = 15.0):
        return director.open(req, timeout=timeout)

    return _open, (dict(proxies) if proxies else None)


def is_connection_refused(exc: BaseException) -> bool:
    if isinstance(exc, ConnectionRefusedError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, ConnectionRefusedError):
        return True
    err_no = getattr(exc, "errno", None)
    if err_no in {errno.ECONNREFUSED, 10061}:
        return True
    reason = getattr(exc, "reason", None)
    if getattr(reason, "errno", None) in {errno.ECONNREFUSED, 10061}:
        return True
    winerr = getattr(exc, "winerror", None) or getattr(reason, "winerror", None)
    if winerr == 10061:
        return True
    text = str(exc).lower()
    return ("10061" in text) or ("connection refused" in text) or ("积极拒绝" in text)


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
        "amazon_detail": "PR_AMAZON_DETAIL_MIN_INTERVAL_S",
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
        self._hits = 0
        self._misses = 0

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
                    self._misses += 1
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
                    self._misses += 1
                    return None
                payload_json, collected_at, stored_at, ttl_seconds = row
                if self._wall_clock() - float(stored_at) > float(ttl_seconds):
                    self._misses += 1
                    return None
                payload = json.loads(payload_json)
                if not payload:
                    self._misses += 1
                    return None
                self._hits += 1
                return payload, str(collected_at)
        except Exception:
            with self._lock:
                self._misses += 1
            return None

    def stats(self) -> dict[str, Any]:
        """返回脱敏缓存统计（不含载荷内容、Cookie 或凭据）。"""
        exists = self.db_path.is_file()
        entry_count = 0
        if exists:
            try:
                with self._lock:
                    conn = self._connect()
                    try:
                        self._ensure_schema(conn)
                        row = conn.execute("SELECT COUNT(*) FROM online_research_cache").fetchone()
                        entry_count = int(row[0]) if row else 0
                    finally:
                        conn.close()
            except Exception:
                entry_count = 0
        with self._lock:
            return {
                "db_path": str(self.db_path),
                "exists": exists,
                "entry_count": entry_count,
                "hits": self._hits,
                "misses": self._misses,
            }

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
