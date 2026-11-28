# -*- coding: utf-8 -*-
"""Files API 试点：把发送的图片从内联 base64 换成 ``file_id`` 引用。

**默认关闭**，且只在「provider 指向 ``api.deepseek.com`` + model 在白名单里」时
才会真的发请求。原因：``file_id`` 是**账号级**的 —— 只有把 chat 请求也打到同一个
DeepSeek 账号才认。对 ch26（new-api → wb-proxy → workbuddy）那条链路，
``file_id`` 会被静默丢掉（HTTP 200 但模型看不到图），所以必须硬性跳过。

实测事实（不要再猜）
--------------------
* ``POST {api_base}/files``，multipart：``file`` + ``purpose``。
* ``purpose`` 只接受 ``user_data`` / ``text_recognition`` /
  ``rich_layout_recognition``；**没有 ``vision``**（传 ``vision`` 直接 400）。
  图片用 ``user_data`` 实测可用。
* 之后 chat/completions 里用 ``{"type": "file", "file_id": "file-api-…"}``
  就能让模型看到图，不需要 ``image_url``、不需要 Responses API。
* 单图上限 64 MiB；``file`` 有有效期，这里按 ``created_at + 3 天`` 过期重传。

判定顺序（**先白名单、再 enabled**）
------------------------------------
1. ``enabled=false`` → 直接走原逻辑（连日志都不打）；
2. provider id 不在白名单 → 原逻辑 + 「当前 provider 不支持 Files API，已跳过」告警一次；
3. model 不在白名单 → 同上；
4. provider 的 api_base / 试点 api_base 的 host 不是 ``api.deepseek.com`` → 同上（硬校验，
   防止 ch26 静默丢图）；
5. 全过 → 逐张图查缓存 / 上传，单个失败只影响那一张（fail-open 回退 base64）。

本模块不 import AstrBot，只依赖 httpx + 标准库，方便单测。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import urlparse

import httpx

DEFAULT_API_BASE = "https://api.deepseek.com"
DEFAULT_PROVIDERS = ("ds-mine",)
DEFAULT_MODELS = ("deepseek-flash",)
DEFAULT_PURPOSE = "user_data"
"""``purpose`` 只有 user_data / text_recognition / rich_layout_recognition 合法。"""

DEFAULT_TTL_DAYS = 3.0
"""文件保质期默认值（天）。用户可用 ``files_api.ttl_days`` 改。"""

MIN_TTL_SECONDS = 3600
MAX_TTL_SECONDS = 30 * 24 * 3600
"""官方 ``expires_after[seconds]`` 的合法区间：1 小时 ~ 30 天。"""

FILE_TTL_SECONDS = int(DEFAULT_TTL_DAYS * 86400)
"""默认文件保质期（259200 秒 = 3 天）。

官方限制（Files API 文档「限制」节）：单用户 **25 GiB** / **10000 个文件**；
`expires_after[seconds]` 允许 **3600–2592000**（1 小时–30 天），**不传则永久有效**。
所以这里直接让**服务端**到点自动删，不需要自己写清理任务。

实际生效值来自配置 `files_api.ttl_days`（见 ``FilesApiSettings.ttl_seconds``），
本常量只是缺省兜底。

