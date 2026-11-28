# -*- coding: utf-8 -*-
"""纯逻辑层单测：占位范围、结构不变性、入参不被修改。

不需要 AstrBot：`image_slim_core` 没有任何框架依赖。
"""

from __future__ import annotations

import copy
import unittest

from astrbot_plugin_image_slim.image_slim_core import (
    DEFAULT_PLACEHOLDER,
    SlimSettings,
    build_placeholder,
    describe_data_uri,
    human_size,
    image_ref_of,
    is_image_part,
    slim_messages,
)

from ._fixtures import make_png, png_data_uri, to_data_uri

IMG_A = to_data_uri(make_png(color=(255, 0, 0)))
IMG_B = to_data_uri(make_png(color=(0, 255, 0)))
IMG_C = to_data_uri(make_png(color=(0, 0, 255)))
IMAGE_REFS = (IMG_A, IMG_B, IMG_C)


def image_part(url: str) -> dict:
    return {"type": "image_url", "image_url": {"url": url}}


def text_part(text: str) -> dict:
    return {"type": "text", "text": text}


def conversation() -> list[dict]:
    """一条带 3 张图、1 组 tool_calls/tool 结果的真实形状会话。"""
    return [
        {"role": "system", "content": "你是助手"},
        {"role": "user", "content": [text_part("看这张"), image_part(IMG_A)]},
        {
            "role": "assistant",
            "content": [image_part(IMG_B), text_part("收到")],
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "search", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
        {"role": "user", "content": [image_part(IMG_C)]},
    ]


def iter_image_parts(messages: list[dict]) -> list[dict]:
    found: list[dict] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            found.extend(part for part in content if is_image_part(part))
    return found


class KeepRecentTest(unittest.TestCase):
    """① 占位只动最后 K 条消息之外。"""

    def test_keep_one_only_strips_older_images(self):
        messages = conversation()
        snapshot = copy.deepcopy(messages)

        out, stats = slim_messages(messages, SlimSettings(keep_recent_messages=1))

        self.assertEqual(stats.messages, 5)
        self.assertEqual(stats.images, 3)
        self.assertEqual(stats.stripped, 2)
        self.assertEqual(stats.kept, 1)
        self.assertTrue(stats.changed)
        self.assertGreater(stats.chars, 0)

        # 最后一条（本轮用户消息）里的图还在，其余两张变成文本
        self.assertTrue(is_image_part(out[4]["content"][0]))
        self.assertEqual(out[1]["content"][1]["type"], "text")
        self.assertEqual(out[2]["content"][0]["type"], "text")
        self.assertIn(DEFAULT_PLACEHOLDER, out[1]["content"][1]["text"])

        # ★入参一个字节都没改（这是「不许碰 req.contexts」的护栏）
        self.assertIsNot(out, messages)
        self.assertEqual(messages, snapshot)

    def test_counts_by_message_not_by_tokens(self):
        messages = conversation()
        out, stats = slim_messages(messages, SlimSettings(keep_recent_messages=3))

        # 最后 3 条消息（assistant / tool / 最后一条 user）里的图保留；
        # 只有第一条 user（索引 1）的图被剥 —— 按消息条数算，不按 token 估算。
        self.assertEqual(stats.stripped, 1)
        self.assertEqual(stats.kept, 2)
        self.assertEqual(out[1]["content"][1]["type"], "text")
        self.assertTrue(is_image_part(out[2]["content"][0]))
        self.assertTrue(is_image_part(out[4]["content"][0]))

    def test_keep_zero_strips_all(self):
        out, stats = slim_messages(conversation(), SlimSettings(keep_recent_messages=0))

        self.assertEqual(stats.stripped, 3)
        self.assertEqual(stats.kept, 0)
        self.assertEqual(iter_image_parts(out), [])

    def test_large_keep_changes_nothing(self):
        messages = conversation()
        snapshot = copy.deepcopy(messages)

        out, stats = slim_messages(messages, SlimSettings(keep_recent_messages=99))

        self.assertEqual(stats.stripped, 0)
        self.assertEqual(stats.kept, 3)
        self.assertFalse(stats.changed)
        self.assertEqual(out, snapshot)
        # 没变的元素连对象都不换（省内存，也证明我们没有无谓拷贝）
        self.assertIs(out[0], messages[0])
        self.assertIs(out[4], messages[4])

    def test_disabled_settings_are_a_noop(self):
        messages = conversation()
        out, stats = slim_messages(messages, SlimSettings(enabled=False))

        self.assertFalse(stats.changed)
        self.assertIs(out, messages)

    def test_non_list_and_empty_input(self):
        self.assertEqual(slim_messages(None, SlimSettings())[1].messages, 0)
        self.assertEqual(slim_messages([], SlimSettings())[1].messages, 0)

    def test_message_shapes_that_must_be_ignored(self):
        messages = [
            "not-a-message",
            {"role": "tool", "tool_call_id": "x", "content": "纯字符串结果"},
            {"role": "user", "content": "纯文本"},
            {"role": "user", "content": [{"type": "text", "text": "无图"}]},
        ]
        out, stats = slim_messages(messages, SlimSettings(keep_recent_messages=0))

        self.assertEqual(stats.stripped, 0)
        self.assertEqual(stats.images, 0)
        self.assertEqual(out, messages)


class StructureInvariantTest(unittest.TestCase):
    """② 占位后 tool_call / tool_result 配对不变、结构不塌。"""

    def test_tool_calls_and_tool_messages_survive(self):
        messages = conversation()
        out, _ = slim_messages(messages, SlimSettings(keep_recent_messages=1))

        self.assertEqual(out[2]["role"], "assistant")
        self.assertEqual(out[2]["tool_calls"], messages[2]["tool_calls"])
        self.assertEqual(out[3]["role"], "tool")
        self.assertEqual(out[3]["content"], '{"ok": true}')
        self.assertEqual(out[3]["tool_call_id"], "call_1")

        call_ids = [call["id"] for call in out[2]["tool_calls"]]
        tool_ids = [m.get("tool_call_id") for m in out if m.get("role") == "tool"]
        self.assertEqual(call_ids, ["call_1"])
        self.assertEqual(tool_ids, call_ids)

    def test_message_count_order_and_keys_are_preserved(self):
        messages = conversation()
        out, _ = slim_messages(messages, SlimSettings(keep_recent_messages=1))

        self.assertEqual(len(out), len(messages))
        self.assertEqual([m["role"] for m in out], [m["role"] for m in messages])
        for before, after in zip(messages, out):
            self.assertEqual(list(after), list(before))

    def test_no_empty_content(self):
        messages = conversation()
        out, _ = slim_messages(messages, SlimSettings(keep_recent_messages=1))

        for message in out:
            content = message.get("content")
            if isinstance(content, list):
                self.assertTrue(content, "空 content 会让 OpenAI 返回 400")
                for part in content:
                    self.assertIsInstance(part, dict)
                    self.assertTrue(part.get("type"))

    def test_image_only_assistant_message_becomes_text_not_empty(self):
        messages = [{"role": "assistant", "content": [image_part(IMG_A)]}]
        out, stats = slim_messages(messages, SlimSettings(keep_recent_messages=0))

        self.assertEqual(stats.stripped, 1)
        content = out[0]["content"]
        self.assertEqual(len(content), 1)
        self.assertEqual(content[0]["type"], "text")
        self.assertTrue(content[0]["text"].strip())

    def test_surrounding_parts_keep_their_positions(self):
        messages = [
            {
                "role": "user",
                "content": [text_part("前"), image_part(IMG_A), text_part("后")],
            }
        ]
        out, _ = slim_messages(messages, SlimSettings(keep_recent_messages=0))

        content = out[0]["content"]
        self.assertEqual(len(content), 3)
        self.assertEqual(content[0], text_part("前"))
        self.assertEqual(content[2], text_part("后"))
        self.assertEqual(content[1]["type"], "text")


class PlaceholderTextTest(unittest.TestCase):
    def test_default_is_exactly_the_placeholder(self):
        out, _ = slim_messages(
            [{"role": "user", "content": [image_part(IMG_A)]}],
            SlimSettings(keep_recent_messages=0, include_digest=False),
        )
        self.assertEqual(out[0]["content"][0]["text"], DEFAULT_PLACEHOLDER)

    def test_digest_size_source_details(self):
        settings = SlimSettings(
            keep_recent_messages=0,
            include_digest=True,
            include_size=True,
            include_source=True,
        )
        out, _ = slim_messages(
            [{"role": "user", "content": [image_part(IMG_A)]}], settings
        )
        text = out[0]["content"][0]["text"]

        self.assertRegex(text, r"sha256:[0-9a-f]{8}\b")
        self.assertIn("image/png", text)
        self.assertIn("data:image/png;base64", text)
        # 占位里绝不能塞 base64 正文
        self.assertNotIn(IMG_A.split(",", 1)[1][:32], text)
        self.assertNotIn("\n", text)

    def test_custom_text_trimmed_and_blank_falls_back(self):
        custom, _ = slim_messages(
            [{"role": "user", "content": [image_part(IMG_A)]}],
            SlimSettings(
                keep_recent_messages=0,
                placeholder_text="  [图]  ",
                include_digest=False,
            ),
        )
        self.assertEqual(custom[0]["content"][0]["text"], "[图]")

        blank, _ = slim_messages(
            [{"role": "user", "content": [image_part(IMG_A)]}],
            SlimSettings(
                keep_recent_messages=0, placeholder_text="   ", include_digest=False
            ),
        )
        self.assertEqual(blank[0]["content"][0]["text"], DEFAULT_PLACEHOLDER)

    def test_build_placeholder_handles_missing_url(self):
        settings = SlimSettings(include_digest=True, include_size=True, include_source=True)
        # 完全没有引用串 → 只有占位文本，不能带空的 sha256/来源尾巴
        self.assertEqual(
            build_placeholder({"type": "image_url"}, settings), DEFAULT_PLACEHOLDER
        )
        self.assertEqual(
            build_placeholder({"type": "image_url", "image_url": {}}, settings),
            DEFAULT_PLACEHOLDER,
        )
        # image_url 直接是字符串的非常规形状：能取到引用串，就正常带细节
        lenient = build_placeholder(
            {"type": "image_url", "image_url": "https://x/y.png"}, settings
        )
        self.assertIn("sha256:", lenient)
        self.assertIn("https://x/y.png", lenient)
        self.assertEqual(image_ref_of({"type": "image_url", "image_url": "a"}), "a")
        self.assertEqual(image_ref_of({}), "")
        self.assertEqual(image_ref_of({"type": "image_url", "image_url": {"url": 5}}), "")


class InPlaceTest(unittest.TestCase):
    def test_in_place_mutates_the_given_objects(self):
        messages = conversation()
        out, stats = slim_messages(
            messages, SlimSettings(keep_recent_messages=1), in_place=True
        )

        self.assertIs(out, messages)
        self.assertEqual(stats.stripped, 2)
        self.assertEqual(messages[1]["content"][1]["type"], "text")

    def test_dry_run_reports_without_changing_anything(self):
        messages = conversation()
        snapshot = copy.deepcopy(messages)

        out, stats = slim_messages(
            messages, SlimSettings(keep_recent_messages=0, dry_run=True)
        )

        self.assertTrue(stats.changed)
        self.assertEqual(stats.stripped, 3)
        self.assertGreater(stats.chars, 0)
        self.assertEqual(out, snapshot)
        self.assertEqual(messages, snapshot)
        self.assertEqual(len(iter_image_parts(out)), 3)


class DescribeDataUriTest(unittest.TestCase):
    def test_size_matches_real_bytes(self):
        payload = make_png(7, 5)
        mime, size = describe_data_uri(to_data_uri(payload))

        self.assertEqual(mime, "image/png")
        self.assertEqual(size, len(payload))

    def test_non_data_uri(self):
        self.assertEqual(describe_data_uri("https://example.com/a.png"), (None, None))
        self.assertEqual(describe_data_uri("data:image/png;base64"), (None, None))
        self.assertEqual(describe_data_uri("data:;base64,QUJD"), (None, 3))

    def test_human_size(self):
        self.assertEqual(human_size(0), "0B")
        self.assertEqual(human_size(1023), "1023B")
        self.assertEqual(human_size(1024), "1.0KB")
        self.assertEqual(human_size(2 * 1024 * 1024), "2.0MB")


class SettingsFromConfigTest(unittest.TestCase):
    def test_defaults(self):
        settings = SlimSettings.from_config({})

        self.assertTrue(settings.enabled)
        self.assertEqual(settings.keep_recent_messages, 1)
        self.assertEqual(settings.placeholder_text, DEFAULT_PLACEHOLDER)
        self.assertTrue(settings.include_digest)
        self.assertFalse(settings.include_size)
        self.assertFalse(settings.include_source)
        self.assertFalse(settings.dry_run)
        self.assertTrue(settings.log_summary)

    def test_string_and_bad_values(self):
        settings = SlimSettings.from_config(
            {
                "enabled": "false",
                "keep_recent_messages": "3",
                "include_size": "1",
                "include_source": "on",
                "dry_run": "YES",
            }
        )
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.keep_recent_messages, 3)
        self.assertTrue(settings.include_size)
        self.assertTrue(settings.include_source)
        self.assertTrue(settings.dry_run)

        broken = SlimSettings.from_config(
            {"keep_recent_messages": "abc", "placeholder_text": ""}
        )
        self.assertEqual(broken.keep_recent_messages, 1)
        self.assertEqual(broken.placeholder_text, DEFAULT_PLACEHOLDER)

        negative = SlimSettings.from_config({"keep_recent_messages": -5})
        self.assertEqual(negative.keep_recent_messages, 0)

    def test_none_config(self):
        self.assertTrue(SlimSettings.from_config(None).enabled)


class SchemaDefaultsMatchCoreDefaultsTest(unittest.TestCase):
    """`_conf_schema.json` 的默认值必须和 `SlimSettings` 的默认值一致。"""

    def test_schema_defaults(self):
        import json
        import os

        plugin_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(
            os.path.join(plugin_dir, "_conf_schema.json"), encoding="utf-8"
        ) as handle:
            schema = json.load(handle)

        from_schema = SlimSettings.from_config(
            {key: value.get("default") for key, value in schema.items()}
        )
        self.assertEqual(from_schema, SlimSettings())


if __name__ == "__main__":
    unittest.main()
