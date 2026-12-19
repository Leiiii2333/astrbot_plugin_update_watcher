"""AstrBot plugin: asynchronous update watcher with LLM summarization."""

from __future__ import annotations

import asyncio
import json
import shlex
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .fetchers import (
    FTC_GAME_URL,
    FeedItem,
    FetchResult,
    UpdateFetcher,
    resolve_proxy,
)
from .store import Subscription, WatcherStore
from .summarizer import summarize_item

PLUGIN_NAME = "astrbot_plugin_update_watcher"
INITIAL_POLL_DELAY_SECONDS = 12


def _safe_int(value: Any, default: int, *, minimum: int = 0, maximum: int = 100000) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _format_ts(ts: float | None) -> str:
    if not ts:
        return "从未"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _mask_target(umo: str) -> str:
    parts = (umo or "").split(":")
    if len(parts) >= 3 and len(parts[2]) > 10:
        return f"{parts[0]}:{parts[1]}:{parts[2][:6]}...{parts[2][-4:]}"
    return (umo or "")[:12] + ("..." if len(umo or "") > 12 else "")


def _parse_add_args(raw_text: str) -> tuple[str, str, str, str]:
    """Parse ``/watch_add <type> [url] [name] [--selector=CSS]``."""
    text = (raw_text or "").strip()
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    if tokens and tokens[0].lstrip("/").lower() in ("watch_add", "sub_update"):
        tokens = tokens[1:]
    if not tokens:
        return "", "", "", ""

    selector = ""
    positional: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--selector="):
            selector = tok.split("=", 1)[1].strip()
        elif tok == "--selector" and i + 1 < len(tokens):
            selector = tokens[i + 1].strip()
            i += 1
        else:
            positional.append(tok)
        i += 1

    if not positional:
        return "", "", "", selector
    stype = positional[0].strip().lower()
    if stype == "ftc_gm":
        url = FTC_GAME_URL
        name = " ".join(positional[1:]).strip() if len(positional) > 1 else "FTC 规则与 Team Updates"
        return stype, url, name, ""
    url = positional[1].strip() if len(positional) > 1 else ""
    name = " ".join(positional[2:]).strip() if len(positional) > 2 else ""
    return stype, url, name, selector


def _strip_cmd_prefix(raw_text: str, names: tuple[str, ...]) -> str:
    text = (raw_text or "").strip()
    parts = text.split(maxsplit=1)
    if parts and parts[0].lstrip("/").lower() in names:
        return parts[1].strip() if len(parts) > 1 else ""
    return text


