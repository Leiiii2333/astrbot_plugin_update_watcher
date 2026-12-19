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
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _install_astrbot_stubs() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    astrbot.__path__ = []
    api = types.ModuleType("astrbot.api")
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
                setattr(func, "__astrbot_filter__", kind)
                setattr(func, "__astrbot_filter_args__", (args, kwargs))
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

    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.__path__ = []
    event_mod.AstrMessageEvent = type("AstrMessageEvent", (), {})
    event_mod.filter = _Filter()
    event_mod.MessageChain = type("MessageChain", (), {})

    class _Star:
        def __init__(self, context, config=None):
            self.context = context

    star = types.ModuleType("astrbot.api.star")
    star.__path__ = []
    star.Context = type("Context", (), {})
    star.Star = _Star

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
        payload: dict = {}

        async def json(self, default=None):
            return self.payload

    web = types.ModuleType("astrbot.api.web")
    web.__path__ = []
    web.json_response = json_response
    web.error_response = error_response
    web.request = _RequestStub()

    core = types.ModuleType("astrbot.core")
    core.__path__ = []
    msg_mod = types.ModuleType("astrbot.core.message")
    msg_mod.__path__ = []

    class _MessageChain:
        def __init__(self):
            self.chain = []
            self.text = ""

        def message(self, text):
            self.text = text
            return self

    result_mod = types.ModuleType("astrbot.core.message.message_event_result")
    result_mod.MessageChain = _MessageChain
    utils = types.ModuleType("astrbot.core.utils")
    utils.__path__ = []
    path_mod = types.ModuleType("astrbot.core.utils.astrbot_path")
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
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


plugin_module = _load_plugin()
from data.plugins.astrbot_plugin_update_watcher import cards, fetchers, summarizer  # noqa: E402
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

    async def fetch_ftc_gm(self, url, **kwargs):
        return self._next(kwargs.get("source_key", "ftc_gm"), **kwargs)

    async def fetch_ftc_pdf_excerpt(self, *args, **kwargs):
        return ""

    async def fetch_image_bytes(self, *args, **kwargs):
        raise AssertionError("no image expected")

    async def close(self):
        return None


class FakeContext:
    def __init__(self):
        self.sent = []
        self.send_ok = True

    async def send_message(self, umo, chain):
        self.sent.append((umo, chain.text))
        return self.send_ok

    def get_platform_inst(self, platform_id):
        return None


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
        self.assertTrue(any("CSS 选择器无效" in text for text in outputs), outputs)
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
        from datetime import datetime, timezone
        stamp = calendar.timegm(datetime(2026, 12, 19, 1, 30, tzinfo=timezone.utc).timetuple())
        struct = time.gmtime(stamp)
        formatted, ts = fetchers._format_published_utc8(struct)
        self.assertEqual(formatted, "2026-12-19 09:30")
        self.assertEqual(ts, stamp)
        self.assertEqual(fetchers.validate_css_selector(".news-list > li"), ".news-list > li")
        with self.assertRaises(ValueError):
            fetchers.validate_css_selector("a[[")

    def test_rss_parse_cleans_tracks_dedups_sorts_and_formats(self) -> None:
        rss = """<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<rss version=\"2.0\"><channel><title>Example EN</title>
<item><title>Older</title><link>https://example.com/old?utm_source=x&amp;id=1</link><guid>old-1</guid>
<pubDate>Fri, 18 Dec 2026 01:00:00 GMT</pubDate><description><![CDATA[<p>Older <img src=\"https://example.com/old.png\"> text</p>]]></description></item>
<item><title>Newer</title><link>https://example.com/new?utm_medium=y&amp;id=2</link><guid>new-2</guid>
<pubDate>Sat, 19 Dec 2026 01:30:00 GMT</pubDate><description>Newer body</description></item>
<item><title>Duplicate link</title><link>https://example.com/new?utm_campaign=z&amp;id=2</link><guid>new-dup</guid>
<pubDate>Sat, 19 Dec 2026 02:30:00 GMT</pubDate></item>
</channel></rss>""".encode("utf-8")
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
                return httpx.Response(200, content=rss_bytes, headers={"content-type": "application/rss+xml", "etag": "\"e1\""})
            return httpx.Response(200, content=b"<html><head><title>Page</title><script>x()</script></head><body><div class='item'>Hello <a href='/more'>More</a></div><div class='item'>World</div></body></html>", headers={"content-type": "text/html"})

        async def resolver(host):
            return ["93.184.216.34"]

        fetcher = fetchers.UpdateFetcher(transport=httpx.MockTransport(handler), resolver=resolver)
        rss = await fetcher.fetch_rss("https://example.com/feed", source_key="rss:https://example.com/feed")
        self.assertEqual(rss.etag, "\"e1\"")
        self.assertEqual(len(rss.items), 1)
        self.assertEqual(rss.items[0].url, "https://example.com/a")
        page = await fetcher.fetch_webpage("https://example.com/news", source_key="webpage:https://example.com/news#sel:.item", css_selector=".item")
        self.assertEqual(len(page.items), 1)
        self.assertIn("Hello", page.items[0].excerpt)
        self.assertIn("World", page.items[0].excerpt)
        self.assertNotIn("x()", page.items[0].excerpt)
        self.assertNotEqual(page.content_hash, "")
        await fetcher.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