注意：同一个时长也用于**本地缓存**条目的过期。两边必须一致 —— 本地若比服务端
活得久，就会拿一个已被删掉的 `file_id` 去请求（400）。所以 pilot 建 cache 时
显式传入 ``settings.ttl_seconds``。
"""

IMAGE_PART_TYPE = "image_url"
FILE_PART_TYPE = "file"
CACHE_MAX_ENTRIES = 512

_PLUGIN_DIR = Path(__file__).resolve().parent
DEFAULT_CACHE_PATH = _PLUGIN_DIR / "data" / "files_api_cache.json"

_MIME_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/avif": ".avif",
}


class FilesApiError(RuntimeError):
    """上传或响应格式不符合预期。"""


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "y"}
    return default


def humanize_ttl(seconds: int) -> str:
    """日志用：259200 → ``3.0天``；7200 → ``2.0小时``。"""
    seconds = int(seconds or 0)
    if seconds >= 86400:
        return f"{seconds / 86400:.1f}天"
    return f"{seconds / 3600:.1f}小时"


def _as_float(value: Any, default: float) -> float:
    """接受数字或数字字符串；不合法 → 默认值（NaN/inf 也算不合法）。"""
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return default
    return parsed


def _as_str_list(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    """接受 list、逗号/空格/换行分隔的字符串；空 → 默认值。"""
    items: list[str] = []
    if isinstance(value, str):
        normalized = value.replace(",", " ").replace(";", " ").replace("\n", " ")
        items = [part for part in normalized.split(" ") if part.strip()]
    elif isinstance(value, (list, tuple, set)):
        items = [str(part) for part in value if str(part).strip()]
    if not items:
        return tuple(default)
    return tuple(item.strip() for item in items if item.strip())


@dataclass(slots=True)
class FilesApiSettings:
    """``files_api`` 配置组。"""

    enabled: bool = False
    provider_allowlist: tuple[str, ...] = DEFAULT_PROVIDERS
    model_allowlist: tuple[str, ...] = DEFAULT_MODELS
    api_base: str = DEFAULT_API_BASE
    api_key_ref: str = ""
    """空 = 用 provider 自己的 key；也可以直接写 ``sk-...``。"""
    cache_path: str = ""
    ttl_days: float = DEFAULT_TTL_DAYS
    """文件保质期（天）。用户可配；换算成秒后夹在官方区间内。"""

    @property
    def ttl_seconds(self) -> int:
        """实际发给服务端的 ``expires_after[seconds]``。

        官方只接受 **3600–2592000**（1 小时–30 天），所以这里夹紧：
        写 0 或负数 → 回落到默认 3 天；写 0.01 天 → 1 小时；写 999 天 → 30 天。
        """
        try:
            raw = float(self.ttl_days)
        except (TypeError, ValueError):
            raw = DEFAULT_TTL_DAYS
        if raw != raw or raw <= 0:  # NaN 或非正数
            raw = DEFAULT_TTL_DAYS
        seconds = int(round(raw * 86400))
        return max(MIN_TTL_SECONDS, min(seconds, MAX_TTL_SECONDS))

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "FilesApiSettings":
        cfg: Mapping[str, Any] = config or {}
        api_base = str(cfg.get("api_base") or "").strip() or DEFAULT_API_BASE
        return cls(
            enabled=_as_bool(cfg.get("enabled"), False),
            provider_allowlist=_as_str_list(
                cfg.get("provider_allowlist"), DEFAULT_PROVIDERS
            ),
            model_allowlist=_as_str_list(cfg.get("model_allowlist"), DEFAULT_MODELS),
            api_base=api_base,
            api_key_ref=str(cfg.get("api_key_ref") or "").strip(),
            cache_path=str(cfg.get("cache_path") or "").strip(),
            ttl_days=_as_float(cfg.get("ttl_days"), DEFAULT_TTL_DAYS),
        )

    @property
    def resolved_cache_path(self) -> Path:
        if not self.cache_path:
            return DEFAULT_CACHE_PATH
        path = Path(self.cache_path)
        return path if path.is_absolute() else (_PLUGIN_DIR / path)


@dataclass(slots=True)
class ProviderIdentity:
    """从 provider 实例上抠出来的判定依据。"""

    provider_id: str = ""
    model: str = ""
    api_base: str = ""
    api_key: str = ""

    @property
    def api_host(self) -> str:
        return (urlparse(self.api_base).hostname or "").lower()


@dataclass(slots=True)
class PilotStats:
    """一次 payload 转换的统计。"""

    converted: int = 0
    reused: int = 0
    uploaded: int = 0
    skipped: int = 0
    failed: int = 0

    @property
    def changed(self) -> bool:
        return self.converted > 0

    def summary(self) -> str:
        return (
            f"file_blocks={self.converted} reused={self.reused} "
            f"uploaded={self.uploaded} skipped={self.skipped} failed={self.failed}"
        )


# --------------------------------------------------------------------------- #
# 图片字节
# --------------------------------------------------------------------------- #
def image_bytes_from_ref(ref: str) -> tuple[bytes, str] | None:
    """从 ``data:<mime>;base64,...`` 取出 ``(bytes, mime)``；其它形式返回 None。

    只处理 data URI：历史图片都是这种形式（``assemble_context()`` 的产物），
    其它形式（http URL / 本地路径）交给框架原本的 resolver，试点不去碰。
    """
    if not isinstance(ref, str) or not ref.startswith("data:"):
        return None
    header, separator, payload = ref.partition(",")
    if not separator:
        return None
    header_parts = header[5:].split(";")
    if not any(part.strip().lower() == "base64" for part in header_parts[1:]):
        return None
    mime = header_parts[0].strip() or "application/octet-stream"
    cleaned = "".join(payload.split())
    missing_padding = len(cleaned) % 4
    if missing_padding:
        cleaned += "=" * (4 - missing_padding)
    try:
        return base64.b64decode(cleaned), mime
    except (binascii.Error, ValueError):
        return None


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def filename_for(digest: str, mime: str) -> str:
    return f"image-{digest[:12]}{_MIME_EXTENSIONS.get(mime.lower(), '.bin')}"


# --------------------------------------------------------------------------- #
# 缓存
# --------------------------------------------------------------------------- #
def _default_clock() -> float:
    return time.time()


@dataclass
class FileIdCache:
    """``sha256(图片字节) → {file_id, bytes, created_at, expires_at}`` 的落盘缓存。

    写入用 tmp + ``os.replace``，所以进程被杀也不会留下半截 JSON。
    """

    path: Path
    clock: Callable[[], float] = _default_clock
    ttl_seconds: int = FILE_TTL_SECONDS
    max_entries: int = CACHE_MAX_ENTRIES
    _entries: dict[str, dict[str, Any]] = field(default_factory=dict)
    _loaded: bool = False

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = self.path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return
        entries = payload.get("entries") if isinstance(payload, dict) else None
        if isinstance(entries, dict):
            self._entries = {
                str(key): value
                for key, value in entries.items()
                if isinstance(value, dict) and isinstance(value.get("file_id"), str)
            }

    def get(self, digest: str) -> dict[str, Any] | None:
        """返回**未过期**的缓存条目。"""
        self.load()
        entry = self._entries.get(digest)
        if not entry:
            return None
        if float(entry.get("expires_at") or 0) <= self.clock():
            self._entries.pop(digest, None)
            return None
        return entry

    def put(self, digest: str, *, file_id: str, size: int) -> dict[str, Any]:
        self.load()
        now = self.clock()
        entry = {
            "file_id": file_id,
            "bytes": int(size),
            "created_at": now,
            "expires_at": now + self.ttl_seconds,
        }
        self._entries[digest] = entry
        if len(self._entries) > self.max_entries:
            oldest = sorted(
                self._entries.items(), key=lambda item: item[1].get("created_at", 0)
            )
            for key, _ in oldest[: len(self._entries) - self.max_entries]:
                self._entries.pop(key, None)
        self.save()
        return entry

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"version": 1, "purpose": DEFAULT_PURPOSE, "entries": self._entries},
            ensure_ascii=False,
            indent=2,
        )
        fd, tmp_name = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def stats(self) -> dict[str, int]:
        self.load()
        return {"entries": len(self._entries)}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _proxy_from_env() -> str | None:
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"):
        value = os.environ.get(name)
        if value:
            return value
    return None


def build_client() -> httpx.AsyncClient:
    """单独建 client：上传是低频操作，不必和 provider 的 client 抢连接池。

    2026-11-29 实测踩到的坑：本机 Windows 的 ProxyOverride（``no_proxy``）里有
    ``::1,[::1]``，而 httpx 在 ``trust_env=True`` 时会把这些 bypass 项也拿去做
    ``URLPattern`` 并在**构造阶段**就抛 ``InvalidURL: Invalid port: ':1]'``。
    也就是说上传会 100% 失败、然后被 fail-open 吞掉 —— 表现是「试点开着但永远
    不生效」。所以先试默认（尊重系统代理），失败就退回显式代理 + trust_env=False。
    """
    timeout = httpx.Timeout(120.0, connect=15.0)
    try:
        return httpx.AsyncClient(timeout=timeout)
    except Exception:  # noqa: BLE001 - 任何构造失败都退回显式配置
        proxy = _proxy_from_env()
        if proxy:
            return httpx.AsyncClient(timeout=timeout, trust_env=False, proxy=proxy)
        return httpx.AsyncClient(timeout=timeout, trust_env=False)


async def upload_file(
    *,
    api_base: str,
    api_key: str,
    filename: str,
    data: bytes,
    purpose: str = DEFAULT_PURPOSE,
    expires_after: int | None = FILE_TTL_SECONDS,
    content_type: str = "application/octet-stream",
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> dict[str, Any]:
    """``POST {api_base}/files``，返回响应 JSON（含 ``file-api-…`` 的 id）。

    ``expires_after``（秒，官方范围 3600–2592000）让**服务端**自动过期；
    不传就是永久有效（会一直占 10000 个文件 / 25 GiB 的额度）。

    表单用有序列表而不是 dict：官方明确要求上传文档时 ``purpose`` 必须排在
    ``file`` **之前**（``user_data`` 不强制，但统一按文档要求排更稳）。

    Raises:
        FilesApiError: 非 2xx、或响应里没有 ``file-`` 前缀的 id。
    """
    url = api_base.rstrip("/") + "/files"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    parts: list[tuple[str, Any]] = [("purpose", (None, purpose))]
    if expires_after:
        parts.append(("expires_after[anchor]", (None, "created_at")))
        parts.append(("expires_after[seconds]", (None, str(int(expires_after)))))
    parts.append(("file", (filename, data, content_type)))

    factory = client_factory or build_client
    client = factory()
    try:
        response = await client.post(url, files=parts, headers=headers)
    finally:
        try:
            await client.aclose()
        except Exception:
            pass

    if response.status_code >= 400:
        raise FilesApiError(
            f"HTTP {response.status_code}: {(response.text or '')[:200]}"
        )
    try:
        payload = response.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise FilesApiError(f"响应不是 JSON: {exc}") from exc
    file_id = payload.get("id") if isinstance(payload, dict) else None
    if not isinstance(file_id, str) or not file_id.startswith("file-"):
        raise FilesApiError(f"响应缺少 file id: {str(payload)[:200]}")
    return payload


# --------------------------------------------------------------------------- #
# 试点主体
# --------------------------------------------------------------------------- #
class FilesApiPilot:
    """把图片块换成 ``{"type": "file", "file_id": ...}``。

    Args:
        settings: ``files_api`` 配置。
        cache: 落盘缓存（测试可注入 clock / 路径）。
        upload: 上传函数，签名同 :func:`upload_file`（测试可替换）。
        log: ``logging.Logger`` 或任何有 ``warning/info`` 的对象。
    """

    def __init__(
        self,
        settings: FilesApiSettings,
        *,
        cache: FileIdCache | None = None,
        upload: Callable[..., Awaitable[dict[str, Any]]] = upload_file,
        log: Any = None,
    ) -> None:
        self.settings = settings
        self.cache = cache or FileIdCache(
            settings.resolved_cache_path, ttl_seconds=settings.ttl_seconds
        )
        # 不变量：本地缓存不能比服务端活得久，否则会拿已被删掉的 file_id 去请求（400）。
        # 外部注入的 cache 也要强制对齐到配置。
        self.cache.ttl_seconds = settings.ttl_seconds
        self._upload = upload
        self._log = log
        self._locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()
        self._warned: set[str] = set()

    # -- 日志（同一条只告警一次） -------------------------------------------- #
    def _warn_once(self, message: str) -> None:
        if message in self._warned:
            return
        self._warned.add(message)
        if self._log is not None:
            self._log.warning("[imgslim/files] %s", message)

    # -- 判定 --------------------------------------------------------------- #
    def is_allowed(self, identity: ProviderIdentity) -> tuple[bool, str]:
        """先白名单（provider → model），再硬校验 api_base；都不涉及 enabled。"""
        provider_id = identity.provider_id.strip()
        model = identity.model.strip()

        # AstrBot 的 provider_config["id"] 是复合形式 "<source>/<model>"
        # （例：ds-mine/deepseek-flash、强强/deepseek-v4.1-flash），而白名单一般
        # 只写 source 名。复合写法与 source 名两种都要认，否则永远匹配不上。
        provider_ids = {provider_id}
        if "/" in provider_id:
            source_id = provider_id.split("/", 1)[0].strip()
            if source_id:
                provider_ids.add(source_id)
        provider_ids.discard("")

        if not any(
            _match_any(self.settings.provider_allowlist, candidate)
            for candidate in provider_ids
        ):
            return False, (
                f"当前 provider 不支持 Files API，已跳过"
                f"（provider={provider_id or '?'}，白名单={list(self.settings.provider_allowlist)}）"
            )
        if not _match_any(self.settings.model_allowlist, model):
            return False, (
                f"当前 provider 不支持 Files API，已跳过"
                f"（model={model or '?'}，白名单={list(self.settings.model_allowlist)}）"
            )
        # file_id 是账号级的：必须打到 api.deepseek.com，否则会静默丢图。
        provider_host = identity.api_host
        pilot_host = (urlparse(self.settings.api_base).hostname or "").lower()
        if provider_host != "api.deepseek.com" or pilot_host != "api.deepseek.com":
            return False, (
                "当前 provider 不支持 Files API，已跳过"
                f"（api_base={provider_host or '?'}，试点 api_base={pilot_host or '?'}；"
                "file_id 只在 api.deepseek.com 账号内有效）"
            )
        return True, ""

    # -- 主流程 ------------------------------------------------------------- #
    async def convert_messages(
        self, provider: Any, messages: Any
    ) -> tuple[Any, PilotStats]:
        """返回 ``(处理后的列表, 统计)``；任何意外都保留原样（fail-open）。"""
        stats = PilotStats()
        if not self.settings.enabled:
            return messages, stats
        if not isinstance(messages, list) or not messages:
            return messages, stats

        identity = provider_identity(provider)
        allowed, reason = self.is_allowed(identity)
        if not allowed:
            self._warn_once(reason)
            return messages, stats

        out = list(messages)
        for index, message in enumerate(messages):
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if not isinstance(content, list):
                continue
            new_content = None
            for position, part in enumerate(content):
                if not isinstance(part, dict) or part.get("type") != IMAGE_PART_TYPE:
                    continue
                ref = _image_ref_of(part)
                extracted = image_bytes_from_ref(ref)
                if extracted is None:
                    stats.skipped += 1
                    continue
                data, mime = extracted
                try:
                    file_id, reused = await self.file_id_for(identity, data, mime)
                except Exception as exc:  # 单张失败只影响这一张
                    stats.failed += 1
                    self._warn_once(f"上传失败，已回退 base64：{type(exc).__name__}: {exc}")
                    continue
                if new_content is None:
                    new_content = list(content)
                new_content[position] = {"type": FILE_PART_TYPE, "file_id": file_id}
                stats.converted += 1
                if reused:
                    stats.reused += 1
                else:
                    stats.uploaded += 1
            if new_content is not None:
                replacement = dict(message)
                replacement["content"] = new_content
                out[index] = replacement
        return out, stats

    async def file_id_for(
        self, identity: ProviderIdentity, data: bytes, mime: str
    ) -> tuple[str, bool]:
        """命中缓存返回 ``(file_id, True)``，否则上传并返回 ``(file_id, False)``。

        同一个 sha256 的并发调用会合并到同一把锁上，只上传一次。
        """
        digest = sha256_hex(data)
        lock = await self._lock_for(digest)
        async with lock:
            cached = self.cache.get(digest)
            if cached is not None:
                return str(cached["file_id"]), True

            payload = await self._upload(
                api_base=self.settings.api_base,
                api_key=self._api_key(identity),
                filename=filename_for(digest, mime),
                data=data,
                purpose=DEFAULT_PURPOSE,
                expires_after=self.settings.ttl_seconds,
            )
            file_id = str(payload["id"])
            self.cache.put(digest, file_id=file_id, size=len(data))
            return file_id, False

    def _api_key(self, identity: ProviderIdentity) -> str:
        configured = self.settings.api_key_ref.strip()
        if configured:
            return configured
        return identity.api_key

    async def _lock_for(self, digest: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._locks.get(digest)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[digest] = lock
            return lock


def _match_any(patterns: tuple[str, ...], value: str) -> bool:
    """大小写不敏感的精确匹配，``*`` 通配。"""
    if not value:
        return False
    lowered = value.strip().lower()
    for pattern in patterns:
        candidate = str(pattern).strip().lower()
        if not candidate:
            continue
        if candidate == "*" or candidate == lowered:
            return True
    return False


def _image_ref_of(part: Mapping[str, Any]) -> str:
    image_url = part.get("image_url")
    if isinstance(image_url, dict):
        url = image_url.get("url")
        return url if isinstance(url, str) else ""
    if isinstance(image_url, str):
        return image_url
    return ""


def provider_identity(provider: Any) -> ProviderIdentity:
    """从 provider 实例抠出 (id, model, api_base, api_key)，取不到就留空。"""
    config = getattr(provider, "provider_config", None)
    config = config if isinstance(config, Mapping) else {}

    provider_id = str(
        config.get("id") or config.get("provider_id") or config.get("name") or ""
    ).strip()

    model = ""
    get_model = getattr(provider, "get_model", None)
    if callable(get_model):
        try:
            model = str(get_model() or "").strip()
        except Exception:
            model = ""
    if not model:
        model = str(config.get("model") or "").strip()

    api_base = str(config.get("api_base") or "").strip()
    if not api_base:
        client = getattr(provider, "client", None)
        base_url = getattr(client, "base_url", None)
        if base_url is not None:
            api_base = str(base_url)

    api_key = ""
    get_current_key = getattr(provider, "get_current_key", None)
    if callable(get_current_key):
        try:
            api_key = str(get_current_key() or "")
        except Exception:
            api_key = ""
    if not api_key:
        api_key = str(config.get("key") or config.get("api_key") or "")

    return ProviderIdentity(
        provider_id=provider_id,
        model=model,
        api_base=api_base,
        api_key=api_key,
    )
