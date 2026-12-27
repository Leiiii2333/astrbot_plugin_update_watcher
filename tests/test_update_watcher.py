"""Offline regression tests for astrbot_plugin_update_watcher (no real network/LLM)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import shutil
import sys
import time
import types
import unittest
from datetime import UTC
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _install_astrbot_stubs() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot: Any = types.ModuleType("astrbot")
    astrbot.__path__ = []
    api: Any = types.ModuleType("astrbot.api")
    api.__path__ = []
    api.AstrBotConfig = dict
    api.logger = logging.getLogger("astrbot.test")

    class _PermissionType:
        ADMIN = "admin"

    class _Filter:
        PermissionType = _PermissionType

        @staticmethod
        def _mark(kind, *args, **kwargs):
            def decorator(func):
                func.__astrbot_filter__ = kind
                func.__astrbot_filter_args__ = args, kwargs
                return func
            return decorator

        @classmethod
        def llm_tool(cls, *args, **kwargs):
            return cls._mark("llm_tool", *args, **kwargs)

        @classmethod
        def permission_type(cls, *args, **kwargs):
            return cls._mark("permission_type", *args, **kwargs)

        @classmethod
        def command(cls, *args, **kwargs):
            return cls._mark("command", *args, **kwargs)

    class _MessageChain:
        def __init__(self):
            self.chain = []
            self.text = ""

        def message(self, text):
            self.text = text
            return self

    event_mod: Any = types.ModuleType("astrbot.api.event")
    event_mod.__path__ = []
    event_mod.AstrMessageEvent = type("AstrMessageEvent", (), {})
    event_mod.filter = _Filter()
    event_mod.MessageChain = _MessageChain

    class _Star:
        def __init__(self, context, config=None):
            self.context = context

    class _StarTools:
        @classmethod
        def get_data_dir(cls, plugin_name: str | None = None) -> Path:
            return PLUGIN_DIR / "plugin_data" / (plugin_name or "astrbot_plugin_update_watcher")

    star: Any = types.ModuleType("astrbot.api.star")
    star.__path__ = []
    star.Context = type("Context", (), {})
    star.Star = _Star
    star.StarTools = _StarTools

    class _StubResponse:
        def __init__(self, data=None, status_code=200):
            self.status_code = status_code
            self.body = json.dumps({} if data is None else data).encode("utf-8")
            self.headers = {}

    def json_response(data=None, *, status_code=200, headers=None):
        return _StubResponse(data, status_code)

    def error_response(message, *, status_code=400, data=None, headers=None):
        return _StubResponse({"status": "error", "message": message, "data": data}, status_code)

    class _RequestStub:
        username = "tester"
        payload: dict[str, Any] = {}
        query: dict[str, Any] = {}

        async def json(self, default=None):
            return self.payload

    web: Any = types.ModuleType("astrbot.api.web")
    web.__path__ = []
    web.json_response = json_response
    web.error_response = error_response
    web.request = _RequestStub()

    core: Any = types.ModuleType("astrbot.core")
    core.__path__ = []
    msg_mod: Any = types.ModuleType("astrbot.core.message")
    msg_mod.__path__ = []

    result_mod: Any = types.ModuleType("astrbot.core.message.message_event_result")
    result_mod.MessageChain = _MessageChain
    utils: Any = types.ModuleType("astrbot.core.utils")
    utils.__path__ = []
    path_mod: Any = types.ModuleType("astrbot.core.utils.astrbot_path")
    path_mod.get_astrbot_data_path = lambda: str(PLUGIN_DIR)

    astrbot.api = api
    sys.modules.update({
        "astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event_mod,
        "astrbot.api.star": star, "astrbot.api.web": web, "astrbot.core": core,
        "astrbot.core.message": msg_mod, "astrbot.core.message.message_event_result": result_mod,
        "astrbot.core.utils": utils, "astrbot.core.utils.astrbot_path": path_mod,
    })


_install_astrbot_stubs()

PACKAGE_NAME = "data.plugins.astrbot_plugin_update_watcher"


def _load_plugin():
    name = f"{PACKAGE_NAME}.main"
    if name in sys.modules:
        return sys.modules[name]
    for pkg in ("data", "data.plugins"):
        if pkg not in sys.modules:
            mod = types.ModuleType(pkg)
            mod.__path__ = []
            sys.modules[pkg] = mod
    package = types.ModuleType(PACKAGE_NAME)
    package.__path__ = [str(PLUGIN_DIR)]
    sys.modules[PACKAGE_NAME] = package
    spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / "main.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


plugin_module = _load_plugin()

from data.plugins.astrbot_plugin_update_watcher import cards, fetchers, rule_updates, summarizer  # noqa: E402
from data.plugins.astrbot_plugin_update_watcher.fetchers import FeedItem, FetchResult  # noqa: E402


class FakeFetcher:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def _next(self, key, **kwargs):
        self.calls.append((key, kwargs))
        if not self.results:
            raise AssertionError(f"unexpected fetch for {key}")
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        if callable(result):
            return result(key, kwargs)
        return result

    async def fetch_rss(self, url, **kwargs):
        return self._next(kwargs.get("source_key", ""), **kwargs)

    async def fetch_webpage(self, url, **kwargs):
        return self._next(kwargs.get("source_key", ""), **kwargs)

    async def fetch_json_feed(self, url, **kwargs):
        return self._next(kwargs.get("source_key", ""), **kwargs)

    async def fetch_github_releases(self, url, **kwargs):
        return self._next(kwargs.get("source_key", ""), **kwargs)

    async def fetch_image_bytes(self, *args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("no image expected")

    async def close(self):
        return None


class FakeContext:
    def __init__(self):
        self.sent = []
        self.send_ok = True
        self.llm_calls = []
        self.current_model_calls: list[Any] = []
        self.current_model_error: Exception | None = None
        self.using_provider: Any = None
        self.llm_response = "- AI 摘要：规则更新"

    async def send_message(self, umo, chain):
        self.sent.append((umo, chain.text))
        return self.send_ok

    def get_platform_inst(self, platform_id):
        return None

    async def get_current_chat_provider_id(self, umo=None):
        self.current_model_calls.append(umo)
        if self.current_model_error is not None:
            raise self.current_model_error
        return "test/current-model"

    async def get_using_provider_async(self, umo=None):
        return self.using_provider

    async def llm_generate(self, **kwargs):
        self.llm_calls.append(kwargs)
        if isinstance(self.llm_response, Exception):
            raise self.llm_response
        return types.SimpleNamespace(completion_text=self.llm_response)


def make_item(item_id="i1", title="新规则", **extra):
    return FeedItem(source_key=extra.pop("source_key", "rss:https://example.com/feed"), item_id=item_id, title=title, url="https://example.com/item/" + item_id, published_at="2026-12-19 09:00", excerpt="正文", category="rss", **extra)


class FakeEvent:
    def __init__(self, text, umo="aiocqhttp:GroupMessage:100"):
        self._text = text
        self.unified_msg_origin = umo
        self._group_id = "100"

    def get_message_str(self):
        return self._text

    def get_group_id(self):
        return self._group_id

    def plain_result(self, text):
        return types.SimpleNamespace(text=text)


async def collect(async_gen):
    return [item.text async for item in async_gen]


class BaseWatcherTest(unittest.IsolatedAsyncioTestCase):
    tmp_dir: Path
    instances: list[Any]
    context: FakeContext
    config: dict[str, Any]

    async def asyncSetUp(self):
        self.tmp_dir = PLUGIN_DIR / "tests" / f"_runtime_tmp_{os.getpid()}_{time.time_ns()}"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.instances = []
        self.context = FakeContext()
        self.config = {
            "enabled": False,
            "seed_on_first_run": True,
            "enable_llm_summary": False,
            "max_items_per_poll_per_sub": 5,
            "extract_ftc_pdf_text": False,
            "request_timeout_seconds": 10,
            "request_attempts": 1,
            "ftc_rules_enabled": False,
            "frc_rules_enabled": False,
        }

    async def asyncTearDown(self):
        for instance in self.instances:
            try:
                await instance.store.close()
            except Exception:
                pass
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    async def build(self, fetcher, config=None):
        cfg = {**self.config, **(config or {})}
        instance = plugin_module.UpdateWatcherPlugin(
            self.context, cfg, data_dir=self.tmp_dir, fetcher=fetcher,
        )
        await instance.initialize()
        self.instances.append(instance)
        return instance, cfg

    async def add_sub(self, instance, *, baseline_seeded=True, source_type="rss", url="https://example.com/feed", name="测试源"):
        sub, _ = await instance.store.upsert_subscription(
            umo="aiocqhttp:GroupMessage:100", source_type=source_type, url=url, name=name, summary_enabled=False,
        )
        if baseline_seeded:
            await instance.store.mark_baseline_seeded(sub.id)
            sub = await instance.store.get_subscription(sub.id)
        return sub


class PollerRegressionTest(BaseWatcherTest):
    async def test_config_reference_is_not_copied(self) -> None:
        instance = plugin_module.UpdateWatcherPlugin(self.context, self.config, data_dir=PLUGIN_DIR / "tests" / "_unused_tmp", fetcher=FakeFetcher([]))
        self.assertIs(instance.config, self.config)

    async def test_check_update_feeds_is_pure_and_does_not_block_poll(self) -> None:
        item = make_item("i1")
        fetcher = FakeFetcher([
            FetchResult(items=[item], content_hash="h1", etag="etag1"),
            FetchResult(items=[item], content_hash="h1", etag="etag1"),
        ])
        instance, _ = await self.build(fetcher)
        sub = await self.add_sub(instance)
        event = FakeEvent("/watch_check")
        raw = await instance.check_update_feeds(event, source=sub.source_key, limit=5)
        self.assertIn("新规则", raw)
        state = await instance.store.get_source_state(sub.source_key)
        self.assertEqual(state.last_content_hash, "")
        self.assertEqual(state.etag, "")
        stats = await instance.poll_once(seed_only_override=False)
        self.assertEqual(stats["sent_items"], 1)
        self.assertEqual(len(self.context.sent), 1)
        state = await instance.store.get_source_state(sub.source_key)
        self.assertEqual(state.last_content_hash, "h1")
        self.assertEqual(state.etag, "etag1")
        self.assertTrue(await instance.store.is_delivered_to_sub(sub.id, "i1"))

    async def test_failed_delivery_does_not_advance_hash_and_retries(self) -> None:
        item = make_item("i2")
        fetcher = FakeFetcher([
            FetchResult(items=[item], content_hash="h2"),
            FetchResult(items=[item], content_hash="h2"),
        ])
        instance, _ = await self.build(fetcher)
        sub = await self.add_sub(instance)
        self.context.send_ok = False
        first = await instance.poll_once(seed_only_override=False)
        self.assertEqual(first["failed_sends"], 1)
        state = await instance.store.get_source_state(sub.source_key)
        self.assertEqual(state.last_content_hash, "")
        self.assertFalse(await instance.store.is_delivered_to_sub(sub.id, "i2"))
        self.context.send_ok = True
        await instance.store.reset_delivery_state(sub.umo)
        second = await instance.poll_once(seed_only_override=False)
        self.assertEqual(second["sent_items"], 1)
        state = await instance.store.get_source_state(sub.source_key)
        self.assertEqual(state.last_content_hash, "h2")
        self.assertTrue(await instance.store.is_delivered_to_sub(sub.id, "i2"))

    async def test_304_uses_snapshot_to_deliver_pending_item(self) -> None:
        item = make_item("i3")
        fetcher = FakeFetcher([
            FetchResult(items=[item], content_hash="h3", etag="e3"),
            FetchResult(items=[], not_modified=True, status_code=304, content_hash="h3", etag="e3"),
        ])
        instance, _ = await self.build(fetcher)
        sub = await self.add_sub(instance)
        self.context.send_ok = False
        await instance.poll_once(seed_only_override=False)
        snapshot = await instance.store.get_source_snapshot(sub.source_key)
        self.assertEqual(len(snapshot), 1)
        # Simulate an older/other writer having advanced the source state already.
        state = await instance.store.get_source_state(sub.source_key)
        state.last_content_hash = "h3"
        state.etag = "e3"
        await instance.store.save_source_state(state)
        self.context.send_ok = True
        await instance.store.reset_delivery_state(sub.umo)
        stats = await instance.poll_once(seed_only_override=False)
        self.assertEqual(stats["sent_items"], 1)
        self.assertTrue(await instance.store.is_delivered_to_sub(sub.id, "i3"))
        self.assertEqual(len(self.context.sent), 2)

    async def test_304_without_snapshot_forces_unconditional_refetch(self) -> None:
        item = make_item("i4")
        calls = []

        def behave(source_key, kwargs):
            calls.append(kwargs.get("etag", ""))
            if kwargs.get("etag"):
                return FetchResult(items=[], not_modified=True, status_code=304, etag=kwargs.get("etag"))
            return FetchResult(items=[item], content_hash="h4", etag="e4")

        fetcher = FakeFetcher([behave, behave])
        instance, _ = await self.build(fetcher)
        sub = await self.add_sub(instance, baseline_seeded=False)
        await instance.store.mark_baseline_seeded(sub.id)
        state = await instance.store.get_source_state(sub.source_key)
        state.etag = "e4"
        await instance.store.save_source_state(state)
        stats = await instance.poll_once(seed_only_override=False)
        self.assertEqual(stats["sent_items"], 1)
        self.assertEqual(calls, ["e4", ""])
        self.assertTrue(await instance.store.is_delivered_to_sub(sub.id, "i4"))

    async def test_overflow_is_deferred_not_silently_dropped(self) -> None:
        i1, i2 = make_item("i1", "第一条"), make_item("i2", "第二条")
        fetcher = FakeFetcher([
            FetchResult(items=[i1, i2], content_hash="h5"),
            FetchResult(items=[i1, i2], content_hash="h5"),
        ])
        instance, _ = await self.build(fetcher, {"max_items_per_poll_per_sub": 1})
        sub = await self.add_sub(instance)
        first = await instance.poll_once(seed_only_override=False)
        self.assertEqual(first["sent_items"], 1)
        self.assertEqual(first["deferred_items"], 1)
        self.assertIn("另有 1 条", self.context.sent[0][1])
        self.assertTrue(await instance.store.is_delivered_to_sub(sub.id, "i1"))
        self.assertFalse(await instance.store.is_delivered_to_sub(sub.id, "i2"))
        state = await instance.store.get_source_state(sub.source_key)
        self.assertEqual(state.last_content_hash, "")
        second = await instance.poll_once(seed_only_override=False)
        self.assertEqual(second["sent_items"], 1)
        self.assertTrue(await instance.store.is_delivered_to_sub(sub.id, "i2"))
        state = await instance.store.get_source_state(sub.source_key)
        self.assertEqual(state.last_content_hash, "h5")

    async def test_tripped_breaker_skips_delivery_without_advancing_state(self) -> None:
        item = make_item("i6")
        fetcher = FakeFetcher([FetchResult(items=[item], content_hash="h6")])
        instance, _ = await self.build(fetcher)
        sub = await self.add_sub(instance)
        for _ in range(5):
            await instance.store.record_delivery_failure(sub.umo, "boom", max_failures=5)
        stats = await instance.poll_once(seed_only_override=False)
        self.assertEqual(stats["skipped_breaker"], 1)
        self.assertEqual(stats["sent_items"], 0)
        state = await instance.store.get_source_state(sub.source_key)
        self.assertEqual(state.last_content_hash, "")

    async def test_watch_add_rejects_invalid_css_selector(self) -> None:
        instance, _ = await self.build(FakeFetcher([]))
        event = FakeEvent("/watch_add webpage https://example.com/news 公告 --selector=a[[")
        outputs = await collect(instance.cmd_watch_add(event))
        self.assertTrue(any("CSS 选择器" in text for text in outputs), outputs)
        self.assertEqual(await instance.store.list_subscriptions(), [])


class CardsAndSummaryTest(unittest.TestCase):
    def test_item_card_fields(self) -> None:
        item = FeedItem(source_key="ftc_gm", item_id="ftc:tu:05:1", title="Team Update 05", url="https://example.com/tu-05.pdf", version="1.0", published_at="2026-12-19 09:00", excerpt="English clause", category="team_update", image_url="https://example.com/cover.png")
        summary = summarizer.SummaryResult("text", "- 中文要点", True, "sys")
        card = cards.build_item_card(item, summary, source_name="FTC", cover_image_key="img_key", remaining=2)
        self.assertEqual(card["schema"], "2.0")
        self.assertEqual(card["header"]["template"], "orange")
        self.assertIn("TU 05", json.dumps(card, ensure_ascii=False))
        self.assertIn("另有 2 条", json.dumps(card, ensure_ascii=False))
        elements = card["body"]["elements"]
        self.assertEqual(elements[0]["tag"], "img")
        self.assertEqual(elements[0]["img_key"], "img_key")
        buttons = [e for e in elements if e.get("tag") == "column_set"]
        self.assertEqual(buttons[0]["columns"][0]["elements"][0]["behaviors"][0]["type"], "open_url")

    def test_digest_card_and_text_show_overflow(self) -> None:
        rows = []
        for idx in (1, 2):
            item = make_item(f"i{idx}", f"标题{idx}")
            rows.append((item, summarizer.SummaryResult(f"text{idx}", f"- 要点{idx}", True)))
        card = cards.build_digest_card(rows, source_name="测试源", remaining=3)
        dumped = json.dumps(card, ensure_ascii=False)
        self.assertIn("标题1", dumped)
        self.assertIn("标题2", dumped)
        self.assertIn("另有 **3** 条", dumped)
        self.assertIn("原文 1", dumped)
        text = cards.build_items_text(rows, source_name="测试源", remaining=3)
        self.assertIn("text1", text)
        self.assertIn("text2", text)
        self.assertIn("另有 3 条", text)

    def test_english_summary_template_and_empty_completion_warning(self) -> None:
        item = FeedItem(source_key="rss:en", item_id="i", title="New Game Manual Released", url="https://example.com/a", excerpt="This section describes the updated scoring rules and robot inspection requirements for all teams.", category="rss")
        self.assertTrue(summarizer.looks_like_english(item))
        self.assertIn("关键条款对照", summarizer.build_system_prompt(item))
        self.assertIn("中文要点", summarizer.SUMMARY_SYSTEM_PROMPT_EN)

        class Ctx:
            async def llm_generate(self, **kwargs):
                return types.SimpleNamespace(completion_text="")

        async def run():
            with self.assertLogs(level="WARNING") as logs:
                result = await summarizer.summarize_item_structured(Ctx(), item, enable_llm=True, provider_id="p")
            self.assertFalse(result.used_llm)
            self.assertIn("降级", "\n".join(logs.output))
            return result

        asyncio.run(run())


class ConsoleApiTest(BaseWatcherTest):
    async def test_subscription_crud_and_masked_state(self) -> None:
        instance, _ = await self.build(FakeFetcher([]))
        req = plugin_module.request
        req.payload = {"source_type": "webpage", "url": "https://example.com/news", "name": "公告", "css_selector": "a[[", "umo": "aiocqhttp:GroupMessage:100"}
        bad = await instance.api_save_subscription()
        self.assertEqual(bad.status_code, 400)
        self.assertIn("无效的 CSS 选择器", json.loads(bad.body)["message"])
        req.payload["css_selector"] = ".news-list"
        ok = await instance.api_save_subscription()
        self.assertEqual(ok.status_code, 200)
        sub = json.loads(ok.body)["subscription"]
        self.assertIn("...", sub["umo_masked"])
        state = json.loads((await instance.api_state()).body)
        self.assertEqual(len(state["subscriptions"]), 1)
        self.assertNotIn("umo", state["subscriptions"][0])
        req.payload = {"id": sub["id"], "field": "summary_enabled", "value": False}
        toggled = await instance.api_toggle_subscription()
        self.assertEqual(toggled.status_code, 200)
        self.assertFalse(json.loads(toggled.body)["summary_enabled"])
        req.payload = {"id": sub["id"]}
        deleted = await instance.api_delete_subscription()
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(await instance.store.list_subscriptions(), [])

    async def test_preview_is_pure_and_builds_card(self) -> None:
        item = make_item("pv1", "预览标题")
        fetcher = FakeFetcher([FetchResult(items=[item], content_hash="pv-hash")])
        instance, _ = await self.build(fetcher)
        sub = await self.add_sub(instance)
        plugin_module.request.payload = {"id": sub.id}
        response = await instance.api_preview()
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.body)
        self.assertFalse(body["empty"])
        self.assertEqual(body["card"]["schema"], "2.0")
        self.assertIn("预览标题", body["text"])
        state = await instance.store.get_source_state(sub.source_key)
        self.assertEqual(state.last_content_hash, "")
        self.assertEqual(self.context.sent, [])

    async def test_manual_trigger_and_reset(self) -> None:
        item = make_item("tr1", "触发标题")
        fetcher = FakeFetcher([FetchResult(items=[item], content_hash="tr-hash")])
        instance, _ = await self.build(fetcher, {"seed_on_first_run": False})
        sub = await self.add_sub(instance, baseline_seeded=False)
        plugin_module.request.payload = {"id": sub.id}
        response = await instance.api_trigger()
        self.assertEqual(response.status_code, 200)
        stats = json.loads(response.body)["stats"]
        self.assertEqual(stats["sent_items"], 1)
        self.assertEqual(len(self.context.sent), 1)
        await instance.store.record_delivery_failure(sub.umo, "x", max_failures=1)
        plugin_module.request.payload = {"all": True}
        reset = await instance.api_reset()
        self.assertEqual(json.loads(reset.body)["reset"], 1)


class FetcherHelpersTest(unittest.IsolatedAsyncioTestCase):
    def test_tracking_params_cleaned(self) -> None:
        url = "https://example.com/post?id=42&utm_source=x&spm=a1&fbclid=zzz&lang=zh"
        self.assertEqual(fetchers.clean_tracking_params(url), "https://example.com/post?id=42&lang=zh")

    def test_time_utc8_and_selector_validation(self) -> None:
        import calendar
        from datetime import datetime
        stamp = calendar.timegm(datetime(2026, 12, 19, 1, 30, tzinfo=UTC).timetuple())
        struct = time.gmtime(stamp)
        formatted, ts = fetchers._format_published_utc8(struct)
        self.assertEqual(formatted, "2026-12-19 09:30")
        self.assertEqual(ts, stamp)
        self.assertEqual(fetchers.validate_css_selector(".news-list > li"), ".news-list > li")
        with self.assertRaises(ValueError):
            fetchers.validate_css_selector("a[[")

    def test_rss_parse_cleans_tracks_dedups_sorts_and_formats(self) -> None:
        rss = b"""<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<rss version=\"2.0\"><channel><title>Example EN</title>
