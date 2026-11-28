# -*- coding: utf-8 -*-
"""③④ `media_utils` 的 ``data:`` 短路：逐字节等价 + 不落临时文件。

这里导入**真实的** AstrBot 模块（不是 stub），所以它验证的是生产上真会跑的代码。
"""

from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import os
import sys
import unittest

import astrbot.core.utils.media_utils as media_utils
from astrbot.core.utils.media_utils import (
    MediaResolver,
    resolve_image_ref_to_base64_data,
)

from ._fixtures import astrbot_root, count_files, make_jpeg, make_png, to_data_uri

BACKUP = os.path.join(
    os.path.dirname(os.path.abspath(media_utils.__file__)),
    "media_utils.py.bak-imgslim",
)

if not os.path.exists(BACKUP):
    # 干净安装的 AstrBot core 没有打过 data: 短路补丁，也就没有对照基线。
    # 这不是插件坏了，而是本模块的前提不存在 —— 直接跳过，不要报错。
    raise unittest.SkipTest(
        "需要打过 data: 短路补丁的 AstrBot core（同目录 media_utils.py.bak-imgslim 作对照基线）；"
        "当前 core 没有该补丁，跳过本模块"
    )


def _load_legacy_module():
    """把改动前的备份当独立模块加载，用来做等价性对照。"""
    loader = importlib.machinery.SourceFileLoader(
        "astrbot_media_utils_legacy", BACKUP
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


class ShortCircuitEquivalenceTest(unittest.TestCase):
    """③ mime 与原串语义一致、bytes 与原 base64 解码结果逐字节一致。"""

    def setUp(self):
        self.png = make_png(5, 4)
        self.uri = to_data_uri(self.png)

    def test_real_png_round_trip(self):
        resolved = asyncio.run(resolve_image_ref_to_base64_data(self.uri))

        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.mime_type, "image/png")
        self.assertEqual(resolved.to_bytes(), self.png)
        # 规范化后的 base64 必须等于原字节的 base64（下游 provider 拿到的就是这个）
        import base64

        self.assertEqual(
            resolved.base64_data, base64.b64encode(self.png).decode("ascii")
        )
        self.assertEqual(resolved.to_data_url(), self.uri)

    def test_jpeg_uri(self):
        jpeg = make_jpeg()
        resolved = asyncio.run(
            resolve_image_ref_to_base64_data(to_data_uri(jpeg, "image/jpeg"))
        )

        self.assertEqual(resolved.mime_type, "image/jpeg")
        self.assertEqual(resolved.to_bytes(), jpeg)

    def test_mime_follows_content_sniffing_like_before(self):
        # 头部写 octet-stream、内容是真 PNG：旧路径会嗅探成 image/png，短路必须一致
        resolved = asyncio.run(
            resolve_image_ref_to_base64_data(
                to_data_uri(self.png, "application/octet-stream")
            )
        )
        self.assertEqual(resolved.mime_type, "image/png")

    def test_padding_and_whitespace_are_normalized(self):
        import base64

        uri = self.uri.rstrip("=")
        resolved = asyncio.run(resolve_image_ref_to_base64_data(uri))
        self.assertEqual(resolved.to_bytes(), self.png)

        payload = base64.b64encode(self.png).decode("ascii")
        wrapped = "data:image/png;base64," + "\n".join(
            payload[i : i + 16] for i in range(0, len(payload), 16)
        )
        resolved_wrapped = asyncio.run(resolve_image_ref_to_base64_data(wrapped))
        self.assertEqual(resolved_wrapped.to_bytes(), self.png)

    def test_matches_legacy_backup_byte_for_byte(self):
        """拿改动前的源码当对照组，矩阵式比对 (base64, mime, bytes)。"""
        if not os.path.exists(BACKUP):
            self.skipTest(f"备份不存在：{BACKUP}")
        legacy = _load_legacy_module()

        import base64

        jpeg = make_jpeg()
        payload = base64.b64encode(self.png).decode("ascii")
        refs = [
            self.uri,
            to_data_uri(jpeg, "image/jpeg"),
            to_data_uri(self.png, "application/octet-stream"),
            self.uri.rstrip("="),
            "data:image/png;base64," + "\n".join(
                payload[i : i + 16] for i in range(0, len(payload), 16)
            ),
            "data:image/png;base64,!!!!",
            "data:image/png," + payload,  # 不是 base64 编码 → 两边都返回 None
        ]

        with astrbot_root() as sandbox:
            for ref in refs:
                with self.subTest(ref=ref[:48]):
                    new = asyncio.run(resolve_image_ref_to_base64_data(ref))
                    old = asyncio.run(
                        legacy.resolve_image_ref_to_base64_data(ref)
                    )
                    if old is None:
                        self.assertIsNone(new)
                        continue
                    self.assertIsNotNone(new)
                    self.assertEqual(new.base64_data, old.base64_data)
                    self.assertEqual(new.mime_type, old.mime_type)
                    self.assertEqual(new.to_bytes(), old.to_bytes())
                    self.assertEqual(new.to_bytes(), old.to_bytes())

            # 对照组确实写过临时文件（证明这条用例不是空跑）
            sandbox_temp = sandbox / "data" / "temp"
            self.assertTrue(
                sandbox_temp.exists(),
                "对照组旧路径应当 materialize 过临时文件；没有说明用例无效",
            )


