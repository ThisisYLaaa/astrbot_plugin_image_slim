# -*- coding: utf-8 -*-
"""astrbot_plugin_image_slim —— 发送侧旧图降级（只改 provider 的深拷贝）。

为什么
------
AstrBot 把对话历史里的图片整块以 ``data:<mime>;base64,...`` 落库
(``core/provider/entities.py: assemble_context()``)，而**每一轮**请求都会把这些
块原样带走：``_prepare_chat_payload()`` 深拷贝 contexts 后调
``_materialize_context_image_parts()`` 再编码一遍。于是同一会话里只要贴过几张图，
之后每一轮的请求体都是几十 MB —— 费带宽、撞网关 413、按输入计费。

做法
----
在 provider 准备请求体时，把「最近 K 条消息以外」的 ``image_url`` 块换成一行
文本占位（``[图片已省略]``）。默认 K=1：只保留本轮用户消息里的图，历史图全部
降级成文本。

挂点（两个，都在**已经是深拷贝**的地方）
----------------------------------------
1. ``ProviderOpenAIOfficial._materialize_context_image_parts()`` —— 主挂点。
   ``openai_source.py:992`` 与 ``openai_responses_source.py:263`` 传进来的都是
   ``copy.deepcopy(...)`` 的结果；本插件在这里**先剥旧图再交给原函数**，所以
   被剥掉的图连一次本地重编码都不会发生。返回值是**新列表**，入参一个字节都
   不改（`slim_messages(in_place=False)`）。
   Responses API 走的是同一个基类方法，所以它也一起生效。
2. ``ProviderOpenAIOfficial._prepare_chat_payload()`` 返回后的
   ``payloads["messages"]`` —— 兜底。它和上面那个深拷贝是同一个 list，改它同样
   碰不到库里存的 context。

★雷区（务必保持）
-----------------
**绝不碰 ``req.contexts``。** ``_save_to_history()`` 会把 context 列表整体写回
数据库；在活上下文里留一个占位，等于永久删掉那张历史图片（本机已经踩过一次：
50 段历史被削成 1 段）。本插件没有任何 ``@filter.on_llm_request`` 钩子。

失败策略
--------
fail-open：钩子里任何异常都只告警一次，然后原样调用原函数 —— 宁可多发几张图，
也不能让整轮对话 500。
"""

from __future__ import annotations

import traceback
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.star import Context, Star

from .files_api import FilesApiPilot, FilesApiSettings, humanize_ttl
from .image_slim_core import SlimSettings, slim_messages

PLUGIN_NAME = "astrbot_plugin_image_slim"

_DISABLED = SlimSettings(enabled=False)
"""类上还没挂设置时的兜底：等于「啥也不做」。"""

_state: dict[str, Any] = {
    "originals": {},
    "installed": False,
    "pilot": None,
    "log": logger,
}
_reported: set[str] = set()


def _report_once(message: str) -> None:
    """同一个错误只告警一次，避免每轮请求刷屏。"""
    if message in _reported:
        return
    _reported.add(message)
    log = _state.get("log") or logger
    log.warning("[imgslim] %s", message)


def _current_settings(provider: Any) -> SlimSettings:
    """从 provider 类上取当前设置（热重载后仍然是最新值）。"""
    settings = getattr(type(provider), "_imgslim_settings", None)
    if isinstance(settings, SlimSettings):
        return settings
    return _DISABLED


def _model_of(provider: Any) -> str:
    try:
        model = provider.get_model()
    except Exception:
        return "?"
    return str(model) if model else "?"


def _current_pilot(provider: Any) -> FilesApiPilot | None:
    """从 provider 类上取 Files API 试点实例（热重载后仍是最新那个）。"""
    pilot = getattr(type(provider), "_imgslim_pilot", None)
    return pilot if isinstance(pilot, FilesApiPilot) else None


def _note(stats: Any, provider: Any) -> None:
    """真正剥掉了东西才记一行，作为生产验证的观测点。"""
    settings = _current_settings(provider)
    if not stats.changed or not settings.log_summary:
        return
    log = _state.get("log") or logger
    log.info(
        "[imgslim] model=%s %s dry_run=%s",
        _model_of(provider),
        stats.summary(),
        settings.dry_run,
    )


