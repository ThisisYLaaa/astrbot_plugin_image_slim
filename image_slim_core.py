# -*- coding: utf-8 -*-
"""image_slim 的纯逻辑层：把「旧图」换成文本占位。

本模块**不 import AstrBot**，所以既能被插件主文件调用，也能用任意 Python
单独跑单测（不需要拉起框架）。

铁律（改代码前先读）
--------------------
交进来的必须是**本轮请求的深拷贝**（`copy.deepcopy(contexts)`），绝不能是
`ProviderRequest.contexts` 本体。`_save_to_history()` 会把 context 列表整体写回
数据库 —— 在活上下文里留一个占位，等于永久删掉那张历史图片（本机已经踩过
一次：50 段历史被削成 1 段）。

因此 `slim_messages()` 默认 `in_place=False`：它返回**新列表**，一个字节都不改
入参。只有调用方明确知道自己在改「已构建好的 payload」时，才传 `in_place=True`。

结构不变的保证
--------------
* 一个 `{"type": "image_url", ...}` 块被**一对一**换成
  `{"type": "text", "text": "..."}`，所以 content 列表长度不变 → 永远不会产生
  空 content（OpenAI 会因此 400）。
* 消息数量、顺序、`role`、`tool_calls`、`tool_call_id` 全部原样保留 ——
  assistant 的 tool_calls 与 tool 消息的配对关系不会被破坏。
* content 不是 list 的消息（`role: "tool"` 的结果串、纯文本 user 消息）一律不碰。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Mapping

DEFAULT_PLACEHOLDER = "[图片已省略]"
"""默认占位文本。"""

IMAGE_PART_TYPE = "image_url"
"""OpenAI chat-completions 的图片块类型。"""

TEXT_PART_TYPE = "text"
"""替换后使用的文本块类型。"""

_SOURCE_HINT_MAX_CHARS = 120


def human_size(num: int | float) -> str:
    """把字节数写成 ``1.2MB`` 这样的短串。"""
    size = float(num)
    if size < 1024:
        return f"{int(size)}B"
    for unit in ("KB", "MB", "GB"):
        size /= 1024.0
        if size < 1024 or unit == "GB":
            return f"{size:.1f}{unit}"
    return f"{size:.1f}GB"


@dataclass(slots=True)
class SlimSettings:
    """一次占位策略的全部参数（由 `_conf_schema.json` 映射而来）。"""

    enabled: bool = True
    keep_recent_messages: int = 1
    """保留图片的消息条数（从末尾数）；0 = 全部剥离。"""
    placeholder_text: str = DEFAULT_PLACEHOLDER
    include_digest: bool = True
    """占位里带 ``sha256:<前 8 位>``（对引用串取哈希，便于对照日志）。"""
    include_size: bool = False
    """占位里带像素/blob 大小提示，如 ``image/png, 2.3MB``。"""
    include_source: bool = False
    """占位里带来源提示（http URL / 文件路径 / data URI 头）。"""
    dry_run: bool = False
    """只统计不替换：用来先观察「本来会剥掉多少」。"""
    log_summary: bool = True
    """每次真正剥离时打一行 INFO 汇总。"""

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "SlimSettings":
        """从 AstrBot 的插件配置字典构造设置，类型错就回退默认值。"""
        cfg: Mapping[str, Any] = config or {}

        def _as_bool(key: str, default: bool) -> bool:
            value = cfg.get(key, default)
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return bool(value)
            if isinstance(value, str):
                return value.strip().lower() in {"1", "true", "yes", "on", "y"}
            return default

        def _as_int(key: str, default: int, *, minimum: int = 0) -> int:
            try:
                value = int(cfg.get(key, default))
            except (TypeError, ValueError):
                return default
            return max(minimum, value)

        placeholder = cfg.get("placeholder_text")
        if not isinstance(placeholder, str) or not placeholder.strip():
            placeholder = DEFAULT_PLACEHOLDER

        return cls(
            enabled=_as_bool("enabled", True),
            keep_recent_messages=_as_int("keep_recent_messages", 1),
            placeholder_text=placeholder,
            include_digest=_as_bool("include_digest", True),
            include_size=_as_bool("include_size", False),
            include_source=_as_bool("include_source", False),
            dry_run=_as_bool("dry_run", False),
            log_summary=_as_bool("log_summary", True),
        )


@dataclass(slots=True)
class SlimStats:
    """一次占位操作的统计（也是生产验证的观测口径）。"""

    messages: int = 0
    images: int = 0
    stripped: int = 0
    kept: int = 0
    chars: int = 0
    """被剥离的引用串总字符数 —— 约等于省下的请求体字节数。"""

    @property
    def changed(self) -> bool:
        return self.stripped > 0

    def summary(self) -> str:
        return (
            f"messages={self.messages} images={self.images} "
            f"stripped={self.stripped} kept={self.kept} "
            f"saved={human_size(self.chars)}"
        )


def is_image_part(part: Any) -> bool:
    """判断一个 content 块是不是 ``{"type": "image_url", ...}``。"""
    return isinstance(part, dict) and part.get("type") == IMAGE_PART_TYPE


def image_ref_of(part: Mapping[str, Any]) -> str:
    """取出图片块里的引用串（data URI / http URL / 本地路径），取不到返回空串。"""
    image_url = part.get("image_url")
    if isinstance(image_url, dict):
        url = image_url.get("url")
        if isinstance(url, str):
            return url
        return ""
    if isinstance(image_url, str):
        return image_url
    return ""


def describe_data_uri(url: str) -> tuple[str | None, int | None]:
    """从 data URI 里便宜地读出 ``(mime, 解码后字节数)``，不真的解码。"""
    if not url.startswith("data:"):
        return None, None
    header, separator, payload = url.partition(",")
    if not separator:
        return None, None
    header_parts = header[5:].split(";")
    mime = header_parts[0].strip() if header_parts and header_parts[0].strip() else None
    cleaned = "".join(payload.split())
    padding = len(cleaned) - len(cleaned.rstrip("="))
    size = (len(cleaned) * 3) // 4 - padding
    return mime, max(0, size)


def _digest8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:8]


def _source_hint(url: str) -> str:
    if url.startswith("data:"):
        return url.partition(",")[0][:_SOURCE_HINT_MAX_CHARS]
    if len(url) <= _SOURCE_HINT_MAX_CHARS:
        return url
    return url[: _SOURCE_HINT_MAX_CHARS - 1] + "…"


def build_placeholder(part: Mapping[str, Any], settings: SlimSettings) -> str:
    """按设置拼出一行占位文本（单行，绝不含换行）。"""
    url = image_ref_of(part)
    details: list[str] = []
    if settings.include_size:
        mime, size_bytes = describe_data_uri(url)
        if size_bytes is not None:
            details.append(f"{mime or 'image'}, {human_size(size_bytes)}")
    if settings.include_digest and url:
        details.append(f"sha256:{_digest8(url)}")
    if settings.include_source and url:
        details.append(_source_hint(url))

    text = (settings.placeholder_text or "").strip() or DEFAULT_PLACEHOLDER
    if details:
        text = f"{text} ({'; '.join(details)})"
    return text


def slim_messages(
    messages: Any,
    settings: SlimSettings,
    *,
    in_place: bool = False,
) -> tuple[Any, SlimStats]:
    """把「最近 K 条消息以外」的图片块换成文本占位。

    Args:
        messages: chat-completions 格式的消息列表（**必须**是深拷贝，见模块文档）。
        settings: 占位策略。
        in_place: False（默认）返回新列表、不改入参；True 直接改传入的消息
            （只在「payload 已经构建完成、确定是深拷贝」时使用）。

    Returns:
        ``(处理后的列表, 统计)``。`settings.enabled` 为 False 时原样返回。
    """
    stats = SlimStats()
    if not isinstance(messages, list) or not messages:
        return messages, stats

    stats.messages = len(messages)
    if not settings.enabled:
        return messages, stats

    keep = max(0, int(settings.keep_recent_messages))
    keep_from = max(0, len(messages) - keep)
    out = messages if in_place else list(messages)

    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            # role="tool" 的结果串、纯文本消息：一律不碰。
            continue
        image_indexes = [
            position for position, part in enumerate(content) if is_image_part(part)
        ]
        if not image_indexes:
            continue

        stats.images += len(image_indexes)
        if index >= keep_from:
            stats.kept += len(image_indexes)
            continue

        if settings.dry_run:
            stats.stripped += len(image_indexes)
            stats.chars += sum(len(image_ref_of(content[i])) for i in image_indexes)
            continue

        new_content = list(content)
        for position in image_indexes:
            part = content[position]
            stats.chars += len(image_ref_of(part))
            new_content[position] = {
                "type": TEXT_PART_TYPE,
                "text": build_placeholder(part, settings),
            }

        # 一对一替换：列表长度不变 → 不会出现空 content（OpenAI 会 400）。
        if in_place:
            message["content"] = new_content
        else:
            replacement = dict(message)
            replacement["content"] = new_content
            out[index] = replacement
        stats.stripped += len(image_indexes)

    return out, stats
