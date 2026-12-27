"""Windows 当前用户 DPAPI 加密凭据存储与 ERP 接入配置（04-B-3）。

安全边界：
- 仅使用 Python 标准库 ctypes 调用 Windows Crypt32 DPAPI（CurrentUser 范围），零第三方依赖；
- 加密文件保存在用户本地 %LOCALAPPDATA%\\ecommerce_agent_platform\\erp_credentials.dpapi，严禁提交 Git；
- 所有对外状态/摘要函数严禁返回 app_id、app_secret 或明文凭据；
- 支持更新、清除、停用/启用和重启后复用，且保留独立 DeepSeek 环境变量配置；
- 非 Windows 或离线测试可注入 encrypt_fn / decrypt_fn 替身，避免触碰宿主机 DPAPI。
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sys
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ecommerce_agent_platform.infrastructure.erp.auth_client import (
    ErpAuthConfig,
    ErpAuthConfigError,
    _validate_base_url,
)

DEFAULT_CACHE_TTL_SECONDS = 300
DEFAULT_TENANT_ID = "default"
PROFILE_ENV_VAR = "ERP_CREDENTIAL_PROFILE_PATH"
ALLOWED_TRUST_MODES = frozenset({"system_ca", "ca_bundle", "pinned_cert"})
CRYPTPROTECT_UI_FORBIDDEN = 0x1

EncryptFn = Callable[[bytes], bytes]
DecryptFn = Callable[[bytes], bytes]


class ErpCredentialStoreError(RuntimeError):
    """凭据存储读写或加解密异常（消息严格脱敏）。"""


def default_profile_path() -> Path:
    override = (os.environ.get(PROFILE_ENV_VAR) or "").strip()
    if override:
        return Path(override)
    local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        return Path(local_app) / "ecommerce_agent_platform" / "erp_credentials.dpapi"
    return Path.home() / ".ecommerce_agent_platform" / "erp_credentials.dpapi"


def default_sqlite_cache_path() -> Path:
    override = (os.environ.get("ERP_DATA_SQLITE_PATH") or "").strip()
    if override:
        return Path(override)
    local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        return Path(local_app) / "ecommerce_agent_platform" / "erp_cache.sqlite3"
    return Path.home() / ".ecommerce_agent_platform" / "erp_cache.sqlite3"


def compute_account_scope_id(tenant_id: str, base_url: str, app_id: str) -> str:
    """生成稳定、不可逆的账号隔离标识（绝不在 SQLite 或状态中保存明文 app_id）。"""
    raw = f"{tenant_id.strip()}|{base_url.strip().rstrip('/')}|{app_id.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _normalize_fingerprint(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.replace(":", "").replace(" ", "").strip().upper()
    if not cleaned:
        return None
    if len(cleaned) != 64 or any(c not in "0123456789ABCDEF" for c in cleaned):
        raise ErpCredentialStoreError("证书 SHA256 指纹格式无效（须为 64 位十六进制字符）")
    return ":".join(cleaned[i:i + 2] for i in range(0, 64, 2))


def _windows_dpapi_crypt(data: bytes, *, protect: bool) -> bytes:
    if sys.platform != "win32":
        raise ErpCredentialStoreError("当前系统不支持 Windows DPAPI 加密存储")
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()

    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            "ecommerce_agent_platform_erp",
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
    if not ok:
        action = "加密" if protect else "解密"
        raise ErpCredentialStoreError(f"Windows DPAPI {action}失败（请确认使用同一 Windows 账户操作）")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def dpapi_encrypt(data: bytes) -> bytes:
    return _windows_dpapi_crypt(data, protect=True)


def dpapi_decrypt(data: bytes) -> bytes:
    return _windows_dpapi_crypt(data, protect=False)


@dataclass(frozen=True)
class ErpProfile:
    """本机加密保存的 ERP 接入配置（敏感字段在 repr 中隐藏）。"""

    base_url: str
    app_id: str = field(repr=False)
    app_secret: str = field(repr=False)
    tenant_id: str = DEFAULT_TENANT_ID
    ca_bundle: str | None = None
    trust_mode: str = "system_ca"
    confirmed_cert_sha256: str | None = None
    cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS
    enabled: bool = True
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def __post_init__(self) -> None:
        url = _validate_base_url(self.base_url)
        if type(self.app_id) is not str or not self.app_id.strip():
            raise ErpCredentialStoreError("ERP AppId 不能为空")
        if type(self.app_secret) is not str or not self.app_secret.strip():
            raise ErpCredentialStoreError("ERP AppSecret 不能为空")
        tenant = (self.tenant_id or DEFAULT_TENANT_ID).strip() or DEFAULT_TENANT_ID
        if self.trust_mode not in ALLOWED_TRUST_MODES:
            raise ErpCredentialStoreError(f"trust_mode 非法：{self.trust_mode!r}")
        fp = _normalize_fingerprint(self.confirmed_cert_sha256)
        if self.trust_mode == "ca_bundle" and (not self.ca_bundle or not str(self.ca_bundle).strip()):
            raise ErpCredentialStoreError("trust_mode=ca_bundle 时必须指定可信证书文件路径")
        if self.trust_mode == "pinned_cert" and (not fp or not self.ca_bundle or not str(self.ca_bundle).strip()):
            raise ErpCredentialStoreError("trust_mode=pinned_cert 时必须同时提供老师确认的证书文件与 SHA256 指纹")
        ttl = int(self.cache_ttl_seconds)
        if ttl <= 0 or ttl > 86400:
            raise ErpCredentialStoreError("cache_ttl_seconds 必须在 1..86400 秒之间")
        object.__setattr__(self, "base_url", url)
        object.__setattr__(self, "tenant_id", tenant)
        object.__setattr__(self, "confirmed_cert_sha256", fp)
        object.__setattr__(self, "cache_ttl_seconds", ttl)

    @property
    def account_scope_id(self) -> str:
        return compute_account_scope_id(self.tenant_id, self.base_url, self.app_id)

    def to_auth_config(self, *, timeout_seconds: float = 10.0) -> ErpAuthConfig:
        if self.trust_mode == "pinned_cert":
            if not self.ca_bundle or not self.confirmed_cert_sha256:
                raise ErpCredentialStoreError("trust_mode=pinned_cert 时必须同时提供老师确认的证书文件与 SHA256 指纹")
            try:
                matched = verify_pem_matches_fingerprint(self.ca_bundle, self.confirmed_cert_sha256)
            except (OSError, UnicodeDecodeError, ValueError):
                raise ErpCredentialStoreError("证书文件缺失、损坏或无法读取，已拒绝连接") from None
            if not matched:
                raise ErpCredentialStoreError("证书文件 SHA256 指纹与独立确认值不匹配，已拒绝连接")
        return ErpAuthConfig(
            base_url=self.base_url,
            app_id=self.app_id,
            app_secret=self.app_secret,
            ca_bundle=self.ca_bundle if self.trust_mode in {"ca_bundle", "pinned_cert"} else None,
            timeout_seconds=timeout_seconds,
            pinned_cert_sha256=self.confirmed_cert_sha256 if self.trust_mode == "pinned_cert" else None,
        )

    def sanitized_summary(self, *, storage_backend: str = "windows_dpapi") -> dict[str, Any]:
        parsed = urllib.parse.urlsplit(self.base_url)
        return {
            "configured": True,
            "enabled": bool(self.enabled),
            "storage_backend": storage_backend,
            "tenant_id": self.tenant_id,
            "account_id": self.account_scope_id,
            "base_url_host": parsed.hostname,
            "base_url_prefix": parsed.path or "/",
            "trust_mode": self.trust_mode,
            "ca_bundle_configured": bool(self.ca_bundle),
            "cert_fingerprint_confirmed": bool(self.confirmed_cert_sha256),
            "cache_ttl_seconds": self.cache_ttl_seconds,
            "updated_at": self.updated_at,
        }

    def __repr__(self) -> str:
        return (
            f"ErpProfile(host={urllib.parse.urlsplit(self.base_url).hostname!r}, "
            f"tenant_id={self.tenant_id!r}, account_id={self.account_scope_id!r}, "
            f"trust_mode={self.trust_mode!r}, enabled={self.enabled!r}, "
            "app_id='<redacted>', app_secret='<redacted>')"
        )


def verify_pem_matches_fingerprint(ca_bundle_path: str | Path, expected_sha256: str) -> bool:
    """核验项目专用证书文件 DER SHA256 指纹与老师独立确认值一致。"""
    import base64

    norm_expected = _normalize_fingerprint(expected_sha256)
    if norm_expected is None:
        return False
    pem_text = Path(ca_bundle_path).read_text(encoding="ascii")
    blocks = []
    inside = False
    lines: list[str] = []
    for raw in pem_text.splitlines():
        line = raw.strip()
        if line == "-----BEGIN CERTIFICATE-----":
            inside = True
            lines = []
        elif line == "-----END CERTIFICATE-----" and inside:
            inside = False
            blocks.append("".join(lines))
        elif inside:
            lines.append(line)
    for b64 in blocks:
        der = base64.b64decode(b64)
        fp = ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())
        if fp == norm_expected:
            return True
    return False


def save_erp_profile(
    profile: ErpProfile,
    *,
    path: str | Path | None = None,
    encrypt_fn: EncryptFn | None = None,
) -> Path:
    if not isinstance(profile, ErpProfile):
        raise ErpCredentialStoreError("profile 必须为 ErpProfile 实例")
    if profile.trust_mode == "pinned_cert" and profile.ca_bundle and profile.confirmed_cert_sha256:
        if not verify_pem_matches_fingerprint(profile.ca_bundle, profile.confirmed_cert_sha256):
            raise ErpCredentialStoreError("证书文件 SHA256 指纹与独立确认值不匹配，已拒绝保存")
    target = Path(path) if path is not None else default_profile_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(
        {
            "version": 1,
            "base_url": profile.base_url,
            "app_id": profile.app_id,
            "app_secret": profile.app_secret,
            "tenant_id": profile.tenant_id,
            "ca_bundle": profile.ca_bundle,
            "trust_mode": profile.trust_mode,
            "confirmed_cert_sha256": profile.confirmed_cert_sha256,
            "cache_ttl_seconds": profile.cache_ttl_seconds,
            "enabled": bool(profile.enabled),
            "updated_at": profile.updated_at,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    enc = dpapi_encrypt if encrypt_fn is None else encrypt_fn
    blob = enc(raw)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_bytes(blob)
    tmp.replace(target)
    return target


def load_erp_profile(
    *,
    path: str | Path | None = None,
    decrypt_fn: DecryptFn | None = None,
) -> ErpProfile | None:
    target = Path(path) if path is not None else default_profile_path()
    if not target.is_file():
        return None
    dec = dpapi_decrypt if decrypt_fn is None else decrypt_fn
    blob = target.read_bytes()
    try:
        raw = dec(blob)
        data = json.loads(raw.decode("utf-8"))
    except ErpCredentialStoreError:
        raise
    except Exception:
        raise ErpCredentialStoreError("本机加密 ERP 配置文件损坏或无法解密") from None
    if not isinstance(data, dict):
        raise ErpCredentialStoreError("本机加密 ERP 配置结构无效")
    try:
        return ErpProfile(
            base_url=str(data.get("base_url") or ""),
            app_id=str(data.get("app_id") or ""),
            app_secret=str(data.get("app_secret") or ""),
            tenant_id=str(data.get("tenant_id") or DEFAULT_TENANT_ID),
            ca_bundle=data.get("ca_bundle"),
            trust_mode=str(data.get("trust_mode") or "system_ca"),
            confirmed_cert_sha256=data.get("confirmed_cert_sha256"),
            cache_ttl_seconds=int(data.get("cache_ttl_seconds") or DEFAULT_CACHE_TTL_SECONDS),
            enabled=bool(data.get("enabled", True)),
            updated_at=str(data.get("updated_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
    except ErpAuthConfigError as exc:
        raise ErpCredentialStoreError(str(exc)) from None


def update_erp_profile_enabled(
    enabled: bool,
    *,
    path: str | Path | None = None,
    encrypt_fn: EncryptFn | None = None,
    decrypt_fn: DecryptFn | None = None,
) -> ErpProfile | None:
    existing = load_erp_profile(path=path, decrypt_fn=decrypt_fn)
    if existing is None:
        return None
    updated = ErpProfile(
        base_url=existing.base_url,
        app_id=existing.app_id,
        app_secret=existing.app_secret,
        tenant_id=existing.tenant_id,
        ca_bundle=existing.ca_bundle,
        trust_mode=existing.trust_mode,
        confirmed_cert_sha256=existing.confirmed_cert_sha256,
        cache_ttl_seconds=existing.cache_ttl_seconds,
        enabled=bool(enabled),
        updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    save_erp_profile(updated, path=path, encrypt_fn=encrypt_fn)
    return updated


def clear_erp_profile(*, path: str | Path | None = None) -> bool:
    target = Path(path) if path is not None else default_profile_path()
    if target.is_file():
        target.unlink()
        return True
    return False


def profile_from_env(env: Mapping[str, str] | None = None) -> ErpProfile | None:
    src = os.environ if env is None else env
    base_url = (src.get("ERP_BASE_URL") or "").strip()
    app_id = (src.get("ERP_APP_ID") or "").strip()
    app_secret = (src.get("ERP_APP_SECRET") or "").strip()
    if not (base_url and app_id and app_secret):
        return None
    ca_bundle = (src.get("ERP_CA_BUNDLE") or "").strip() or None
    fp = (src.get("ERP_CERT_SHA256") or "").strip() or None
    trust_mode = "pinned_cert" if (ca_bundle and fp) else ("ca_bundle" if ca_bundle else "system_ca")
    tenant_id = (src.get("ERP_TENANT_ID") or DEFAULT_TENANT_ID).strip() or DEFAULT_TENANT_ID
    ttl_raw = (src.get("ERP_CACHE_TTL_SECONDS") or "").strip()
    ttl = int(ttl_raw) if ttl_raw.isdigit() else DEFAULT_CACHE_TTL_SECONDS
    return ErpProfile(
        base_url=base_url,
        app_id=app_id,
        app_secret=app_secret,
        tenant_id=tenant_id,
        ca_bundle=ca_bundle,
        trust_mode=trust_mode,
        confirmed_cert_sha256=fp,
        cache_ttl_seconds=ttl,
        enabled=True,
    )