class UpdateWatcherPlugin(Star):
    """监控 FTC 规则手册 / Team Updates、RSS/Atom 与网页变更并生成中文摘要。"""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | None = None,
        *,
        data_dir: Path | None = None,
        fetcher: UpdateFetcher | None = None,
        store: WatcherStore | None = None,
    ) -> None:
        super().__init__(context)
        self.config: dict[str, Any] = dict(config) if config is not None else {}
        self._data_dir = Path(data_dir) if data_dir is not None else self._resolve_data_dir()
        db_path = self._data_dir / "plugin_data" / PLUGIN_NAME / "watcher.db"
        self.store = store if store is not None else WatcherStore(db_path)
        self._fetcher = fetcher
        self._poll_task: asyncio.Task[None] | None = None
        self._poll_lock = asyncio.Lock()
        self._initialized = False

    @staticmethod
    def _resolve_data_dir() -> Path:
        try:
            return Path(get_astrbot_data_path())
        except Exception:
            return Path("data")

    def _get_fetcher(self) -> UpdateFetcher:
        if self._fetcher is None:
            effective_proxy = resolve_proxy(
                str(self.config.get("proxy", "") or ""),
                data_dir=self._data_dir,
            )
            timeout = _safe_int(self.config.get("request_timeout_seconds", 20), 20, minimum=5, maximum=120)
            attempts = _safe_int(self.config.get("request_attempts", 2), 2, minimum=1, maximum=5)
            self._fetcher = UpdateFetcher(
                proxy=effective_proxy,
                timeout_seconds=float(timeout),
                request_attempts=attempts,
            )
        return self._fetcher

    def _load_preconfigured_list(self) -> list[dict[str, Any]]:
        raw = self.config.get("preconfigured_subscriptions", [])
        if isinstance(raw, str):
            raw = raw.strip()
            if not raw:
                return []
            try:
                raw = json.loads(raw)
            except ValueError:
                logger.warning("[%s] preconfigured_subscriptions JSON 解析失败，已忽略。", PLUGIN_NAME)
                return []
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, dict)]

    async def _seed_preconfigured_subscriptions(self) -> int:
        count = 0
        for entry in self._load_preconfigured_list():
            umo = str(entry.get("umo", "") or "").strip()
            stype = str(entry.get("source_type", "") or "").strip().lower()
            url = str(entry.get("url", "") or "").strip()
            if not umo or stype not in ("ftc_gm", "rss", "webpage"):
                continue
            if stype == "ftc_gm" and not url:
                url = FTC_GAME_URL
            if stype != "ftc_gm" and not url.startswith(("http://", "https://")):
                continue
            _, created = await self.store.upsert_subscription(
                umo=umo,
                source_type=stype,
                url=url,
                name=str(entry.get("name", "") or "").strip(),
                css_selector=str(entry.get("css_selector", "") or "").strip(),
                summary_enabled=bool(entry.get("summary_enabled", True)),
                enabled=bool(entry.get("enabled", True)),
                preserve_existing=True,
            )
            if created:
                count += 1
        return count

    async def initialize(self) -> None:
        """Initialize SQLite store, import preconfigured subscriptions, and start poller."""
        if self._initialized:
            return
        await self.store.initialize()
        added = await self._seed_preconfigured_subscriptions()
        retention_days = _safe_int(self.config.get("seen_retention_days", 90), 90, minimum=1, maximum=3650)
        await self.store.prune_old_items(retention_days)
        effective_proxy = resolve_proxy(
            str(self.config.get("proxy", "") or ""),
            data_dir=self._data_dir,
        )
        logger.info(
            "[%s] 已初始化（新导入预置订阅=%d，代理=%s，首次静默基线=%s）。",
            PLUGIN_NAME,
            added,
            "已配置" if effective_proxy else "直连",
            bool(self.config.get("seed_on_first_run", True)),
        )
        self._initialized = True
        if bool(self.config.get("enabled", True)) and (
            self._poll_task is None or self._poll_task.done()
        ):
            self._poll_task = asyncio.create_task(
                self._poll_loop(),
                name=f"{PLUGIN_NAME}:poller",
            )

    async def terminate(self) -> None:
        """Cancel background poller and close HTTP/SQLite resources cleanly."""
        task = self._poll_task
        self._poll_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if self._fetcher is not None:
            with suppress(Exception):
                await self._fetcher.close()
        with suppress(Exception):
            await self.store.close()
        self._initialized = False
        logger.info("[%s] 已停止并释放资源。", PLUGIN_NAME)

    async def _poll_loop(self) -> None:
        try:
            await asyncio.sleep(INITIAL_POLL_DELAY_SECONDS)
            while True:
                if bool(self.config.get("enabled", True)):
                    try:
                        await self.poll_once()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.error("[%s] 轮询周期异常：%s", PLUGIN_NAME, exc)
                interval_min = _safe_int(
                    self.config.get("poll_interval_minutes", 30),
                    30,
                    minimum=5,
                    maximum=1440,
                )
                await asyncio.sleep(interval_min * 60)
        except asyncio.CancelledError:
            return

    async def _fetch_for_source(
        self,
        sub: Subscription,
        *,
        use_conditional: bool = True,
    ) -> FetchResult:
        fetcher = self._get_fetcher()
        state = await self.store.get_source_state(sub.source_key)
        etag = state.etag if use_conditional else ""
        lm = state.last_modified if use_conditional else ""
        last_hash = state.last_content_hash if use_conditional else ""
        max_chars = _safe_int(self.config.get("summary_max_source_chars", 5000), 5000, minimum=500, maximum=20000)

        if sub.source_type == "ftc_gm":
            result = await fetcher.fetch_ftc_gm(
                sub.url or FTC_GAME_URL,
                source_key=sub.source_key,
                etag=etag,
                last_modified=lm,
            )
        elif sub.source_type == "rss":
            result = await fetcher.fetch_rss(
                sub.url,
                source_key=sub.source_key,
                etag=etag,
                last_modified=lm,
                max_excerpt_chars=max_chars,
            )
        elif sub.source_type == "webpage":
            result = await fetcher.fetch_webpage(
                sub.url,
                source_key=sub.source_key,
                css_selector=sub.css_selector,
                etag=etag,
                last_modified=lm,
                last_content_hash=last_hash,
                max_excerpt_chars=max_chars,
            )
        else:
            raise ValueError(f"Unsupported source_type: {sub.source_type}")

        state.etag = result.etag or state.etag
        state.last_modified = result.last_modified or state.last_modified
        if result.content_hash:
            state.last_content_hash = result.content_hash
        state.last_checked_at = time.time()
        state.last_status = result.status_code
        state.last_error = ""
        await self.store.save_source_state(state)
        return result

    async def _send_text(self, umo: str, text: str) -> bool:
        chain = MessageChain().message(text)
        return bool(await self.context.send_message(umo, chain))

    def _get_admin_ids(self) -> list[str]:
        cfg_path = self._data_dir / "cmd_config.json"
        if not cfg_path.is_file():
            return []
        try:
            obj = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            admins = obj.get("admins_id", [])
            if isinstance(admins, list):
                return [str(a).strip() for a in admins if str(a).strip()]
        except (OSError, ValueError, TypeError):
            return []
        return []

    async def _notify_admin_breaker(self, target_umo: str, failures: int, error: str) -> None:
        masked = _mask_target(target_umo)
        msg = (
            f"【更新监控熔断告警】目标 {masked} 连续投递失败 {failures} 次，已自动暂停推送。\n"
            f"最近错误：{error[:200]}\n"
            "请排查权限/群状态后在群内或私聊执行 /watch_reset 恢复。"
        )
        logger.warning("[%s] %s", PLUGIN_NAME, msg.replace("\n", " | "))
        # Best-effort DM notification to first configured admin using the same platform prefix.
        platform_prefix = target_umo.split(":", 1)[0] if ":" in target_umo else ""
        admins = self._get_admin_ids()
        if platform_prefix and admins:
            admin_umo = f"{platform_prefix}:FriendMessage:{admins[0]}"
            with suppress(Exception):
                await self._send_text(admin_umo, msg)

    async def _enrich_item_if_needed(self, item: FeedItem) -> FeedItem:
        if (
            item.category == "team_update"
            and bool(self.config.get("extract_ftc_pdf_text", True))
            and item.url.startswith(("http://", "https://"))
        ):
            max_chars = _safe_int(
                self.config.get("summary_max_source_chars", 5000),
                5000,
                minimum=500,
                maximum=20000,
            )
            pdf_text = await self._get_fetcher().fetch_ftc_pdf_excerpt(
                item.url,
                max_chars=max_chars,
            )
            if pdf_text:
                item.excerpt = pdf_text
        return item

    async def poll_once(
        self,
        *,
        umo: str | None = None,
        source_key: str | None = None,
        force_fetch: bool = False,
        seed_only_override: bool | None = None,
    ) -> dict[str, Any]:
        """Run one poll cycle across matching enabled subscriptions."""
        async with self._poll_lock:
            if not self._initialized:
                await self.store.initialize()
                self._initialized = True

            retention_days = _safe_int(self.config.get("seen_retention_days", 90), 90, minimum=1, maximum=3650)
            await self.store.prune_old_items(retention_days)

            subs = await self.store.list_subscriptions(umo=umo, enabled_only=True)
            if source_key:
                subs = [s for s in subs if s.source_key == source_key]

            seed_first = (
                bool(self.config.get("seed_on_first_run", True))
                if seed_only_override is None
                else bool(seed_only_override)
            )
            max_failures = _safe_int(self.config.get("max_failures_before_trip", 5), 5, minimum=1, maximum=20)
            max_per_poll = _safe_int(self.config.get("max_items_per_poll_per_sub", 5), 5, minimum=1, maximum=20)
            global_llm = bool(self.config.get("enable_llm_summary", True))
            provider_id = str(self.config.get("summary_provider_id", "deepseek/deepseek-flash") or "").strip()
            max_source_chars = _safe_int(
                self.config.get("summary_max_source_chars", 5000),
                5000,
                minimum=500,
                maximum=20000,
            )

            stats: dict[str, Any] = {
                "checked_subs": 0,
                "fetched_sources": 0,
                "seeded_items": 0,
                "sent_items": 0,
                "failed_sends": 0,
                "skipped_breaker": 0,
                "errors": [],
                "latest_by_source": {},
            }

            # Group subscriptions by canonical source_key so each source is fetched once per cycle.
            by_source: dict[str, list[Subscription]] = {}
            for sub in subs:
                by_source.setdefault(sub.source_key, []).append(sub)

            for skey, group_subs in by_source.items():
                has_unseeded = any(not s.baseline_seeded for s in group_subs)
                rep = group_subs[0]
                try:
                    result = await self._fetch_for_source(
                        rep,
                        use_conditional=not (force_fetch or has_unseeded),
                    )
                    stats["fetched_sources"] += 1
                except Exception as exc:
                    err_msg = f"{type(exc).__name__}: {exc}"
                    stats["errors"].append(f"{skey}: {err_msg}")
                    logger.warning("[%s] 抓取源 %s 失败：%s", PLUGIN_NAME, skey, err_msg)
                    state = await self.store.get_source_state(skey)
                    state.last_checked_at = time.time()
                    state.last_error = err_msg
                    await self.store.save_source_state(state)
                    for sub in group_subs:
                        await self.store.update_sub_checked(sub.id, err_msg)
                    continue

                if result.items:
                    stats["latest_by_source"][skey] = result.items[0]

                # Cache enriched excerpts per poll cycle so multiple groups don't re-download PDFs.
                enriched_cache: dict[str, FeedItem] = {}

                for sub in group_subs:
                    stats["checked_subs"] += 1
                    if not sub.baseline_seeded and seed_first:
                        for item in result.items:
                            await self.store.record_seen_item(
                                source_key=item.source_key,
                                item_id=item.item_id,
                                title=item.title,
                                url=item.url,
                                version=item.version,
                                published_at=item.published_at,
                                content_hash=item.content_hash,
                                excerpt=item.excerpt,
                            )
                            await self.store.mark_delivered(sub.id, item.item_id)
                            stats["seeded_items"] += 1
                        await self.store.mark_baseline_seeded(sub.id)
                        logger.info(
                            "[%s] 已为 %s 静默建立基线（%s，%d 条）。",
                            PLUGIN_NAME,
                            _mask_target(sub.umo),
                            sub.source_key,
                            len(result.items),
                        )
                        continue

                    if result.not_modified:
                        await self.store.update_sub_checked(sub.id, "")
                        continue

                    # Identify items not yet delivered to this specific subscription.
                    pending: list[FeedItem] = []
                    for item in result.items:
                        if await self.store.is_delivered_to_sub(sub.id, item.item_id):
                            continue
                        pending.append(item)

                    if not pending:
                        if not sub.baseline_seeded:
                            await self.store.mark_baseline_seeded(sub.id)
                        else:
                            await self.store.update_sub_checked(sub.id, "")
                        continue

                    can_send, reason = await self.store.can_deliver(sub.umo)
                    if not can_send:
                        stats["skipped_breaker"] += 1
                        logger.debug(
                            "[%s] 跳过投递 %s（%s）：%s",
                            PLUGIN_NAME,
                            _mask_target(sub.umo),
                            sub.source_key,
                            reason,
                        )
                        continue

                    to_send = pending[:max_per_poll]
                    overflow = pending[max_per_poll:]
                    sub_ok = True

                    for item in to_send:
                        if item.item_id not in enriched_cache:
                            enriched_cache[item.item_id] = await self._enrich_item_if_needed(item)
                        cur_item = enriched_cache[item.item_id]
                        text, _ = await summarize_item(
                            self.context,
                            cur_item,
                            source_name=sub.name or sub.source_key,
                            enable_llm=global_llm and sub.summary_enabled,
                            provider_id=provider_id,
                            max_source_chars=max_source_chars,
                        )
                        try:
                            sent = await self._send_text(sub.umo, text)
                            if not sent:
                                raise RuntimeError("context.send_message returned False")
                        except Exception as exc:
                            err_msg = f"{type(exc).__name__}: {exc}"
                            outcome = await self.store.record_delivery_failure(
                                sub.umo,
                                err_msg,
                                max_failures=max_failures,
                            )
                            stats["failed_sends"] += 1
                            stats["errors"].append(f"send:{_mask_target(sub.umo)}: {err_msg}")
                            await self.store.update_sub_checked(sub.id, err_msg)
                            if outcome.should_send_warning:
                                await self._notify_admin_breaker(
                                    sub.umo,
                                    outcome.consecutive_failures,
                                    err_msg,
                                )
                            sub_ok = False
                            break

                        await self.store.record_delivery_success(sub.umo)
                        await self.store.record_seen_item(
                            source_key=cur_item.source_key,
                            item_id=cur_item.item_id,
                            title=cur_item.title,
                            url=cur_item.url,
                            version=cur_item.version,
                            published_at=cur_item.published_at,
                            content_hash=cur_item.content_hash,
                            excerpt=cur_item.excerpt,
                        )
                        await self.store.mark_delivered(sub.id, cur_item.item_id)
                        stats["sent_items"] += 1

                    if sub_ok:
                        for extra in overflow:
                            await self.store.record_seen_item(
                                source_key=extra.source_key,
                                item_id=extra.item_id,
                                title=extra.title,
                                url=extra.url,
                                version=extra.version,
                                published_at=extra.published_at,
                                content_hash=extra.content_hash,
                                excerpt=extra.excerpt,
                            )
                            await self.store.mark_delivered(sub.id, extra.item_id)
                        if not sub.baseline_seeded:
                            await self.store.mark_baseline_seeded(sub.id)
                        else:
                            await self.store.update_sub_checked(sub.id, "")

            return stats

    # ---- Chat Commands ----

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("watch_add", alias={"sub_update"})
    async def cmd_watch_add(self, event: AstrMessageEvent):
        """添加更新监控订阅：/watch_add <ftc_gm|rss|webpage> [url] [名称] [--selector=CSS]"""
        stype, url, name, selector = _parse_add_args(event.get_message_str())
        if stype not in ("ftc_gm", "rss", "webpage"):
            yield event.plain_result(
                "用法：/watch_add <ftc_gm|rss|webpage> [url] [名称] [--selector=CSS]\n"
                "示例：\n"
                "  /watch_add ftc_gm\n"
                "  /watch_add rss https://example.com/feed.xml 示例RSS\n"
                "  /watch_add webpage https://example.com/news 公告页 --selector=.news-list"
            )
            return
        if stype != "ftc_gm" and not url.startswith(("http://", "https://")):
            yield event.plain_result("请提供以 http:// 或 https:// 开头的有效 URL。")
            return

        if not self._initialized:
            await self.initialize()

        umo = event.unified_msg_origin
        sub, created = await self.store.upsert_subscription(
            umo=umo,
            source_type=stype,
            url=url,
            name=name,
            css_selector=selector,
            summary_enabled=True,
            enabled=True,
        )
        action = "已添加" if created else "已更新"
        note = "（首次轮询将静默记录基线，不会刷屏推送历史条目。）" if (created and self.config.get("seed_on_first_run", True)) else ""
        yield event.plain_result(
            f"{action}订阅 #{sub.id}：{sub.name}\n"
            f"类型：{sub.source_type} | Key：{sub.source_key}\n"
            f"URL：{sub.url}{note}"
        )

    @filter.command("watch_del", alias={"unsub_update"})
    async def cmd_watch_del(self, event: AstrMessageEvent):
        """移除当前会话的更新监控订阅：/watch_del <编号|名称|source_key>"""
        ident = _strip_cmd_prefix(event.get_message_str(), ("watch_del", "unsub_update"))
        if not ident:
            yield event.plain_result("用法：/watch_del <订阅编号 | 名称 | source_key>")
            return
        if not self._initialized:
            await self.initialize()
        deleted = await self.store.delete_subscription(event.unified_msg_origin, ident)
        if deleted is None:
            yield event.plain_result(f"未找到匹配的订阅：{ident}（可用 /watch_list 查看）。")
            return
        yield event.plain_result(f"已移除订阅 #{deleted.id}：{deleted.name} ({deleted.source_key})")

    @filter.command("watch_list")
    async def cmd_watch_list(self, event: AstrMessageEvent):
        """查看当前会话的更新监控订阅列表。"""
        if not self._initialized:
            await self.initialize()
        umo = event.unified_msg_origin
        subs = await self.store.list_subscriptions(umo=umo)
        if not subs:
            yield event.plain_result("当前会话暂无更新监控订阅。使用 /watch_add 添加。")
            return
        breaker = await self.store.get_delivery_state(umo)
        status_line = (
            f"投递状态：已熔断（连续失败 {breaker.consecutive_failures} 次，管理员可用 /watch_reset 恢复）"
            if breaker.tripped
            else (
                f"投递状态：退避中（失败 {breaker.consecutive_failures} 次）"
                if breaker.backoff_until > time.time()
                else "投递状态：正常"
            )
        )
        lines = [f"当前会话订阅（共 {len(subs)} 项）", status_line]
        for s in subs:
            flag = "启用" if s.enabled else "停用"
            sum_flag = "开" if s.summary_enabled else "关"
            base_flag = "已建基线" if s.baseline_seeded else "待建基线"
            lines.append(
                f"#{s.id} [{s.source_type}] {s.name}\n"
                f"   状态：{flag} | 摘要：{sum_flag} | {base_flag} | 上次检查：{_format_ts(s.last_checked_at)}"
            )
            if s.last_error:
                lines.append(f"   最近错误：{s.last_error[:120]}")
        yield event.plain_result("\n".join(lines))

    @filter.command("watch_check")
    async def cmd_watch_check(self, event: AstrMessageEvent):
        """立即检查当前会话的更新监控源：/watch_check [source_key]"""
        if not self._initialized:
            await self.initialize()
        arg = _strip_cmd_prefix(event.get_message_str(), ("watch_check",))
        umo = event.unified_msg_origin
        subs = await self.store.list_subscriptions(umo=umo, enabled_only=True)
        if not subs:
            yield event.plain_result("当前会话暂无已启用的订阅。")
            return
        skey = arg if arg else None
        stats = await self.poll_once(umo=umo, source_key=skey, force_fetch=True)
        lines = [
            f"检查完成：订阅 {stats['checked_subs']} 项 | "
            f"基线写入 {stats['seeded_items']} 条 | "
            f"新推送 {stats['sent_items']} 条 | "
            f"失败 {stats['failed_sends']} 条"
        ]
        if stats["errors"]:
            lines.append("错误：" + "; ".join(stats["errors"][:3]))
        for src_key, latest in stats["latest_by_source"].items():
            ver = f" ({latest.version})" if latest.version else ""
            dt = f" [{latest.published_at}]" if latest.published_at else ""
            lines.append(f"最新 [{src_key}]：{latest.title}{ver}{dt}\n  {latest.url}")
        yield event.plain_result("\n".join(lines))

    @filter.command("watch_summary")
    async def cmd_watch_summary(self, event: AstrMessageEvent):
        """开关当前会话的 LLM 中文摘要：/watch_summary <on|off>"""
        if not self._initialized:
            await self.initialize()
        arg = _strip_cmd_prefix(event.get_message_str(), ("watch_summary",)).lower()
        if arg not in ("on", "off", "true", "false", "开", "关"):
            yield event.plain_result("用法：/watch_summary on 或 /watch_summary off")
            return
        enabled = arg in ("on", "true", "开")
        updated = await self.store.set_summary_enabled(event.unified_msg_origin, enabled)
        yield event.plain_result(
            f"已将当前会话 {updated} 项订阅的 LLM 中文摘要设置为：{'开启' if enabled else '关闭'}。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("watch_reset")
    async def cmd_watch_reset(self, event: AstrMessageEvent):
        """（管理员）重置投递熔断与退避状态：/watch_reset [all]"""
        if not self._initialized:
            await self.initialize()
        arg = _strip_cmd_prefix(event.get_message_str(), ("watch_reset",)).lower()
        if arg == "all":
            count = await self.store.reset_delivery_state(None)
            yield event.plain_result(f"已重置全部投递熔断状态（清理 {count} 条记录）。")
        else:
            count = await self.store.reset_delivery_state(event.unified_msg_origin)
            yield event.plain_result(f"已重置当前会话的投递熔断状态（清理 {count} 条记录）。")

    # ---- LLM Tool ----

    @filter.llm_tool(name="check_update_feeds")
    async def check_update_feeds(
        self,
        event: AstrMessageEvent,
        source: str = "ftc_gm",
        limit: int = 5,
    ) -> str:
        """查询 FTC 官方规则手册/Team Updates 或当前会话已订阅更新源的最新条目。

        Args:
            source(string): 要查询的来源，例如 "ftc_gm" 或 "all"（查询当前会话全部已订阅源），或具体 source_key。
            limit(number): 每个来源最多返回的最新条目数，默认 5。
        """
        if not self._initialized:
            await self.initialize()
        max_items = _safe_int(limit, 5, minimum=1, maximum=10)
        req = (source or "ftc_gm").strip()
        umo = event.unified_msg_origin

        targets: list[Subscription] = []
        if req.lower() == "ftc_gm":
            sub_list = [s for s in await self.store.list_subscriptions(umo=umo) if s.source_key == "ftc_gm"]
            if sub_list:
                targets = sub_list
            else:
                targets = [
                    Subscription(
                        id=0,
                        umo=umo,
                        source_key="ftc_gm",
                        source_type="ftc_gm",
                        url=FTC_GAME_URL,
                        name="FTC Competition Manual & Team Updates",
                        css_selector="",
                        summary_enabled=False,
                        enabled=True,
                        baseline_seeded=True,
                        last_checked_at=None,
                        last_error="",
                        created_at=0.0,
                        updated_at=0.0,
                    )
                ]
        elif req.lower() == "all":
            targets = await self.store.list_subscriptions(umo=umo, enabled_only=True)
        else:
            targets = [
                s
                for s in await self.store.list_subscriptions(umo=umo)
                if s.source_key == req or req.lower() in s.name.lower()
            ]

        if not targets:
            return json.dumps({"ok": False, "error": f"未找到匹配的订阅源: {req}"}, ensure_ascii=False)

        output: list[dict[str, Any]] = []
        for sub in targets:
            try:
                res = await self._fetch_for_source(sub, use_conditional=False)
                items_data = [
                    {
                        "item_id": it.item_id,
                        "title": it.title,
                        "version": it.version,
                        "published_at": it.published_at,
                        "url": it.url,
                    }
                    for it in res.items[:max_items]
                ]
                output.append(
                    {
                        "source_key": sub.source_key,
                        "name": sub.name,
                        "total_found": len(res.items),
                        "latest_items": items_data,
                    }
                )
            except Exception as exc:
                output.append(
                    {
                        "source_key": sub.source_key,
                        "name": sub.name,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
        return json.dumps({"ok": True, "sources": output}, ensure_ascii=False, indent=2)
