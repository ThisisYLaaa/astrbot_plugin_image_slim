# -*- coding: utf-8 -*-
"""Files API 试点：白名单硬跳过 / 缓存 / 过期重传 / fail-open / 并发合并。

全部离线：HTTP 用注入的 upload 桩或 ``httpx.MockTransport``，不碰真实网络。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from astrbot_plugin_image_slim.files_api import (
    DEFAULT_PURPOSE,
    FILE_TTL_SECONDS,
    FileIdCache,
    FilesApiError,
    FilesApiPilot,
    FilesApiSettings,
    MAX_TTL_SECONDS,
    MIN_TTL_SECONDS,
    image_bytes_from_ref,
    build_client,
    provider_identity,
    upload_file,
)

from ._fixtures import make_png, to_data_uri


class Clock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class RecordingLog:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.infos: list[str] = []

    def warning(self, fmt, *args):
        self.warnings.append(fmt % args if args else str(fmt))

    def info(self, fmt, *args):
        self.infos.append(fmt % args if args else str(fmt))


class UploadSpy:
    def __init__(self, *, fail: bool = False, delay: float = 0.0) -> None:
        self.calls: list[dict] = []
        self.fail = fail
        self.delay = delay

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise FilesApiError("HTTP 500: boom")
        return {"id": f"file-api-{len(self.calls):04d}", "purpose": kwargs.get("purpose")}


class FakeProvider:
    def __init__(
        self,
        provider_id: str = "my-deepseek",
        model: str = "deepseek-flash",
        api_base: str = "https://api.deepseek.com",
        api_key: str = "sk-provider",
    ) -> None:
        self.provider_config = {"id": provider_id, "api_base": api_base}
        self._model = model
        self._key = api_key
        self.client = SimpleNamespace(
            base_url=SimpleNamespace(host=api_base.split("//")[-1].split("/")[0])
        )

    def get_model(self) -> str:
        return self._model

    def get_current_key(self) -> str:
        return self._key


def image_messages(png: bytes | None = None, count: int = 1) -> list[dict]:
    png = png or make_png()
    content = [
        {"type": "image_url", "image_url": {"url": to_data_uri(png)}} for _ in range(count)
    ]
    content.append({"type": "text", "text": "看图"})
    return [{"role": "user", "content": content}]


class PilotTestCase(unittest.TestCase):
    """公共夹具：临时目录 + 可控时钟 + 上传桩。"""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="imgslim_files_"))
        self.clock = Clock()
        self.log = RecordingLog()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def make_pilot(self, spy: UploadSpy, **overrides) -> FilesApiPilot:
        config = {
            "enabled": True,
            "cache_path": str(self.tmpdir / "files_api_cache.json"),
        }
        config.update(overrides)
        settings = FilesApiSettings.from_config(config)
        cache = FileIdCache(settings.resolved_cache_path, clock=self.clock)
        return FilesApiPilot(settings, cache=cache, upload=spy, log=self.log)


class AllowlistTest(PilotTestCase):
    """① 白名单外不发请求（HTTP 计数必须为 0）。"""

    def test_provider_not_in_allowlist(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy)
        messages = image_messages()

        out, stats = asyncio.run(
            pilot.convert_messages(FakeProvider(provider_id="ch26"), messages)
        )

        self.assertEqual(spy.calls, [])
        self.assertEqual(out, messages)
        self.assertEqual(stats.converted, 0)
        self.assertEqual(len(self.log.warnings), 1)
        self.assertIn("当前 provider 不支持 Files API", self.log.warnings[0])

    def test_composite_provider_id_matches_source(self):
        """2026-11-29 生产实测踩到：provider_config["id"] 是 "my-deepseek/deepseek-flash"，
        而白名单只写 my-deepseek → 精确匹配必然失败。复合 id 的 source 段也要认。"""
        spy = UploadSpy()
        pilot = self.make_pilot(spy)

        out, stats = asyncio.run(
            pilot.convert_messages(
                FakeProvider(provider_id="my-deepseek/deepseek-flash"), image_messages()
            )
        )

        self.assertEqual(len(spy.calls), 1)
        self.assertEqual(stats.converted, 1)
        self.assertEqual(self.log.warnings, [])

    def test_composite_provider_id_other_source_is_skipped(self):
        """别的 source 的复合 id 不能被白名单误放行。"""
        spy = UploadSpy()
        pilot = self.make_pilot(spy)

        out, stats = asyncio.run(
            pilot.convert_messages(
                FakeProvider(provider_id="other-provider/deepseek-v4.1-flash", model="deepseek-v4.1-flash"),
                image_messages(),
            )
        )

        self.assertEqual(spy.calls, [])
        self.assertEqual(stats.converted, 0)
        self.assertEqual(len(self.log.warnings), 1)

    def test_model_not_in_allowlist(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy)
        messages = image_messages()

        out, stats = asyncio.run(
            pilot.convert_messages(FakeProvider(model="deepseek-chat"), messages)
        )

        self.assertEqual(spy.calls, [])
        self.assertEqual(stats.converted, 0)
        self.assertEqual(len(self.log.warnings), 1)

    def test_provider_api_base_not_deepseek_is_a_hard_skip(self):
        """ch26 那种链路：白名单命中也不能发，否则 file_id 静默丢图。"""
        spy = UploadSpy()
        pilot = self.make_pilot(spy)
        provider = FakeProvider(
            provider_id="my-deepseek", api_base="https://relay.example.com"
        )

        out, stats = asyncio.run(pilot.convert_messages(provider, image_messages()))

        self.assertEqual(spy.calls, [])
        self.assertEqual(stats.converted, 0)
        self.assertIn("file_id 只在 api.deepseek.com 账号内有效", self.log.warnings[0])

    def test_pilot_api_base_not_deepseek_is_a_hard_skip(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy, api_base="https://ch26.example.com")

        out, stats = asyncio.run(pilot.convert_messages(FakeProvider(), image_messages()))

        self.assertEqual(spy.calls, [])
        self.assertEqual(stats.converted, 0)

    def test_disabled_reads_nothing_and_warns_nothing(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy, enabled=False)
        messages = image_messages()

        out, stats = asyncio.run(pilot.convert_messages(FakeProvider(), messages))

        self.assertEqual(spy.calls, [])
        self.assertIs(out, messages)
        self.assertEqual(self.log.warnings, [])

    def test_warning_is_emitted_once(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy)

        for _ in range(3):
            asyncio.run(
                pilot.convert_messages(FakeProvider(provider_id="ch26"), image_messages())
            )

        self.assertEqual(len(self.log.warnings), 1)

    def test_wildcards_allow_everything(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy, provider_allowlist=["*"], model_allowlist=["*"])

        out, stats = asyncio.run(pilot.convert_messages(FakeProvider(), image_messages()))

        self.assertEqual(len(spy.calls), 1)
        self.assertEqual(stats.converted, 1)


class ConvertTest(PilotTestCase):
    def test_image_block_becomes_file_block(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy)
        messages = image_messages()

        out, stats = asyncio.run(pilot.convert_messages(FakeProvider(), messages))

        part = out[0]["content"][0]
        self.assertEqual(part["type"], "file")
        self.assertTrue(part["file_id"].startswith("file-api-"))
        self.assertNotIn("image_url", part)
        # 紧挨着的文本块原样保留
        self.assertEqual(out[0]["content"][1], {"type": "text", "text": "看图"})
        self.assertEqual(stats.converted, 1)
        self.assertEqual(stats.uploaded, 1)
        # purpose 必须是 user_data（传 vision 会 400）
        self.assertEqual(spy.calls[0]["purpose"], DEFAULT_PURPOSE)
        self.assertEqual(DEFAULT_PURPOSE, "user_data")
        # 入参没被改
        self.assertEqual(messages[0]["content"][0]["type"], "image_url")
        self.assertEqual(len(spy.calls), 1)

    def test_multiple_distinct_images_are_uploaded_separately(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy)
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": to_data_uri(make_png(color=(r, 0, 0)))
                        },
                    }
                    for r in (10, 20, 30)
                ],
            }
        ]

        out, stats = asyncio.run(pilot.convert_messages(FakeProvider(), messages))

        self.assertEqual(stats.uploaded, 3)
        self.assertEqual(len(spy.calls), 3)
        types = [part["type"] for part in out[0]["content"]]
        self.assertEqual(types, ["file", "file", "file"])

    def test_same_image_twice_is_uploaded_once(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy)
        messages = image_messages(count=2)

        out, stats = asyncio.run(pilot.convert_messages(FakeProvider(), messages))

        self.assertEqual(len(spy.calls), 1)
        self.assertEqual(stats.uploaded, 1)
        self.assertEqual(stats.reused, 1)
        first, second = out[0]["content"][0], out[0]["content"][1]
        self.assertEqual(first["file_id"], second["file_id"])

    def test_non_data_refs_are_left_alone(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy)
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
                    {"type": "image_url", "image_url": {"url": "data:image/png,abc"}},
                ],
            }
        ]

        out, stats = asyncio.run(pilot.convert_messages(FakeProvider(), messages))

        self.assertEqual(stats.skipped, 2)
        self.assertEqual(spy.calls, [])
        self.assertEqual(out, messages)


class CacheTest(PilotTestCase):
    """② 命中缓存不重传；③ 过期会重传。"""

    def test_second_call_reuses_file_id(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy)

        first, first_stats = asyncio.run(
            pilot.convert_messages(FakeProvider(), image_messages())
        )
        second, second_stats = asyncio.run(
            pilot.convert_messages(FakeProvider(), image_messages())
        )

        self.assertEqual(len(spy.calls), 1)
        self.assertEqual(first_stats.uploaded, 1)
        self.assertEqual(second_stats.reused, 1)
        self.assertEqual(first[0]["content"][0], second[0]["content"][0])

    def test_expired_entry_is_reuploaded(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy)

        asyncio.run(pilot.convert_messages(FakeProvider(), image_messages()))
        self.clock.advance(FILE_TTL_SECONDS - 10)
        _, fresh = asyncio.run(pilot.convert_messages(FakeProvider(), image_messages()))
        self.assertEqual(len(spy.calls), 1, "还没过期，不该重传")
        self.assertEqual(fresh.reused, 1)

        self.clock.advance(20)  # 越过 3 天
        _, expired = asyncio.run(pilot.convert_messages(FakeProvider(), image_messages()))
        self.assertEqual(len(spy.calls), 2, "过期后应重传")
        self.assertEqual(expired.uploaded, 1)

    def test_cache_file_shape_and_reload(self):
        spy = UploadSpy()
        pilot = self.make_pilot(spy)
        asyncio.run(pilot.convert_messages(FakeProvider(), image_messages()))

        cache_path = Path(pilot.cache.path)
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["purpose"], DEFAULT_PURPOSE)
        self.assertEqual(len(payload["entries"]), 1)
        entry = next(iter(payload["entries"].values()))
        self.assertTrue(entry["file_id"].startswith("file-api-"))
        self.assertEqual(entry["bytes"], len(make_png()))
        self.assertAlmostEqual(
            entry["expires_at"] - entry["created_at"], FILE_TTL_SECONDS
        )
        # tmp 文件不能残留
        self.assertEqual(list(cache_path.parent.glob("*.tmp")), [])

        reloaded = FileIdCache(cache_path, clock=self.clock)
        self.assertIsNotNone(reloaded.get(next(iter(payload["entries"]))))

    def test_corrupt_cache_file_is_ignored(self):
        path = self.tmpdir / "broken.json"
        path.write_text("{not json", encoding="utf-8")
        cache = FileIdCache(path, clock=self.clock)
        self.assertIsNone(cache.get("deadbeef"))


class FailOpenTest(PilotTestCase):
    """④ 上传失败回退 base64（消息仍然发得出去）。"""

    def test_upload_failure_keeps_image_url(self):
        spy = UploadSpy(fail=True)
        pilot = self.make_pilot(spy)
        messages = image_messages()

        out, stats = asyncio.run(pilot.convert_messages(FakeProvider(), messages))

        self.assertEqual(stats.failed, 1)
        self.assertEqual(stats.converted, 0)
        self.assertEqual(out[0]["content"][0]["type"], "image_url")
        self.assertEqual(out, messages)
        self.assertEqual(len(self.log.warnings), 1)

    def test_failure_warning_is_emitted_once(self):
        spy = UploadSpy(fail=True)
        pilot = self.make_pilot(spy)
        for _ in range(3):
            asyncio.run(pilot.convert_messages(FakeProvider(), image_messages()))
        self.assertEqual(len(self.log.warnings), 1)


class ConcurrencyTest(PilotTestCase):
    """⑤ 并发两次只上传一次。"""

    def test_concurrent_uploads_are_coalesced(self):
        spy = UploadSpy(delay=0.05)
        pilot = self.make_pilot(spy)
        provider = FakeProvider()

        async def run_both():
            return await asyncio.gather(
                pilot.convert_messages(provider, image_messages()),
                pilot.convert_messages(provider, image_messages()),
            )

        (out_a, stats_a), (out_b, stats_b) = asyncio.run(run_both())

        self.assertEqual(len(spy.calls), 1, "同一 sha256 的并发上传必须合并")
        self.assertEqual(out_a[0]["content"][0]["file_id"], out_b[0]["content"][0]["file_id"])
        self.assertEqual(stats_a.uploaded + stats_b.uploaded, 1)
        self.assertEqual(stats_a.reused + stats_b.reused, 1)


class HelpersTest(PilotTestCase):
    def test_image_bytes_from_ref(self):
        png = make_png()
        data, mime = image_bytes_from_ref(to_data_uri(png))
        self.assertEqual(data, png)
        self.assertEqual(mime, "image/png")

        self.assertIsNone(image_bytes_from_ref("https://x/y.png"))
        self.assertIsNone(image_bytes_from_ref("data:image/png;base64"))  # 没有逗号
        self.assertIsNone(image_bytes_from_ref("data:image/png,abc"))  # 不是 base64
        self.assertIsNone(image_bytes_from_ref(""))

    def test_provider_identity_from_fake_provider(self):
        identity = provider_identity(FakeProvider())
        self.assertEqual(identity.provider_id, "my-deepseek")
        self.assertEqual(identity.model, "deepseek-flash")
        self.assertEqual(identity.api_host, "api.deepseek.com")
        self.assertEqual(identity.api_key, "sk-provider")

    def test_provider_identity_survives_empty_object(self):
        identity = provider_identity(object())
        self.assertEqual(identity.provider_id, "")
        self.assertEqual(identity.model, "")
        self.assertEqual(identity.api_host, "")

    def test_settings_defaults_and_string_lists(self):
        settings = FilesApiSettings.from_config({})
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.provider_allowlist, ("my-deepseek",))
        self.assertEqual(settings.model_allowlist, ("deepseek-flash",))
        self.assertEqual(settings.api_base, "https://api.deepseek.com")

        parsed = FilesApiSettings.from_config(
            {"provider_allowlist": "my-deepseek, ds-backup", "model_allowlist": ["a", "b"]}
        )
        self.assertEqual(parsed.provider_allowlist, ("my-deepseek", "ds-backup"))
        self.assertEqual(parsed.model_allowlist, ("a", "b"))

    def test_ttl_days_is_user_configurable_and_clamped(self):
        """保质期可配；官方只接受 1 小时~30 天，越界要夹紧。"""
        # 默认 3 天
        self.assertEqual(FilesApiSettings.from_config({}).ttl_seconds, 3 * 86400)
        # 正常改
        self.assertEqual(
            FilesApiSettings.from_config({"ttl_days": 7}).ttl_seconds, 7 * 86400
        )
        # 字符串也认
        self.assertEqual(
            FilesApiSettings.from_config({"ttl_days": "1.5"}).ttl_seconds, int(1.5 * 86400)
        )
        # 下界：1 小时
        self.assertEqual(
            FilesApiSettings.from_config({"ttl_days": 0.001}).ttl_seconds, MIN_TTL_SECONDS
        )
        # 上界：30 天
        self.assertEqual(
            FilesApiSettings.from_config({"ttl_days": 999}).ttl_seconds, MAX_TTL_SECONDS
        )
        # 0 / 负数 / 乱填 → 回落默认
        for bad in (0, -5, "abc", None, float("nan"), float("inf")):
            self.assertEqual(
                FilesApiSettings.from_config({"ttl_days": bad}).ttl_seconds,
                3 * 86400,
                f"ttl_days={bad!r} 应回落默认",
            )

    def test_upload_uses_configured_ttl(self):
        """pilot 上传时必须把用户配的 ttl 作为 expires_after 发出去。"""
        spy = UploadSpy()
        pilot = self.make_pilot(spy, ttl_days=7)

        asyncio.run(pilot.convert_messages(FakeProvider(), image_messages()))

        self.assertEqual(len(spy.calls), 1)
        self.assertEqual(spy.calls[0].get("expires_after"), 7 * 86400)

    def test_cache_ttl_follows_settings(self):
        """本地缓存不能比服务端活得久，否则会拿已删的 file_id 去请求（400）。"""
        for days in (1, 3, 10):
            pilot = self.make_pilot(UploadSpy(), ttl_days=days)
            self.assertEqual(pilot.cache.ttl_seconds, days * 86400)

    def test_stats_summary(self):
        from astrbot_plugin_image_slim.files_api import PilotStats

        stats = PilotStats(converted=2, reused=1, uploaded=1)
        text = stats.summary()
        self.assertIn("file_blocks=2", text)
        self.assertTrue(stats.changed)


class BuildClientTest(unittest.TestCase):
    """2026-11-29 生产坑：本机 ProxyOverride 含 '::1,[::1]'，httpx 在 trust_env=True
    时构造阶段就抛 InvalidURL，上传 100% 失败并被 fail-open 吞掉（看起来"试点开着
    但永远不生效"）。build_client() 必须能退回 trust_env=False + 显式代理。"""

    def test_falls_back_when_trust_env_construction_raises(self):
        real = httpx.AsyncClient
        seen: list[dict] = []

        def boom(*args, **kwargs):
            seen.append(kwargs)
            if "trust_env" not in kwargs:
                raise httpx.InvalidURL("Invalid port: ':1]'")
            return real(*args, **kwargs)

        httpx.AsyncClient = boom
        try:
            client = build_client()
        finally:
            httpx.AsyncClient = real

        self.assertEqual(len(seen), 2)
        self.assertNotIn("trust_env", seen[0])
        self.assertIs(seen[1].get("trust_env"), False)
        self.assertIsInstance(client, real)

    def test_prefers_default_client_when_construction_succeeds(self):
        """构造成功时不要多此一举地关掉 trust_env（企业代理场景要靠它）。"""
        real = httpx.AsyncClient
        sentinel = object()
        seen: list[dict] = []

        def ok(*args, **kwargs):
            seen.append(kwargs)
            return sentinel

        httpx.AsyncClient = ok
        try:
            client = build_client()
        finally:
            httpx.AsyncClient = real

        self.assertEqual(len(seen), 1)
        self.assertNotIn("trust_env", seen[0])
        self.assertIs(client, sentinel)