class NoTempFileTest(unittest.TestCase):
    """④ 短路不产生新临时文件。"""

    def test_no_temp_path_is_ever_allocated(self):
        uri = to_data_uri(make_png())
        calls = {"count": 0}
        original = media_utils._temp_media_path

        def spy(*args, **kwargs):
            calls["count"] += 1
            return original(*args, **kwargs)

        media_utils._temp_media_path = spy
        try:
            with astrbot_root() as sandbox:
                before = count_files(sandbox / "data" / "temp")
                resolved = asyncio.run(resolve_image_ref_to_base64_data(uri))
                after = count_files(sandbox / "data" / "temp")
                temp_dir_exists = (sandbox / "data" / "temp").exists()
        finally:
            media_utils._temp_media_path = original

        self.assertIsNotNone(resolved)
        self.assertEqual(calls["count"], 0, "短路后不应再分配临时路径")
        self.assertEqual(before, 0)
        self.assertEqual(after, 0)
        self.assertFalse(
            temp_dir_exists, "连 data/temp 目录都不该被创建（旧路径会 mkdir）"
        )


class PathConsumersStillWorkTest(unittest.TestCase):
    """路径消费者（as_path / to_path / open）的契约不能被短路改掉。"""

    def test_as_path_still_materializes_a_real_file(self):
        png = make_png(3, 2)
        uri = to_data_uri(png)

        async def run():
            resolver = MediaResolver(uri, media_type="image", default_suffix=".bin")
            async with resolver.as_path() as resolved:
                self.assertTrue(resolved.path.exists())
                self.assertEqual(resolved.read_bytes(), png)
                self.assertEqual(resolved.mime_type, "image/png")
                return resolved.path

        with astrbot_root() as sandbox:
            path = asyncio.run(run())
            self.assertFalse(path.exists(), "as_path 退出时应清掉临时文件")
            self.assertTrue((sandbox / "data" / "temp").exists())

    def test_local_file_ref_unaffected(self):
        png = make_png(2, 2)
        with astrbot_root() as sandbox:
            target = sandbox / "sample.png"
            target.write_bytes(png)
            resolved = asyncio.run(resolve_image_ref_to_base64_data(str(target)))

        self.assertEqual(resolved.mime_type, "image/png")
        self.assertEqual(resolved.to_bytes(), png)

    def test_audio_and_file_refs_do_not_use_the_image_shortcut(self):
        # 只有 image 分支短路；audio/file 的 data: 仍走原路径（要转码/落盘）
        with astrbot_root():
            resolver = MediaResolver(
                "data:application/octet-stream;base64," + "QUJD",
                media_type="file",
                default_suffix=".bin",
            )
            data = asyncio.run(resolver.to_base64_data())
        self.assertEqual(data.to_bytes(), b"ABC")


if __name__ == "__main__":
    unittest.main()
