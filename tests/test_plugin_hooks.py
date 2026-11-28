# -*- coding: utf-8 -*-
"""插件本体：能按包名 import、钩子幂等、不原地改入参、卸载可还原。

这一组用**真实的** AstrBot provider 类，验证的是生产上真正会被调用到的包装器。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import os
import shutil
import tempfile
import unittest

import astrbot_plugin_image_slim.main as plugin_main
from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
from astrbot_plugin_image_slim.image_slim_core import SlimSettings
from astrbot_plugin_image_slim.main import ImageSlimPlugin

from ._fixtures import astrbot_root, make_png, to_data_uri

OLD_IMAGE = to_data_uri(make_png(color=(10, 20, 30)))
NEW_IMAGE = to_data_uri(make_png(color=(30, 20, 10)))
PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = logging.getLogger("test_imgslim")

HOOKS = ("_materialize_context_image_parts", "_prepare_chat_payload")


def conversation() -> list[dict]:
    return [
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": OLD_IMAGE}}]},
        {"role": "assistant", "content": "好的"},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": NEW_IMAGE}},
                {"type": "text", "text": "看这张"},
            ],
        },
    ]


class HookLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.originals = {name: getattr(ProviderOpenAIOfficial, name) for name in HOOKS}

    def tearDown(self):
        plugin_main.uninstall_hooks()
        for name, function in self.originals.items():
            setattr(ProviderOpenAIOfficial, name, function)

    def test_install_is_idempotent_and_refreshes_settings(self):
        self.assertTrue(plugin_main.install_hooks(SlimSettings(keep_recent_messages=1), log=LOG))
        patched = ProviderOpenAIOfficial._materialize_context_image_parts
        self.assertTrue(getattr(patched, "_imgslim_patched", False))

        self.assertTrue(
            plugin_main.install_hooks(SlimSettings(keep_recent_messages=2), log=LOG)
        )
        self.assertIs(
            ProviderOpenAIOfficial._materialize_context_image_parts,
            patched,
            "重复安装不应套第二层",
        )
        self.assertEqual(ProviderOpenAIOfficial._imgslim_settings.keep_recent_messages, 2)

    def test_uninstall_restores_original_functions(self):
        plugin_main.install_hooks(SlimSettings(), log=LOG)
        self.assertIsNot(
            ProviderOpenAIOfficial._prepare_chat_payload,
            self.originals["_prepare_chat_payload"],
        )

        self.assertTrue(plugin_main.uninstall_hooks())

        for name in HOOKS:
            self.assertIs(getattr(ProviderOpenAIOfficial, name), self.originals[name])

    def test_uninstall_after_double_install_restores_original(self):
        """__init__ 与 initialize() 各装一次，卸载仍要能还原（这里回归过一个 bug）。"""
        plugin_main.install_hooks(SlimSettings(), log=LOG)
        plugin_main.install_hooks(SlimSettings(), log=LOG)

        self.assertTrue(plugin_main.uninstall_hooks())

        for name in HOOKS:
            self.assertIs(getattr(ProviderOpenAIOfficial, name), self.originals[name])

    def test_uninstall_works_even_if_module_state_was_lost(self):
        """模块被重新 import（_state 归零）时，靠包装器自带的 _imgslim_orig 还原。"""
        plugin_main.install_hooks(SlimSettings(), log=LOG)
        plugin_main._state["originals"] = {}

        self.assertTrue(plugin_main.uninstall_hooks())

        for name in HOOKS:
            self.assertIs(getattr(ProviderOpenAIOfficial, name), self.originals[name])

    def test_plugin_class_does_not_define_dunder_del(self):
        # star_manager 里：有 __del__ 就**不会**调用 terminate()，钩子就拆不掉了。
        self.assertNotIn("__del__", ImageSlimPlugin.__dict__)
        self.assertTrue(inspect.iscoroutinefunction(ImageSlimPlugin.terminate))
        self.assertTrue(inspect.iscoroutinefunction(ImageSlimPlugin.initialize))


class MaterializeHookTest(unittest.TestCase):
    def setUp(self):
        self.originals = {name: getattr(ProviderOpenAIOfficial, name) for name in HOOKS}
        self.provider = ProviderOpenAIOfficial.__new__(ProviderOpenAIOfficial)

    def tearDown(self):
        plugin_main.uninstall_hooks()
        for name, function in self.originals.items():
            setattr(ProviderOpenAIOfficial, name, function)

    def test_strips_old_images_and_never_mutates_input(self):
        plugin_main.install_hooks(
            SlimSettings(keep_recent_messages=1, log_summary=False), log=LOG
        )
        messages = conversation()
        snapshot = copy.deepcopy(messages)

        with astrbot_root():
            out = asyncio.run(
                self.provider._materialize_context_image_parts(messages)
            )

        # 旧图 → 文本占位
        self.assertEqual(out[0]["content"][0]["type"], "text")
        self.assertIn("[图片已省略]", out[0]["content"][0]["text"])
        # 本轮图仍然是图片块（被原函数 materialize 成 data URL）
        self.assertEqual(out[2]["content"][0]["type"], "image_url")
        self.assertEqual(out[2]["content"][1]["text"], "看这张")
        # ★关键：入参（= 深拷贝传进来的那个列表）一个字节都没改
        self.assertEqual(messages, snapshot)
        self.assertIsNot(out, messages)

    def test_disabled_sends_every_image(self):
        plugin_main.install_hooks(SlimSettings(enabled=False), log=LOG)
        messages = conversation()

        with astrbot_root():
            out = asyncio.run(
                self.provider._materialize_context_image_parts(messages)
            )

        self.assertEqual(out[0]["content"][0]["type"], "image_url")
        self.assertEqual(out[2]["content"][0]["type"], "image_url")

    def test_fails_open_when_stripping_raises(self):
        plugin_main.install_hooks(SlimSettings(log_summary=False), log=LOG)
        original_slim = plugin_main.slim_messages

        def boom(*args, **kwargs):
            raise RuntimeError("boom")

        plugin_main.slim_messages = boom
        try:
            messages = conversation()
            with astrbot_root():
                out = asyncio.run(
                    self.provider._materialize_context_image_parts(messages)
                )
        finally:
            plugin_main.slim_messages = original_slim

        # 原函数照样跑完，图片原样保留（宁可多发图，也不能让这轮请求挂）
        self.assertEqual(len(out), len(messages))
        self.assertEqual(out[0]["content"][0]["type"], "image_url")


class PrepareHookTest(unittest.TestCase):
    def test_fallback_slims_payload_messages_in_place(self):
        class _Fake:
            _imgslim_settings = SlimSettings(keep_recent_messages=1, log_summary=False)

        messages = conversation()

        async def original(self, *args, **kwargs):
            return {"messages": messages}, messages

        wrapped = plugin_main._wrap_prepare(original)
        payloads, context = asyncio.run(wrapped(_Fake()))

        self.assertIs(payloads["messages"], context)
        self.assertEqual(messages[0]["content"][0]["type"], "text")
        self.assertEqual(messages[2]["content"][0]["type"], "image_url")

    def test_fallback_failure_keeps_payload(self):
        class _Fake:
            _imgslim_settings = SlimSettings(log_summary=False)

        messages = [{"role": "user", "content": "纯文本"}]

        async def original(self, *args, **kwargs):
            return {"messages": messages}, messages

        wrapped = plugin_main._wrap_prepare(original)
        payloads, context = asyncio.run(wrapped(_Fake()))

        self.assertEqual(payloads["messages"], [{"role": "user", "content": "纯文本"}])


class PrepareChatPayloadIntegrationTest(unittest.TestCase):
    """跑真实的 `_prepare_chat_payload`：**历史 contexts 必须原封不动**。"""

    def setUp(self):
        self.originals = {name: getattr(ProviderOpenAIOfficial, name) for name in HOOKS}

    def tearDown(self):
        plugin_main.uninstall_hooks()
        for name, function in self.originals.items():
            setattr(ProviderOpenAIOfficial, name, function)

    @staticmethod
    def _make_provider():
        from types import SimpleNamespace

        provider = ProviderOpenAIOfficial.__new__(ProviderOpenAIOfficial)
        provider.model_name = "deepseek-chat"
        provider.provider_config = {}
        provider.provider_settings = {}
        provider.client = SimpleNamespace(
            base_url=SimpleNamespace(host="api.example.com")
        )
        return provider

    def test_history_contexts_are_never_written_to(self):
        plugin_main.install_hooks(
            SlimSettings(keep_recent_messages=2, log_summary=False), log=LOG
        )
        provider = self._make_provider()
        history = conversation()
        snapshot = copy.deepcopy(history)

        with astrbot_root():
            payloads, context_query = asyncio.run(
                provider._prepare_chat_payload(
                    prompt="hi",
                    contexts=history,
                    system_prompt="sys",
                )
            )

        messages = payloads["messages"]
        self.assertIs(messages, context_query, "payload 与 context_query 是同一个 list")
        self.assertEqual(len(messages), 5)  # system + 3 条历史 + 本轮 prompt
        self.assertEqual(messages[0], {"role": "system", "content": "sys"})
        # 索引 3 是本轮之前的最后一条带图消息（K=2 → 保留），索引 1 的旧图被降级
        self.assertEqual(messages[1]["content"][0]["type"], "text")
        self.assertIn("[图片已省略]", messages[1]["content"][0]["text"])
        self.assertEqual(messages[3]["content"][0]["type"], "image_url")

        # ★★ 最重要的断言：数据库里那份 contexts 一个字节都没被改
        self.assertEqual(history, snapshot)
        self.assertEqual(history[0]["content"][0]["type"], "image_url")


class FrameworkLoadTest(unittest.TestCase):
    """照 star_manager 的装载流程走一遍：schema → AstrBotConfig → 实例化 → 卸载。"""

    def setUp(self):
        self.originals = {name: getattr(ProviderOpenAIOfficial, name) for name in HOOKS}
        self.tmpdir = tempfile.mkdtemp(prefix="imgslim_cfg_")

    def tearDown(self):
        plugin_main.uninstall_hooks()
        for name, function in self.originals.items():
            setattr(ProviderOpenAIOfficial, name, function)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_schema_to_instance_to_terminate(self):
        import json

        from astrbot.core.config.astrbot_config import AstrBotConfig

        with open(
            os.path.join(PLUGIN_DIR, "_conf_schema.json"), encoding="utf-8"
        ) as handle:
            schema = json.load(handle)

        config = AstrBotConfig(
            config_path=os.path.join(
                self.tmpdir, "astrbot_plugin_image_slim_config.json"
            ),
            schema=schema,
        )
        # 框架用 schema 的默认值建配置；默认必须是「开、K=1」
        self.assertIs(config["enabled"], True)
        self.assertEqual(config["keep_recent_messages"], 1)

        plugin = ImageSlimPlugin(context=None, config=config)
        self.assertTrue(
            getattr(
                ProviderOpenAIOfficial._materialize_context_image_parts,
                "_imgslim_patched",
                False,
            )
        )

        asyncio.run(plugin.initialize())
        asyncio.run(plugin.terminate())

        for name in HOOKS:
            self.assertIs(getattr(ProviderOpenAIOfficial, name), self.originals[name])


class PluginPackageTest(unittest.TestCase):
    def test_module_is_importable_by_package_name(self):
        # AstrBot 就是按 data.plugins.<name>.main 加载的，相对 import 必须成立
        self.assertTrue(plugin_main.__name__.endswith("astrbot_plugin_image_slim.main"))
        self.assertTrue(callable(plugin_main.install_hooks))
        self.assertTrue(callable(plugin_main.uninstall_hooks))

    def test_metadata_yaml_matches_directory(self):
        try:
            import yaml
        except ImportError:  # pragma: no cover - 环境里一定有 PyYAML
            self.skipTest("PyYAML 不可用")

        with open(os.path.join(PLUGIN_DIR, "metadata.yaml"), encoding="utf-8") as handle:
            metadata = yaml.safe_load(handle)

        self.assertEqual(metadata["name"], os.path.basename(PLUGIN_DIR))
        self.assertEqual(metadata["name"], "astrbot_plugin_image_slim")
        for key in ("display_name", "short_desc", "desc", "version", "author", "repo"):
            self.assertIn(key, metadata)

        from astrbot.core.config.default import VERSION
        from packaging.specifiers import SpecifierSet

        self.assertIn(VERSION, SpecifierSet(str(metadata["astrbot_version"])))

    def test_conf_schema_uses_supported_types(self):
        import json

        from astrbot.core.config.default import DEFAULT_VALUE_MAP

        with open(
            os.path.join(PLUGIN_DIR, "_conf_schema.json"), encoding="utf-8"
        ) as handle:
            schema = json.load(handle)

        self.assertIn("enabled", schema)
        self.assertIn("keep_recent_messages", schema)
        for key, item in schema.items():
            with self.subTest(key=key):
                self.assertIn(item["type"], DEFAULT_VALUE_MAP)
                self.assertTrue(item.get("description"))
                self.assertIn("default", item)

    def test_default_config_matches_readme_contract(self):
        settings = SlimSettings.from_config({})
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.keep_recent_messages, 1)


if __name__ == "__main__":
    unittest.main()