class UploadContractTest(unittest.TestCase):
    """`upload_file` 的 multipart / purpose / 错误处理契约（用 MockTransport，无网络）。"""

    def _client_factory(self, handler):
        transport = httpx.MockTransport(handler)
        return lambda: httpx.AsyncClient(transport=transport)

    def test_multipart_purpose_and_headers(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("authorization")
            seen["body"] = request.content
            return httpx.Response(
                200,
                json={
                    "id": "file-api-1234",
                    "object": "file",
                    "bytes": 10,
                    "purpose": "user_data",
                },
            )

        payload = asyncio.run(
            upload_file(
                api_base="https://api.deepseek.com",
                api_key="sk-test",
                filename="image-abc.png",
                data=b"1234567890",
                client_factory=self._client_factory(handler),
            )
        )

        self.assertEqual(payload["id"], "file-api-1234")
        self.assertEqual(seen["url"], "https://api.deepseek.com/files")
        self.assertEqual(seen["auth"], "Bearer sk-test")
        body = seen["body"]
        self.assertIn(b'name="purpose"', body)
        self.assertIn(b"user_data", body)
        self.assertIn(b'name="file"', body)
        self.assertIn(b'filename="image-abc.png"', body)
        self.assertIn(b"1234567890", body)
        self.assertNotIn(b"vision", body)

    def test_purpose_precedes_file_and_carries_server_side_ttl(self):
        """官方要求：purpose 排在 file 之前；expires_after 让服务端自动过期
        （不传就永久有效，会一直占 10000 文件 / 25 GiB 的额度）。"""
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = request.content
            return httpx.Response(200, json={"id": "file-api-ttl", "object": "file"})

        asyncio.run(
            upload_file(
                api_base="https://api.deepseek.com",
                api_key="sk-test",
                filename="a.png",
                data=b"x",
                client_factory=self._client_factory(handler),
            )
        )

        body = seen["body"]
        self.assertLess(body.index(b'name="purpose"'), body.index(b'name="file"'))
        self.assertIn(b'name="expires_after[anchor]"', body)
        self.assertIn(b"created_at", body)
        self.assertIn(b'name="expires_after[seconds]"', body)
        self.assertIn(str(FILE_TTL_SECONDS).encode(), body)

    def test_no_ttl_fields_when_expires_after_is_none(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = request.content
            return httpx.Response(200, json={"id": "file-api-notll", "object": "file"})

        asyncio.run(
            upload_file(
                api_base="https://api.deepseek.com",
                api_key="sk-test",
                filename="a.png",
                data=b"x",
                expires_after=None,
                client_factory=self._client_factory(handler),
            )
        )

        self.assertNotIn(b"expires_after", seen["body"])

    def test_http_error_raises_files_api_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": {"message": "bad purpose"}})

        with self.assertRaises(FilesApiError) as ctx:
            asyncio.run(
                upload_file(
                    api_base="https://api.deepseek.com",
                    api_key="sk-test",
                    filename="x.png",
                    data=b"abc",
                    client_factory=self._client_factory(handler),
                )
            )
        self.assertIn("HTTP 400", str(ctx.exception))

    def test_response_without_file_id_raises(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"object": "file"})

        with self.assertRaises(FilesApiError):
            asyncio.run(
                upload_file(
                    api_base="https://api.deepseek.com",
                    api_key="sk-test",
                    filename="x.png",
                    data=b"abc",
                    client_factory=self._client_factory(handler),
                )
            )


class PipelineIntegrationTest(PilotTestCase):
    """装进真钩子，跑框架 `_materialize_context_image_parts`：file 块要原样活下来。"""

    def setUp(self):
        super().setUp()
        import astrbot_plugin_image_slim.main as main
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial

        self.main = main
        self.provider_cls = ProviderOpenAIOfficial
        self.originals = {
            name: getattr(ProviderOpenAIOfficial, name)
            for name in ("_materialize_context_image_parts", "_prepare_chat_payload")
        }

    def tearDown(self):
        self.main.uninstall_hooks()
        for name, function in self.originals.items():
            setattr(self.provider_cls, name, function)
        super().tearDown()

    def _provider(self):
        provider = self.provider_cls.__new__(self.provider_cls)
        provider.model_name = "deepseek-flash"
        provider.provider_config = {
            "id": "my-deepseek",
            "api_base": "https://api.deepseek.com",
        }
        return provider

    def test_file_block_survives_the_frame_work_pipeline(self):
        from astrbot_plugin_image_slim.image_slim_core import SlimSettings

        spy = UploadSpy()
        pilot = self.make_pilot(spy)
        self.main.install_hooks(
            SlimSettings(keep_recent_messages=1, log_summary=False),
            pilot=pilot,
            log=self.log,
        )
        messages = image_messages()

        out = asyncio.run(
            self._provider()._materialize_context_image_parts(messages)
        )

        part = out[0]["content"][0]
        self.assertEqual(part["type"], "file")
        self.assertTrue(part["file_id"].startswith("file-api-"))
        self.assertEqual(part.get("image_url"), None)
        self.assertEqual(len(spy.calls), 1)
        # 文本块照旧
        self.assertEqual(out[0]["content"][1], {"type": "text", "text": "看图"})
        # 原始消息没被改
        self.assertEqual(messages[0]["content"][0]["type"], "image_url")


if __name__ == "__main__":
    unittest.main()