def _strip_copy(messages: Any, settings: SlimSettings, provider: Any) -> Any:
    """返回剥过旧图的新列表；不修改入参。"""
    slimmed, stats = slim_messages(messages, settings, in_place=False)
    _note(stats, provider)
    return slimmed


def _note_pilot(stats: Any, provider: Any) -> None:
    """Files API 试点真的换了图才记一行。"""
    log = _state.get("log") or logger
    log.info("[imgslim/files] model=%s %s", _model_of(provider), stats.summary())


def _wrap_materialize(original):
    """包一层 ``_materialize_context_image_parts``：先剥旧图，再走原逻辑。"""

    async def _materialize_context_image_parts(self, context_query):
        settings = _current_settings(self)
        if not settings.enabled or not isinstance(context_query, list):
            return await original(self, context_query)
        try:
            context_query = _strip_copy(context_query, settings, self)
        except Exception:
            # fail-open：任何意外都不能让这轮请求挂掉
            _report_once(
                "strip before materialize failed: "
                + traceback.format_exc(limit=3).strip().splitlines()[-1]
            )
        # Files API 试点（默认关闭；不在白名单时内部直接原样返回）
        pilot = _current_pilot(self)
        if pilot is not None:
            try:
                context_query, pilot_stats = await pilot.convert_messages(
                    self, context_query
                )
                if pilot_stats.changed:
                    _note_pilot(pilot_stats, self)
            except Exception:
                _report_once("files-api pilot failed; keeping base64 images")
        return await original(self, context_query)

    _materialize_context_image_parts._imgslim_patched = True
    _materialize_context_image_parts._imgslim_orig = original
    _materialize_context_image_parts.__name__ = getattr(
        original, "__name__", "_materialize_context_image_parts"
    )
    _materialize_context_image_parts.__doc__ = getattr(original, "__doc__", None)
    return _materialize_context_image_parts


def _wrap_prepare(original):
    """包一层 ``_prepare_chat_payload``：返回后对 payload 里的 messages 兜底。"""

    async def _prepare_chat_payload(self, *args, **kwargs):
        result = await original(self, *args, **kwargs)
        settings = _current_settings(self)
        if not settings.enabled:
            return result
        try:
            payloads = result[0] if isinstance(result, tuple) and result else None
            messages = payloads.get("messages") if isinstance(payloads, dict) else None
            if isinstance(messages, list):
                # 这个 list 就是 _prepare_chat_payload 内部那个深拷贝，
                # 改它碰不到库里存的 context；主挂点已经处理过时这里是空操作。
                _slimmed, stats = slim_messages(messages, settings, in_place=True)
                _note(stats, self)
        except Exception:
            _report_once("payload fallback failed (images kept as-is)")
        return result

    _prepare_chat_payload._imgslim_patched = True
    _prepare_chat_payload._imgslim_orig = original
    _prepare_chat_payload.__name__ = getattr(original, "__name__", "_prepare_chat_payload")
    _prepare_chat_payload.__doc__ = getattr(original, "__doc__", None)
    return _prepare_chat_payload


_HOOKS = (
    ("_materialize_context_image_parts", _wrap_materialize),
    ("_prepare_chat_payload", _wrap_prepare),
)
_HOOK_NAMES = tuple(name for name, _ in _HOOKS)


