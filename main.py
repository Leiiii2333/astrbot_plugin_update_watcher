"""AstrBot plugin: asynchronous update watcher with LLM summarization."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import shlex
import time
import uuid
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.api.web import error_response, json_response, request
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .cards import build_digest_card, build_item_card, build_items_text, build_preview_card, build_rule_update_card, build_rule_update_text
from .fetchers import (
    FTC_GAME_URL,
    FeedItem,
    FetchResult,
    UpdateFetcher,
    resolve_proxy,
    validate_css_selector,
)
from .store import Subscription, WatcherStore
from .summarizer import SummaryResult, summarize_item_structured
from .rule_updates import (
    FRC_MANUAL_PAGE_URL,
    FRC_RULES_KEY,
    FTC_MANUAL_PAGE_URL,
    FTC_RULES_KEY,
    RULE_SOURCE_SPECS,
    RULE_SOURCE_KEYS,
    RuleSourceSpec,
    RuleVersionMeta,
    RuleVersionStore,
    compute_rule_diff,
    discover_manual,
    extract_document_text,
    extract_version,
    normalize_rule_text,
    render_diff_markdown,
    summarize_rule_diff,
)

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
        # Keep the AstrBotConfig object itself: copying it to a plain dict
        # severed the link and made dashboard hot-reload changes invisible.
        self.config: Any = config if config is not None else {}
        self._data_dir = Path(data_dir) if data_dir is not None else self._resolve_data_dir()
        db_path = self._data_dir / "plugin_data" / PLUGIN_NAME / "watcher.db"
        self.store = store if store is not None else WatcherStore(db_path)
        self._rule_store = RuleVersionStore(self._data_dir / "plugin_data" / PLUGIN_NAME / "rule_versions")
        self._fetcher = fetcher
        self._poll_task: asyncio.Task[None] | None = None
        self._poll_lock = asyncio.Lock()
        self._initialized = False
        self._register_web_apis(context)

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
            if not umo or stype not in ("ftc_gm", "ftc_rules", "frc_rules", "rss", "webpage"):
                continue
            if stype == "ftc_gm" and not url:
                url = FTC_GAME_URL
            if stype == FTC_RULES_KEY and not url:
                url = FTC_MANUAL_PAGE_URL
            if stype == FRC_RULES_KEY and not url:
                url = FRC_MANUAL_PAGE_URL
            if stype != "ftc_gm" and not url.startswith(("http://", "https://")):
                continue
            try:
                css_selector = validate_css_selector(str(entry.get("css_selector", "") or ""))
            except ValueError as exc:
                logger.warning("[%s] 预置订阅 %s 的 CSS 选择器无效，已跳过：%s", PLUGIN_NAME, entry.get("name", ""), exc)
                continue
            _, created = await self.store.upsert_subscription(
                umo=umo,
                source_type=stype,
                url=url,
                name=str(entry.get("name", "") or "").strip(),
                css_selector=css_selector,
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

        # Pure read/fetch: never advance ETag/Last-Modified/content hash here.
        # The poller commits source state only after baseline/delivery succeeds;
        # check_update_feeds (LLM tool) must never mutate the poller's baseline.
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

    # ---- FTC/FRC Rule Version Updates ----

    def _rule_enabled(self, key: str) -> bool:
        cfg_key = "ftc_rules_enabled" if key == FTC_RULES_KEY else "frc_rules_enabled"
        value = self.config.get(cfg_key, True)
        if isinstance(value, bool):
            return value
        return str(value or "").strip().lower() not in ("0", "false", "off", "no", "")

    def _rule_status(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for spec in RULE_SOURCE_SPECS.values():
            current = self._rule_store.get_current(spec.key)
            previous = self._rule_store.get_previous(spec.key)
            pending = self._rule_store.get_pending(spec.key)
            state = self._rule_store.get_state(spec.key)
            rows.append({
                "key": spec.key,
                "label": spec.label,
                "enabled": self._rule_enabled(spec.key),
                "page_url": spec.page_url,
                "current_version": current[0].version if current else "",
                "current_updated_at": current[0].fetched_at if current else 0,
                "previous_version": previous[0].version if previous else "",
                "pending_version": pending[0].version if pending else "",
                "pending_from_version": pending[0].from_version if pending else "",
                "pending_counts": pending[0].counts if pending else {},
                "last_checked_at": state.get("last_checked_at"),
                "last_error": state.get("last_error", ""),
            })
        return rows

    async def _fetch_rule_candidate(self, spec: RuleSourceSpec, current_meta: RuleVersionMeta | None, *, use_conditional: bool) -> dict[str, Any]:
        fetcher = self._get_fetcher()
        page_resp = await fetcher._request_get(spec.page_url, max_bytes=4 * 1024 * 1024)
        page_resp.raise_for_status()
        manual_url, hint = await asyncio.to_thread(discover_manual, spec, page_resp.text)
        etag = current_meta.etag if (use_conditional and current_meta and current_meta.manual_url == manual_url) else ""
        lm = current_meta.last_modified if (use_conditional and current_meta and current_meta.manual_url == manual_url) else ""
        resp = await fetcher._request_get(manual_url, etag=etag, last_modified=lm, max_bytes=12 * 1024 * 1024)
        if resp.status_code == 304:
            return {
                "not_modified": True, "status_code": 304, "manual_url": manual_url,
                "etag": resp.headers.get("etag", etag), "last_modified": resp.headers.get("last-modified", lm),
            }
        resp.raise_for_status()
        raw = resp.content
        sha = hashlib.sha256(raw).hexdigest()
        if use_conditional and current_meta and current_meta.sha256 == sha:
            return {
                "not_modified": True, "status_code": resp.status_code, "manual_url": manual_url,
                "etag": resp.headers.get("etag", ""), "last_modified": resp.headers.get("last-modified", ""),
            }
        text = await asyncio.to_thread(extract_document_text, raw)
        normalized = normalize_rule_text(text)
        version = extract_version(text, hint=hint, raw_sha=sha)
        first_lines = [line.strip() for line in normalized.splitlines()[:6] if line.strip()]
        title = first_lines[0][:160] if first_lines else spec.label
        meta = RuleVersionMeta(
            source_key=spec.key,
            version=version,
            manual_url=manual_url,
            etag=resp.headers.get("etag", ""),
            last_modified=resp.headers.get("last-modified", ""),
            sha256=sha,
            normalized_sha256=hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
            fetched_at=time.time(),
            source_page_url=spec.page_url,
            title=title,
        )
        return {"not_modified": False, "status_code": resp.status_code, "raw": raw, "normalized": normalized, "meta": meta}

    async def _resolve_rule_provider_id(self, umo: str = "") -> str:
        """Follow the core-selected chat model for this target; fixed config is fallback."""
        mode = str(self.config.get("summary_model_mode", "auto") or "auto").strip().lower()
        if mode != "fixed":
            getter = getattr(self.context, "get_current_chat_provider_id", None)
            if callable(getter):
                try:
                    pid = await getter(umo or None)
                    if pid:
                        return str(pid)
                except TypeError:
                    try:
                        pid = await getter(umo)
                        if pid:
                            return str(pid)
                    except Exception as exc:  # noqa: BLE001 - fall back to core default
                        logger.debug("[%s] 无法按目标解析当前对话模型：%s", PLUGIN_NAME, exc)
                except Exception as exc:  # noqa: BLE001 - fall back to core default
                    logger.debug("[%s] 无法按目标解析当前对话模型：%s", PLUGIN_NAME, exc)
            using = getattr(self.context, "get_using_provider_async", None)
            if callable(using):
                try:
                    prov = await using(umo or None)
                    meta_obj = prov.meta() if callable(getattr(prov, "meta", None)) else None
                    pid = getattr(meta_obj, "id", "") if meta_obj is not None else ""
                    if pid:
                        return str(pid)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[%s] 无法解析默认 chat provider：%s", PLUGIN_NAME, exc)
        return str(self.config.get("summary_provider_id", "") or "").strip()

    async def _send_rule_bundle(self, sub: Subscription, spec: RuleSourceSpec, pending_meta: RuleVersionMeta, summary_text: str, used_ai: bool) -> bool:
        lark_info = self._lark_target(sub.umo)
        if lark_info is not None:
            template = "green" if spec.key == FTC_RULES_KEY else "orange"
            card = build_rule_update_card(
                source_label=spec.label,
                old_version=pending_meta.from_version or "?",
                new_version=pending_meta.version,
                summary_text=summary_text,
                counts=pending_meta.counts or {},
                manual_url=pending_meta.manual_url,
                template=template,
                used_ai=used_ai,
            )
            if await self._send_lark_card(lark_info, sub.umo, card):
                return True
        text = build_rule_update_text(
            source_label=spec.label,
            old_version=pending_meta.from_version or "?",
            new_version=pending_meta.version,
            summary_text=summary_text,
            counts=pending_meta.counts or {},
            manual_url=pending_meta.manual_url,
            used_ai=used_ai,
        )
        return await self._send_text(sub.umo, text)

    async def _deliver_rule_pending(self, spec: RuleSourceSpec, store: RuleVersionStore, stats: dict[str, Any]) -> bool:
        pending = store.get_pending(spec.key)
        if pending is None:
            return True
        pending_meta, _pending_text = pending
        targets = [
            s for s in await self.store.list_subscriptions(enabled_only=True)
            if s.source_type == spec.key or s.source_key == spec.key
        ]
        if not targets:
            return True
        try:
            diff = json.loads(Path(pending_meta.diff_json).read_text(encoding="utf-8")) if pending_meta.diff_json else {"counts": pending_meta.counts, "changes": []}
            if not isinstance(diff, dict):
                diff = {"counts": pending_meta.counts, "changes": []}
        except (OSError, ValueError):
            diff = {"counts": pending_meta.counts, "changes": []}
        item_id = f"rule:{spec.key}:{pending_meta.from_version}->{pending_meta.version}"
        max_failures = _safe_int(self.config.get("max_failures_before_trip", 5), 5, minimum=1, maximum=20)
        all_complete = True
        for sub in targets:
            if await self.store.is_delivered_to_sub(sub.id, item_id):
                continue
            can_send, reason = await self.store.can_deliver(sub.umo)
            if not can_send:
                stats["rule_deferred"] = stats.get("rule_deferred", 0) + 1
                logger.debug("[%s] 规则更新跳过投递 %s（%s）", PLUGIN_NAME, _mask_target(sub.umo), reason)
                all_complete = False
                continue
            provider_id = await self._resolve_rule_provider_id(sub.umo) if bool(self.config.get("enable_llm_summary", True)) else ""
            try:
                summary_text, used_ai = await summarize_rule_diff(
                    self.context, diff,
                    source_label=spec.label,
                    old_version=pending_meta.from_version or "?",
                    new_version=pending_meta.version,
                    provider_id=provider_id,
                )
                sent = await self._send_rule_bundle(sub, spec, pending_meta, summary_text, used_ai)
                if not sent:
                    raise RuntimeError("send returned False")
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                outcome = await self.store.record_delivery_failure(sub.umo, err_msg, max_failures=max_failures)
                stats["failed_sends"] += 1
                stats["errors"].append(f"send:{_mask_target(sub.umo)}: {err_msg}")
                await self.store.update_sub_checked(sub.id, err_msg)
                if outcome.should_send_warning:
                    await self._notify_admin_breaker(sub.umo, outcome.consecutive_failures, err_msg)
                all_complete = False
                continue
            await self.store.record_delivery_success(sub.umo)
            await self.store.record_seen_item(
                source_key=spec.key, item_id=item_id,
                title=f"{spec.label} {pending_meta.from_version} → {pending_meta.version}",
                url=pending_meta.manual_url or spec.page_url, version=pending_meta.version,
                published_at="", content_hash=pending_meta.sha256, excerpt=(summary_text or "")[:1000],
            )
            await self.store.mark_delivered(sub.id, item_id)
            stats["sent_items"] += 1
            stats["rule_notifications_sent"] += 1
        return all_complete

    async def _poll_rule_sources(self, stats: dict[str, Any], *, source_key: str | None = None, force_fetch: bool = False) -> None:
        for spec in RULE_SOURCE_SPECS.values():
            if source_key and source_key != spec.key:
                continue
            if not self._rule_enabled(spec.key):
                continue
            stats["rule_sources_checked"] += 1
            store = self._rule_store
            pending = store.get_pending(spec.key)
            if pending is not None:
                if await self._deliver_rule_pending(spec, store, stats):
                    store.promote_pending(spec.key)
                else:
                    store.save_state(spec.key, last_checked_at=time.time(), last_error="规则更新通知尚未投递完成")
                    continue
            current = store.get_current(spec.key)
            current_meta = current[0] if current is not None else None
            try:
                candidate = await self._fetch_rule_candidate(spec, current_meta, use_conditional=not force_fetch)
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                stats["errors"].append(f"rule:{spec.key}: {err_msg}")
                logger.warning("[%s] %s 规则抓取失败：%s", PLUGIN_NAME, spec.label, err_msg)
                store.save_state(spec.key, last_checked_at=time.time(), last_error=err_msg[:500])
                continue
            if candidate.get("not_modified"):
                store.save_state(spec.key, last_checked_at=time.time(), last_status=candidate.get("status_code"), last_error="")
                continue
            meta: RuleVersionMeta = candidate["meta"]
            raw: bytes = candidate["raw"]
            normalized: str = candidate["normalized"]
            if current is None:
                # First-ever baseline is completely silent (no notification, no diff).
                store.save_current(spec.key, raw, normalized, meta, keep_previous=False)
                store.save_state(spec.key, last_checked_at=time.time(), last_status=candidate.get("status_code"), last_error="")
                stats["rule_baselines"] += 1
                logger.info("[%s] 已静默建立 %s 规则基线：%s", PLUGIN_NAME, spec.label, meta.version)
                continue
            old_meta, old_normalized = current
            if meta.version == old_meta.version and meta.sha256 == old_meta.sha256:
                store.save_state(spec.key, last_checked_at=time.time(), last_status=candidate.get("status_code"), last_error="")
                continue
            try:
                diff = await asyncio.to_thread(compute_rule_diff, old_normalized, normalized)
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                stats["errors"].append(f"rule:{spec.key}: {err_msg}")
                logger.warning("[%s] %s 规则差异计算失败，保留旧基线：%s", PLUGIN_NAME, spec.label, err_msg)
                store.save_state(spec.key, last_checked_at=time.time(), last_status=candidate.get("status_code"), last_error=err_msg[:500])
                continue
            if not diff.get("has_changes"):
                # Comparable versions but no textual rule change: update baseline silently.
                store.save_current(spec.key, raw, normalized, meta, keep_previous=True)
                store.save_state(spec.key, last_checked_at=time.time(), last_status=candidate.get("status_code"), last_error="")
                logger.info("[%s] %s %s→%s 无规则文本差异，已静默更新本地版本。", PLUGIN_NAME, spec.label, old_meta.version, meta.version)
                continue
            report = render_diff_markdown(diff, source_label=spec.label, old_version=old_meta.version, new_version=meta.version)
            diff_paths = store.save_diff(spec.key, old_meta.version, meta.version, diff, report)
            stats["rule_updates_detected"] += 1
            targets = [
                s for s in await self.store.list_subscriptions(enabled_only=True)
                if s.source_type == spec.key or s.source_key == spec.key
            ]
            if not targets:
                # No manually selected targets yet: keep everything local and silent.
                store.save_current(spec.key, raw, normalized, meta, keep_previous=True)
                store.save_state(spec.key, last_checked_at=time.time(), last_status=candidate.get("status_code"), last_error="")
                logger.info("[%s] %s %s→%s 已生成差异报告，但暂无推送目标，未发送通知。", PLUGIN_NAME, spec.label, old_meta.version, meta.version)
                continue
            pending_meta = replace(
                meta,
                from_version=old_meta.version,
                diff_json=diff_paths["json"],
                diff_markdown=diff_paths["markdown"],
                counts=diff.get("counts") or {},
            )
            store.save_pending(spec.key, raw, normalized, pending_meta)
            store.save_state(spec.key, last_checked_at=time.time(), last_status=candidate.get("status_code"), last_error="")
            if await self._deliver_rule_pending(spec, store, stats):
                store.promote_pending(spec.key)
            logger.info("[%s] %s 新版本 %s→%s 检测到 %d 条规则差异。", PLUGIN_NAME, spec.label, old_meta.version, meta.version, int(diff.get("total") or 0))

    @staticmethod
    def _serialize_items(items: list[FeedItem]) -> list[dict[str, Any]]:
        return [
            {
                "source_key": it.source_key, "item_id": it.item_id, "title": it.title,
                "url": it.url, "version": it.version, "published_at": it.published_at,
                "content_hash": it.content_hash, "excerpt": it.excerpt,
                "category": it.category, "image_url": it.image_url,
            }
            for it in items
        ]

    @staticmethod
    def _deserialize_items(rows: list[dict[str, Any]]) -> list[FeedItem]:
        items: list[FeedItem] = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("item_id"):
                continue
            items.append(
                FeedItem(
                    source_key=str(row.get("source_key") or ""),
                    item_id=str(row.get("item_id") or ""),
                    title=str(row.get("title") or ""),
                    url=str(row.get("url") or ""),
                    version=str(row.get("version") or ""),
                    published_at=str(row.get("published_at") or ""),
                    content_hash=str(row.get("content_hash") or ""),
                    excerpt=str(row.get("excerpt") or ""),
                    category=str(row.get("category") or ""),
                    image_url=str(row.get("image_url") or ""),
                )
            )
        return items

    def _lark_target(self, umo: str) -> tuple[Any, str, str] | None:
        parts = (umo or "").split(":", 2)
        if len(parts) != 3:
            return None
        platform_id, message_type, session_id = parts
        getter = getattr(self.context, "get_platform_inst", None)
        if not callable(getter):
            return None
        try:
            platform = getter(platform_id)
        except Exception as exc:  # noqa: BLE001 - console/network optional
            logger.debug("[%s] 获取平台实例失败: %s", PLUGIN_NAME, exc)
            return None
        if platform is None:
            return None
        meta = getattr(platform, "meta", None)
        if callable(meta):
            try:
                name = str(getattr(meta(), "name", "") or "").lower()
            except Exception:  # noqa: BLE001
                name = ""
            if name and name not in ("lark", "feishu"):
                return None
        lark_api = getattr(platform, "lark_api", None)
        if lark_api is None or getattr(lark_api, "cardkit", None) is None or getattr(lark_api, "im", None) is None:
            return None
        return lark_api, message_type, session_id

    async def _upload_lark_cover(self, lark_api: Any, image_url: str) -> str:
        try:
            from lark_oapi.api.im.v1 import CreateImageRequest, CreateImageRequestBody
        except ImportError:
            return ""
        data = await self._get_fetcher().fetch_image_bytes(image_url)
        buf = io.BytesIO(data)
        buf.name = "cover.jpg"
        req = (
            CreateImageRequest.builder()
            .request_body(CreateImageRequestBody.builder().image_type("message").image(buf).build())
            .build()
        )
        resp = await lark_api.im.v1.image.acreate(req)
        if not resp.success() or resp.data is None or not getattr(resp.data, "image_key", ""):
            logger.warning("[%s] 飞书封面图上传失败 (%s): %s", PLUGIN_NAME, getattr(resp, "code", "?"), getattr(resp, "msg", ""))
            return ""
        return str(resp.data.image_key)

    async def _send_lark_card(self, lark_info: tuple[Any, str, str], umo: str, card: dict[str, Any]) -> bool:
        lark_api, message_type, session_id = lark_info
        try:
            from lark_oapi.api.cardkit.v1 import CreateCardRequest, CreateCardRequestBody
            from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody
        except ImportError:
            logger.warning("[%s] lark_oapi 不可用，无法发送飞书卡片。", PLUGIN_NAME)
            return False
        try:
            card_resp = await lark_api.cardkit.v1.card.acreate(
                CreateCardRequest.builder()
                .request_body(
                    CreateCardRequestBody.builder()
                    .type("card_json")
                    .data(json.dumps(card, ensure_ascii=False))
                    .build()
                )
                .build()
            )
            if not card_resp.success() or card_resp.data is None or not getattr(card_resp.data, "card_id", ""):
                logger.warning("[%s] 飞书卡片创建失败 (%s): %s", PLUGIN_NAME, getattr(card_resp, "code", "?"), getattr(card_resp, "msg", ""))
                return False
            content = json.dumps({"type": "card", "data": {"card_id": card_resp.data.card_id}}, ensure_ascii=False)
            is_group = "group" in str(message_type).lower()
            receive_id = session_id.split("%", 1)[1] if is_group and "%" in session_id else session_id
            send_resp = await lark_api.im.v1.message.acreate(
                CreateMessageRequest.builder()
                .receive_id_type("chat_id" if is_group else "open_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(receive_id)
                    .content(content)
                    .msg_type("interactive")
                    .uuid(str(uuid.uuid4()))
                    .build()
                )
                .build()
            )
            if not send_resp.success():
                logger.warning("[%s] 飞书卡片消息发送失败 (%s): %s", PLUGIN_NAME, getattr(send_resp, "code", "?"), getattr(send_resp, "msg", ""))
                return False
            return True
        except Exception as exc:  # noqa: BLE001 - fall back to plain text
            logger.warning("[%s] 飞书卡片发送异常，将回退纯文本：%s", PLUGIN_NAME, exc)
            return False

    async def _send_update_bundle(
        self,
        sub: Subscription,
        rows: list[tuple[FeedItem, SummaryResult]],
        remaining: int,
    ) -> bool:
        source_name = sub.name or sub.source_key
        lark_info = self._lark_target(sub.umo)
        if lark_info is not None:
            cover_key = ""
            if len(rows) == 1 and rows[0][0].image_url:
                try:
                    cover_key = await self._upload_lark_cover(lark_info[0], rows[0][0].image_url)
                except Exception as exc:  # noqa: BLE001 - cover is optional
                    logger.warning("[%s] 封面图处理失败，卡片将不带封面：%s", PLUGIN_NAME, exc)
            if len(rows) == 1:
                card = build_item_card(
                    rows[0][0], rows[0][1], source_name=source_name,
                    cover_image_key=cover_key, remaining=remaining,
                )
            else:
                card = build_digest_card(
                    rows, source_name=source_name, remaining=remaining, cover_image_key=cover_key,
                )
            if await self._send_lark_card(lark_info, sub.umo, card):
                return True
        text = build_items_text(rows, source_name=source_name, remaining=remaining)
        return await self._send_text(sub.umo, text)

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
            # Rule-version subscriptions are delivered by the rule poller below.
            subs = [s for s in subs if s.source_type not in RULE_SOURCE_KEYS]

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
                self.config.get("summary_max_source_chars", 5000), 5000, minimum=500, maximum=20000
            )

            stats: dict[str, Any] = {
                "checked_subs": 0,
                "fetched_sources": 0,
                "seeded_items": 0,
                "sent_items": 0,
                "deferred_items": 0,
                "failed_sends": 0,
                "skipped_breaker": 0,
                "rule_sources_checked": 0,
                "rule_baselines": 0,
                "rule_updates_detected": 0,
                "rule_notifications_sent": 0,
                "rule_deferred": 0,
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

                group_complete = True
                if result.not_modified:
                    snapshot = await self.store.get_source_snapshot(skey)
                    if not snapshot:
                        # No persisted items yet: never let a 304 hide pending deliveries.
                        try:
                            full = await self._fetch_for_source(rep, use_conditional=False)
                            if not full.not_modified:
                                result = full
                        except Exception as exc:
                            err_msg = f"{type(exc).__name__}: {exc}"
                            stats["errors"].append(f"{skey}: {err_msg}")
                            logger.warning("[%s] 304 后补抓 %s 失败：%s", PLUGIN_NAME, skey, err_msg)
                            group_complete = False
                    if result.not_modified:
                        items = self._deserialize_items(snapshot)
                    else:
                        items = result.items
                        await self.store.save_source_snapshot(skey, self._serialize_items(items))
                else:
                    items = result.items
                    await self.store.save_source_snapshot(skey, self._serialize_items(items))

                if items:
                    stats["latest_by_source"][skey] = items[0]

                # Cache enriched excerpts per poll cycle so multiple groups don't re-download PDFs.
                enriched_cache: dict[str, FeedItem] = {}

                for sub in group_subs:
                    stats["checked_subs"] += 1
                    if not sub.baseline_seeded and seed_first:
                        for item in items:
                            await self.store.record_seen_item(
                                source_key=item.source_key, item_id=item.item_id,
                                title=item.title, url=item.url, version=item.version,
                                published_at=item.published_at, content_hash=item.content_hash,
                                excerpt=item.excerpt,
                            )
                            await self.store.mark_delivered(sub.id, item.item_id)
                            stats["seeded_items"] += 1
                        await self.store.mark_baseline_seeded(sub.id)
                        logger.info(
                            "[%s] 已为 %s 静默建立基线（%s，%d 条）。",
                            PLUGIN_NAME, _mask_target(sub.umo), sub.source_key, len(items),
                        )
                        continue

                    # Identify items not yet delivered to this specific subscription.
                    pending: list[FeedItem] = []
                    for item in items:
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
                        group_complete = False
                        logger.debug(
                            "[%s] 跳过投递 %s（%s）：%s",
                            PLUGIN_NAME, _mask_target(sub.umo), sub.source_key, reason,
                        )
                        continue

                    to_send = pending[:max_per_poll]
                    overflow = pending[max_per_poll:]
                    rows: list[tuple[FeedItem, SummaryResult]] = []
                    try:
                        for item in to_send:
                            cur_item = enriched_cache.get(item.item_id)
                            if cur_item is None:
                                cur_item = await self._enrich_item_if_needed(item)
                                enriched_cache[item.item_id] = cur_item
                            summary = await summarize_item_structured(
                                self.context, cur_item,
                                source_name=sub.name or sub.source_key,
                                enable_llm=global_llm and sub.summary_enabled,
                                provider_id=provider_id,
                                max_source_chars=max_source_chars,
                            )
                            rows.append((cur_item, summary))
                        sent = await self._send_update_bundle(sub, rows, len(overflow))
                        if not sent:
                            raise RuntimeError("send returned False")
                    except Exception as exc:
                        err_msg = f"{type(exc).__name__}: {exc}"
                        outcome = await self.store.record_delivery_failure(
                            sub.umo, err_msg, max_failures=max_failures,
                        )
                        stats["failed_sends"] += 1
                        stats["errors"].append(f"send:{_mask_target(sub.umo)}: {err_msg}")
                        await self.store.update_sub_checked(sub.id, err_msg)
                        if outcome.should_send_warning:
                            await self._notify_admin_breaker(sub.umo, outcome.consecutive_failures, err_msg)
                        group_complete = False
                        continue

                    await self.store.record_delivery_success(sub.umo)
                    for cur_item, _summary in rows:
                        await self.store.record_seen_item(
                            source_key=cur_item.source_key, item_id=cur_item.item_id,
                            title=cur_item.title, url=cur_item.url, version=cur_item.version,
                            published_at=cur_item.published_at, content_hash=cur_item.content_hash,
                            excerpt=cur_item.excerpt,
                        )
                        await self.store.mark_delivered(sub.id, cur_item.item_id)
                        stats["sent_items"] += 1

                    if overflow:
                        # Keep overflow undelivered (顺延待推) and visible in the digest.
                        stats["deferred_items"] += len(overflow)
                        group_complete = False
                        await self.store.update_sub_checked(sub.id, "")
                        logger.info(
                            "[%s] %s 单轮达到推送上限，另有 %d 条顺延到下一轮。",
                            PLUGIN_NAME, _mask_target(sub.umo), len(overflow),
                        )
                    elif not sub.baseline_seeded:
                        await self.store.mark_baseline_seeded(sub.id)
                    else:
                        await self.store.update_sub_checked(sub.id, "")

                # Commit source state only after baseline/delivery succeeded for every sub.
                if group_complete:
                    state = await self.store.get_source_state(skey)
                    state.etag = result.etag or state.etag
                    state.last_modified = result.last_modified or state.last_modified
                    if result.content_hash:
                        state.last_content_hash = result.content_hash
                    state.last_checked_at = time.time()
                    state.last_status = result.status_code
                    state.last_error = ""
                    await self.store.save_source_state(state)
                else:
                    state = await self.store.get_source_state(skey)
                    state.last_checked_at = time.time()
                    state.last_status = result.status_code
                    await self.store.save_source_state(state)

            await self._poll_rule_sources(stats, source_key=source_key, force_fetch=force_fetch)
            return stats

    # ---- Management Console Web API ----

    @staticmethod
    def _public_subscription(sub: Subscription) -> dict[str, Any]:
        return {
            "id": sub.id,
            "umo_masked": _mask_target(sub.umo),
            "source_key": sub.source_key,
            "source_type": sub.source_type,
            "url": sub.url,
            "name": sub.name,
            "css_selector": sub.css_selector,
            "summary_enabled": sub.summary_enabled,
            "enabled": sub.enabled,
            "baseline_seeded": sub.baseline_seeded,
            "last_checked_at": sub.last_checked_at,
            "last_error": sub.last_error,
        }

    @staticmethod
    def _public_stats(stats: dict[str, Any]) -> dict[str, Any]:
        public = {key: value for key, value in stats.items() if key != "latest_by_source"}
        public["latest_by_source"] = {
            key: {
                "title": item.title, "url": item.url, "version": item.version,
                "published_at": item.published_at, "category": item.category,
            }
            for key, item in (stats.get("latest_by_source") or {}).items()
        }
        return public

    def _register_web_apis(self, context: Context) -> None:
        routes = [
            (f"/{PLUGIN_NAME}/state", self.api_state, ["GET"], "更新监控控制台状态"),
            (f"/{PLUGIN_NAME}/subscriptions/save", self.api_save_subscription, ["POST"], "新增或编辑订阅"),
            (f"/{PLUGIN_NAME}/subscriptions/delete", self.api_delete_subscription, ["POST"], "删除订阅"),
            (f"/{PLUGIN_NAME}/subscriptions/toggle", self.api_toggle_subscription, ["POST"], "切换启停/摘要"),
            (f"/{PLUGIN_NAME}/preview", self.api_preview, ["POST"], "预览飞书卡片"),
            (f"/{PLUGIN_NAME}/trigger", self.api_trigger, ["POST"], "手动触发检查"),
            (f"/{PLUGIN_NAME}/reset", self.api_reset, ["POST"], "复位投递熔断"),
            (f"/{PLUGIN_NAME}/history", self.api_history, ["GET"], "投递历史"),
            (f"/{PLUGIN_NAME}/rule_diff", self.api_rule_diff, ["GET"], "最近一次规则差异报告"),
        ]
        for route, handler, methods, desc in routes:
            try:
                context.register_web_api(route, handler, methods, desc)
            except Exception as exc:  # noqa: BLE001 - older core without Web API support
                logger.warning("[%s] 注册控制台接口 %s 失败：%s", PLUGIN_NAME, route, exc)

    async def api_state(self):
        if not self._initialized:
            await self.initialize()
        subs = await self.store.list_subscriptions()
        history = await self.store.list_delivery_history(50)
        states = await self.store.list_delivery_states()
        return json_response({
            "plugin": PLUGIN_NAME,
            "configured": {
                "enabled": bool(self.config.get("enabled", True)),
                "poll_interval_minutes": _safe_int(self.config.get("poll_interval_minutes", 30), 30, minimum=5, maximum=1440),
                "seed_on_first_run": bool(self.config.get("seed_on_first_run", True)),
                "enable_llm_summary": bool(self.config.get("enable_llm_summary", True)),
                "summary_provider_id": str(self.config.get("summary_provider_id", "") or ""),
                "summary_model_mode": str(self.config.get("summary_model_mode", "auto") or "auto"),
                "ftc_rules_enabled": self._rule_enabled(FTC_RULES_KEY),
                "frc_rules_enabled": self._rule_enabled(FRC_RULES_KEY),
                "max_items_per_poll_per_sub": _safe_int(self.config.get("max_items_per_poll_per_sub", 5), 5, minimum=1, maximum=20),
            },
            "rule_sources": self._rule_status(),
            "subscriptions": [self._public_subscription(s) for s in subs],
            "delivery_states": [
                {**{k: v for k, v in state.items() if k != "target_key"}, "target_masked": _mask_target(str(state.get("target_key") or ""))}
                for state in states
            ],
            "history": [
                {**{k: v for k, v in row.items() if k != "umo"}, "umo_masked": _mask_target(str(row.get("umo") or ""))}
                for row in history
            ],
            "username": getattr(request, "username", "") or "",
        })

    async def api_save_subscription(self):
        if not self._initialized:
            await self.initialize()
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        source_type = str(payload.get("source_type") or "").strip().lower()
        if source_type not in ("ftc_gm", "ftc_rules", "frc_rules", "rss", "webpage"):
            return error_response("source_type 必须是 ftc_rules / frc_rules / rss / webpage（ftc_gm 兼容旧数据）", status_code=400)
        url = str(payload.get("url") or "").strip()
        if source_type == "ftc_gm" and not url:
            url = FTC_GAME_URL
        if source_type == FTC_RULES_KEY:
            url = FTC_MANUAL_PAGE_URL
            if not str(payload.get("name") or "").strip():
                payload = {**payload, "name": RULE_SOURCE_SPECS[FTC_RULES_KEY].label}
        if source_type == FRC_RULES_KEY:
            url = FRC_MANUAL_PAGE_URL
            if not str(payload.get("name") or "").strip():
                payload = {**payload, "name": RULE_SOURCE_SPECS[FRC_RULES_KEY].label}
        if source_type != "ftc_gm" and not url.startswith(("http://", "https://")):
            return error_response("请提供以 http:// 或 https:// 开头的有效 URL", status_code=400)
        try:
            selector = validate_css_selector(str(payload.get("css_selector") or ""))
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        if source_type != "webpage":
            selector = ""
        name = str(payload.get("name") or "").strip()
        summary_enabled = bool(payload.get("summary_enabled", True))
        enabled = bool(payload.get("enabled", True))
        sub_id = payload.get("id")
        if sub_id not in (None, ""):
            if isinstance(sub_id, bool):
                return error_response("订阅 id 无效", status_code=400)
            try:
                parsed_id = int(sub_id)
            except (TypeError, ValueError):
                return error_response("订阅 id 无效", status_code=400)
            try:
                sub = await self.store.update_subscription_by_id(
                    parsed_id, source_type=source_type, url=url, name=name,
                    css_selector=selector, summary_enabled=summary_enabled, enabled=enabled,
                )
            except Exception as exc:  # noqa: BLE001 - e.g. UNIQUE(umo, source_key)
                return error_response(f"保存订阅失败（可能已存在同一来源）：{exc}", status_code=409)
            if sub is None:
                return error_response("订阅不存在", status_code=404)
            return json_response({"ok": True, "subscription": self._public_subscription(sub)})
        umo = str(payload.get("umo") or "").strip()
        if umo.count(":") < 2:
            return error_response("UMO 格式应类似 aiocqhttp:GroupMessage:123456", status_code=400)
        sub, created = await self.store.upsert_subscription(
            umo=umo, source_type=source_type, url=url, name=name, css_selector=selector,
            summary_enabled=summary_enabled, enabled=enabled,
        )
        return json_response({"ok": True, "created": created, "subscription": self._public_subscription(sub)})

    async def api_delete_subscription(self):
        if not self._initialized:
            await self.initialize()
        payload = await request.json(default={})
        if not isinstance(payload, dict) or payload.get("id") in (None, ""):
            return error_response("缺少订阅 id", status_code=400)
        try:
            deleted = await self.store.delete_subscription_by_id(int(payload["id"]))
        except (TypeError, ValueError):
            return error_response("订阅 id 无效", status_code=400)
        if deleted is None:
            return error_response("订阅不存在", status_code=404)
        return json_response({"ok": True, "deleted_id": deleted.id})

    async def api_toggle_subscription(self):
        if not self._initialized:
            await self.initialize()
        payload = await request.json(default={})
        if not isinstance(payload, dict) or payload.get("id") in (None, ""):
            return error_response("缺少订阅 id", status_code=400)
        field = str(payload.get("field") or "")
        if field not in ("enabled", "summary_enabled"):
            return error_response("field 必须是 enabled 或 summary_enabled", status_code=400)
        try:
            sub_id = int(payload["id"])
        except (TypeError, ValueError):
            return error_response("订阅 id 无效", status_code=400)
        value = bool(payload.get("value"))
        changed = await (self.store.set_enabled_by_id(sub_id, value) if field == "enabled" else self.store.set_summary_enabled_by_id(sub_id, value))
        if not changed:
            return error_response("订阅不存在", status_code=404)
        return json_response({"ok": True, "id": sub_id, field: value})

    async def api_preview(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict) or payload.get("id") in (None, ""):
            return error_response("缺少订阅 id", status_code=400)
        if not self._initialized:
            await self.initialize()
        try:
            sub = await self.store.get_subscription(int(payload["id"]))
        except (TypeError, ValueError):
            return error_response("订阅 id 无效", status_code=400)
        if sub is None:
            return error_response("订阅不存在", status_code=404)
        try:
            result = await self._fetch_for_source(sub, use_conditional=False)
        except Exception as exc:  # noqa: BLE001
            return error_response(f"预览抓取失败: {type(exc).__name__}: {exc}", status_code=502)
        if not result.items:
            return json_response({"ok": True, "empty": True, "card": None, "text": "", "message": "该来源当前没有可预览的条目。"})
        item = result.items[0]
        summary = await summarize_item_structured(
            self.context, item, source_name=sub.name or sub.source_key, enable_llm=False,
        )
        return json_response({
            "ok": True,
            "empty": False,
            "card": build_preview_card(item, summary, source_name=sub.name or sub.source_key),
            "text": build_items_text([(item, summary)], source_name=sub.name or sub.source_key),
        })

    async def api_trigger(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            payload = {}
        umo: str | None = None
        skey: str | None = None
        if not self._initialized:
            await self.initialize()
        if payload.get("id") not in (None, ""):
            raw_id = payload["id"]
            if isinstance(raw_id, bool):
                return error_response("订阅 id 无效", status_code=400)
            try:
                sub_id = int(raw_id)
            except (TypeError, ValueError):
                return error_response("订阅 id 无效", status_code=400)
            sub = await self.store.get_subscription(sub_id)
            if sub is None:
                return error_response("订阅不存在", status_code=404)
            umo, skey = sub.umo, sub.source_key
        elif payload.get("umo"):
            umo = str(payload["umo"]).strip()
        stats = await self.poll_once(umo=umo, source_key=skey, force_fetch=True)
        return json_response({"ok": True, "stats": self._public_stats(stats)})

    async def api_reset(self):
        if not self._initialized:
            await self.initialize()
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            payload = {}
        if payload.get("id") not in (None, ""):
            if not self._initialized:
                await self.store.initialize()
                self._initialized = True
            try:
                sub = await self.store.get_subscription(int(payload["id"]))
            except (TypeError, ValueError):
                return error_response("订阅 id 无效", status_code=400)
            if sub is None:
                return error_response("订阅不存在", status_code=404)
            count = await self.store.reset_delivery_state(sub.umo)
            return json_response({"ok": True, "reset": count})
        if payload.get("umo"):
            count = await self.store.reset_delivery_state(str(payload["umo"]).strip())
            return json_response({"ok": True, "reset": count})
        count = await self.store.reset_delivery_state(None)
        return json_response({"ok": True, "reset": count})

    async def api_history(self):
        if not self._initialized:
            await self.initialize()
        rows = await self.store.list_delivery_history(50)
        return json_response({"history": [
            {**{k: v for k, v in row.items() if k != "umo"}, "umo_masked": _mask_target(str(row.get("umo") or ""))}
            for row in rows
        ]})

    async def api_rule_diff(self):
        key = str(request.query.get("source_key", FTC_RULES_KEY) or FTC_RULES_KEY).strip()
        if key not in RULE_SOURCE_KEYS:
            return error_response("source_key 必须是 ftc_rules 或 frc_rules", status_code=400)
        latest = self._rule_store.get_latest_diff_markdown(key)
        if latest is None:
            return json_response({"ok": True, "found": False, "markdown": "", "filename": ""})
        return json_response({"ok": True, "found": True, **latest})

    # ---- Chat Commands ----

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("watch_add", alias={"sub_update"})
    async def cmd_watch_add(self, event: AstrMessageEvent):
        """添加更新监控订阅：/watch_add <ftc_rules|frc_rules|rss|webpage|ftc_gm> [url] [名称] [--selector=CSS]"""
        stype, url, name, selector = _parse_add_args(event.get_message_str())
        if stype not in ("ftc_gm", "ftc_rules", "frc_rules", "rss", "webpage"):
            yield event.plain_result(
                "用法：/watch_add <ftc_rules|frc_rules|rss|webpage|ftc_gm> [url] [名称] [--selector=CSS]\n"
                "示例：\n"
                "  /watch_add ftc_rules\n"
                "  /watch_add frc_rules\n"
                "  /watch_add ftc_gm\n"
                "  /watch_add rss https://example.com/feed.xml 示例RSS\n"
                "  /watch_add webpage https://example.com/news 公告页 --selector=.news-list"
            )
            return
        if stype == FTC_RULES_KEY:
            url = FTC_MANUAL_PAGE_URL
            name = name or RULE_SOURCE_SPECS[FTC_RULES_KEY].label
        elif stype == FRC_RULES_KEY:
            url = FRC_MANUAL_PAGE_URL
            name = name or RULE_SOURCE_SPECS[FRC_RULES_KEY].label
        if stype != "ftc_gm" and not url.startswith(("http://", "https://")):
            yield event.plain_result("请提供以 http:// 或 https:// 开头的有效 URL。")
            return
        try:
            selector = validate_css_selector(selector)
        except ValueError as exc:
            yield event.plain_result(f"CSS 选择器无效：{exc}")
            return

        if not self._initialized:
            await self.initialize()

        umo = event.unified_msg_origin
        sub, created = await self.store.upsert_subscription(
            umo=umo,
            source_type=stype,
            url=url,
            name=name,
            css_selector=selector if stype == "webpage" else "",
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

    @filter.permission_type(filter.PermissionType.ADMIN)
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

    @filter.permission_type(filter.PermissionType.ADMIN)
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

    @filter.permission_type(filter.PermissionType.ADMIN)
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
