# -*- coding: utf-8 -*-
"""⑤ `_image_ref_to_data_url` 的进程内 LRU：命中/淘汰/只缓存 data: 引用。"""

from __future__ import annotations

import asyncio
import unittest

import astrbot.core.provider.sources.openai_source as openai_source

try:
    from astrbot.core.provider.sources.openai_source import (
        ProviderOpenAIOfficial,
        _DataUrlLRU,
        _IMAGE_DATA_URL_CACHE,
    )
except ImportError as _exc:  # 干净安装的 core 没有这个 LRU 补丁
    raise unittest.SkipTest(
        "需要打过 data URL LRU 补丁的 AstrBot core（缺少 _DataUrlLRU/_IMAGE_DATA_URL_CACHE）；"
        f"跳过本模块：{_exc}"
    ) from None

from ._fixtures import astrbot_root, make_png, to_data_uri


def make_provider() -> ProviderOpenAIOfficial:
    """不跑 __init__（不建 client），只要方法本身。"""
    return ProviderOpenAIOfficial.__new__(ProviderOpenAIOfficial)


class CacheHitTest(unittest.TestCase):
    def setUp(self):
        _IMAGE_DATA_URL_CACHE.clear()
        self._original = openai_source.resolve_media_ref_to_base64_data
        self.calls = 0

        async def counting(image_ref, **kwargs):
            self.calls += 1
            return await self._original(image_ref, **kwargs)

        openai_source.resolve_media_ref_to_base64_data = counting

    def tearDown(self):
        openai_source.resolve_media_ref_to_base64_data = self._original
        _IMAGE_DATA_URL_CACHE.clear()

    def test_second_call_hits_cache_and_skips_resolver(self):
        provider = make_provider()
        uri = to_data_uri(make_png())

        with astrbot_root():
            first = asyncio.run(provider._image_ref_to_data_url(uri))
            second = asyncio.run(provider._image_ref_to_data_url(uri))

        self.assertEqual(first, uri)
        self.assertEqual(second, uri)
        self.assertEqual(self.calls, 1, "第二次应当命中缓存，不再调用 resolver")

        stats = _IMAGE_DATA_URL_CACHE.stats()
        self.assertEqual(stats["hits"], 1)
        self.assertEqual(stats["misses"], 1)
        self.assertEqual(stats["entries"], 1)

    def test_strict_and_safe_share_the_same_entry(self):
        provider = make_provider()
        uri = to_data_uri(make_png())

        with astrbot_root():
            asyncio.run(provider._image_ref_to_data_url(uri, mode="safe"))
            asyncio.run(provider._image_ref_to_data_url(uri, mode="strict"))

        self.assertEqual(self.calls, 1)

    def test_local_path_refs_are_never_cached(self):
        """同一个路径的文件内容可能变（QQ 临时文件就是这样），绝不能缓存。"""
        provider = make_provider()
        with astrbot_root() as sandbox:
            target = sandbox / "a.png"
            target.write_bytes(make_png())
            asyncio.run(provider._image_ref_to_data_url(str(target)))
            asyncio.run(provider._image_ref_to_data_url(str(target)))

        self.assertEqual(self.calls, 2)
        self.assertEqual(_IMAGE_DATA_URL_CACHE.stats()["entries"], 0)

    def test_distinct_images_are_distinct_entries(self):
        provider = make_provider()
        first_uri = to_data_uri(make_png(color=(1, 2, 3)))
        second_uri = to_data_uri(make_png(color=(4, 5, 6)))

        with astrbot_root():
            asyncio.run(provider._image_ref_to_data_url(first_uri))
            asyncio.run(provider._image_ref_to_data_url(second_uri))
            asyncio.run(provider._image_ref_to_data_url(first_uri))

        self.assertEqual(self.calls, 2)
        self.assertEqual(_IMAGE_DATA_URL_CACHE.stats()["entries"], 2)


class LRUUnitTest(unittest.TestCase):
    def test_default_caps(self):
        cache = _DataUrlLRU()
        self.assertEqual(cache._max_entries, 64)
        self.assertEqual(cache._max_bytes, 64 * 1024 * 1024)

    def test_entry_limit_evicts_least_recently_used(self):
        cache = _DataUrlLRU(max_entries=2, max_bytes=10**9)
        cache.put("a", "A" * 10)
        cache.put("b", "B" * 10)
        self.assertEqual(cache.get("a"), "A" * 10)  # a 变成最近使用
        cache.put("c", "C" * 10)

        self.assertEqual(cache.stats()["entries"], 2)
        self.assertIsNone(cache.get("b"), "b 是最近最少使用的，应被淘汰")
        self.assertEqual(cache.get("a"), "A" * 10)
        self.assertEqual(cache.get("c"), "C" * 10)

    def test_byte_budget_evicts(self):
        cache = _DataUrlLRU(max_entries=10, max_bytes=100)
        cache.put("a", "A" * 60)
        cache.put("b", "B" * 60)

        stats = cache.stats()
        self.assertEqual(stats["entries"], 1)
        self.assertLessEqual(stats["bytes"], 100)
        self.assertIsNone(cache.get("a"))
        self.assertEqual(cache.get("b"), "B" * 60)

    def test_value_bigger_than_budget_is_not_stored(self):
        cache = _DataUrlLRU(max_entries=10, max_bytes=10)
        cache.put("a", "A" * 11)

        self.assertEqual(
            cache.stats(), {"entries": 0, "bytes": 0, "hits": 0, "misses": 0}
        )

    def test_same_key_replaces_without_double_counting(self):
        cache = _DataUrlLRU(max_entries=10, max_bytes=1000)
        cache.put("a", "A" * 10)
        cache.put("a", "A" * 20)

        stats = cache.stats()
        self.assertEqual(stats["entries"], 1)
        self.assertEqual(stats["bytes"], 20)

    def test_clear(self):
        cache = _DataUrlLRU()
        cache.put("a", "A")
        cache.clear()

        self.assertEqual(cache.stats()["entries"], 0)
        self.assertIsNone(cache.get("a"))


if __name__ == "__main__":
    unittest.main()