<item><title>Older</title><link>https://example.com/old?utm_source=x&amp;id=1</link><guid>old-1</guid>
<pubDate>Fri, 18 Dec 2026 01:00:00 GMT</pubDate><description><![CDATA[<p>Older <img src=\"https://example.com/old.png\"> text</p>]]></description></item>
<item><title>Newer</title><link>https://example.com/new?utm_medium=y&amp;id=2</link><guid>new-2</guid>
<pubDate>Sat, 19 Dec 2026 01:30:00 GMT</pubDate><description>Newer body</description></item>
<item><title>Duplicate link</title><link>https://example.com/new?utm_campaign=z&amp;id=2</link><guid>new-dup</guid>
<pubDate>Sat, 19 Dec 2026 02:30:00 GMT</pubDate></item>
</channel></rss>"""
        result = fetchers.parse_rss_feed(rss, url="https://example.com/feed", source_key="rss:https://example.com/feed", max_excerpt_chars=500)
        self.assertEqual([i.title for i in result.items], ["Newer", "Older"])
        self.assertEqual(result.items[0].url, "https://example.com/new?id=2")
        self.assertEqual(result.items[0].published_at, "2026-12-19 09:30")
        self.assertEqual(result.items[1].url, "https://example.com/old?id=1")
        self.assertEqual(result.items[1].image_url, "https://example.com/old.png")
        self.assertEqual(len(result.items), 2)

    async def test_streaming_response_cap(self) -> None:
        import httpx

        def handler(request):
            return httpx.Response(200, content=b"hello world", headers={"content-type": "text/html"})

        async def resolver(host):
            return ["93.184.216.34"]

        fetcher = fetchers.UpdateFetcher(transport=httpx.MockTransport(handler), resolver=resolver)
        with self.assertRaises(fetchers.ResponseTooLargeError):
            await fetcher._request_get("https://example.com/", max_bytes=5)
        await fetcher.close()
        fetcher2 = fetchers.UpdateFetcher(transport=httpx.MockTransport(handler), resolver=resolver)
        resp = await fetcher2._request_get("https://example.com/", max_bytes=100)
        self.assertEqual(resp.text, "hello world")
        await fetcher2.close()

    async def test_mock_transport_rss_and_webpage_parsing(self) -> None:
        import httpx

        rss_bytes = b"<?xml version='1.0'?><rss version='2.0'><channel><title>T</title><item><title>A</title><link>https://example.com/a?utm_source=x</link><guid>g1</guid><pubDate>Sat, 19 Dec 2026 01:30:00 GMT</pubDate><description>Body</description></item></channel></rss>"

        def handler(request):
            if str(request.url).endswith("/feed"):
                return httpx.Response(200, content=rss_bytes, headers={"content-type": "application/rss+xml", "etag": '"e1"'})
            return httpx.Response(200, content=b"<html><head><title>Page</title><script>x()</script></head><body><div class='item'>Hello <a href='/more'>More</a></div><div class='item'>World</div></body></html>", headers={"content-type": "text/html"})

        async def resolver(host):
            return ["93.184.216.34"]

        fetcher = fetchers.UpdateFetcher(transport=httpx.MockTransport(handler), resolver=resolver)
        rss = await fetcher.fetch_rss("https://example.com/feed", source_key="rss:https://example.com/feed")
        self.assertEqual(rss.etag, '"e1"')
        self.assertEqual(len(rss.items), 1)
        self.assertEqual(rss.items[0].url, "https://example.com/a")
        page = await fetcher.fetch_webpage("https://example.com/news", source_key="webpage:https://example.com/news#sel:.item", css_selector=".item")
        self.assertEqual(len(page.items), 1)
        self.assertIn("Hello", page.items[0].excerpt)
        self.assertIn("World", page.items[0].excerpt)
        self.assertNotIn("x()", page.items[0].excerpt)
        self.assertNotEqual(page.content_hash, "")
        await fetcher.close()

    async def test_gzip_response_is_decoded_once(self) -> None:
        import gzip

        import httpx
        body = gzip.compress(b"hello gzip manual")
        def handler(request):
            return httpx.Response(200, content=body, headers={"content-type": "text/html", "content-encoding": "gzip"})
        async def resolver(host):
            return ["93.184.216.34"]
        fetcher = fetchers.UpdateFetcher(transport=httpx.MockTransport(handler), resolver=resolver)
        resp = await fetcher._request_get("https://example.com/")
        self.assertEqual(resp.text, "hello gzip manual")
        await fetcher.close()


RULES_V13 = """1 Introduction
Welcome to the manual.
R101 ROBOT must fit within an 18 in cube.
R102 Keep it safe.
2 Game Play
G101 MATCH begins on time.
G102 Stay inside the field.
T101 Endgame starts at 30 seconds.
A101 Judges use the Engineering Portfolio.
"""

RULES_V14 = """1 Introduction
Welcome to the manual.
R101 ROBOT must fit within a 20 in cube.
R103 New inspection marker required.
2 Game Play
G101 MATCH begins on time.
G102 Stay inside the field.
T101 Endgame starts at 30 seconds.
A101 Judges use the Engineering Portfolio.
"""


class FakeRuleResponse:
    def __init__(self, status_code=200, content=b"", headers=None, url=""):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.url = url
        self.text = content.decode("utf-8", errors="replace")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeRuleFetcher:
    def __init__(self):
        self.versions = {}
        self.extra_urls = {}
        self.head_responses = {}
        self.calls = []

    def set_rule(self, which, version, rules_text, etag=None, *, as_html=True, tu_links=None, combined_url=""):
        if which == "ftc":
            page_url = rule_updates.FTC_MANUAL_PAGE_URL
            manual_url = "https://ftc-resources.firstinspires.org/ftc/game/cm-html"
            final_url = f"https://ftc-resources.firstinspires.org/ftc/game/cm-html/BIOBUZZ%20Competition%20Manual%20-%20{version}.htm"
            tu_html = "".join(f'<a href="{u}">Team Update {lbl[2:]}</a>' for lbl, u in (tu_links or []))
            if not tu_html:
                tu_html = f'<a href="/ftc/game/tu-{version[2:].lower()}">Team Update {version[2:]}</a>'
            comb = f'<a href="{combined_url}">Combined Team Update</a>' if combined_url else ""
            page_html = (
                f'<html><body>'
                f'<a href="/ftc/game/manual">BIOBUZZ Competition Manual - Version {version} (updated Dec 23, 2026)</a>'
                f'<a href="/ftc/game/cm-html">BIOBUZZ Competition Manual HTML</a>'
                f'{tu_html}{comb}</body></html>'
            )
            body = (
                '<html><head><meta http-equiv=Content-Type content="text/html; charset=windows-1252"></head>'
                '<body>' + "".join(f"<p>{line}</p>" for line in rules_text.splitlines() if line.strip()) + "</body></html>"
            ).encode("windows-1252")
            headers = {"etag": etag or f'"{which}-{version}"', "last-modified": "Wed, 23 Dec 2026 17:00:20 GMT", "content-type": "text/html"}
        else:
            page_url = rule_updates.FRC_MANUAL_PAGE_URL
            pdf_url = "https://firstfrc.blob.core.windows.net/frc2027/Manual/2027GameManual.pdf"
            html_url = "https://firstfrc.blob.core.windows.net/frc2027/Manual/HTML/2027GameManual.htm"
            manual_url = html_url if as_html else pdf_url
            final_url = manual_url
            tu_num = version[2:] if version.upper().startswith("TU") else "01"
            tu_url = f"https://firstfrc.blob.core.windows.net/frc2027/Manual/TeamUpdates/REBUILT_TeamUpdate{tu_num}.pdf"
            comb = f'<a href="{combined_url}">Team Updates - Combined</a>' if combined_url else ""
            page_html = (
                f'<html><body><a href="{pdf_url}">Game Manual</a>'
                f'<a href="{tu_url}">Team Update {int(tu_num) if tu_num.isdigit() else 1}</a>'
                f'{comb}<a href="https://x/blurb">Game Manual Translations</a></body></html>'
            )
            if as_html:
                body = (
                    f'<html><head><meta http-equiv=Content-Type content="text/html; charset=macintosh"></head>'
                    f'<body><p>Version: {version}</p>' + "".join(f"<p>{line}</p>" for line in rules_text.splitlines() if line.strip()) + "</body></html>"
                ).encode("mac_roman")
                headers = {"etag": etag or f'"{which}-{version}"', "last-modified": "Thu, 07 May 2026 14:00:00 GMT", "content-type": "text/html"}
                self.head_responses[html_url] = FakeRuleResponse(200, b"", headers, url=html_url)
                self.head_responses[pdf_url] = FakeRuleResponse(200, b"", {"last-modified": "Thu, 07 May 2026 13:28:28 GMT"}, url=pdf_url)
            else:
                body = (f"Version: {version}\n" + rules_text).encode("utf-8")
                headers = {"etag": etag or f'"{which}-{version}"', "last-modified": "Thu, 07 May 2026 13:28:28 GMT", "content-type": "application/pdf"}
                self.head_responses[html_url] = FakeRuleResponse(404, b"", {}, url=html_url)
                self.head_responses[pdf_url] = FakeRuleResponse(200, b"", headers, url=pdf_url)
        self.versions[which] = {
            "page_url": page_url,
            "manual_url": manual_url,
            "final_url": final_url,
            "page_html": page_html,
            "body": body,
            "etag": headers["etag"],
            "headers": headers,
        }

    async def _request_head(self, url, *, extra_headers=None):
        self.calls.append({"method": "HEAD", "url": url})
        if url in self.head_responses:
            return self.head_responses[url]
        return FakeRuleResponse(404, b"", url=url)

    async def _request_get(self, url, *, etag="", last_modified="", max_bytes=0, extra_headers=None):
        self.calls.append({"method": "GET", "url": url, "etag": etag, "max_bytes": max_bytes})
        if url in self.extra_urls:
            resp = self.extra_urls[url]
            return resp() if callable(resp) else resp
        for version in self.versions.values():
            if url == version["page_url"]:
                return FakeRuleResponse(200, version["page_html"].encode("utf-8"), url=url)
            if url == version["manual_url"]:
                if etag and etag == version["etag"]:
                    return FakeRuleResponse(304, b"", {"etag": etag}, url=version["final_url"])
                return FakeRuleResponse(200, version["body"], version["headers"], url=version["final_url"])
        return FakeRuleResponse(404, b"", url=url)

    async def close(self):
        return None


class RuleUpdatesTest(BaseWatcherTest):
    async def _build_rule_plugin(self, fetcher, config=None):
        return await self.build(fetcher, {"ftc_rules_enabled": True, "frc_rules_enabled": False, "enable_llm_summary": True, **(config or {})})

    async def _add_rule_target(self, instance, which="ftc_rules"):
        url = rule_updates.FTC_MANUAL_PAGE_URL if which == "ftc_rules" else rule_updates.FRC_MANUAL_PAGE_URL
        sub, _ = await instance.store.upsert_subscription(
            umo="aiocqhttp:GroupMessage:100", source_type=which, url=url, name=f"{which}-target", summary_enabled=True,
        )
        return sub

    async def test_first_baseline_is_silent_and_no_target_update_is_silent(self) -> None:
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("ftc", "TU13", RULES_V13)
        instance, _ = await self._build_rule_plugin(fetcher)
        stats = await instance.poll_once()
        self.assertEqual(stats["rule_baselines"], 1)
        self.assertEqual(stats["rule_notifications_sent"], 0)
        self.assertEqual(self.context.sent, [])
        self.assertEqual(self.context.llm_calls, [])
        current = instance._rule_store.get_current("ftc_rules")
        self.assertIsNotNone(current)
        self.assertEqual(current[0].version, "TU13")
        self.assertIsNone(instance._rule_store.get_previous("ftc_rules"))
        # V14 with a comparable local V13 but zero manually selected targets: keep local, send nothing.
        fetcher.set_rule("ftc", "TU14", RULES_V14)
        stats = await instance.poll_once()
        self.assertEqual(stats["rule_updates_detected"], 1)
        self.assertEqual(stats["rule_notifications_sent"], 0)
        self.assertEqual(self.context.sent, [])
        self.assertEqual(self.context.llm_calls, [])
        current = instance._rule_store.get_current("ftc_rules")
        previous = instance._rule_store.get_previous("ftc_rules")
        self.assertEqual(current[0].version, "TU14")
        self.assertEqual(previous[0].version, "TU13")
        self.assertIsNone(instance._rule_store.get_pending("ftc_rules"))
        diffs = list(instance._rule_store._dir("ftc_rules").glob("diffs/*.json"))
        self.assertEqual(len(diffs), 1)

    async def test_comparable_update_uses_current_model_and_pushes(self) -> None:
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("ftc", "TU13", RULES_V13)
        instance, _ = await self._build_rule_plugin(fetcher)
        sub = await self._add_rule_target(instance)
        await instance.poll_once()
        self.assertEqual(self.context.llm_calls, [])
        fetcher.set_rule("ftc", "TU14", RULES_V14)
        stats = await instance.poll_once()
        self.assertEqual(stats["rule_notifications_sent"], 1)
        self.assertEqual(self.context.current_model_calls[-1], sub.umo)
        self.assertEqual(self.context.llm_calls[-1]["chat_provider_id"], "test/current-model")
        self.assertEqual(len(self.context.sent), 1)
        sent_text = self.context.sent[0][1]
        self.assertIn("【规则更新】FTC Competition Manual [HTML] TU13 → TU14", sent_text)
        self.assertIn("官方 Team Update PDF：https://ftc-resources.firstinspires.org/ftc/game/tu-14", sent_text)
        self.assertIn("AI 摘要", sent_text)
        self.assertIn("新增 1 条 | 修改 1 条 | 删除 1 条", sent_text)
        self.assertEqual(instance._rule_store.get_current("ftc_rules")[0].version, "TU14")
        self.assertEqual(instance._rule_store.get_previous("ftc_rules")[0].version, "TU13")
        self.assertIsNone(instance._rule_store.get_pending("ftc_rules"))
        history = await instance.store.list_delivery_history(10)
        self.assertTrue(any("TU13 → TU14" in str(row.get("title")) for row in history))

    async def test_model_resolution_falls_back_to_fixed_provider(self) -> None:
        self.context.current_model_error = RuntimeError("no current provider")
        self.context.using_provider = None
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("ftc", "TU13", RULES_V13)
        instance, _ = await self._build_rule_plugin(fetcher, {"summary_model_mode": "auto", "summary_provider_id": "fixed/fallback"})
        await self._add_rule_target(instance)
        await instance.poll_once()
        fetcher.set_rule("ftc", "TU14", RULES_V14)
        await instance.poll_once()
        self.assertEqual(self.context.llm_calls[-1]["chat_provider_id"], "fixed/fallback")
        self.assertIn("AI 摘要", self.context.sent[0][1])

    async def test_failed_delivery_keeps_old_baseline_and_retries(self) -> None:
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("ftc", "TU13", RULES_V13)
        instance, _ = await self._build_rule_plugin(fetcher)
        sub = await self._add_rule_target(instance)
        await instance.poll_once()
        fetcher.set_rule("ftc", "TU14", RULES_V14)
        self.context.send_ok = False
        stats = await instance.poll_once()
        self.assertEqual(stats["failed_sends"], 1)
        self.assertEqual(stats["rule_notifications_sent"], 0)
        self.assertEqual(instance._rule_store.get_current("ftc_rules")[0].version, "TU13")
        pending = instance._rule_store.get_pending("ftc_rules")
        self.assertIsNotNone(pending)
        self.assertEqual(pending[0].version, "TU14")
        self.assertEqual(pending[0].from_version, "TU13")
        self.assertFalse(await instance.store.is_delivered_to_sub(sub.id, "rule:ftc_rules:TU13->TU14"))
        self.context.send_ok = True
        await instance.store.reset_delivery_state(sub.umo)
        stats = await instance.poll_once()
        self.assertEqual(stats["rule_notifications_sent"], 1)
        self.assertEqual(instance._rule_store.get_current("ftc_rules")[0].version, "TU14")
        self.assertEqual(instance._rule_store.get_previous("ftc_rules")[0].version, "TU13")
        self.assertIsNone(instance._rule_store.get_pending("ftc_rules"))
        self.assertTrue(await instance.store.is_delivered_to_sub(sub.id, "rule:ftc_rules:TU13->TU14"))
        self.assertEqual(len(self.context.sent), 2)

    async def test_missing_local_current_is_silent_new_baseline(self) -> None:
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("ftc", "TU13", RULES_V13)
        instance, _ = await self._build_rule_plugin(fetcher)
        await self._add_rule_target(instance)
        await instance.poll_once()
        instance._rule_store._file("ftc_rules", "current", "txt").unlink()
        fetcher.set_rule("ftc", "TU14", RULES_V14)
        stats = await instance.poll_once()
        self.assertEqual(stats["rule_notifications_sent"], 0)
        self.assertEqual(stats["rule_baselines"], 1)
        self.assertEqual(self.context.sent, [])
        self.assertEqual(self.context.llm_calls, [])
        self.assertEqual(instance._rule_store.get_current("ftc_rules")[0].version, "TU14")
        self.assertIsNone(instance._rule_store.get_pending("ftc_rules"))

    async def test_identical_text_version_bump_is_silent(self) -> None:
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("ftc", "TU13", RULES_V13)
        instance, _ = await self._build_rule_plugin(fetcher)
        await self._add_rule_target(instance)
        await instance.poll_once()
        fetcher.set_rule("ftc", "TU14", RULES_V13)
        stats = await instance.poll_once()
        self.assertEqual(stats["rule_updates_detected"], 0)
        self.assertEqual(stats["rule_notifications_sent"], 0)
        self.assertEqual(self.context.sent, [])
        self.assertEqual(self.context.llm_calls, [])
        self.assertEqual(instance._rule_store.get_current("ftc_rules")[0].version, "TU14")
        self.assertEqual(instance._rule_store.get_previous("ftc_rules")[0].version, "TU13")

    async def test_disabled_source_is_not_polled(self) -> None:
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("ftc", "TU13", RULES_V13)
        fetcher.set_rule("frc", "TU01", RULES_V13)
        instance, _ = await self._build_rule_plugin(fetcher, {"ftc_rules_enabled": False, "frc_rules_enabled": True})
        stats = await instance.poll_once()
        self.assertEqual(stats["rule_sources_checked"], 1)
        self.assertEqual(stats["rule_baselines"], 1)
        self.assertIsNone(instance._rule_store.get_current("ftc_rules"))
        self.assertEqual(instance._rule_store.get_current("frc_rules")[0].version, "TU01")
        self.assertTrue(any("season-materials" in call["url"] for call in fetcher.calls))
        self.assertFalse(any("ftc-resources" in call["url"] for call in fetcher.calls))


class RuleEngineTest(unittest.TestCase):
    def test_clause_diff_detects_added_removed_modified_and_ignores_version(self) -> None:
        diff = rule_updates.compute_rule_diff("Version: TU13\n" + RULES_V13, "Version: TU14\n" + RULES_V14)
        self.assertTrue(diff["has_changes"])
        self.assertEqual(diff["counts"], {"added": 1, "removed": 1, "modified": 1})
        keys = {(c["change"], c["key"]) for c in diff["changes"]}
        self.assertIn(("modified", "rule:R101"), keys)
        self.assertIn(("removed", "rule:R102"), keys)
        self.assertIn(("added", "rule:R103"), keys)
        same = rule_updates.compute_rule_diff("Version: TU13\n" + RULES_V13, "Version: TU14\n" + RULES_V13)
        self.assertFalse(same["has_changes"])

    def test_normalization_ignores_headers_toc_and_hash_only_difference(self) -> None:
        old = "Version: TU13\nContents\n1 Introduction ..... 5\n1 Introduction\nHello\nworld. 5 of 175\n"
        new = "Version: TU14\nContents\n1 Introduction ..... 5\n1 Introduction\nHello\nworld. 6 of 176\n"
        self.assertEqual(rule_updates.normalize_rule_text(old), rule_updates.normalize_rule_text(new))
        self.assertFalse(rule_updates.compute_rule_diff(old, new)["has_changes"])

    def test_manual_discovery_and_version_extraction(self) -> None:
        ftc_html = '<a href="/ftc/game/manual">BIOBUZZ Competition Manual - Version TU14 (updated Dec 17, 2026)</a><a href="/ftc/game/cm-html">Competition Manual HTML</a><a href="/ftc/game/tu-14">Team Update 14</a><a href="x">Competition Manual - Chinese</a>'
        url, hint = rule_updates.choose_ftc_manual(ftc_html)
        self.assertEqual(url, "https://ftc-resources.firstinspires.org/ftc/game/cm-html")
        self.assertEqual(hint, "TU14")
        ftc_info = rule_updates.discover_ftc_manual(ftc_html)
        self.assertEqual(ftc_info.tu_pdf_url, "https://ftc-resources.firstinspires.org/ftc/game/tu-14")
        frc_html = '<a href="https://firstfrc.blob.core.windows.net/frc2027/Manual/2027GameManual.pdf">Game Manual</a><a href="https://firstfrc.blob.core.windows.net/frc2027/Manual/TeamUpdates/REBUILT_TeamUpdate03.pdf">Team Update 3</a><a href="https://firstfrc.blob.core.windows.net/frc2027/Manual/Translations/2027GameManual-CS.pdf">Simplified Chinese Game Manual</a>'
        frc_info = rule_updates.discover_frc_manual(frc_html)
        self.assertEqual(frc_info.pdf_url, "https://firstfrc.blob.core.windows.net/frc2027/Manual/2027GameManual.pdf")
        self.assertEqual(frc_info.html_url, "https://firstfrc.blob.core.windows.net/frc2027/Manual/HTML/2027GameManual.htm")
        self.assertEqual(len(frc_info.tu_links), 3)
        self.assertEqual(rule_updates.extract_version(" \nVersion: TU14 \n2026-2027 Manual"), "TU14")
        self.assertEqual(
            rule_updates.extract_version(
                "No banner in body",
                final_url="https://ftc-resources.firstinspires.org/ftc/game/cm-html/BIOBUZZ%20Competition%20Manual%20-%20TU15.htm",
            ),
            "TU15",
        )

    def test_version_store_roundtrip_promote_and_restart(self) -> None:
        import shutil
        root = PLUGIN_DIR / "tests" / f"_rule_store_tmp_{time.time_ns()}"
        try:
            store = rule_updates.RuleVersionStore(root)
            m13 = rule_updates.RuleVersionMeta(source_key="ftc_rules", version="TU13", manual_url="https://x/manual", etag="e13")
            store.save_current("ftc_rules", b"raw13", "text13", m13, keep_previous=False)
            m14 = rule_updates.RuleVersionMeta(source_key="ftc_rules", version="TU14", manual_url="https://x/manual", etag="e14", from_version="TU13")
            store.save_pending("ftc_rules", b"raw14", "text14", m14)
            cur13 = store.get_current("ftc_rules")
            assert cur13 is not None
            self.assertEqual(cur13[0].version, "TU13")
            self.assertTrue(store.promote_pending("ftc_rules"))
            restarted = rule_updates.RuleVersionStore(root)
            cur14 = restarted.get_current("ftc_rules")
            prev13 = restarted.get_previous("ftc_rules")
            assert cur14 is not None and prev13 is not None
            self.assertEqual(cur14[0].version, "TU14")
            self.assertEqual(prev13[0].version, "TU13")
            self.assertEqual(cur14[1], "text14")
            self.assertEqual(prev13[1], "text13")
            self.assertIsNone(restarted.get_pending("ftc_rules"))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_rule_summary_fallback_and_prompt(self) -> None:
        diff = rule_updates.compute_rule_diff(RULES_V13, RULES_V14)
        prompt = rule_updates.build_rule_diff_prompt(diff, "FTC Competition Manual", "TU13", "TU14")
        self.assertIn("旧版本：TU13", prompt)
        self.assertIn("rule:R101", prompt)
        fallback = rule_updates.deterministic_rule_summary(diff, "FTC Competition Manual", "TU13", "TU14")
        self.assertIn("新增 1 条、修改 1 条、删除 1 条", fallback)
        self.assertIn("R101", fallback)
        self.assertIn("机器人结构", fallback)


class V3FeaturesTest(BaseWatcherTest):
    async def test_html_charset_and_table_to_markdown(self) -> None:
        win_html = (
            '<html><head><meta http-equiv=Content-Type content="text/html; charset=windows-1252"></head>'
            '<body><h1>1 FIRST\xae Tech\r\nChallenge</h1>'
            '<p class="MsoToc1">1 Introduction ..... 3</p>'
            '<table><tr><th>Rule</th><th>Points</th></tr><tr><td>G101</td><td>10</td></tr></table>'
            '<table><tr><td><p>R101 Robot weight is 42 lbs.</p></td></tr></table>'
            '</body></html>'
        ).encode("windows-1252")
        md = rule_updates.html_to_markdown(win_html)
        self.assertIn("# 1 FIRST® Tech Challenge", md)
        self.assertNotIn("MsoToc1", md)
        self.assertNotIn("..... 3", md)
        self.assertIn("| Rule | Points |", md)
        self.assertIn("| G101 | 10 |", md)
        self.assertIn("R101 Robot weight is 42 lbs.", md)

        mac_html = (
            '<html><head><meta http-equiv=Content-Type content="text/html; charset=macintosh"></head>'
            '<body><h2>2 FIRST® Robotics</h2><p>G201 Match length.</p></body></html>'
        ).encode("mac_roman")
        md_mac = rule_updates.html_to_markdown(mac_html)
        self.assertIn("## 2 FIRST® Robotics", md_mac)

    async def test_frc_stale_html_falls_back_to_pdf(self) -> None:
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("frc", "TU22", RULES_V13, as_html=True)
        pdf_url = "https://firstfrc.blob.core.windows.net/frc2027/Manual/2027GameManual.pdf"
        html_url = "https://firstfrc.blob.core.windows.net/frc2027/Manual/HTML/2027GameManual.htm"
        # Make HTML 15 days older than PDF (matching real 2026-04-22 vs 2026-05-07 probe).
        fetcher.head_responses[html_url] = FakeRuleResponse(200, b"", {"last-modified": "Wed, 22 Apr 2026 00:08:20 GMT"}, url=html_url)
        fetcher.head_responses[pdf_url] = FakeRuleResponse(200, b"", {"last-modified": "Thu, 07 May 2026 13:28:28 GMT"}, url=pdf_url)
        fetcher.extra_urls[pdf_url] = FakeRuleResponse(
            200,
            ("Version: TU22\n" + RULES_V13).encode("utf-8"),
            {"content-type": "application/pdf", "last-modified": "Thu, 07 May 2026 13:28:28 GMT"},
            url=pdf_url,
        )
        instance, _ = await self.build(fetcher, {"ftc_rules_enabled": False, "frc_rules_enabled": True})
        stats = await instance.poll_once()
        self.assertEqual(stats["rule_baselines"], 1)
        cur = instance._rule_store.get_current("frc_rules")
        self.assertIsNotNone(cur)
        self.assertEqual(cur[0].effective_format(), "pdf")
        self.assertEqual(cur[0].version, "TU22")

    async def test_cross_format_switch_silently_rebuilds_baseline(self) -> None:
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("ftc", "TU15", RULES_V14)
        instance, _ = await self.build(fetcher, {"ftc_rules_enabled": True, "frc_rules_enabled": False, "enable_llm_summary": True})
        await instance.store.upsert_subscription(
            umo="aiocqhttp:GroupMessage:100", source_type="ftc_rules", url=rule_updates.FTC_MANUAL_PAGE_URL, name="FTC",
        )
        # Seed a legacy v2.0.0 PDF baseline (empty source_format -> treated as pdf).
        old_meta = rule_updates.RuleVersionMeta(
            source_key="ftc_rules", version="TU14", manual_url="https://ftc-resources.firstinspires.org/ftc/game/manual",
            sha256="oldsha", source_format="",
        )
        instance._rule_store.save_current("ftc_rules", b"%PDF-1.4 old", RULES_V13, old_meta, keep_previous=False)
        stats = await instance.poll_once()
        self.assertEqual(stats["rule_baselines"], 1)
        self.assertEqual(stats["rule_updates_detected"], 0)
        self.assertEqual(stats["rule_notifications_sent"], 0)
        self.assertEqual(self.context.sent, [])
        self.assertEqual(self.context.llm_calls, [])
        cur = instance._rule_store.get_current("ftc_rules")
        self.assertEqual(cur[0].effective_format(), "html")
        self.assertEqual(cur[0].version, "TU15")

    async def test_long_term_history_watch_history_and_llm_tool(self) -> None:
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("ftc", "TU13", RULES_V13)
        instance, _ = await self.build(fetcher, {"ftc_rules_enabled": True, "frc_rules_enabled": False})
        await instance.poll_once()
        fetcher.set_rule("ftc", "TU14", RULES_V14)
        await instance.poll_once()
        rules_v15 = RULES_V14 + "\nR101 Updated robot weight is 48 lbs."
        fetcher.set_rule("ftc", "TU15", rules_v15)
        await instance.poll_once()

        hist = instance._rule_store.list_history_versions("ftc_rules")
        vers = {h["version"] for h in hist}
        self.assertEqual(vers, {"TU13", "TU14", "TU15"})

        out_tl = await collect(instance.cmd_watch_history(FakeEvent("/watch_history ftc")))
        self.assertIn("TU14 → TU15", out_tl[0])
        self.assertIn("TU13 → TU14", out_tl[0])

        out_r101 = await collect(instance.cmd_watch_history(FakeEvent("/watch_history ftc R101")))
        self.assertIn("R101", out_r101[0])
        self.assertIn("48 lbs", out_r101[0])

        tool_json = json.loads(await instance.query_rule_history(FakeEvent("q"), source="ftc", query="R101"))
        self.assertTrue(tool_json["ok"])
        self.assertGreaterEqual(len(tool_json["hits"]), 2)

        web_mod = sys.modules["astrbot.api.web"]
        web_mod.request.query = {"source_key": "ftc_rules", "query": "R101"}
        resp = await instance.api_rule_timeline()
        data = json.loads(resp.body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(len(data["hits"]), 2)

    async def test_backfill_idempotent_combined_fallback_and_on_demand_ai(self) -> None:
        from unittest import mock

        fetcher = FakeRuleFetcher()
        comb_url = "https://firstfrc.blob.core.windows.net/frc2027/Manual/TeamUpdates/REBUILT_TeamUpdate-Combined.pdf"
        tu01_url = "https://firstfrc.blob.core.windows.net/frc2027/Manual/TeamUpdates/REBUILT_TeamUpdate01.pdf"
        tu02_url = "https://firstfrc.blob.core.windows.net/frc2027/Manual/TeamUpdates/REBUILT_TeamUpdate02.pdf"
        fetcher.set_rule("frc", "TU02", RULES_V13, combined_url=comb_url)
        fetcher.extra_urls[tu01_url] = FakeRuleResponse(404, b"", url=tu01_url)
        fetcher.extra_urls[tu02_url] = FakeRuleResponse(200, b"%PDF-1.4 tu02", url=tu02_url)
        fetcher.extra_urls[comb_url] = FakeRuleResponse(200, b"%PDF-1.4 combined", url=comb_url)

        def fake_pdf_text(raw, **kwargs):
            if b"tu02" in raw:
                return "Team Update 02\nG101 updated scoring to 15 points."
            return "Team Update 01\nR101 robot bumper height clarification.\nTeam Update 02\nG101 updated scoring."

        instance, _ = await self.build(fetcher, {"ftc_rules_enabled": False, "frc_rules_enabled": True, "enable_llm_summary": True})
        with mock.patch.object(plugin_module, "extract_pdf_text", side_effect=fake_pdf_text):
            res1 = await instance.backfill_rule_history("frc_rules", with_ai=False)
            self.assertEqual(res1["archived"], 2)
            self.assertEqual(res1["analyzed"], 0)
            self.assertTrue(res1["sources"]["frc_rules"]["used_combined"])
            self.assertEqual(self.context.sent, [])
            self.assertEqual(self.context.llm_calls, [])
            self.assertIsNone(instance._rule_store.get_current("frc_rules"))

            # Idempotent second run skips both.
            res2 = await instance.backfill_rule_history("frc_rules", with_ai=False)
            self.assertEqual(res2["archived"], 0)
            self.assertEqual(res2["skipped"], 2)

        # On-demand AI analysis for TU01 caches summary.
        ar1 = await instance.analyze_tu_archive("frc_rules", "TU01")
        self.assertTrue(ar1["used_ai"])
        self.assertIn("AI 摘要", ar1["ai_summary"])
        self.assertEqual(len(self.context.llm_calls), 1)
        # Rule lookup finds TU01 via R101.
        hits = instance._rule_store.search_rule_history("frc_rules", "R101")
        self.assertTrue(any(h["version"] == "TU01" for h in hits))

    async def test_github_releases_api_etag_and_atom_fallback_and_json_feed(self) -> None:
        import httpx

        gh_json = json.dumps([
            {"id": 101, "tag_name": "v10.2.0", "name": "SDK 10.2", "html_url": "https://github.com/org/repo/releases/tag/v10.2.0", "published_at": "2026-12-20T01:30:00Z", "body": "Fix telemetry"},
            {"id": 102, "tag_name": "v10.3.0-draft", "draft": True, "html_url": "https://github.com/org/repo/releases/tag/draft"},
        ]).encode("utf-8")
        atom_xml = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b'<feed xmlns="http://www.w3.org/2005/Atom"><title>Releases</title>'
            b'<entry><id>tag:github.com,2008:Repository/1/v10.2.0</id><title>v10.2.0</title>'
            b'<link href="https://github.com/org/repo/releases/tag/v10.2.0?utm_source=x"/>'
            b'<updated>2026-12-20T01:30:00Z</updated><content>Atom fallback body</content></entry></feed>'
        )
        jf_bytes = json.dumps({
            "version": "https://jsonfeed.org/version/1.1",
            "title": "Robotics Feed",
            "home_page_url": "https://example.org",
            "items": [
                {"id": "a1", "url": "https://example.org/p1?utm_campaign=c", "title": "Older", "content_text": "old", "date_published": "2026-12-18T10:00:00Z"},
                {"id": "a2", "url": "https://example.org/p2?fbclid=123", "title": "Newer", "content_html": "<p>hello</p>", "date_published": "2026-12-19T16:00:00Z"},
            ],
        }).encode("utf-8")
        mode = {"gh": "ok"}

        def handler(req: httpx.Request) -> httpx.Response:
            if "api.github.com" in str(req.url):
                if mode["gh"] == "304" and req.headers.get("if-none-match") == '"gh-e1"':
                    return httpx.Response(304, headers={"etag": '"gh-e1"'})
                if mode["gh"] == "403":
                    return httpx.Response(403, text="rate limit")
                return httpx.Response(200, content=gh_json, headers={"etag": '"gh-e1"'})
            if str(req.url).endswith("/releases.atom"):
                return httpx.Response(200, content=atom_xml, headers={"content-type": "application/atom+xml"})
            if str(req.url).endswith("/feed.json"):
                return httpx.Response(200, content=jf_bytes, headers={"content-type": "application/feed+json"})
            return httpx.Response(404)

        async def resolver(_host):
            return ["93.184.216.34"]

        fetcher = fetchers.UpdateFetcher(transport=httpx.MockTransport(handler), resolver=resolver)
        try:
            r1 = await fetcher.fetch_github_releases("org/repo", source_key="github_releases:org/repo")
            self.assertEqual(len(r1.items), 1)
            self.assertEqual(r1.items[0].version, "v10.2.0")
            self.assertEqual(r1.items[0].published_at, "2026-12-20 09:30")
            self.assertEqual(r1.items[0].category, "github_releases")

            mode["gh"] = "304"
            r2 = await fetcher.fetch_github_releases("org/repo", source_key="github_releases:org/repo", etag='"gh-e1"')
            self.assertTrue(r2.not_modified)

            mode["gh"] = "403"
            r3 = await fetcher.fetch_github_releases("org/repo", source_key="github_releases:org/repo")
            self.assertEqual(len(r3.items), 1)
            self.assertEqual(r3.items[0].url, "https://github.com/org/repo/releases/tag/v10.2.0")
            self.assertEqual(r3.items[0].category, "github_releases")

            jf = await fetcher.fetch_json_feed("https://example.org/feed.json", source_key="json_feed:https://example.org/feed.json")
            self.assertEqual([i.title for i in jf.items], ["Newer", "Older"])
            self.assertEqual(jf.items[0].url, "https://example.org/p2")
            self.assertEqual(jf.items[0].published_at, "2026-12-20 00:00")
        finally:
            await fetcher.close()

    async def test_keyword_filter_per_sub_interval_and_overnight_quiet_hours(self) -> None:
        from datetime import datetime, timedelta, timezone

        tz8 = timezone(timedelta(hours=8))
        # 23:30 UTC+8 (inside quiet hours 23:00-07:30)
        clock = {"now": datetime(2026, 12, 25, 23, 30, tzinfo=tz8).timestamp()}
        items = [
            make_item("k1", "FTC rules update G101"),
            make_item("k2", "Random spam post"),
            make_item("k3", "FTC rules spam excluded"),
        ]
        fetcher = FakeFetcher([
            FetchResult(items=items, content_hash="hq1"),
            FetchResult(items=items, content_hash="hq1"),
            FetchResult(items=[make_item("k4", "FTC rules morning")], content_hash="hq2"),
        ])
        cfg = {
            **self.config,
            "quiet_hours_enabled": True,
            "quiet_hours_start": "23:00",
            "quiet_hours_end": "07:30",
            "quiet_hours_bypass_rules": False,
        }
        instance = plugin_module.UpdateWatcherPlugin(
            self.context, cfg, data_dir=self.tmp_dir, fetcher=fetcher, now_fn=lambda: clock["now"],
        )
        await instance.initialize()
        self.instances.append(instance)

        sub, _ = await instance.store.upsert_subscription(
            umo="aiocqhttp:GroupMessage:100",
            source_type="rss",
            url="https://example.com/feed",
            name="过滤源",
            include_keywords=["rules"],
            exclude_keywords=["spam"],
            poll_interval_minutes=60,
            summary_enabled=False,
        )
        await instance.store.mark_baseline_seeded(sub.id)
        # Backdate last_checked_at so first poll is due.
        await instance.store._require_conn().execute(
            "UPDATE subscriptions SET last_checked_at = ? WHERE id = ?",
            (clock["now"] - 4000, sub.id),
        )
        await instance.store._require_conn().commit()

        # Quiet hours poll: k2/k3 filtered out, k1 queued into quiet_queue without sending.
        st1 = await instance.poll_once(seed_only_override=False)
        self.assertEqual(st1["filtered_items"], 2)
        self.assertEqual(st1["quiet_queued"], 1)
        self.assertEqual(st1["sent_items"], 0)
        self.assertEqual(self.context.sent, [])

        # 10 minutes later: custom 60m interval skips this sub.
        clock["now"] += 600
        st_skip = await instance.poll_once(seed_only_override=False)
        self.assertEqual(st_skip["skipped_interval"], 1)

        # Next morning 08:00 UTC+8: quiet queue flushes k1 as digest, plus new k4 delivered.
        clock["now"] = datetime(2026, 12, 26, 8, 0, tzinfo=tz8).timestamp()
        st2 = await instance.poll_once(seed_only_override=False)
        self.assertEqual(st2["quiet_flushed"], 1)
        self.assertGreaterEqual(st2["sent_items"], 1)
        self.assertEqual(await instance.store.count_quiet_queue(), 0)
        self.assertTrue(any("FTC rules update G101" in msg for _, msg in self.context.sent))

    async def test_legacy_ftc_gm_rejected_and_stale_db_row_safely_skipped(self) -> None:
        instance, _ = await self.build(FakeFetcher([]))
        web_mod = sys.modules["astrbot.api.web"]
        web_mod.request.payload = {"source_type": "ftc_gm", "umo": "aiocqhttp:GroupMessage:100"}
        resp = await instance.api_save_subscription()
        self.assertEqual(resp.status_code, 400)

        out = await collect(instance.cmd_watch_add(FakeEvent("/watch_add ftc_gm")))
        self.assertIn("用法：", out[0])

        # Insert a legacy ftc_gm row directly to simulate pre-v3.0.0 watcher.db.
        await instance.store._require_conn().execute(
            """
            INSERT INTO subscriptions (umo, source_key, source_type, url, name, created_at, updated_at)
            VALUES ('aiocqhttp:GroupMessage:100', 'ftc_gm', 'ftc_gm', 'https://old', 'Legacy', 1, 1)
            """
        )
        await instance.store._require_conn().commit()
        stats = await instance.poll_once()
        self.assertEqual(stats["skipped_deprecated"], 1)
        self.assertEqual(stats["errors"], [])
        # Stale row is NOT deleted automatically.
        rows = await instance.store.list_subscriptions()
        self.assertTrue(any(r.source_type == "ftc_gm" for r in rows))

    async def test_dual_button_rule_card_includes_tu_pdf(self) -> None:
        card = cards.build_rule_update_card(
            source_label="FTC Competition Manual",
            old_version="TU14",
            new_version="TU15",
            summary_text="## 一句话重点\n- G101 调整",
            counts={"added": 1, "modified": 2, "removed": 0},
            manual_url="https://ftc-resources.firstinspires.org/ftc/game/cm-html",
            tu_pdf_url="https://ftc-resources.firstinspires.org/ftc/game/tu-15",
            source_format="html",
            template="green",
        )
        tags = [t["text"]["content"] for t in card["header"]["text_tag_list"]]
        self.assertIn("HTML", tags)
        col_set = [el for el in card["body"]["elements"] if el["tag"] == "column_set"][0]
        urls = [col["elements"][0]["behaviors"][0]["default_url"] for col in col_set["columns"]]
        self.assertEqual(
            urls,
            [
                "https://ftc-resources.firstinspires.org/ftc/game/cm-html",
                "https://ftc-resources.firstinspires.org/ftc/game/tu-15",
            ],
        )

    async def test_cmd_watch_status_and_detail_masking(self) -> None:
        raw_oc = "oc_1234567890abcdef1234567890abcdef"
        umo = f"lark:GroupMessage:{raw_oc}"
        instance, _ = await self.build(FakeFetcher([]))
        instance.config["quiet_hours_enabled"] = True
        instance.config["quiet_hours_start"] = "23:00"
        instance.config["quiet_hours_end"] = "07:30"
        sub, _ = await instance.store.upsert_subscription(
            umo=umo, source_type="rss", url="https://example.com/feed", name="测试源",
        )
        await instance.store.enqueue_quiet_item(
            sub.id, sub.source_key, "q1", {"item_id": "q1", "title": "夜间暂存条目"},
        )
        m15 = rule_updates.RuleVersionMeta(
            source_key="ftc_rules", version="TU15",
            manual_url="https://ftc-resources.firstinspires.org/ftc/game/cm-html",
            source_format="html", tu_pdf_url="https://ftc-resources.firstinspires.org/ftc/game/tu-15",
        )
        instance._rule_store.save_current("ftc_rules", b"<html>v15</html>", "# 12\nR101 text", m15, keep_previous=False)

        out = await collect(instance.cmd_watch_status(FakeEvent("/watch_status detail", umo=umo)))
        text = out[0]
        self.assertIn(f"v{plugin_module.PLUGIN_VERSION}", text)
        self.assertIn("TU15 (HTML)", text)
        self.assertIn("夜间暂存条目", text)
        self.assertNotIn(raw_oc, text)
        self.assertIn("oc_123...cdef", text)

    async def test_cmd_watch_test_rule_and_subscription_side_effect_free(self) -> None:
        umo = "aiocqhttp:GroupMessage:100"
        fetcher = FakeFetcher([FetchResult(items=[make_item("t1", "测试条目标题")], content_hash="ht1")])
        instance, _ = await self.build(fetcher)
        sub, _ = await instance.store.upsert_subscription(
            umo=umo, source_type="rss", url="https://example.com/feed", name="测试RSS",
        )

        # 1) Synthetic FTC rule card test (no baseline yet)
        out_rule = await collect(instance.cmd_watch_test(FakeEvent("/watch_test ftc", umo=umo)))
        self.assertIn("测试推送已发送", out_rule[0])
        self.assertIn("未写入基线", out_rule[0])
        self.assertEqual(len(self.context.sent), 1)
        self.assertIn("[测试推送]", self.context.sent[0][1])

        # 2) Existing RSS subscription test
        out_sub = await collect(instance.cmd_watch_test(FakeEvent(f"/watch_test {sub.id}", umo=umo)))
        self.assertIn("测试推送已发送", out_sub[0])
        self.assertIn("测试条目标题", out_sub[0])
        self.assertEqual(len(self.context.sent), 2)
        self.assertIn("测试条目标题", self.context.sent[1][1])

        # Verify zero mutation of delivered / delivery history / rule baselines
        self.assertFalse(await instance.store.is_delivered_to_sub(sub.id, "t1"))
        self.assertEqual(await instance.store.list_delivery_history(10), [])
        self.assertIsNone(instance._rule_store.get_current("ftc_rules"))

    async def test_cmd_watch_probe_rules_subscription_and_adhoc_url(self) -> None:
        umo = "aiocqhttp:GroupMessage:100"
        items = [
            make_item("p1", "FTC rules update G101"),
            make_item("p2", "Unrelated announcement"),
        ]
        fetcher = FakeFetcher([
            FetchResult(items=items, content_hash="hp1", status_code=200),
            FetchResult(items=[make_item("gh1", "SDK v10.3.0")], content_hash="hgh", status_code=200),
        ])
        instance, _ = await self.build(fetcher)
        sub, _ = await instance.store.upsert_subscription(
            umo=umo, source_type="rss", url="https://example.com/feed", name="论坛",
            include_keywords=["rules"],
        )

        # 1) Existing subscription probe with keyword filter summary
        out_sub = await collect(instance.cmd_watch_probe(FakeEvent(f"/watch_probe {sub.id}", umo=umo)))
        self.assertIn("只读探测", out_sub[0])
        self.assertIn("命中 1 / 拦截 1", out_sub[0])
        self.assertIn("FTC rules update G101", out_sub[0])

        # 2) Ad-hoc GitHub owner/repo probe
        out_gh = await collect(instance.cmd_watch_probe(FakeEvent("/watch_probe FIRST-Tech-Challenge/FtcRobotController", umo=umo)))
        self.assertIn("github_releases", out_gh[0])
        self.assertIn("SDK v10.3.0", out_gh[0])

        # 3) Official rule discovery probe (FTC) exercising real _discover_rule_manual + discover_manual_details
        rule_fetcher = FakeRuleFetcher()
        rule_fetcher.set_rule(
            "ftc",
            "TU15",
            RULES_V14,
            tu_links=[
                ("TU14", "https://ftc-resources.firstinspires.org/ftc/game/tu-14"),
                ("TU15", "https://ftc-resources.firstinspires.org/ftc/game/tu-15"),
            ],
        )
        rule_instance, _ = await self.build(rule_fetcher)
        out_ftc = await collect(rule_instance.cmd_watch_probe(FakeEvent("/watch_probe ftc", umo=umo)))
        self.assertIn("只读探测 · FTC Competition Manual", out_ftc[0])
        self.assertIn("HTML（官方 cm-html）", out_ftc[0])
        self.assertIn("可回溯往期 TU：2 期", out_ftc[0])
        # Probe must not create any rule baseline or send any message
        self.assertIsNone(rule_instance._rule_store.get_current("ftc_rules"))
        self.assertEqual(self.context.sent, [])

    async def test_inline_version_noise_stripped_and_tu_first_watch_test_ai(self) -> None:
        # 1) Inline PDF running footer "Version: TU14" vs "Version: TU15" must yield zero false diffs
        old_txt = "1.2 FIRST Tech Challenge\nIntro paragraph Version: TU14\n1.3 Core Values\nText here Version: TU14\nR101 Weight is 42 lbs."
        new_txt = "1.2 FIRST Tech Challenge\nIntro paragraph Version: TU15\n1.3 Core Values\nText here Version: TU15\nR101 Weight is 42 lbs."
        diff_clean = rule_updates.compute_rule_diff(old_txt, new_txt)
        self.assertFalse(diff_clean["has_changes"])

        # 2) Long modified block must slice around actual diff, not char 0
        prefix = "Unchanged lead text. " * 70
        diff_long = rule_updates.compute_rule_diff(
            f"1.1 Intro\nA\n1.2 Rules\nB\nR101 {prefix}Maximum weight is 42 lbs.",
            f"1.1 Intro\nA\n1.2 Rules\nB\nR101 {prefix}Maximum weight is 45 lbs.",
            max_excerpt_chars=220,
        )
        self.assertEqual(diff_long["counts"]["modified"], 1)
        ch = diff_long["changes"][0]
        self.assertIn("42 lbs", ch["old"])
        self.assertIn("45 lbs", ch["new"])

        # 3) /watch_test uses real AI summary with official TU archive text by default, and respects --no-ai
        umo = "aiocqhttp:GroupMessage:100"
        instance, _ = await self.build(FakeFetcher([]))
        instance.config["enable_llm_summary"] = True
        self.context.llm_response = "## 一句话重点\n- FLOWER 管由绿改黄，T404 补充场地一致性优先级。"
        m15 = rule_updates.RuleVersionMeta(
            source_key="ftc_rules", version="TU15",
            manual_url="https://ftc-resources.firstinspires.org/ftc/game/cm-html",
            source_format="html", tu_pdf_url="https://ftc-resources.firstinspires.org/ftc/game/tu-15",
        )
        instance._rule_store.save_current("ftc_rules", b"<html>v15</html>", "# 13\nT404 text", m15, keep_previous=False)
        instance._rule_store.save_tu_archive(
            "ftc_rules", "TU15",
            pdf_url="https://ftc-resources.firstinspires.org/ftc/game/tu-15",
            markdown="Team Update 15\nSwitch from Green to Yellow FLOWER Pipes.\nT404 consistency hierarchy.",
        )

        out_ai = await collect(instance.cmd_watch_test(FakeEvent("/watch_test ftc", umo=umo)))
        self.assertIn("AI 摘要", out_ai[0])
        self.assertEqual(len(self.context.llm_calls), 1)
        self.assertIn("FLOWER Pipes", self.context.llm_calls[0]["prompt"])
        self.assertIn("FLOWER 管由绿改黄", self.context.sent[-1][1])

        out_no_ai = await collect(instance.cmd_watch_test(FakeEvent("/watch_test ftc --no-ai", umo=umo)))
        self.assertIn("本地摘要", out_no_ai[0])
        self.assertEqual(len(self.context.llm_calls), 1)
        self.assertIn("FLOWER Pipes", self.context.sent[-1][1])

    async def test_query_rule_history_single_tu_and_cross_version_compare(self) -> None:
        instance, _ = await self.build(FakeFetcher([]))
        rs = instance._rule_store
        # Seed TU07..TU10 archives (mid-season backfill style, no full manual history for TU07..TU10)
        rs.save_tu_archive("ftc_rules", "TU07", pdf_url="https://ex/tu-07", markdown="TU07 baseline note.")
        rs.save_tu_archive("ftc_rules", "TU08", pdf_url="https://ex/tu-08", markdown="Team Update 08\nG101 Scoring changed to 12 pts.\n" + ("Detail " * 120))
        rs.save_tu_archive("ftc_rules", "TU09", pdf_url="https://ex/tu-09", markdown="Team Update 09\nR101 Weight limit updated to 44 lbs.")
        rs.save_tu_archive("ftc_rules", "TU10", pdf_url="https://ex/tu-10", markdown="Team Update 10\nT404 Field consistency clarification.")

        ev = FakeEvent("query")
        # 1) Single TU full-text read
        raw_single = await instance.query_rule_history(ev, source="ftc", query="TU8")
        single = json.loads(raw_single)
        self.assertEqual(single["mode"], "single_tu")
        self.assertEqual(single["version"], "TU08")
        self.assertGreater(len(single["markdown"]), 600)

        # 2) Adjacent TU7 -> TU8
        r78 = json.loads(await instance.query_rule_history(ev, source="ftc", from_version="TU7", to_version="TU8"))
        self.assertTrue(r78["ok"])
        self.assertEqual(r78["mode"], "tu_range")
        self.assertEqual(r78["included_versions"], ["TU08"])
        self.assertEqual(r78["missing_versions"], [])

        # 3) Multi-version TU7 -> TU10 (also swapped order TU10 -> TU7 + rule filter R101)
        r710 = json.loads(await instance.query_rule_history(ev, source="ftc", from_version="TU10", to_version="TU7"))
        self.assertTrue(r710["swapped"])
        self.assertEqual(r710["included_versions"], ["TU08", "TU09", "TU10"])
        self.assertEqual([e["version"] for e in r710["entries"]], ["TU08", "TU09", "TU10"])

        r_filt = json.loads(await instance.query_rule_history(ev, source="ftc", query="R101", from_version="TU7", to_version="TU10"))
        self.assertEqual([e["version"] for e in r_filt["entries"]], ["TU09"])
        self.assertIn("44 lbs", r_filt["entries"][0]["markdown"])

        # 4) Missing TU versions clearly reported (TU7 -> TU12)
        r_miss = json.loads(await instance.query_rule_history(ev, source="ftc", from_version="TU7", to_version="TU12"))
        self.assertEqual(r_miss["missing_versions"], ["TU11", "TU12"])
        self.assertIn("/watch_backfill", r_miss["hint"])

        # 5) Full manual diff mode when both history/TU14.md and history/TU15.md exist
        m14 = rule_updates.RuleVersionMeta(source_key="ftc_rules", version="TU14", manual_url="https://ex/m14", source_format="html")
        m15 = rule_updates.RuleVersionMeta(source_key="ftc_rules", version="TU15", manual_url="https://ex/m15", source_format="html")
        rs.save_history_version("ftc_rules", "TU14", "1.1 Intro\nA\n1.2 Rules\nB\nR101 Weight 42 lbs.", m14)
        rs.save_history_version("ftc_rules", "TU15", "1.1 Intro\nA\n1.2 Rules\nB\nR101 Weight 45 lbs.", m15)
        r_diff = json.loads(await instance.query_rule_history(ev, source="ftc", from_version="TU14", to_version="TU15"))
        self.assertEqual(r_diff["mode"], "manual_diff")
        self.assertEqual(r_diff["counts"]["modified"], 1)
        self.assertIn("45 lbs", r_diff["changes"][0]["new"])

    async def test_rule_304_backfills_tu_pdf_url_via_update_current_meta(self) -> None:
        """Regression for c1e23fb: update_current_meta must serialize RuleVersionMeta via asdict on 304."""
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("frc", "TU22", RULES_V14, as_html=False)
        instance, _ = await self.build(fetcher, {"frc_rules_enabled": True, "ftc_rules_enabled": False})
        await instance.store.upsert_subscription(
            umo="aiocqhttp:GroupMessage:100",
            source_type="frc_rules",
            url=rule_updates.FRC_MANUAL_PAGE_URL,
            name="FRC",
        )
        # Seed baseline with missing tu_pdf_url (simulating pre-v3.0.0 baseline)
        await instance.poll_once()
        cur = instance._rule_store.get_current("frc_rules")
        assert cur is not None
        meta_no_tu = rule_updates.RuleVersionMeta(
            source_key=cur[0].source_key,
            version=cur[0].version,
            manual_url=cur[0].manual_url,
            etag=cur[0].etag,
            last_modified=cur[0].last_modified,
            sha256=cur[0].sha256,
            normalized_sha256=cur[0].normalized_sha256,
            fetched_at=cur[0].fetched_at,
            source_page_url=cur[0].source_page_url,
            title=cur[0].title,
            source_format=cur[0].source_format,
            tu_pdf_url="",
        )
        instance._rule_store.update_current_meta("frc_rules", meta_no_tu)
        cur_cleared = instance._rule_store.get_current("frc_rules")
        assert cur_cleared is not None
        self.assertEqual(cur_cleared[0].tu_pdf_url, "")

        # Next poll hits 304 Not Modified and must backfill tu_pdf_url without crashing
        await instance.poll_once()
        cur_after = instance._rule_store.get_current("frc_rules")
        assert cur_after is not None
        self.assertIn("REBUILT_TeamUpdate22.pdf", cur_after[0].tu_pdf_url)

    def test_card_tags_hide_zero_counts_and_stay_within_mobile_limit(self) -> None:
        """Regression for c1e23fb: omit +0/0/0 tags and keep Feishu header text_tag_list <= 3."""
        card = cards.build_rule_update_card(
            source_label="FTC Competition Manual",
            old_version="TU14",
            new_version="TU15",
            manual_url="https://ftc-resources.firstinspires.org/ftc/game/cm-html",
            tu_pdf_url="https://ftc-resources.firstinspires.org/ftc/game/tu-15",
            source_format="html",
            counts={"added": 0, "modified": 0, "removed": 0},
            summary_text="## 一句话重点\n- Green → Yellow",
            used_ai=True,
        )
        tags = [t["text"]["content"] for t in card["header"]["text_tag_list"]]
        self.assertLessEqual(len(tags), 3)
        self.assertEqual(tags[0], "HTML")
        self.assertIn("AI 摘要", tags)
        self.assertFalse(any("0" in t for t in tags))

    async def test_season_rollover_archives_old_season_and_rebuilds_baseline(self) -> None:
        """Cross-season transition (e.g. TU15 -> TU00 or frc2027 -> frc2028) must archive old season, not diff two games."""
        # 1) Pure season detector checks (FTC & FRC)
        old_frc = rule_updates.RuleVersionMeta(
            source_key="frc_rules",
            version="TU22",
            manual_url="https://firstfrc.blob.core.windows.net/frc2027/Manual/2027GameManual.pdf",
        )
        new_frc = rule_updates.RuleVersionMeta(
            source_key="frc_rules",
            version="TU00",
            manual_url="https://firstfrc.blob.core.windows.net/frc2028/Manual/2028GameManual.pdf",
        )
        rolled_frc, reason_frc = rule_updates.is_season_rollover(old_frc, new_frc)
        self.assertTrue(rolled_frc)
        self.assertIn("frc2027", reason_frc)
        self.assertIn("frc2028", reason_frc)

        # Same-season TU increment must NOT trigger rollover
        same_frc = rule_updates.RuleVersionMeta(
            source_key="frc_rules",
            version="TU23",
            manual_url="https://firstfrc.blob.core.windows.net/frc2027/Manual/2027GameManual.pdf",
        )
        self.assertFalse(rule_updates.is_season_rollover(old_frc, same_frc)[0])

        # 2) End-to-end FTC season rollover via poll_once()
        fetcher = FakeRuleFetcher()
        fetcher.set_rule("ftc", "TU15", RULES_V14)
        instance, _ = await self.build(fetcher, {"ftc_rules_enabled": True, "frc_rules_enabled": False})
        await instance.store.upsert_subscription(
            umo="aiocqhttp:GroupMessage:100",
            source_type="ftc_rules",
            url=rule_updates.FTC_MANUAL_PAGE_URL,
            name="FTC",
        )
        await instance.poll_once()
        instance._rule_store.save_tu_archive("ftc_rules", "TU15", pdf_url="https://ex/tu-15", markdown="Old season TU15")
        self.assertEqual(len(instance._rule_store.list_tu_archives("ftc_rules")), 1)

        # Simulate next season kickoff: redirected filename changes game name & resets to TU00
        fetcher.set_rule("ftc", "TU00", "1 Brand New Game\nR101 Completely different robot rules.", etag='"new-season-0"')
        fetcher.versions["ftc"]["final_url"] = (
            "https://ftc-resources.firstinspires.org/ftc/game/cm-html/NEXTGAME%20Competition%20Manual%20-%20TU00.htm"
        )
        stats = await instance.poll_once()
        self.assertEqual(stats["rule_updates_detected"], 0)
        self.assertEqual(stats["rule_baselines"], 1)
        self.assertEqual(self.context.sent, [])
        # Current season is clean (no old TU15 mixed in); old season safely preserved under seasons/BIOBUZZ
        self.assertEqual(instance._rule_store.list_tu_archives("ftc_rules"), [])
        cur = instance._rule_store.get_current("ftc_rules")
        assert cur is not None
        self.assertEqual(cur[0].version, "TU00")
        self.assertEqual(cur[0].season, "NEXTGAME")
        archived_dir = instance._rule_store._dir("ftc_rules") / "seasons" / "BIOBUZZ"
        self.assertTrue((archived_dir / "tu_archive" / "TU15.json").is_file())
        self.assertTrue((archived_dir / "history" / "TU15.md").is_file())

    async def test_custom_rule_page_url_override(self) -> None:
        custom_url = "https://mirror.example.org/ftc/game-next"
        instance, _ = await self.build(
            FakeFetcher([]),
            {"ftc_rules_page_url": custom_url, "frc_rules_page_url": ""},
        )
        self.assertEqual(instance._get_rule_spec("ftc_rules").page_url, custom_url)
        self.assertEqual(instance._get_rule_spec("frc_rules").page_url, rule_updates.FRC_MANUAL_PAGE_URL)

    async def test_no_change_tu_detection_diff_fallback_and_old_season_browse_delete(self) -> None:
        # 1) Official N/A TU detection (FRC TU20/TU21 real format)
        self.assertTrue(rule_updates.is_empty_tu_markdown("Team Update 20 April 7, 2026\nTeam Update 20\nGeneral\nN/A\nGame Manual\nN/A"))
        self.assertFalse(rule_updates.is_empty_tu_markdown("Team Update 22\nG403 Robots may not cross CENTER LINE."))

        instance, _ = await self.build(FakeFetcher([]))
        rs = instance._rule_store
        rs.save_tu_archive("frc_rules", "TU20", pdf_url="https://ex/tu20.pdf", markdown="Team Update 20\nGeneral\nN/A\nGame Manual\nN/A")
        rs.save_tu_archive("frc_rules", "TU22", pdf_url="https://ex/tu22.pdf", markdown="Team Update 22\nG403 Updated rule.", ai_summary="## 一句话重点\n- G403 禁止越线")

        tl = rs.get_timeline("frc_rules")
        by_ver = {e["version"]: e for e in tl}
        self.assertTrue(by_ver["TU20"]["is_no_change"])
        self.assertFalse(by_ver["TU22"]["is_no_change"])

        # 2) api_rule_diff falls back to latest archived official TU when no full-manual diff exists
        plugin_module.request.query = {"source_key": "frc_rules"}
        resp = await instance.api_rule_diff()
        body = json.loads(resp.body.decode("utf-8"))
        self.assertTrue(body["found"])
        self.assertEqual(body["mode"], "official_tu")
        self.assertEqual(body["version"], "TU22")
        self.assertIn("G403 禁止越线", body["markdown"])

        # 3) Archived past season read-only query (API + LLM tool) and safe delete
        rs.archive_season("frc_rules", "frc2026")
        self.assertEqual(rs.list_tu_archives("frc_rules"), [])
        seasons = rs.list_seasons("frc_rules")
        self.assertEqual([s["season"] for s in seasons], ["frc2026"])

        ev = FakeEvent("q")
        old_res = json.loads(await instance.query_rule_history(ev, source="frc", query="TU22", season="frc2026"))
        self.assertEqual(old_res["version"], "TU22")
        self.assertEqual(old_res["season"], "frc2026")

        plugin_module.request.payload = {"source_key": "frc_rules", "season": "frc2026"}
        del_resp = await instance.api_rule_season_delete()
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(rs.list_seasons("frc_rules"), [])

    async def test_plugin_version_single_source_of_truth(self) -> None:
        """PLUGIN_VERSION, api_state, and /watch_status must stay synced with metadata.yaml."""
        meta_text = (PLUGIN_DIR / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn(f'version: "{plugin_module.PLUGIN_VERSION}"', meta_text)
        instance, _ = await self.build(FakeFetcher([]))
        resp = await instance.api_state()
        state = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(state["version"], plugin_module.PLUGIN_VERSION)

        ev = FakeEvent("/watch_status")
        replies = await collect(instance.cmd_watch_status(ev))
        self.assertTrue(replies)
        self.assertIn(f"v{plugin_module.PLUGIN_VERSION}", replies[0])

    async def test_low_resolution_cover_and_github_atom_avatar_blocked(self) -> None:
        """GitHub Atom 30x30/60x60 avatars and low-res raster images must never become stretched card covers."""
        import struct

        self.assertTrue(fetchers.is_low_quality_cover_url("https://avatars.githubusercontent.com/u/82099364?s=60&v=4"))
        self.assertTrue(fetchers.is_low_quality_cover_url("https://img.shields.io/badge/build-passing-green.svg"))
        self.assertTrue(fetchers.is_low_quality_cover_url("https://example.org/banner.jpg", width="30", height="30"))
        self.assertFalse(fetchers.is_low_quality_cover_url("https://www.firstinspires.org/hubfs/blog/banner.jpg"))

        def make_png(w: int, h: int) -> bytes:
            return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\x08\x02\x00\x00\x00"

        def make_gif(w: int, h: int) -> bytes:
            return b"GIF89a" + struct.pack("<HH", w, h) + b"\x00\x00\x00"

        def make_jpeg(w: int, h: int) -> bytes:
            sof0_body = struct.pack(">BHHB", 8, h, w, 3)
            return b"\xff\xd8\xff\xc0" + struct.pack(">H", len(sof0_body) + 2) + sof0_body + b"\xff\xd9"

        def make_webp_vp8x(w: int, h: int) -> bytes:
            return (
                b"RIFF" + struct.pack("<I", 22) + b"WEBP" + b"VP8X"
                + struct.pack("<I", 10) + b"\x00\x00\x00\x00"
                + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
            )

        self.assertEqual(fetchers.probe_image_dimensions(make_png(60, 60)), (60, 60))
        self.assertEqual(fetchers.probe_image_dimensions(make_png(640, 360)), (640, 360))
        self.assertEqual(fetchers.probe_image_dimensions(make_gif(400, 200)), (400, 200))
        self.assertEqual(fetchers.probe_image_dimensions(make_jpeg(800, 450)), (800, 450))
        self.assertEqual(fetchers.probe_image_dimensions(make_webp_vp8x(600, 300)), (600, 300))

        gh_atom = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">
          <title>Release notes from DemoRepo</title>
          <entry>
            <id>tag:github.com,2008:Repository/1/v1.0.0</id>
            <updated>2026-12-25T07:12:00Z</updated>
            <link rel="alternate" type="text/html" href="https://github.com/org/demo/releases/tag/v1.0.0"/>
            <title>Demo v1.0.0</title>
            <content type="html">&lt;p&gt;Release notes&lt;/p&gt;</content>
            <media:thumbnail height="30" width="30" url="https://avatars.githubusercontent.com/u/82099364?s=60&amp;v=4"/>
          </entry>
        </feed>"""
        parsed = fetchers.parse_rss_feed(
            gh_atom,
            url="https://github.com/org/demo/releases.atom",
            source_key="github_releases:org/demo",
            category="github_releases",
        )
        self.assertEqual(len(parsed.items), 1)
        self.assertEqual(parsed.items[0].image_url, "")

        # _upload_lark_cover must reject 60x60 raster bytes and allow 640x360 raster bytes
        class _ImageStubFetcher(FakeFetcher):
            def __init__(self, payload: bytes) -> None:
                super().__init__([])
                self._payload = payload

            async def fetch_image_bytes(self, *args: Any, **kwargs: Any) -> bytes:
                return self._payload

        upload_calls: list[Any] = []

        class _FakeResp:
            def __init__(self, key: str) -> None:
                self.data = types.SimpleNamespace(image_key=key)

            def success(self) -> bool:
                return True

        class _FakeImageAPI:
            async def acreate(self, req: Any) -> _FakeResp:
                upload_calls.append(req)
                return _FakeResp("img_ok_123")

        fake_lark_api = types.SimpleNamespace(im=types.SimpleNamespace(v1=types.SimpleNamespace(image=_FakeImageAPI())))

        # Install minimal lark_oapi stub for _upload_lark_cover
        class _ReqBuilder:
            def image_type(self, *_a: Any) -> _ReqBuilder:
                return self

            def image(self, *_a: Any) -> _ReqBuilder:
                return self

            def request_body(self, *_a: Any) -> _ReqBuilder:
                return self

            def build(self) -> dict[str, str]:
                return {"ok": "1"}

        lark_im_v1: Any = types.ModuleType("lark_oapi.api.im.v1")
        lark_im_v1.CreateImageRequest = types.SimpleNamespace(builder=_ReqBuilder)
        lark_im_v1.CreateImageRequestBody = types.SimpleNamespace(builder=_ReqBuilder)
        saved_mods = {k: sys.modules.get(k) for k in ("lark_oapi", "lark_oapi.api", "lark_oapi.api.im", "lark_oapi.api.im.v1")}
        for mod_name in ("lark_oapi", "lark_oapi.api", "lark_oapi.api.im"):
            m: Any = types.ModuleType(mod_name)
            m.__path__ = []
            sys.modules[mod_name] = m
        sys.modules["lark_oapi.api.im.v1"] = lark_im_v1
        try:
            inst_small, _ = await self.build(_ImageStubFetcher(make_png(60, 60)))
            self.assertEqual(await inst_small._upload_lark_cover(fake_lark_api, "https://cdn.example.org/thumb.png"), "")
            self.assertEqual(len(upload_calls), 0)

            inst_big, _ = await self.build(_ImageStubFetcher(make_png(640, 360)))
            self.assertEqual(await inst_big._upload_lark_cover(fake_lark_api, "https://cdn.example.org/banner.png"), "img_ok_123")
            self.assertEqual(len(upload_calls), 1)
        finally:
            for k, old_v in saved_mods.items():
                if old_v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = old_v

    async def test_admin_cross_chat_watch_test_and_probe_deliver_only_to_current_chat(self) -> None:
        """Admin /watch_test and /watch_probe fall back across chats while sending test payloads only to current chat."""
        item = FeedItem(
            source_key="github_releases:first-tech-challenge/ftcrobotcontroller",
            item_id="ghrel:v12",
            title="v12.0",
            url="https://github.com/FIRST-Tech-Challenge/FtcRobotController/releases/tag/v12.0",
            version="v12.0",
            published_at="2026-09-13 02:03",
            content_hash="abc123",
            excerpt="SDK v12.0 release notes.",
            category="github_releases",
        )
        res = FetchResult(items=[item], not_modified=False, content_hash="abc123", status_code=200)
        instance, _ = await self.build(FakeFetcher([res, res]), {"enable_llm_summary": False})

        main_umo = "aiocqhttp:GroupMessage:main_group"
        test_umo = "aiocqhttp:GroupMessage:test_group"
        sub_main, _ = await instance.store.upsert_subscription(
            umo=main_umo,
            source_type="github_releases",
            url="https://github.com/FIRST-Tech-Challenge/FtcRobotController/releases",
            name="FTC SDK (FtcRobotController)",
            summary_enabled=False,
        )

        # Cross-chat /watch_test by numeric ID from test_group
        ev_test = FakeEvent(f"/watch_test {sub_main.id}", umo=test_umo)
        replies = await collect(instance.cmd_watch_test(ev_test))
        self.assertTrue(replies)
        self.assertIn("跨群预览，仅发至本群", replies[0])
        self.assertEqual([u for u, _ in self.context.sent], [test_umo])

        # Cross-chat /watch_probe by substring name from test_group
        ev_probe = FakeEvent("/watch_probe sdk", umo=test_umo)
        probe_replies = await collect(instance.cmd_watch_probe(ev_probe))
        self.assertTrue(probe_replies)
        self.assertIn("跨群", probe_replies[0])
        self.assertIn("v12.0", probe_replies[0])

        # Local chat subscription still takes priority when both chats share a keyword
        sub_local, _ = await instance.store.upsert_subscription(
            umo=test_umo,
            source_type="rss",
            url="https://example.org/local-sdk.xml",
            name="Local SDK Feed",
        )
        matched = await instance._find_subscription_in_chat(test_umo, "sdk", allow_cross_chat=True)
        assert matched is not None
        self.assertEqual(matched.id, sub_local.id)

    async def test_store_ai_summary_storage_cleanup_and_vacuum(self) -> None:
        """seen_items AI cache, storage overview, trim/clear actions, and WAL VACUUM must all succeed."""
        instance, _ = await self.build(FakeFetcher([]))
        st = instance.store
        skey = "github_releases:org/repo"
        for idx in range(5):
            await st.record_seen_item(
                source_key=skey,
                item_id=f"ghrel:{idx}",
                title=f"Release v1.{idx}",
                url=f"https://github.com/org/repo/releases/tag/v1.{idx}",
                version=f"v1.{idx}",
                published_at=f"2026-12-2{idx} 10:00",
                content_hash=f"h{idx}",
                excerpt="x" * 200,
            )
            await st._require_conn().execute(
                "UPDATE seen_items SET seen_at = ? WHERE source_key = ? AND item_id = ?",
                (1700000000.0 + idx * 100.0, skey, f"ghrel:{idx}"),
            )
        await st._require_conn().commit()
        saved = await st.save_item_ai_summary(skey, "ghrel:4", "## 一句话重点\n- 关键修复", used_ai=True)
        self.assertTrue(saved)

        ov = await st.get_storage_overview()
        self.assertEqual(ov["counts"]["seen_items"], 5)
        self.assertEqual(ov["per_source"][0]["ai_cache_count"], 1)

        cleared = await st.clear_ai_summaries(skey)
        self.assertEqual(cleared, 1)

        removed = await st.trim_source_seen_items(skey, keep_latest=2)
        self.assertEqual(removed, 3)
        remaining = await st.list_seen_items(skey, limit=10)
        self.assertEqual([r["item_id"] for r in remaining], ["ghrel:4", "ghrel:3"])

        before_bytes, after_bytes = await st.vacuum()
        self.assertGreater(before_bytes, 0)
        self.assertGreater(after_bytes, 0)

    async def test_non_rule_ai_push_cards_and_query_feed_history(self) -> None:
        """Verify GitHub card tags/buttons/fallback note, rule change stats footer, and query_feed_history tool."""
        gh_item = FeedItem(
            source_key="github_releases:first-tech-challenge/ftcrobotcontroller",
            item_id="ghrel:v12",
            title="v12.0",
            url="https://github.com/FIRST-Tech-Challenge/FtcRobotController/releases/tag/v12.0",
            version="v12.0",
            published_at="2026-09-13 02:03",
            content_hash="h12",
            excerpt="Added AprilTag improvements.",
            category="github_releases",
        )
        ai_card = cards.build_item_card(
            gh_item,
            summarizer.SummaryResult(text="ok", bullets="## 一句话重点\n- 改进 AprilTag", used_llm=True, ai_attempted=True),
            source_name="FTC SDK",
        )
        ai_tags = [t["text"]["content"] for t in ai_card["header"]["text_tag_list"]]
        self.assertIn("AI 摘要", ai_tags)
        self.assertIn("查看 Release", json.dumps(ai_card, ensure_ascii=False))

        fallback_card = cards.build_item_card(
            gh_item,
            summarizer.SummaryResult(text="raw", bullets="Added AprilTag improvements.", used_llm=False, ai_attempted=True),
            source_name="FTC SDK",
        )
        self.assertIn(summarizer.AI_FALLBACK_NOTE, json.dumps(fallback_card, ensure_ascii=False))

        disabled_card = cards.build_item_card(
            gh_item,
            summarizer.SummaryResult(text="raw", bullets="Added AprilTag improvements.", used_llm=False, ai_attempted=False),
            source_name="FTC SDK",
        )
        disabled_tags = [t["text"]["content"] for t in disabled_card["header"]["text_tag_list"]]
        self.assertIn("原文摘录", disabled_tags)
        self.assertNotIn(summarizer.AI_FALLBACK_NOTE, json.dumps(disabled_card, ensure_ascii=False))

        rule_card = cards.build_rule_update_card(
            source_label="FTC",
            old_version="TU14",
            new_version="TU15",
            summary_text="## 一句话重点\n- 更新了赛场规则",
            counts={"added": 2, "modified": 3, "removed": 1},
            source_format="html",
            used_ai=True,
        )
        self.assertIn("**变更统计**：新增 2 条 · 修改 3 条 · 删除 1 条", json.dumps(rule_card, ensure_ascii=False))

        # query_feed_history returns cached AI summaries for non-rule subscriptions in current chat
        instance, _ = await self.build(FakeFetcher([]))
        umo = "aiocqhttp:GroupMessage:100"
        await instance.store.upsert_subscription(
            umo=umo,
            source_type="github_releases",
            url="https://github.com/FIRST-Tech-Challenge/FtcRobotController/releases",
            name="FTC SDK (FtcRobotController)",
        )
        await instance.store.record_seen_item(
            source_key=gh_item.source_key,
            item_id=gh_item.item_id,
            title=gh_item.title,
            url=gh_item.url,
            version=gh_item.version,
            published_at=gh_item.published_at,
            content_hash=gh_item.content_hash,
            excerpt=gh_item.excerpt,
        )
        await instance.store.save_item_ai_summary(gh_item.source_key, gh_item.item_id, "AI 缓存摘要：支持新 AprilTag", used_ai=True)
        ev = FakeEvent("query", umo=umo)
        raw = await instance.query_feed_history(ev, source="FtcRobotController", query="v12")
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["sources"][0]["items"][0]["ai_summary"], "AI 缓存摘要：支持新 AprilTag")


if __name__ == "__main__":
    unittest.main(verbosity=2)