def install_hooks(
    settings: SlimSettings,
    *,
    pilot: FilesApiPilot | None = None,
    log: Any = None,
) -> bool:
    """把占位钩子装到 openai 兼容 provider 上。

    幂等：重复调用只会刷新设置，不会套第二层。
    设置/试点实例存在 **provider 类** 上（``_imgslim_settings`` /
    ``_imgslim_pilot``），所以插件热重载换了新模块对象时，旧包装器读到的也是最新配置。

    Args:
        settings: 旧图降级策略。
        pilot: Files API 试点实例（None = 不启用该模式）。
        log: 插件自己的 logger。

    Returns:
        bool: 是否至少装上了一处。装不上（框架改了方法名）时返回 False，
        调用方只告警、不影响框架本身。
    """
    if log is not None:
        _state["log"] = log
    try:
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
    except Exception:
        _report_once("cannot import ProviderOpenAIOfficial; image slimming disabled")
        return False

    cls = ProviderOpenAIOfficial
    setattr(cls, "_imgslim_settings", settings)
    setattr(cls, "_imgslim_pilot", pilot)
    _state["pilot"] = pilot

    originals: dict[str, Any] = {}
    installed = False
    for name, wrapper in _HOOKS:
        current = getattr(cls, name, None)
        if current is None:
            continue
        if getattr(current, "_imgslim_patched", False):
            # 已经装过（例如热重载后旧包装器还在）：只刷新设置。
            installed = True
            continue
        originals[name] = current
        setattr(cls, name, wrapper(current))
        installed = True

    if not installed:
        _report_once(
            "provider hook methods missing (AstrBot changed?); image slimming disabled"
        )
        return False

    # 累加而不是覆盖：__init__ 与 initialize() 会各装一次，第二次不能再把
    # 第一次记下的原函数冲掉，否则 terminate() 就还原不回去了。
    _state.setdefault("originals", {}).update(originals)
    _state["installed"] = True
    return True


def uninstall_hooks() -> bool:
    """还原被包装的原函数（插件停用 / 卸载时调用）。"""
    try:
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
    except Exception:
        return False

    cls = ProviderOpenAIOfficial
    saved = _state.get("originals", {})
    restored = False
    for name in _HOOK_NAMES:
        current = getattr(cls, name, None)
        if current is None or not getattr(current, "_imgslim_patched", False):
            continue
        # 包装器自己记着原函数：即使模块被重新 import（_state 归零），
        # 也能把类属性还原回框架原本的方法。
        original = saved.get(name) or getattr(current, "_imgslim_orig", None)
        if original is None:
            continue
        setattr(cls, name, original)
        restored = True
    _state["originals"] = {}
    _state["installed"] = False
    setattr(cls, "_imgslim_pilot", None)
    _state["pilot"] = None
    return restored


class ImageSlimPlugin(Star):
    """发送侧旧图降级插件本体（无事件钩子，只在加载时装 provider 包装器）。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self.settings = SlimSettings.from_config(self.config)
        self._install()

    def _install(self) -> None:
        pilot = self._build_pilot()
        if install_hooks(self.settings, pilot=pilot, log=self.logger):
            # __init__ 与 initialize() 都会调 _install()，install_hooks 是幂等的，
            # 但日志会打两遍、看起来像装了两次；这里只打一次。
            if getattr(self, "_imgslim_logged", False):
                return
            self._imgslim_logged = True
            self.logger.info(
                "[imgslim] active: keep_recent=%d placeholder=%r digest=%s size=%s "
                "source=%s dry_run=%s",
                self.settings.keep_recent_messages,
                self.settings.placeholder_text,
                self.settings.include_digest,
                self.settings.include_size,
                self.settings.include_source,
                self.settings.dry_run,
            )
            if pilot.settings.enabled:
                self.logger.info(
                    "[imgslim/files] pilot ON: providers=%s models=%s api_base=%s ttl=%s cache=%s",
                    list(pilot.settings.provider_allowlist),
                    list(pilot.settings.model_allowlist),
                    pilot.settings.api_base,
                    humanize_ttl(pilot.settings.ttl_seconds),
                    pilot.cache.path,
                )
        else:
            self.logger.warning(
                "[imgslim] hooks not installed; sender keeps full images (see warnings)"
            )

    def _build_pilot(self) -> FilesApiPilot:
        """按 ``files_api`` 配置组建试点实例（默认 enabled=False）。"""
        files_config: dict[str, Any] = {}
        config = self.config if isinstance(self.config, dict) else {}
        candidate = config.get("files_api")
        if isinstance(candidate, dict):
            files_config = dict(candidate)
        return FilesApiPilot(
            FilesApiSettings.from_config(files_config),
            log=self.logger,
        )

    async def initialize(self) -> None:
        """框架加载完插件后调用（热重载也会走这里）。"""
        self.settings = SlimSettings.from_config(self.config)
        self._install()

    async def terminate(self) -> None:
        """停用插件时还原原函数，恢复框架原生行为。"""
        if uninstall_hooks():
            self.logger.info("[imgslim] hooks removed; original behaviour restored.")
