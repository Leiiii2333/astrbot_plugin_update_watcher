"""AstrBot plugin: FTC/FRC HTML-first rule watcher, TU backfill, and multi-source RSS/Feed push."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import shlex
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.web import error_response, json_response, request

from .cards import (
    build_digest_card,
    build_item_card,
    build_items_text,
    build_preview_card,
    build_rule_update_card,
    build_rule_update_text,
)
from .fetchers import (
    MIN_COVER_HEIGHT,
    MIN_COVER_WIDTH,
    FeedItem,
    FetchResult,
    SSRFBlockedError,
    UpdateFetcher,
    is_low_quality_cover_url,
    normalize_github_releases_url,
    parse_http_datetime,
    probe_image_dimensions,
    resolve_proxy,
    validate_css_selector,
)
from .rule_updates import (
    FRC_MANUAL_PAGE_URL,
    FRC_RULES_KEY,
    FTC_MANUAL_PAGE_URL,
    FTC_RULES_KEY,
    RULE_SOURCE_KEYS,
    RULE_SOURCE_SPECS,
    ManualDiscovery,
    RuleSourceSpec,
    RuleVersionMeta,
    RuleVersionStore,
    compute_rule_diff,
    detect_source_format,
    deterministic_rule_summary,
    discover_manual_details,
    extract_document_text,
    extract_pdf_text,
    extract_season_id,
    extract_version,
    is_season_rollover,
    normalize_rule_text,
    normalize_tu_label,
    render_diff_markdown,
    split_combined_tu_text,
    summarize_rule_diff,
    summarize_tu_archive_entry,
)
from .store import (
    SUPPORTED_SOURCE_TYPES,
    QuietQueueRow,
    Subscription,
    WatcherStore,
    normalize_keywords,
    normalize_poll_interval,
)
from .summarizer import (
    SummaryResult,
    build_cached_summary_result,
    summarize_feed_comparison,
    summarize_item_structured,
)

PLUGIN_NAME = "astrbot_plugin_update_watcher"
INITIAL_POLL_DELAY_SECONDS = 12
_UTC8 = timezone(timedelta(hours=8))


def _load_plugin_version() -> str:
    """Read plugin version from metadata.yaml as the single source of truth."""
    meta_path = Path(__file__).resolve().parent / "metadata.yaml"
    try:
        text = meta_path.read_text(encoding="utf-8")
    except OSError:
        return "0.0.0"
    match = re.search(r"""^\s*version\s*:\s*["']?v?([0-9]+\.[0-9]+\.[0-9]+[^\s"'#]*)["']?""", text, re.MULTILINE)
    return match.group(1).strip() if match else "0.0.0"


PLUGIN_VERSION = _load_plugin_version()

CONSOLE_PRESETS: list[dict[str, Any]] = [
    {
        "label": "FTC 官方规则更新（HTML）",
        "source_type": FTC_RULES_KEY,
        "url": "",
        "name": "FTC Competition Manual",
        "hint": "自动抓取官方 cm-html，条款级对比并附当期 TU PDF 按钮",
    },
    {
        "label": "FRC 官方规则更新（HTML 优先 / PDF 回退）",
        "source_type": FRC_RULES_KEY,
        "url": "",
        "name": "FRC Game Manual",
        "hint": "优先探测官方 HTML，滞后或缺失时自动回退 PDF",
    },
    {
        "label": "FTC 官方论坛最新帖子（Discourse RSS）",
        "source_type": "rss",
        "url": "https://ftc-community.firstinspires.org/latest.rss",
        "name": "FTC 官方论坛动态",
        "hint": "建议配合关键词白名单（如 rules, inspection, SDK）降低刷屏",
    },
    {
        "label": "FTC Robot Controller SDK（GitHub Releases）",
        "source_type": "github_releases",
        "url": "https://github.com/FIRST-Tech-Challenge/FtcRobotController/releases",
        "name": "FtcRobotController 发版",
        "hint": "支持 owner/repo 或 GitHub 仓库链接，自动 ETag + Atom 回退",
    },
    {
        "label": "WPILib Suite（GitHub Releases）",
        "source_type": "github_releases",
        "url": "https://github.com/wpilibsuite/allwpilib/releases",
        "name": "WPILib 发版",
        "hint": "跟踪 FRC 官方工具链与库更新",
    },
    {
        "label": "JSON Feed 1.1 示例",
        "source_type": "json_feed",
        "url": "https://www.jsonfeed.org/feed.json",
        "name": "JSON Feed 订阅",
        "hint": "支持标准 JSON Feed 1.0 / 1.1 接口",
    },
]


def _safe_int(value: Any, default: int, *, minimum: int = 0, maximum: int = 100000) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _format_ts(ts: float | None) -> str:
    if not ts:
        return "从未"
    return datetime.fromtimestamp(ts, tz=_UTC8).strftime("%Y-%m-%d %H:%M")


def _mask_target(umo: str) -> str:
    parts = (umo or "").split(":")
    if len(parts) >= 3 and len(parts[2]) > 10:
        return f"{parts[0]}:{parts[1]}:{parts[2][:6]}...{parts[2][-4:]}"
    return (umo or "")[:12] + ("..." if len(umo or "") > 12 else "")


def _parse_hhmm(raw: str, default_minutes: int) -> int:
    m = re.match(r"^\s*(\d{1,2})\s*:\s*(\d{2})\s*$", str(raw or ""))
    if not m:
        return default_minutes
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh * 60 + mm
    return default_minutes


def _matches_keywords(item: FeedItem, include_keywords: list[str], exclude_keywords: list[str]) -> bool:
    """Case-insensitive substring matching across title, version, and excerpt."""
    haystack = f"{item.title}\n{item.version}\n{item.excerpt}".lower()
    if include_keywords and not any(kw.lower() in haystack for kw in include_keywords):
        return False
    if exclude_keywords and any(kw.lower() in haystack for kw in exclude_keywords):
        return False
    return True


def _parse_add_args(raw_text: str) -> dict[str, Any]:
    """Parse ``/watch_add <type> [url] [name] [--selector=CSS] [--include=a,b] [--exclude=c,d] [--interval=60]``."""
    text = (raw_text or "").strip()
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    if tokens and tokens[0].lstrip("/").lower() in ("watch_add", "sub_update"):
        tokens = tokens[1:]

    selector = ""
    include_raw = ""
    exclude_raw = ""
    interval_raw = ""
    positional: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--selector="):
            selector = tok.split("=", 1)[1].strip()
        elif tok == "--selector" and i + 1 < len(tokens):
            selector = tokens[i + 1].strip()
            i += 1
        elif tok.startswith("--include="):
            include_raw = tok.split("=", 1)[1].strip()
        elif tok == "--include" and i + 1 < len(tokens):
            include_raw = tokens[i + 1].strip()
            i += 1
        elif tok.startswith("--exclude="):
            exclude_raw = tok.split("=", 1)[1].strip()
        elif tok == "--exclude" and i + 1 < len(tokens):
            exclude_raw = tokens[i + 1].strip()
            i += 1
        elif tok.startswith("--interval="):
            interval_raw = tok.split("=", 1)[1].strip()
        elif tok == "--interval" and i + 1 < len(tokens):
            interval_raw = tokens[i + 1].strip()
            i += 1
        else:
            positional.append(tok)
        i += 1

    if not positional:
        return {"source_type": "", "url": "", "name": "", "selector": selector, "include": include_raw, "exclude": exclude_raw, "interval": interval_raw}
    stype = positional[0].strip().lower()
    if stype in RULE_SOURCE_KEYS:
        name = " ".join(positional[1:]).strip()
        return {"source_type": stype, "url": "", "name": name, "selector": "", "include": include_raw, "exclude": exclude_raw, "interval": interval_raw}
    url = positional[1].strip() if len(positional) > 1 else ""
    name = " ".join(positional[2:]).strip() if len(positional) > 2 else ""
    return {
        "source_type": stype,
        "url": url,
        "name": name,
        "selector": selector,
        "include": include_raw,
        "exclude": exclude_raw,
        "interval": interval_raw,
    }


def _strip_cmd_prefix(raw_text: str, names: tuple[str, ...]) -> str:
    text = (raw_text or "").strip()
    parts = text.split(maxsplit=1)
    if parts and parts[0].lstrip("/").lower() in names:
        return parts[1].strip() if len(parts) > 1 else ""
    return text


def _normalize_rule_source_arg(raw: str) -> str:
    val = (raw or "").strip().lower()
    if val in ("ftc", "ftc_rules"):
        return FTC_RULES_KEY
    if val in ("frc", "frc_rules"):
        return FRC_RULES_KEY
    return ""


class UpdateWatcherPlugin(Star):
    """Background FTC/FRC HTML rule watcher + multi-source RSS/JSON Feed/GitHub Releases watcher."""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | None = None,
        *,
        data_dir: Path | None = None,
        fetcher: UpdateFetcher | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(context)
        # Keep AstrBotConfig reference intact so Dashboard hot-reloads take effect live.
        self.config: Any = config if config is not None else {}
        if data_dir is not None:
            self._data_dir = Path(data_dir)
            self._plugin_data_dir = self._data_dir / "plugin_data" / PLUGIN_NAME
        else:
            self._plugin_data_dir = self._resolve_plugin_data_dir()
            self._data_dir = self._plugin_data_dir.parent.parent
        self.store = WatcherStore(self._plugin_data_dir / "watcher.db")
        self._rule_store = RuleVersionStore(self._plugin_data_dir / "rule_versions")
        self._injected_fetcher = fetcher
        self._fetcher: UpdateFetcher | None = fetcher
        self._now_fn: Callable[[], float] = now_fn if now_fn is not None else time.time
        self._poll_task: asyncio.Task[None] | None = None
        self._poll_lock = asyncio.Lock()
        self._backfill_lock = asyncio.Lock()
        self._initialized = False
        self._register_web_apis(context)

    @staticmethod
    def _resolve_plugin_data_dir() -> Path:
        try:
            return Path(StarTools.get_data_dir(PLUGIN_NAME))
        except Exception:  # pragma: no cover
            return Path("data") / "plugin_data" / PLUGIN_NAME

    def _now(self) -> float:
        return float(self._now_fn())

    def _get_fetcher(self) -> UpdateFetcher:
        if self._injected_fetcher is not None:
            return self._injected_fetcher
        if self._fetcher is None:
            proxy = resolve_proxy(str(self.config.get("proxy", "") or ""), data_dir=self._data_dir)
            timeout = float(_safe_int(self.config.get("request_timeout_seconds", 20), 20, minimum=5, maximum=120))
            attempts = _safe_int(self.config.get("request_attempts", 2), 2, minimum=1, maximum=5)
            self._fetcher = UpdateFetcher(
                proxy=proxy,
                timeout_seconds=timeout,
                request_attempts=attempts,
            )
        return self._fetcher

    def _is_quiet_hours(self) -> bool:
        if not bool(self.config.get("quiet_hours_enabled", False)):
            return False
        start_min = _parse_hhmm(str(self.config.get("quiet_hours_start", "23:00") or "23:00"), 23 * 60)
        end_min = _parse_hhmm(str(self.config.get("quiet_hours_end", "07:30") or "07:30"), 7 * 60 + 30)
        if start_min == end_min:
            return False
        dt = datetime.fromtimestamp(self._now(), tz=_UTC8)
        cur_min = dt.hour * 60 + dt.minute
        if start_min < end_min:
            return start_min <= cur_min < end_min
        return cur_min >= start_min or cur_min < end_min

    def _is_sub_due(self, sub: Subscription, global_interval_min: int) -> bool:
        # Subscriptions inheriting the global interval follow the caller/poller schedule directly;
        # only explicit per-subscription intervals throttle poll_once().
        if sub.poll_interval_minutes is None:
            return True
        if not sub.baseline_seeded or not sub.last_checked_at:
            return True
        return (self._now() - float(sub.last_checked_at)) >= max(1, int(sub.poll_interval_minutes)) * 60

    def _load_preconfigured_list(self) -> list[dict[str, Any]]:
        raw = self.config.get("preconfigured_subscriptions", [])
        if isinstance(raw, str):
            raw = raw.strip()
            if not raw:
                return []
            try:
                raw = json.loads(raw)
            except ValueError:
                logger.warning("[%s] preconfigured_subscriptions 不是合法 JSON，已忽略。", PLUGIN_NAME)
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
            if not umo or stype not in SUPPORTED_SOURCE_TYPES:
                continue
            if stype == FTC_RULES_KEY:
                url = FTC_MANUAL_PAGE_URL
            elif stype == FRC_RULES_KEY:
                url = FRC_MANUAL_PAGE_URL
            elif stype == "github_releases":
                try:
                    url = normalize_github_releases_url(url)
                except ValueError as exc:
                    logger.warning("[%s] 预置订阅 GitHub 地址无效，已跳过：%s", PLUGIN_NAME, exc)
                    continue
            elif not url:
                continue
            try:
                selector = validate_css_selector(str(entry.get("css_selector", "") or ""))
                interval = normalize_poll_interval(entry.get("poll_interval_minutes"))
            except ValueError as exc:
                logger.warning("[%s] 预置订阅参数无效，已跳过：%s", PLUGIN_NAME, exc)
                continue
            _, created = await self.store.upsert_subscription(
                umo=umo,
                source_type=stype,
                url=url,
                name=str(entry.get("name", "") or "").strip(),
                css_selector=selector if stype == "webpage" else "",
                summary_enabled=bool(entry.get("summary_enabled", True)),
                enabled=bool(entry.get("enabled", True)),
                preserve_existing=True,
                include_keywords=entry.get("include_keywords"),
                exclude_keywords=entry.get("exclude_keywords"),
                poll_interval_minutes=interval,
            )
            if created:
                count += 1
        return count

    async def initialize(self) -> None:
        """Initialize SQLite store, import preconfigured subscriptions, and start poller."""
        if self._initialized:
            return
        await self.store.initialize()
        imported = await self._seed_preconfigured_subscriptions()
        self._initialized = True
        if imported:
            logger.info("[%s] 已导入 %d 条预置订阅。", PLUGIN_NAME, imported)
        if bool(self.config.get("enabled", True)):
            if self._poll_task is None or self._poll_task.done():
                self._poll_task = asyncio.create_task(self._poll_loop(), name=f"{PLUGIN_NAME}_poller")
                logger.info(
                    "[%s] 后台轮询已启动（间隔 %d 分钟）。",
                    PLUGIN_NAME,
                    _safe_int(self.config.get("poll_interval_minutes", 30), 30, minimum=5, maximum=1440),
                )
        else:
            logger.info("[%s] 后台轮询未启用（enabled=false），仅手动命令与工具可用。", PLUGIN_NAME)

    async def terminate(self) -> None:
        """Cleanly cancel background poller and release HTTP/SQLite resources."""
        task = self._poll_task
        self._poll_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if self._fetcher is not None and self._fetcher is not self._injected_fetcher:
            await self._fetcher.close()
            self._fetcher = None
        await self.store.close()
        self._initialized = False
        logger.info("[%s] 插件资源已清理。", PLUGIN_NAME)

    async def _poll_loop(self) -> None:
        try:
            await asyncio.sleep(INITIAL_POLL_DELAY_SECONDS)
            while True:
                if bool(self.config.get("enabled", True)):
                    try:
                        await self.poll_once()
                    except Exception as exc:  # noqa: BLE001 - keep loop alive
                        logger.exception("[%s] 后台轮询异常：%s", PLUGIN_NAME, exc)
                interval_min = _safe_int(
                    self.config.get("poll_interval_minutes", 30), 30, minimum=5, maximum=1440
                )
                try:
                    subs = await self.store.list_subscriptions(enabled_only=True)
                    custom_intervals = [
                        s.poll_interval_minutes for s in subs
                        if s.poll_interval_minutes and s.source_type not in RULE_SOURCE_KEYS
                    ]
                    if custom_intervals:
                        interval_min = max(5, min(interval_min, min(custom_intervals)))
                except Exception:  # noqa: BLE001
                    pass
                await asyncio.sleep(interval_min * 60)
        except asyncio.CancelledError:
            raise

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

        if sub.source_type == "rss":
            return await fetcher.fetch_rss(
                sub.url,
                source_key=sub.source_key,
                etag=etag,
                last_modified=lm,
                max_excerpt_chars=max_chars,
            )
        if sub.source_type == "json_feed":
            return await fetcher.fetch_json_feed(
                sub.url,
                source_key=sub.source_key,
                etag=etag,
                last_modified=lm,
                max_excerpt_chars=max_chars,
            )
        if sub.source_type == "github_releases":
            return await fetcher.fetch_github_releases(
                sub.url,
                source_key=sub.source_key,
                etag=etag,
                last_modified=lm,
                max_excerpt_chars=max_chars,
            )
        if sub.source_type == "webpage":
            return await fetcher.fetch_webpage(
                sub.url,
                source_key=sub.source_key,
                css_selector=sub.css_selector,
                etag=etag,
                last_modified=lm,
                last_content_hash=last_hash,
                max_excerpt_chars=max_chars,
            )
        raise ValueError(f"Unsupported source_type: {sub.source_type}")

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
        platform_prefix = target_umo.split(":", 1)[0] if ":" in target_umo else ""
        admins = self._get_admin_ids()
        if platform_prefix and admins:
            admin_umo = f"{platform_prefix}:FriendMessage:{admins[0]}"
            with suppress(Exception):
                await self._send_text(admin_umo, msg)

    # ---- FTC/FRC HTML-first Rule Version Updates ----

    def _rule_enabled(self, key: str) -> bool:
        cfg_key = "ftc_rules_enabled" if key == FTC_RULES_KEY else "frc_rules_enabled"
        value = self.config.get(cfg_key, True)
        if isinstance(value, bool):
            return value
        return str(value or "").strip().lower() not in ("0", "false", "off", "no", "")

    def _get_rule_spec(self, key: str) -> RuleSourceSpec:
        """Return official RuleSourceSpec with optional user-configured page_url override."""
        base = RULE_SOURCE_SPECS[key]
        cfg_key = "ftc_rules_page_url" if key == FTC_RULES_KEY else "frc_rules_page_url"
        override = str(self.config.get(cfg_key, "") or "").strip()
        if override.startswith(("http://", "https://")):
            return RuleSourceSpec(base.key, base.label, override, base.language)
        return base

    def _rule_status(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for key in RULE_SOURCE_KEYS:
            spec = self._get_rule_spec(key)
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
                "current_format": current[0].effective_format() if current else "",
                "manual_url": current[0].manual_url if current else "",
                "tu_pdf_url": current[0].tu_pdf_url if current else "",
                "current_updated_at": current[0].fetched_at if current else 0,
                "previous_version": previous[0].version if previous else "",
                "pending_version": pending[0].version if pending else "",
                "pending_from_version": pending[0].from_version if pending else "",
                "pending_counts": pending[0].counts if pending else {},
                "history_count": len(self._rule_store.list_history_versions(spec.key)),
                "tu_archive_count": len(self._rule_store.list_tu_archives(spec.key)),
                "diff_count": len(self._rule_store.list_diffs(spec.key)),
                "seasons": self._rule_store.list_seasons(spec.key),
                "last_checked_at": state.get("last_checked_at"),
                "last_error": state.get("last_error", ""),
            })
        return rows

    async def _probe_frc_prefer_html(self, html_url: str, pdf_url: str) -> bool:
        """Return True when FRC HTML exists and is at least as fresh as the official PDF."""
        if not html_url:
            return False
        fetcher = self._get_fetcher()
        try:
            html_head = await fetcher._request_head(html_url)
        except SSRFBlockedError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] FRC HTML HEAD 探测失败，回退 PDF (%s: %s)", PLUGIN_NAME, type(exc).__name__, exc)
            return False
        if html_head.status_code != 200:
            logger.info("[%s] FRC HTML 不可用（status=%s），回退 PDF。", PLUGIN_NAME, html_head.status_code)
            return False

        html_dt = parse_http_datetime(html_head.headers.get("last-modified", ""))
        if pdf_url:
            try:
                pdf_head = await fetcher._request_head(pdf_url)
                if pdf_head.status_code == 200:
                    pdf_dt = parse_http_datetime(pdf_head.headers.get("last-modified", ""))
                    if pdf_dt is not None and (html_dt is None or html_dt < pdf_dt):
                        logger.info(
                            "[%s] FRC HTML 更新时间（%s）早于 PDF（%s），自动回退 PDF。",
                            PLUGIN_NAME,
                            html_head.headers.get("last-modified", "未知"),
                            pdf_head.headers.get("last-modified", "未知"),
                        )
                        return False
            except SSRFBlockedError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.debug("[%s] FRC PDF HEAD 探测异常，继续尝试 HTML：%s", PLUGIN_NAME, exc)
        return True

    async def _download_and_parse_rule(
        self,
        spec: RuleSourceSpec,
        target_url: str,
        *,
        expected_format: str,
        hint: str,
        tu_pdf_url: str,
        current_meta: RuleVersionMeta | None,
        use_conditional: bool,
    ) -> dict[str, Any]:
        fetcher = self._get_fetcher()
        same_target = (
            use_conditional
            and current_meta is not None
            and current_meta.manual_url == target_url
            and current_meta.effective_format() == expected_format
        )
        etag = current_meta.etag if (same_target and current_meta is not None) else ""
        lm = current_meta.last_modified if (same_target and current_meta is not None) else ""
        resp = await fetcher._request_get(target_url, etag=etag, last_modified=lm, max_bytes=12 * 1024 * 1024)
        if resp.status_code == 304:
            return {
                "not_modified": True,
                "status_code": 304,
                "manual_url": target_url,
                "tu_pdf_url": tu_pdf_url,
                "etag": resp.headers.get("etag", etag),
                "last_modified": resp.headers.get("last-modified", lm),
            }
        resp.raise_for_status()
        raw = resp.content
        final_url = str(resp.url) or target_url
        ct = resp.headers.get("content-type", "")
        source_format = detect_source_format(raw, content_type=ct, url=final_url)
        sha = hashlib.sha256(raw).hexdigest()
        if (
            use_conditional
            and current_meta is not None
            and current_meta.sha256 == sha
            and current_meta.manual_url == final_url
            and current_meta.effective_format() == source_format
        ):
            return {
                "not_modified": True,
                "status_code": resp.status_code,
                "manual_url": final_url,
                "tu_pdf_url": tu_pdf_url,
                "etag": resp.headers.get("etag", ""),
                "last_modified": resp.headers.get("last-modified", ""),
            }
        text = await asyncio.to_thread(extract_document_text, raw, content_type=ct)
        normalized = normalize_rule_text(text)
        if len(normalized.strip()) < 10:
            raise ValueError(f"解析到的规则文本为空（format={source_format}）")
        version = extract_version(text, final_url=final_url, hint=hint, raw_sha=sha)
        first_lines = [line.lstrip("# ").strip() for line in normalized.splitlines()[:6] if line.strip()]
        title = first_lines[0][:160] if first_lines else spec.label
        meta = RuleVersionMeta(
            source_key=spec.key,
            version=version,
            manual_url=final_url,
            etag=resp.headers.get("etag", ""),
            last_modified=resp.headers.get("last-modified", ""),
            sha256=sha,
            normalized_sha256=hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
            fetched_at=self._now(),
            source_page_url=spec.page_url,
            title=title,
            source_format=source_format,
            tu_pdf_url=tu_pdf_url,
            season=extract_season_id(spec.key, final_url, title=title, text=text[:2000]),
        )
        return {
            "not_modified": False,
            "status_code": resp.status_code,
            "raw": raw,
            "normalized": normalized,
            "meta": meta,
        }

    async def _discover_rule_manual(self, spec: RuleSourceSpec) -> ManualDiscovery:
        """Single source of truth for fetching a rule landing page and parsing ManualDiscovery."""
        fetcher = self._get_fetcher()
        page_resp = await fetcher._request_get(spec.page_url, max_bytes=4 * 1024 * 1024)
        page_resp.raise_for_status()
        return await asyncio.to_thread(discover_manual_details, spec, page_resp.text)

    async def _fetch_rule_candidate(
        self,
        spec: RuleSourceSpec,
        current_meta: RuleVersionMeta | None,
        *,
        use_conditional: bool,
    ) -> dict[str, Any]:
        discovery = await self._discover_rule_manual(spec)

        if spec.key == FTC_RULES_KEY:
            target_url = discovery.html_url or discovery.pdf_url
            return await self._download_and_parse_rule(
                spec,
                target_url,
                expected_format="html" if target_url == discovery.html_url else "pdf",
                hint=discovery.version_hint,
                tu_pdf_url=discovery.tu_pdf_url,
                current_meta=current_meta,
                use_conditional=use_conditional,
            )

        # FRC: prefer HTML when present and >= PDF Last-Modified; automatically fall back to PDF.
        if discovery.html_url and await self._probe_frc_prefer_html(discovery.html_url, discovery.pdf_url):
            try:
                return await self._download_and_parse_rule(
                    spec,
                    discovery.html_url,
                    expected_format="html",
                    hint=discovery.version_hint,
                    tu_pdf_url=discovery.tu_pdf_url,
                    current_meta=current_meta,
                    use_conditional=use_conditional,
                )
            except SSRFBlockedError:
                raise
            except Exception as exc:  # noqa: BLE001 - intentional fallback to official PDF
                logger.warning("[%s] FRC HTML 拉取/解析失败，自动回退 PDF (%s: %s)", PLUGIN_NAME, type(exc).__name__, exc)

        return await self._download_and_parse_rule(
            spec,
            discovery.pdf_url,
            expected_format="pdf",
            hint=discovery.version_hint,
            tu_pdf_url=discovery.tu_pdf_url,
            current_meta=current_meta,
            use_conditional=use_conditional,
        )

    async def _resolve_rule_provider_id(self, umo: str = "") -> str:
        """Follow the core-selected chat model for this target; fixed config is fallback."""
        mode = str(self.config.get("summary_model_mode", "auto") or "auto").strip().lower()
        if mode != "fixed":
            ctx_any: Any = self.context
            getter: Callable[..., Awaitable[Any]] | None = getattr(ctx_any, "get_current_chat_provider_id", None)
            if getter is not None and callable(getter):
                try:
                    pid = await getter(umo or None)
                    if pid:
                        return str(pid)
                except TypeError:
                    try:
                        pid = await getter(umo)
                        if pid:
                            return str(pid)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("[%s] 无法按目标解析当前对话模型：%s", PLUGIN_NAME, exc)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[%s] 无法按目标解析当前对话模型：%s", PLUGIN_NAME, exc)
            using: Callable[..., Awaitable[Any]] | None = getattr(ctx_any, "get_using_provider_async", None)
            if using is not None and callable(using):
                try:
                    prov: Any = await using(umo or None)
                    meta_obj = prov.meta() if callable(getattr(prov, "meta", None)) else None
                    pid = getattr(meta_obj, "id", "") if meta_obj is not None else ""
                    if pid:
                        return str(pid)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[%s] 无法解析默认 chat provider：%s", PLUGIN_NAME, exc)
        return str(self.config.get("summary_provider_id", "") or "").strip()

    async def _send_rule_bundle(
        self,
        sub: Subscription,
        spec: RuleSourceSpec,
        pending_meta: RuleVersionMeta,
        summary_text: str,
        used_ai: bool,
    ) -> bool:
        fmt = pending_meta.effective_format()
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
                tu_pdf_url=pending_meta.tu_pdf_url,
                source_format=fmt,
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
            tu_pdf_url=pending_meta.tu_pdf_url,
            source_format=fmt,
            used_ai=used_ai,
        )
        return await self._send_text(sub.umo, text)

    async def _ensure_tu_archive_text(
        self,
        spec: RuleSourceSpec,
        version: str,
        tu_pdf_url: str,
        *,
        allow_fetch: bool = True,
        save: bool = True,
    ) -> str:
        """Return official Team Update text from local archive, fetching the single TU PDF if needed."""
        label = normalize_tu_label(version) if re.search(r"\d+", str(version or "")) else ""
        if label:
            cached = self._rule_store.get_tu_archive(spec.key, label)
            if cached and str(cached.get("markdown") or "").strip():
                return str(cached["markdown"]).strip()
        if not allow_fetch or not label or not tu_pdf_url or not tu_pdf_url.startswith(("http://", "https://")):
            return ""
        try:
            fetcher = self._get_fetcher()
            if not hasattr(fetcher, "_request_get"):
                return ""
            resp = await fetcher._request_get(tu_pdf_url, max_bytes=8 * 1024 * 1024)
            raw = resp.content
            if not raw.startswith(b"%PDF-"):
                return ""
            text = await asyncio.to_thread(extract_pdf_text, raw)
            normalized = normalize_rule_text(text)
            if len(normalized.strip()) < 10:
                return ""
            if save:
                self._rule_store.save_tu_archive(
                    spec.key,
                    label,
                    pdf_url=str(resp.url) or tu_pdf_url,
                    markdown=normalized,
                    from_combined=False,
                )
            return normalized
        except SSRFBlockedError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("[%s] 拉取当期 TU PDF 失败，回退手册差异 (%s %s: %s)", PLUGIN_NAME, spec.key, label, exc)
            return ""

    async def _deliver_rule_pending(
        self,
        spec: RuleSourceSpec,
        store: RuleVersionStore,
        stats: dict[str, Any],
        *,
        force_fetch: bool = False,
    ) -> bool:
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
        if not force_fetch and self._is_quiet_hours() and not bool(self.config.get("quiet_hours_bypass_rules", True)):
            stats["rule_deferred"] = stats.get("rule_deferred", 0) + len(targets)
            logger.info("[%s] 免打扰时段暂缓推送规则更新：%s %s", PLUGIN_NAME, spec.label, pending_meta.version)
            return False
        try:
            diff = json.loads(Path(pending_meta.diff_json).read_text(encoding="utf-8")) if pending_meta.diff_json else {"counts": pending_meta.counts, "changes": []}
            if not isinstance(diff, dict):
                diff = {"counts": pending_meta.counts, "changes": []}
        except (OSError, ValueError):
            diff = {"counts": pending_meta.counts, "changes": []}
        tu_text = await self._ensure_tu_archive_text(spec, pending_meta.version, pending_meta.tu_pdf_url)
        item_id = f"rule:{spec.key}:{pending_meta.from_version}->{pending_meta.version}"
        max_failures = _safe_int(self.config.get("max_failures_before_trip", 5), 5, minimum=1, maximum=20)
        all_complete = True
        for sub in targets:
            if await self.store.is_delivered_to_sub(sub.id, item_id):
                continue
            can_send, reason = await self.store.can_deliver(sub.umo, now=self._now())
            if not can_send:
                stats["rule_deferred"] = stats.get("rule_deferred", 0) + 1
                logger.debug("[%s] 规则更新跳过投递 %s（%s）", PLUGIN_NAME, _mask_target(sub.umo), reason)
                all_complete = False
                continue
            provider_id = await self._resolve_rule_provider_id(sub.umo) if (bool(self.config.get("enable_llm_summary", True)) and sub.summary_enabled) else ""
            try:
                summary_text, used_ai = await summarize_rule_diff(
                    self.context, diff,
                    source_label=spec.label,
                    old_version=pending_meta.from_version or "?",
                    new_version=pending_meta.version,
                    provider_id=provider_id,
                    tu_text=tu_text,
                )
                sent = await self._send_rule_bundle(sub, spec, pending_meta, summary_text, used_ai)
                if not sent:
                    raise RuntimeError("send returned False")
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                outcome = await self.store.record_delivery_failure(sub.umo, err_msg, max_failures=max_failures, now=self._now())
                stats["failed_sends"] += 1
                stats["errors"].append(f"send:{_mask_target(sub.umo)}: {err_msg}")
                await self.store.update_sub_checked(sub.id, err_msg, now=self._now())
                if outcome.should_send_warning:
                    await self._notify_admin_breaker(sub.umo, outcome.consecutive_failures, err_msg)
                all_complete = False
                continue
            await self.store.record_delivery_success(sub.umo, now=self._now())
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
        for key in RULE_SOURCE_KEYS:
            spec = self._get_rule_spec(key)
            if source_key and source_key != spec.key:
                continue
            if not self._rule_enabled(spec.key):
                continue
            stats["rule_sources_checked"] += 1
            store = self._rule_store
            pending = store.get_pending(spec.key)
            if pending is not None:
                if await self._deliver_rule_pending(spec, store, stats, force_fetch=force_fetch):
                    store.promote_pending(spec.key)
                else:
                    store.save_state(spec.key, last_checked_at=self._now(), last_error="规则更新通知尚未投递完成")
                    continue
            current = store.get_current(spec.key)
            current_meta = current[0] if current is not None else None
            try:
                candidate = await self._fetch_rule_candidate(spec, current_meta, use_conditional=not force_fetch)
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                stats["errors"].append(f"rule:{spec.key}: {err_msg}")
                logger.warning("[%s] %s 规则抓取失败：%s", PLUGIN_NAME, spec.label, err_msg)
                store.save_state(spec.key, last_checked_at=self._now(), last_error=err_msg[:500])
                continue
            if candidate.get("not_modified"):
                cand_tu = str(candidate.get("tu_pdf_url") or "").strip()
                if current_meta is not None and cand_tu and not current_meta.tu_pdf_url:
                    store.update_current_meta(spec.key, replace(current_meta, tu_pdf_url=cand_tu))
                store.save_state(spec.key, last_checked_at=self._now(), last_status=candidate.get("status_code"), last_error="")
                continue
            meta: RuleVersionMeta = candidate["meta"]
            raw: bytes = candidate["raw"]
            normalized: str = candidate["normalized"]
            if current is None:
                store.save_current(spec.key, raw, normalized, meta, keep_previous=False)
                store.save_state(spec.key, last_checked_at=self._now(), last_status=candidate.get("status_code"), last_error="")
                stats["rule_baselines"] += 1
                logger.info("[%s] 已静默建立 %s 规则基线：%s (%s)", PLUGIN_NAME, spec.label, meta.version, meta.effective_format())
                continue
            old_meta, old_normalized = current
            rolled, roll_reason = is_season_rollover(old_meta, meta)
            if rolled:
                old_season_label = (
                    old_meta.season
                    or extract_season_id(spec.key, old_meta.manual_url, title=old_meta.title)
                    or old_meta.version
                )
                archived_dir = store.archive_season(spec.key, old_season_label)
                store.save_current(spec.key, raw, normalized, meta, keep_previous=False)
                store.save_state(spec.key, last_checked_at=self._now(), last_status=candidate.get("status_code"), last_error="")
                stats["rule_baselines"] += 1
                logger.info(
                    "[%s] 检测到 %s 跨赛季切换（%s），已将旧赛季归档至 seasons/%s 并静默重建新赛季基线（%s）。",
                    PLUGIN_NAME, spec.label, roll_reason, archived_dir.name, meta.version,
                )
                continue
            if old_meta.effective_format() != meta.effective_format():
                # Format switched (e.g. legacy PDF -> HTML, or FRC HTML <-> PDF fallback):
                # silently rebuild baseline to prevent format-noise false diffs.
                store.save_current(spec.key, raw, normalized, meta, keep_previous=False)
                store.save_state(spec.key, last_checked_at=self._now(), last_status=candidate.get("status_code"), last_error="")
                stats["rule_baselines"] += 1
                logger.info(
                    "[%s] %s 手册格式由 %s 切换为 %s，已静默重建基线（%s），不产生跨格式假差异。",
                    PLUGIN_NAME, spec.label, old_meta.effective_format(), meta.effective_format(), meta.version,
                )
                continue
            if meta.version == old_meta.version and meta.sha256 == old_meta.sha256:
                store.save_state(spec.key, last_checked_at=self._now(), last_status=candidate.get("status_code"), last_error="")
                continue
            try:
                diff = await asyncio.to_thread(compute_rule_diff, old_normalized, normalized)
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                stats["errors"].append(f"rule:{spec.key}: {err_msg}")
                logger.warning("[%s] %s 规则差异计算失败，保留旧基线：%s", PLUGIN_NAME, spec.label, err_msg)
                store.save_state(spec.key, last_checked_at=self._now(), last_status=candidate.get("status_code"), last_error=err_msg[:500])
                continue
            if not diff.get("has_changes"):
                store.save_current(spec.key, raw, normalized, meta, keep_previous=True)
                store.save_state(spec.key, last_checked_at=self._now(), last_status=candidate.get("status_code"), last_error="")
                logger.info("[%s] %s %s→%s 无规则文本差异，已静默更新本地版本。", PLUGIN_NAME, spec.label, old_meta.version, meta.version)
                continue
            report = render_diff_markdown(
                diff,
                source_label=spec.label,
                old_version=old_meta.version,
                new_version=meta.version,
                manual_url=meta.manual_url,
                tu_pdf_url=meta.tu_pdf_url,
            )
            diff_paths = store.save_diff(spec.key, old_meta.version, meta.version, diff, report)
            stats["rule_updates_detected"] += 1
            targets = [
                s for s in await self.store.list_subscriptions(enabled_only=True)
                if s.source_type == spec.key or s.source_key == spec.key
            ]
            if not targets:
                store.save_current(spec.key, raw, normalized, meta, keep_previous=True)
                store.save_state(spec.key, last_checked_at=self._now(), last_status=candidate.get("status_code"), last_error="")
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
            store.save_state(spec.key, last_checked_at=self._now(), last_status=candidate.get("status_code"), last_error="")
            if await self._deliver_rule_pending(spec, store, stats, force_fetch=force_fetch):
                store.promote_pending(spec.key)
            logger.info("[%s] %s 新版本 %s→%s 检测到 %d 条规则差异。", PLUGIN_NAME, spec.label, old_meta.version, meta.version, int(diff.get("total") or 0))

    # ---- Historical TU PDF Backfill & On-Demand AI Analysis ----

    async def backfill_rule_history(
        self,
        source_key: str | None = None,
        *,
        with_ai: bool = False,
        umo: str = "",
    ) -> dict[str, Any]:
        """Manually backfill historical Team Update PDFs into local ``tu_archive`` without pushing to chats."""
        async with self._backfill_lock:
            if not self._initialized:
                await self.store.initialize()
                self._initialized = True
            fetcher = self._get_fetcher()
            keys = [source_key] if source_key in RULE_SOURCE_KEYS else list(RULE_SOURCE_KEYS)
            summary: dict[str, Any] = {
                "ok": True,
                "sources": {},
                "archived": 0,
                "skipped": 0,
                "analyzed": 0,
                "failed": 0,
                "errors": [],
            }
            for key in keys:
                spec = self._get_rule_spec(key)
                src_res: dict[str, Any] = {
                    "archived": 0, "skipped": 0, "analyzed": 0, "failed": 0, "used_combined": False, "errors": [],
                }
                try:
                    discovery = await self._discover_rule_manual(spec)
                except Exception as exc:  # noqa: BLE001
                    err = f"{spec.key}: {type(exc).__name__}: {exc}"
                    src_res["errors"].append(err)
                    src_res["failed"] += 1
                    summary["failed"] += 1
                    summary["errors"].append(err)
                    summary["sources"][key] = src_res
                    continue

                missing_tus: list[tuple[str, str]] = []
                provider_id = (await self._resolve_rule_provider_id(umo)) if (with_ai and bool(self.config.get("enable_llm_summary", True))) else ""

                for tu_label, tu_url in discovery.tu_links:
                    if self._rule_store.has_tu_archive(key, tu_label):
                        if with_ai:
                            existing = self._rule_store.get_tu_archive(key, tu_label)
                            if existing and not existing.get("ai_summary"):
                                text_sum, used_ai = await summarize_tu_archive_entry(
                                    self.context,
                                    source_label=spec.label,
                                    tu_version=tu_label,
                                    markdown_text=str(existing.get("markdown") or ""),
                                    provider_id=provider_id,
                                )
                                self._rule_store.update_tu_archive_summary(key, tu_label, text_sum, used_ai=used_ai)
                                src_res["analyzed"] += 1
                                summary["analyzed"] += 1
                        src_res["skipped"] += 1
                        summary["skipped"] += 1
                        continue
                    try:
                        resp = await fetcher._request_get(tu_url, max_bytes=8 * 1024 * 1024)
                        raw = resp.content
                        if not raw.startswith(b"%PDF-"):
                            raise ValueError("响应不是有效的 PDF 文件")
                        pdf_text = await asyncio.to_thread(extract_pdf_text, raw)
                        normalized = normalize_rule_text(pdf_text)
                        ai_text, used_ai = "", False
                        if with_ai:
                            ai_text, used_ai = await summarize_tu_archive_entry(
                                self.context,
                                source_label=spec.label,
                                tu_version=tu_label,
                                markdown_text=normalized,
                                provider_id=provider_id,
                            )
                            src_res["analyzed"] += 1
                            summary["analyzed"] += 1
                        self._rule_store.save_tu_archive(
                            key,
                            tu_label,
                            pdf_url=str(resp.url) or tu_url,
                            markdown=normalized,
                            ai_summary=ai_text,
                            used_ai=used_ai,
                            from_combined=False,
                        )
                        src_res["archived"] += 1
                        summary["archived"] += 1
                    except SSRFBlockedError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("[%s] 往期 %s %s 拉取失败，记入 Combined 兜底：%s", PLUGIN_NAME, key, tu_label, exc)
                        missing_tus.append((tu_label, tu_url))

                # Combined PDF fallback for missing individual TU PDFs (especially FRC).
                if (missing_tus or not discovery.tu_links) and discovery.combined_tu_url:
                    try:
                        c_resp = await fetcher._request_get(discovery.combined_tu_url, max_bytes=12 * 1024 * 1024)
                        c_raw = c_resp.content
                        if not c_raw.startswith(b"%PDF-"):
                            raise ValueError("Combined 响应不是有效的 PDF")
                        c_text = await asyncio.to_thread(extract_pdf_text, c_raw)
                        sections = await asyncio.to_thread(split_combined_tu_text, c_text)
                        target_labels = [lbl for lbl, _ in missing_tus] if missing_tus else sorted(sections.keys())
                        for tu_label in target_labels:
                            if self._rule_store.has_tu_archive(key, tu_label):
                                continue
                            body = sections.get(tu_label, "")
                            if not body:
                                src_res["failed"] += 1
                                summary["failed"] += 1
                                continue
                            ai_text, used_ai = "", False
                            if with_ai:
                                ai_text, used_ai = await summarize_tu_archive_entry(
                                    self.context,
                                    source_label=spec.label,
                                    tu_version=tu_label,
                                    markdown_text=body,
                                    provider_id=provider_id,
                                )
                                src_res["analyzed"] += 1
                                summary["analyzed"] += 1
                            self._rule_store.save_tu_archive(
                                key,
                                tu_label,
                                pdf_url=discovery.combined_tu_url,
                                markdown=body,
                                ai_summary=ai_text,
                                used_ai=used_ai,
                                from_combined=True,
                            )
                            src_res["archived"] += 1
                            summary["archived"] += 1
                            src_res["used_combined"] = True
                    except SSRFBlockedError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        err = f"{key}:combined: {type(exc).__name__}: {exc}"
                        src_res["errors"].append(err)
                        src_res["failed"] += len(missing_tus) or 1
                        summary["failed"] += len(missing_tus) or 1
                        summary["errors"].append(err)
                elif missing_tus:
                    src_res["failed"] += len(missing_tus)
                    summary["failed"] += len(missing_tus)

                summary["sources"][key] = src_res
            return summary

    async def analyze_tu_archive(self, source_key: str, tu_version: str, *, umo: str = "") -> dict[str, Any]:
        """Generate (or return cached) AI Chinese summary for one archived TU entry."""
        spec = self._get_rule_spec(source_key)
        label = normalize_tu_label(tu_version)
        entry = self._rule_store.get_tu_archive(source_key, label)
        if entry is None:
            raise KeyError(f"未找到已归档的 {source_key} {label}")
        provider_id = (await self._resolve_rule_provider_id(umo)) if bool(self.config.get("enable_llm_summary", True)) else ""
        text_sum, used_ai = await summarize_tu_archive_entry(
            self.context,
            source_label=spec.label,
            tu_version=label,
            markdown_text=str(entry.get("markdown") or ""),
            provider_id=provider_id,
        )
        updated = self._rule_store.update_tu_archive_summary(source_key, label, text_sum, used_ai=used_ai)
        return updated or {**entry, "ai_summary": text_sum, "used_ai": used_ai}

    # ---- Item Serialization & Delivery ----

    @staticmethod
    def _serialize_item(it: FeedItem) -> dict[str, Any]:
        return {
            "source_key": it.source_key, "item_id": it.item_id, "title": it.title,
            "url": it.url, "version": it.version, "published_at": it.published_at,
            "content_hash": it.content_hash, "excerpt": it.excerpt,
            "category": it.category, "image_url": it.image_url,
        }

    @classmethod
    def _serialize_items(cls, items: list[FeedItem]) -> list[dict[str, Any]]:
        return [cls._serialize_item(it) for it in items]

    @staticmethod
    def _deserialize_item(row: dict[str, Any]) -> FeedItem | None:
        if not isinstance(row, dict) or not row.get("item_id"):
            return None
        return FeedItem(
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

    @classmethod
    def _deserialize_items(cls, rows: list[dict[str, Any]]) -> list[FeedItem]:
        items: list[FeedItem] = []
        for row in rows:
            item = cls._deserialize_item(row)
            if item is not None:
                items.append(item)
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
        except Exception as exc:  # noqa: BLE001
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
        if lark_api is None or getattr(lark_api, "im", None) is None:
            return None
        return lark_api, message_type, session_id

    async def _upload_lark_cover(self, lark_api: Any, image_url: str) -> str:
        if is_low_quality_cover_url(image_url):
            return ""
        try:
            from lark_oapi.api.im.v1 import CreateImageRequest, CreateImageRequestBody
        except ImportError:
            return ""
        data = await self._get_fetcher().fetch_image_bytes(image_url)
        dims = probe_image_dimensions(data)
        if dims is None or dims[0] < MIN_COVER_WIDTH or dims[1] < MIN_COVER_HEIGHT:
            logger.debug(
                "[%s] 跳过低分辨率/非栅格封面图 (%s, dims=%s)",
                PLUGIN_NAME,
                image_url,
                dims,
            )
            return ""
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
            from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody
        except ImportError:
            logger.warning("[%s] lark_oapi 不可用，无法发送飞书卡片。", PLUGIN_NAME)
            return False
        try:
            # Send Card JSON 2.0 directly via im/v1/messages (msg_type="interactive")
            # so no extra cardkit:card:write tenant scope is required.
            content = json.dumps(card, ensure_ascii=False)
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
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] 飞书卡片投递异常，将回退纯文本 (%s: %s)", PLUGIN_NAME, type(exc).__name__, exc)
            return False

    async def _send_update_bundle(
        self,
        sub: Subscription,
        rows: list[tuple[FeedItem, SummaryResult]],
        remaining: int,
        *,
        force_digest: bool = False,
        title_suffix: str = "更新摘要",
    ) -> bool:
        source_name = sub.name or sub.source_key
        lark_info = self._lark_target(sub.umo)
        if lark_info is not None:
            cover_key = ""
            first_img = next(
                (it.image_url for it, _ in rows if it.image_url and not is_low_quality_cover_url(it.image_url)),
                "",
            )
            if first_img:
                try:
                    cover_key = await self._upload_lark_cover(lark_info[0], first_img)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[%s] 封面图抓取/上传失败，跳过封面: %s", PLUGIN_NAME, exc)
            if len(rows) == 1 and not force_digest:
                card = build_item_card(
                    rows[0][0], rows[0][1], source_name=source_name,
                    cover_image_key=cover_key, remaining=remaining,
                )
            else:
                card = build_digest_card(
                    rows, source_name=source_name, remaining=remaining,
                    cover_image_key=cover_key, title_suffix=title_suffix,
                )
            if await self._send_lark_card(lark_info, sub.umo, card):
                return True
        text = build_items_text(rows, source_name=source_name, remaining=remaining)
        return await self._send_text(sub.umo, text)

    async def _summarize_feed_item(
        self,
        sub: Subscription,
        item: FeedItem,
        *,
        enable_llm: bool,
        provider_id: str = "",
        max_source_chars: int = 5000,
        allow_cache_read: bool = True,
        save_cache_if_exists: bool = False,
    ) -> SummaryResult:
        """Single owner for non-rule AI summarization with seen_items cache reuse."""
        source_name = sub.name or sub.source_key
        if enable_llm and allow_cache_read:
            existing = await self.store.get_seen_item(item.source_key, item.item_id)
            if existing is not None and existing["ai_summary"] and existing["ai_summary_used_ai"]:
                return build_cached_summary_result(
                    item, existing["ai_summary"], source_name=source_name, used_llm=True,
                )
        resolved_pid = provider_id.strip()
        if enable_llm and not resolved_pid:
            resolved_pid = (await self._resolve_rule_provider_id(sub.umo)) or str(
                self.config.get("summary_provider_id", "") or ""
            ).strip()
        summary = await summarize_item_structured(
            self.context,
            item,
            source_name=source_name,
            enable_llm=enable_llm,
            provider_id=resolved_pid,
            max_source_chars=max_source_chars,
        )
        if save_cache_if_exists and summary.used_llm and summary.bullets:
            await self.store.save_item_ai_summary(
                item.source_key, item.item_id, summary.bullets, used_ai=True,
            )
        return summary

    async def _flush_quiet_queue(
        self,
        stats: dict[str, Any],
        *,
        umo: str | None = None,
        source_key: str | None = None,
        global_llm: bool,
        provider_id: str,
        max_source_chars: int,
        max_failures: int,
        max_per_poll: int,
    ) -> None:
        queued = await self.store.list_quiet_queue()
        if not queued:
            return
        by_sub: dict[int, list[QuietQueueRow]] = {}
        for row in queued:
            by_sub.setdefault(row["sub_id"], []).append(row)

        for sub_id, q_rows in by_sub.items():
            sub = await self.store.get_subscription(sub_id)
            if sub is None or not sub.enabled:
                continue
            if umo and sub.umo != umo:
                continue
            if source_key and sub.source_key != source_key:
                continue
            can_send, reason = await self.store.can_deliver(sub.umo, now=self._now())
            if not can_send:
                stats["skipped_breaker"] += 1
                logger.debug("[%s] 免打扰补发跳过 %s：%s", PLUGIN_NAME, _mask_target(sub.umo), reason)
                continue

            items = [it for it in (self._deserialize_item(r["payload"]) for r in q_rows) if it is not None]
            if not items:
                await self.store.delete_quiet_items(sub_id, [r["item_id"] for r in q_rows])
                continue
            to_send = items[:max_per_poll]
            overflow = items[max_per_poll:]
            sub_provider_id = (
                ((await self._resolve_rule_provider_id(sub.umo)) or provider_id)
                if (global_llm and sub.summary_enabled)
                else ""
            )
            rows: list[tuple[FeedItem, SummaryResult]] = []
            try:
                for item in to_send:
                    summary = await self._summarize_feed_item(
                        sub,
                        item,
                        enable_llm=global_llm and sub.summary_enabled,
                        provider_id=sub_provider_id,
                        max_source_chars=max_source_chars,
                    )
                    rows.append((item, summary))
                sent = await self._send_update_bundle(
                    sub, rows, len(overflow), force_digest=True, title_suffix="免打扰时段汇总",
                )
                if not sent:
                    raise RuntimeError("send returned False")
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                outcome = await self.store.record_delivery_failure(sub.umo, err_msg, max_failures=max_failures, now=self._now())
                stats["failed_sends"] += 1
                stats["errors"].append(f"quiet_flush:{_mask_target(sub.umo)}: {err_msg}")
                if outcome.should_send_warning:
                    await self._notify_admin_breaker(sub.umo, outcome.consecutive_failures, err_msg)
                continue

            await self.store.record_delivery_success(sub.umo, now=self._now())
            sent_ids: list[str] = []
            for item, summary in rows:
                if summary.bullets:
                    await self.store.save_item_ai_summary(
                        item.source_key,
                        item.item_id,
                        summary.bullets,
                        used_ai=summary.used_llm,
                    )
                await self.store.mark_delivered(sub.id, item.item_id)
                sent_ids.append(item.item_id)
                stats["sent_items"] += 1
                stats["quiet_flushed"] += 1
            await self.store.delete_quiet_items(sub.id, sent_ids)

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

            all_subs = await self.store.list_subscriptions(umo=umo, enabled_only=True)
            if source_key:
                all_subs = [s for s in all_subs if s.source_key == source_key]

            seed_first = (
                bool(self.config.get("seed_on_first_run", True))
                if seed_only_override is None
                else bool(seed_only_override)
            )
            global_interval = _safe_int(self.config.get("poll_interval_minutes", 30), 30, minimum=5, maximum=1440)
            max_failures = _safe_int(self.config.get("max_failures_before_trip", 5), 5, minimum=1, maximum=20)
            max_per_poll = _safe_int(self.config.get("max_items_per_poll_per_sub", 5), 5, minimum=1, maximum=20)
            global_llm = bool(self.config.get("enable_llm_summary", True))
            provider_id = str(self.config.get("summary_provider_id", "") or "").strip()
            max_source_chars = _safe_int(
                self.config.get("summary_max_source_chars", 5000), 5000, minimum=500, maximum=20000
            )
            in_quiet = (not force_fetch) and self._is_quiet_hours()

            stats: dict[str, Any] = {
                "checked_subs": 0,
                "fetched_sources": 0,
                "seeded_items": 0,
                "sent_items": 0,
                "deferred_items": 0,
                "filtered_items": 0,
                "quiet_queued": 0,
                "quiet_flushed": 0,
                "skipped_interval": 0,
                "skipped_deprecated": 0,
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

            if not in_quiet:
                await self._flush_quiet_queue(
                    stats,
                    umo=umo,
                    source_key=source_key,
                    global_llm=global_llm,
                    provider_id=provider_id,
                    max_source_chars=max_source_chars,
                    max_failures=max_failures,
                    max_per_poll=max_per_poll,
                )

            # Separate normal feed subscriptions; safely skip deprecated legacy rows (e.g. ftc_gm).
            subs: list[Subscription] = []
            for s in all_subs:
                if s.source_type in RULE_SOURCE_KEYS:
                    continue
                if s.source_type not in SUPPORTED_SOURCE_TYPES:
                    stats["skipped_deprecated"] += 1
                    logger.warning(
                        "[%s] 跳过已移除/不支持的订阅 #%d（source_type=%s，%s）；请在控制台迁移或删除。",
                        PLUGIN_NAME, s.id, s.source_type, s.source_key,
                    )
                    continue
                if not force_fetch and not self._is_sub_due(s, global_interval):
                    stats["skipped_interval"] += 1
                    continue
                subs.append(s)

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
                    state.last_checked_at = self._now()
                    state.last_error = err_msg
                    await self.store.save_source_state(state)
                    for sub in group_subs:
                        await self.store.update_sub_checked(sub.id, err_msg, now=self._now())
                    continue

                group_complete = True
                if result.not_modified:
                    snapshot = await self.store.get_source_snapshot(skey)
                    if not snapshot:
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

                    pending: list[FeedItem] = []
                    for item in items:
                        if await self.store.is_delivered_to_sub(sub.id, item.item_id):
                            continue
                        if await self.store.is_quiet_queued(sub.id, item.item_id):
                            continue
                        if not _matches_keywords(item, sub.include_keywords, sub.exclude_keywords):
                            await self.store.record_seen_item(
                                source_key=item.source_key, item_id=item.item_id,
                                title=item.title, url=item.url, version=item.version,
                                published_at=item.published_at, content_hash=item.content_hash,
                                excerpt=item.excerpt,
                            )
                            await self.store.mark_delivered(sub.id, item.item_id)
                            stats["filtered_items"] += 1
                            continue
                        pending.append(item)

                    if not pending:
                        if not sub.baseline_seeded:
                            await self.store.mark_baseline_seeded(sub.id)
                        else:
                            await self.store.update_sub_checked(sub.id, "", now=self._now())
                        continue

                    if in_quiet:
                        for item in pending:
                            await self.store.record_seen_item(
                                source_key=item.source_key, item_id=item.item_id,
                                title=item.title, url=item.url, version=item.version,
                                published_at=item.published_at, content_hash=item.content_hash,
                                excerpt=item.excerpt,
                            )
                            if await self.store.enqueue_quiet_item(sub.id, item.source_key, item.item_id, self._serialize_item(item)):
                                stats["quiet_queued"] += 1
                        await self.store.update_sub_checked(sub.id, "", now=self._now())
                        continue

                    can_send, reason = await self.store.can_deliver(sub.umo, now=self._now())
                    if not can_send:
                        stats["skipped_breaker"] += 1
                        group_complete = False
                        logger.debug("[%s] 跳过投递 %s（%s）：%s", PLUGIN_NAME, _mask_target(sub.umo), sub.source_key, reason)
                        continue

                    to_send = pending[:max_per_poll]
                    overflow = pending[max_per_poll:]
                    sub_provider_id = (
                        ((await self._resolve_rule_provider_id(sub.umo)) or provider_id)
                        if (global_llm and sub.summary_enabled)
                        else ""
                    )
                    rows: list[tuple[FeedItem, SummaryResult]] = []
                    try:
                        for item in to_send:
                            summary = await self._summarize_feed_item(
                                sub,
                                item,
                                enable_llm=global_llm and sub.summary_enabled,
                                provider_id=sub_provider_id,
                                max_source_chars=max_source_chars,
                            )
                            rows.append((item, summary))
                        sent = await self._send_update_bundle(sub, rows, len(overflow))
                        if not sent:
                            raise RuntimeError("send returned False")
                    except Exception as exc:
                        err_msg = f"{type(exc).__name__}: {exc}"
                        outcome = await self.store.record_delivery_failure(
                            sub.umo, err_msg, max_failures=max_failures, now=self._now(),
                        )
                        stats["failed_sends"] += 1
                        stats["errors"].append(f"send:{_mask_target(sub.umo)}: {err_msg}")
                        await self.store.update_sub_checked(sub.id, err_msg, now=self._now())
                        if outcome.should_send_warning:
                            await self._notify_admin_breaker(sub.umo, outcome.consecutive_failures, err_msg)
                        group_complete = False
                        continue

                    await self.store.record_delivery_success(sub.umo, now=self._now())
                    for cur_item, cur_summary in rows:
                        await self.store.record_seen_item(
                            source_key=cur_item.source_key, item_id=cur_item.item_id,
                            title=cur_item.title, url=cur_item.url, version=cur_item.version,
                            published_at=cur_item.published_at, content_hash=cur_item.content_hash,
                            excerpt=cur_item.excerpt,
                            ai_summary=cur_summary.bullets,
                            ai_summary_used_ai=cur_summary.used_llm,
                        )
                        await self.store.mark_delivered(sub.id, cur_item.item_id)
                        stats["sent_items"] += 1

                    if overflow:
                        stats["deferred_items"] += len(overflow)
                        group_complete = False
                        await self.store.update_sub_checked(sub.id, "", now=self._now())
                    elif not sub.baseline_seeded:
                        await self.store.mark_baseline_seeded(sub.id)
                    else:
                        await self.store.update_sub_checked(sub.id, "", now=self._now())

                state = await self.store.get_source_state(skey)
                if group_complete:
                    state.etag = result.etag or state.etag
                    state.last_modified = result.last_modified or state.last_modified
                    if result.content_hash:
                        state.last_content_hash = result.content_hash
                    state.last_error = ""
                state.last_checked_at = self._now()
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
            "include_keywords": list(sub.include_keywords),
            "exclude_keywords": list(sub.exclude_keywords),
            "poll_interval_minutes": sub.poll_interval_minutes,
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
            (f"/{PLUGIN_NAME}/rule_diff", self.api_rule_diff, ["GET"], "规则差异报告"),
            (f"/{PLUGIN_NAME}/rule_timeline", self.api_rule_timeline, ["GET"], "规则版本时间线与规则号搜索"),
            (f"/{PLUGIN_NAME}/rule_backfill", self.api_rule_backfill, ["POST"], "回溯往期 Team Update PDF"),
            (f"/{PLUGIN_NAME}/rule_analyze_tu", self.api_rule_analyze_tu, ["POST"], "按需 AI 分析单期归档 TU"),
            (f"/{PLUGIN_NAME}/rule_season_delete", self.api_rule_season_delete, ["POST"], "删除已归档旧赛季"),
            (f"/{PLUGIN_NAME}/feed_history", self.api_feed_history, ["GET"], "非规则源历史条目与搜索"),
            (f"/{PLUGIN_NAME}/feed_analyze_item", self.api_feed_analyze_item, ["POST"], "按需 AI 分析单条非规则源条目"),
            (f"/{PLUGIN_NAME}/feed_compare", self.api_feed_compare, ["POST"], "多条或区间非规则源 AI 演进对比"),
            (f"/{PLUGIN_NAME}/storage", self.api_storage_overview, ["GET"], "本地存储占用与明细盘点"),
            (f"/{PLUGIN_NAME}/storage/action", self.api_storage_action, ["POST"], "本地存储安全分级清理与维护"),
        ]
        for route, handler, methods, desc in routes:
            try:
                context.register_web_api(route, handler, methods, desc)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[%s] 注册控制台接口 %s 失败：%s", PLUGIN_NAME, route, exc)

    async def _feed_sources_summary(self, subs: list[Subscription]) -> list[dict[str, Any]]:
        """Aggregate non-rule subscriptions (GitHub Releases / RSS / JSON Feed / Webpage) into overview cards."""
        grouped: dict[str, list[Subscription]] = {}
        for sub in subs:
            if sub.source_type in RULE_SOURCE_KEYS or sub.source_type not in SUPPORTED_SOURCE_TYPES:
                continue
            grouped.setdefault(sub.source_key, []).append(sub)

        cards: list[dict[str, Any]] = []
        for skey, group in grouped.items():
            primary = next((s for s in group if s.enabled), group[0])
            snapshot = await self.store.get_source_snapshot(skey)
            seen_rows = await self.store.list_seen_items(skey, limit=200)
            src_state = await self.store.get_source_state(skey)
            ai_cache_count = sum(1 for r in seen_rows if r["ai_summary"])
            latest_raw: dict[str, Any] | None = None
            if snapshot and isinstance(snapshot[0], dict):
                latest_raw = snapshot[0]
            elif seen_rows:
                latest_raw = dict(seen_rows[0])
            latest_item = (
                {
                    "item_id": str(latest_raw.get("item_id") or ""),
                    "title": str(latest_raw.get("title") or ""),
                    "url": str(latest_raw.get("url") or ""),
                    "version": str(latest_raw.get("version") or ""),
                    "published_at": str(latest_raw.get("published_at") or ""),
                }
                if latest_raw is not None
                else None
            )
            checked_candidates = [float(s.last_checked_at) for s in group if s.last_checked_at]
            if src_state.last_checked_at:
                checked_candidates.append(float(src_state.last_checked_at))
            last_checked = max(checked_candidates) if checked_candidates else None
            last_error = src_state.last_error or next((s.last_error for s in group if s.last_error), "")
            cards.append({
                "source_key": skey,
                "source_type": primary.source_type,
                "name": primary.name or skey,
                "url": primary.url,
                "css_selector": primary.css_selector,
                "enabled": any(s.enabled for s in group),
                "sub_count": len(group),
                "enabled_sub_count": sum(1 for s in group if s.enabled),
                "primary_sub_id": primary.id,
                "baseline_seeded": any(s.baseline_seeded for s in group),
                "item_count": len(seen_rows) or len(snapshot),
                "ai_cache_count": ai_cache_count,
                "latest_item": latest_item,
                "last_checked_at": last_checked,
                "last_error": last_error,
            })
        return cards

    async def api_state(self):
        if not self._initialized:
            await self.initialize()
        subs = await self.store.list_subscriptions()
        history = await self.store.list_delivery_history(50)
        states = await self.store.list_delivery_states()
        quiet_count = await self.store.count_quiet_queue()
        feed_sources = await self._feed_sources_summary(subs)
        return json_response({
            "plugin": PLUGIN_NAME,
            "version": PLUGIN_VERSION,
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
                "quiet_hours_enabled": bool(self.config.get("quiet_hours_enabled", False)),
                "quiet_hours_start": str(self.config.get("quiet_hours_start", "23:00") or "23:00"),
                "quiet_hours_end": str(self.config.get("quiet_hours_end", "07:30") or "07:30"),
                "quiet_hours_bypass_rules": bool(self.config.get("quiet_hours_bypass_rules", True)),
                "in_quiet_hours": self._is_quiet_hours(),
                "quiet_queue_count": quiet_count,
            },
            "presets": CONSOLE_PRESETS,
            "rule_sources": self._rule_status(),
            "feed_sources": feed_sources,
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
        if source_type not in SUPPORTED_SOURCE_TYPES:
            return error_response(
                f"source_type 必须是 {' / '.join(SUPPORTED_SOURCE_TYPES)}", status_code=400
            )
        url = str(payload.get("url") or "").strip()
        if source_type == FTC_RULES_KEY:
            url = FTC_MANUAL_PAGE_URL
            if not str(payload.get("name") or "").strip():
                payload = {**payload, "name": RULE_SOURCE_SPECS[FTC_RULES_KEY].label}
        elif source_type == FRC_RULES_KEY:
            url = FRC_MANUAL_PAGE_URL
            if not str(payload.get("name") or "").strip():
                payload = {**payload, "name": RULE_SOURCE_SPECS[FRC_RULES_KEY].label}
        elif source_type == "github_releases":
            try:
                url = normalize_github_releases_url(url)
            except ValueError as exc:
                return error_response(str(exc), status_code=400)
        elif not url.startswith(("http://", "https://")):
            return error_response("请提供以 http:// 或 https:// 开头的有效 URL", status_code=400)

        try:
            selector = validate_css_selector(str(payload.get("css_selector") or ""))
            interval = normalize_poll_interval(payload.get("poll_interval_minutes"))
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        if source_type != "webpage":
            selector = ""
        include_kw = normalize_keywords(payload.get("include_keywords"))
        exclude_kw = normalize_keywords(payload.get("exclude_keywords"))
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
                    parsed_id,
                    source_type=source_type,
                    url=url,
                    name=name,
                    css_selector=selector,
                    summary_enabled=summary_enabled,
                    enabled=enabled,
                    include_keywords=include_kw,
                    exclude_keywords=exclude_kw,
                    poll_interval_minutes=interval if "poll_interval_minutes" in payload else None,
                )
            except Exception as exc:  # noqa: BLE001
                return error_response(f"保存订阅失败（可能已存在同一来源）：{exc}", status_code=409)
            if sub is None:
                return error_response("订阅不存在", status_code=404)
            return json_response({"ok": True, "subscription": self._public_subscription(sub)})

        umo = str(payload.get("umo") or "").strip()
        if umo.count(":") < 2:
            return error_response("UMO 格式应类似 aiocqhttp:GroupMessage:123456", status_code=400)
        sub, created = await self.store.upsert_subscription(
            umo=umo,
            source_type=source_type,
            url=url,
            name=name,
            css_selector=selector,
            summary_enabled=summary_enabled,
            enabled=enabled,
            include_keywords=include_kw,
            exclude_keywords=exclude_kw,
            poll_interval_minutes=interval,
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

        if sub.source_type in RULE_SOURCE_KEYS:
            spec = RULE_SOURCE_SPECS[sub.source_type]
            current = self._rule_store.get_current(spec.key)
            diffs = self._rule_store.list_diffs(spec.key)
            meta = current[0] if current else None
            tu_entry = (
                self._rule_store.get_tu_archive(spec.key, normalize_tu_label(meta.version))
                if (meta is not None and re.search(r"\d+", meta.version or ""))
                else None
            )
            tu_md = str((tu_entry or {}).get("markdown") or "").strip()
            cached_ai = str((tu_entry or {}).get("ai_summary") or "").strip()
            used_ai = False
            if diffs:
                d = diffs[0]
                old_v, new_v, counts = d["old_version"], d["new_version"], d["counts"]
                if cached_ai:
                    summary_text, used_ai = cached_ai, bool((tu_entry or {}).get("used_ai"))
                else:
                    summary_text = deterministic_rule_summary(d, spec.label, old_v, new_v, tu_text=tu_md)
            elif current is not None:
                old_v, new_v, counts = "基线", current[0].version, {}
                if cached_ai:
                    summary_text, used_ai = cached_ai, bool((tu_entry or {}).get("used_ai"))
                elif tu_md:
                    summary_text = deterministic_rule_summary({}, spec.label, old_v, new_v, tu_text=tu_md)
                else:
                    summary_text = f"当前本地基线为 {current[0].version}（{current[0].effective_format().upper()}），尚无新旧版本差异。"
            else:
                return json_response({"ok": True, "empty": True, "card": None, "text": "", "message": "该规则源尚未建立本地基线。"})
            card = build_rule_update_card(
                source_label=spec.label,
                old_version=old_v,
                new_version=new_v,
                summary_text=summary_text,
                counts=counts,
                manual_url=meta.manual_url if meta else spec.page_url,
                tu_pdf_url=meta.tu_pdf_url if meta else "",
                source_format=meta.effective_format() if meta else "",
                template="green" if spec.key == FTC_RULES_KEY else "orange",
                used_ai=used_ai,
            )
            text = build_rule_update_text(
                source_label=spec.label,
                old_version=old_v,
                new_version=new_v,
                summary_text=summary_text,
                counts=counts,
                manual_url=meta.manual_url if meta else spec.page_url,
                tu_pdf_url=meta.tu_pdf_url if meta else "",
                source_format=meta.effective_format() if meta else "",
                used_ai=used_ai,
            )
            return json_response({"ok": True, "empty": False, "card": card, "text": text})

        if sub.source_type not in SUPPORTED_SOURCE_TYPES:
            return error_response(f"订阅类型 {sub.source_type} 已移除，不支持预览。", status_code=400)
        try:
            result = await self._fetch_for_source(sub, use_conditional=False)
        except Exception as exc:  # noqa: BLE001
            return error_response(f"预览抓取失败: {type(exc).__name__}: {exc}", status_code=502)
        if not result.items:
            return json_response({"ok": True, "empty": True, "card": None, "text": "", "message": "该来源当前没有可预览的条目。"})
        item = result.items[0]
        use_ai_preview = (
            bool(payload.get("use_ai", True))
            and bool(self.config.get("enable_llm_summary", True))
            and bool(sub.summary_enabled)
        )
        max_source_chars = _safe_int(
            self.config.get("summary_max_source_chars", 5000), 5000, minimum=500, maximum=20000
        )
        summary = await self._summarize_feed_item(
            sub,
            item,
            enable_llm=use_ai_preview,
            max_source_chars=max_source_chars,
            allow_cache_read=True,
            save_cache_if_exists=True,
        )
        return json_response({
            "ok": True,
            "empty": False,
            "used_ai": summary.used_llm,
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
        elif payload.get("source_key"):
            skey = str(payload["source_key"]).strip()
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
        query_map = getattr(request, "query", None) or {}
        key = str(query_map.get("source_key", FTC_RULES_KEY) or FTC_RULES_KEY).strip()
        filename = str(query_map.get("filename", "") or "").strip()
        season = str(query_map.get("season", "") or "").strip()
        if key not in RULE_SOURCE_KEYS:
            return error_response("source_key 必须是 ftc_rules 或 frc_rules", status_code=400)
        latest = self._rule_store.get_latest_diff_markdown(key, filename=filename, season=season)
        if latest is not None:
            return json_response({"ok": True, "found": True, "mode": "diff", **latest})
        # Fallback: when joined mid-season with no full-manual diff yet, surface the latest archived official TU.
        if not filename:
            archives = self._rule_store.list_tu_archives(key, season=season)
            if archives:
                newest = archives[0]
                ver = str(newest.get("version") or "")
                full = self._rule_store.get_tu_archive(key, ver, season=season) or newest
                ai_sum = str(full.get("ai_summary") or "").strip()
                raw_md = str(full.get("markdown") or full.get("excerpt") or "").strip()
                pdf_url = str(full.get("pdf_url") or "")
                sections = [f"# {self._get_rule_spec(key).label} · {ver} 官方 Team Update"]
                if pdf_url:
                    sections.append(f"官方原文：{pdf_url}")
                if ai_sum:
                    sections.append("## AI 变更摘要\n" + ai_sum)
                if raw_md:
                    sections.append("## 官方 TU 原文\n" + raw_md)
                return json_response({
                    "ok": True,
                    "found": True,
                    "mode": "official_tu",
                    "version": ver,
                    "pdf_url": pdf_url,
                    "filename": f"{ver} 官方 Team Update",
                    "markdown": "\n\n".join(sections),
                })
        return json_response({"ok": True, "found": False, "markdown": "", "filename": ""})

    async def api_rule_timeline(self):
        query_map = getattr(request, "query", None) or {}
        key = str(query_map.get("source_key", FTC_RULES_KEY) or FTC_RULES_KEY).strip()
        q = str(query_map.get("query", "") or "").strip()
        season = str(query_map.get("season", "") or "").strip()
        if key not in RULE_SOURCE_KEYS:
            return error_response("source_key 必须是 ftc_rules 或 frc_rules", status_code=400)
        timeline = self._rule_store.get_timeline(key, season=season)
        history_versions = self._rule_store.list_history_versions(key, season=season)
        hits = self._rule_store.search_rule_history(key, q, season=season) if q else []
        seasons = self._rule_store.list_seasons(key)
        return json_response({
            "ok": True,
            "source_key": key,
            "season": season,
            "seasons": seasons,
            "timeline": timeline,
            "history_versions": history_versions,
            "query": q,
            "hits": hits,
        })

    async def api_rule_season_delete(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        key = str(payload.get("source_key") or "").strip()
        season = str(payload.get("season") or "").strip()
        if key not in RULE_SOURCE_KEYS:
            return error_response("source_key 必须是 ftc_rules 或 frc_rules", status_code=400)
        if not season:
            return error_response("请指定要删除的旧赛季名称", status_code=400)
        deleted = self._rule_store.delete_season(key, season)
        if not deleted:
            return error_response(f"未找到旧赛季归档：{season}", status_code=404)
        return json_response({"ok": True, "source_key": key, "deleted_season": season})

    async def api_rule_backfill(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            payload = {}
        raw_key = str(payload.get("source_key") or "").strip().lower()
        key = raw_key if raw_key in RULE_SOURCE_KEYS else (_normalize_rule_source_arg(raw_key) or None)
        with_ai = bool(payload.get("with_ai", False))
        res = await self.backfill_rule_history(source_key=key, with_ai=with_ai)
        return json_response(res)

    async def api_rule_analyze_tu(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        key = str(payload.get("source_key") or "").strip()
        version = str(payload.get("version") or "").strip()
        if key not in RULE_SOURCE_KEYS or not version:
            return error_response("请提供有效的 source_key（ftc_rules/frc_rules）与 version（如 TU15）", status_code=400)
        try:
            record = await self.analyze_tu_archive(key, version)
        except KeyError as exc:
            return error_response(str(exc), status_code=404)
        return json_response({"ok": True, "archive": record})

    async def api_feed_history(self):
        if not self._initialized:
            await self.initialize()
        query_map = getattr(request, "query", None) or {}
        skey = str(query_map.get("source_key") or "").strip()
        q = str(query_map.get("query") or "").strip()
        limit = _safe_int(query_map.get("limit", 50), 50, minimum=1, maximum=200)
        if not skey:
            return error_response("请提供 source_key", status_code=400)
        subs = [s for s in await self.store.list_subscriptions() if s.source_key == skey]
        primary = next((s for s in subs if s.enabled), subs[0] if subs else None)
        items = await self.store.list_seen_items(skey, query=q, limit=limit)
        return json_response({
            "ok": True,
            "source_key": skey,
            "name": primary.name if primary else skey,
            "source_type": primary.source_type if primary else (skey.split(":", 1)[0] if ":" in skey else ""),
            "url": primary.url if primary else "",
            "query": q,
            "items": items,
        })

    async def api_feed_analyze_item(self):
        if not self._initialized:
            await self.initialize()
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        skey = str(payload.get("source_key") or "").strip()
        item_id = str(payload.get("item_id") or "").strip()
        force = bool(payload.get("force", False))
        if not skey or not item_id:
            return error_response("请提供有效的 source_key 与 item_id", status_code=400)
        row = await self.store.get_seen_item(skey, item_id)
        if row is None:
            return error_response("未找到对应历史条目", status_code=404)
        if row["ai_summary"] and not force:
            return json_response({"ok": True, "cached": True, "item": row})

        subs = [s for s in await self.store.list_subscriptions() if s.source_key == skey]
        primary = next((s for s in subs if s.enabled), subs[0] if subs else None)
        provider_id = (await self._resolve_rule_provider_id(primary.umo if primary else "")) or str(
            self.config.get("summary_provider_id", "") or ""
        ).strip()
        max_source_chars = _safe_int(self.config.get("summary_max_source_chars", 5000), 5000, minimum=500, maximum=20000)
        item_obj = FeedItem(
            source_key=row["source_key"],
            item_id=row["item_id"],
            title=row["title"],
            url=row["url"],
            version=row["version"],
            published_at=row["published_at"],
            content_hash=row["content_hash"],
            excerpt=row["excerpt"],
            category=primary.source_type if primary else "",
        )
        summary = await summarize_item_structured(
            self.context,
            item_obj,
            source_name=primary.name if primary else skey,
            enable_llm=True,
            provider_id=provider_id,
            max_source_chars=max_source_chars,
        )
        stored_text = summary.bullets if summary.used_llm and summary.bullets else summary.text
        await self.store.save_item_ai_summary(skey, item_id, stored_text, used_ai=summary.used_llm)
        updated = await self.store.get_seen_item(skey, item_id)
        return json_response({"ok": True, "cached": False, "used_ai": summary.used_llm, "item": updated or row})

    async def api_feed_compare(self):
        if not self._initialized:
            await self.initialize()
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        skey = str(payload.get("source_key") or "").strip()
        if not skey:
            return error_response("请提供 source_key", status_code=400)
        raw_ids = payload.get("item_ids")
        item_ids = [str(i).strip() for i in raw_ids if str(i).strip()] if isinstance(raw_ids, list) else []
        recent_count = _safe_int(payload.get("recent_count", 5), 5, minimum=2, maximum=20)
        focus_query = str(payload.get("focus_query") or "").strip()

        if item_ids:
            items = await self.store.list_seen_items(skey, item_ids=item_ids, limit=len(item_ids))
        else:
            items = await self.store.list_seen_items(skey, query=focus_query, limit=recent_count)
        if not items:
            return error_response("该监控源下没有可用于对比的历史条目", status_code=404)

        subs = [s for s in await self.store.list_subscriptions() if s.source_key == skey]
        primary = next((s for s in subs if s.enabled), subs[0] if subs else None)
        provider_id = (await self._resolve_rule_provider_id(primary.umo if primary else "")) or str(
            self.config.get("summary_provider_id", "") or ""
        ).strip()
        report, used_ai = await summarize_feed_comparison(
            self.context,
            [dict(it) for it in items],
            source_name=primary.name if primary else skey,
            source_type=primary.source_type if primary else "",
            focus_query=focus_query,
            provider_id=provider_id,
        )
        return json_response({
            "ok": True,
            "source_key": skey,
            "source_name": primary.name if primary else skey,
            "item_count": len(items),
            "used_ai": used_ai,
            "report": report,
        })

    async def api_storage_overview(self):
        if not self._initialized:
            await self.initialize()
        db_overview = await self.store.get_storage_overview()
        rule_overview = self._rule_store.get_storage_summary()
        return json_response({
            "ok": True,
            "seen_retention_days": _safe_int(self.config.get("seen_retention_days", 90), 90, minimum=1, maximum=3650),
            "total_bytes": int(db_overview["db_bytes"]) + int(rule_overview["total_bytes"]),
            "db": db_overview,
            "rules": rule_overview,
        })

    async def api_storage_action(self):
        if not self._initialized:
            await self.initialize()
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是 JSON 对象", status_code=400)
        action = str(payload.get("action") or "").strip().lower()
        skey = str(payload.get("source_key") or "").strip()

        if action == "clear_feed_ai_cache":
            cleared = await self.store.clear_ai_summaries(skey or None)
            return json_response({"ok": True, "action": action, "cleared": cleared})
        if action == "clear_rule_ai_cache":
            cleared = self._rule_store.clear_tu_ai_summaries(skey or None)
            return json_response({"ok": True, "action": action, "cleared": cleared})
        if action == "prune_seen_items":
            days = _safe_int(payload.get("days", self.config.get("seen_retention_days", 90)), 90, minimum=1, maximum=3650)
            seen_del, deliv_del = await self.store.prune_seen_items_by_days(days, source_key=skey or None)
            return json_response({"ok": True, "action": action, "days": days, "seen_deleted": seen_del, "delivered_deleted": deliv_del})
        if action == "trim_source_items":
            if not skey:
                return error_response("请指定 source_key", status_code=400)
            keep_latest = _safe_int(payload.get("keep_latest", 20), 20, minimum=0, maximum=200)
            deleted = await self.store.trim_source_seen_items(skey, keep_latest)
            return json_response({"ok": True, "action": action, "source_key": skey, "keep_latest": keep_latest, "deleted": deleted})
        if action == "clean_orphans":
            res = await self.store.clean_orphan_sources()
            return json_response({"ok": True, "action": action, **res})
        if action == "reset_source_baseline":
            if not skey:
                return error_response("请指定要重置基线的 source_key", status_code=400)
            if skey in RULE_SOURCE_KEYS:
                return error_response("规则引擎当前基线受保护，禁止通过此入口重置", status_code=400)
            res = await self.store.reset_source_baseline(skey)
            return json_response({"ok": True, "action": action, "source_key": skey, **res})
        if action == "clear_quiet_queue":
            sub_id_raw = payload.get("sub_id")
            sub_id = int(sub_id_raw) if sub_id_raw not in (None, "") else None
            cleared = await self.store.clear_quiet_queue(sub_id)
            return json_response({"ok": True, "action": action, "cleared": cleared})
        if action == "vacuum":
            before, after = await self.store.vacuum()
            return json_response({"ok": True, "action": action, "bytes_before": before, "bytes_after": after, "reclaimed_bytes": max(0, before - after)})
        return error_response(f"不支持的存储维护操作：{action}", status_code=400)

    # ---- Chat Commands ----

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("watch_add", alias={"sub_update"})
    async def cmd_watch_add(self, event: AstrMessageEvent):
        """添加更新监控订阅：/watch_add <ftc_rules|frc_rules|rss|webpage|github_releases|json_feed> [url] [名称]"""
        parsed = _parse_add_args(event.get_message_str())
        stype = parsed["source_type"]
        url = parsed["url"]
        name = parsed["name"]
        selector = parsed["selector"]

        if stype not in SUPPORTED_SOURCE_TYPES:
            yield event.plain_result(
                "用法：/watch_add <ftc_rules|frc_rules|rss|webpage|github_releases|json_feed> [url] [名称] "
                "[--selector=CSS] [--include=词1,词2] [--exclude=词3] [--interval=60]\n"
                "示例：\n"
                "  /watch_add ftc_rules\n"
                "  /watch_add frc_rules\n"
                "  /watch_add rss https://ftc-community.firstinspires.org/latest.rss FTC论坛 --include=rules,TU\n"
                "  /watch_add github_releases FIRST-Tech-Challenge/FtcRobotController FTC_SDK\n"
                "  /watch_add json_feed https://example.com/feed.json 示例Feed"
            )
            return

        if stype == FTC_RULES_KEY:
            url = FTC_MANUAL_PAGE_URL
            name = name or RULE_SOURCE_SPECS[FTC_RULES_KEY].label
        elif stype == FRC_RULES_KEY:
            url = FRC_MANUAL_PAGE_URL
            name = name or RULE_SOURCE_SPECS[FRC_RULES_KEY].label
        elif stype == "github_releases":
            try:
                url = normalize_github_releases_url(url)
            except ValueError as exc:
                yield event.plain_result(str(exc))
                return
        elif not url.startswith(("http://", "https://")):
            yield event.plain_result("请提供以 http:// 或 https:// 开头的有效 URL。")
            return

        try:
            selector = validate_css_selector(selector)
            interval = normalize_poll_interval(parsed["interval"])
        except ValueError as exc:
            yield event.plain_result(f"参数无效：{exc}")
            return

        include_kw = normalize_keywords(parsed["include"])
        exclude_kw = normalize_keywords(parsed["exclude"])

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
            include_keywords=include_kw,
            exclude_keywords=exclude_kw,
            poll_interval_minutes=interval,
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
                if breaker.backoff_until > self._now()
                else "投递状态：正常"
            )
        )
        lines = [f"当前会话订阅（共 {len(subs)} 项）", status_line]
        for s in subs:
            flag = "启用" if s.enabled else "停用"
            sum_flag = "开" if s.summary_enabled else "关"
            base_flag = "已建基线" if s.baseline_seeded else "待建基线"
            extra: list[str] = []
            if s.poll_interval_minutes:
                extra.append(f"间隔 {s.poll_interval_minutes}m")
            if s.include_keywords:
                extra.append(f"白名单:{','.join(s.include_keywords[:3])}")
            if s.exclude_keywords:
                extra.append(f"黑名单:{','.join(s.exclude_keywords[:3])}")
            extra_str = f" | {' / '.join(extra)}" if extra else ""
            lines.append(
                f"#{s.id} [{s.source_type}] {s.name}\n"
                f"   状态：{flag} | 摘要：{sum_flag} | {base_flag}{extra_str} | 上次检查：{_format_ts(s.last_checked_at)}"
            )
            if s.last_error:
                lines.append(f"   最近错误：{s.last_error[:120]}")
        yield event.plain_result("\n".join(lines))

    @filter.command("watch_history")
    async def cmd_watch_history(self, event: AstrMessageEvent):
        """只读查询 FTC/FRC 规则演变时间线或指定规则编号历次变动：/watch_history [ftc|frc] [规则编号如 G101]"""
        arg = _strip_cmd_prefix(event.get_message_str(), ("watch_history",))
        parts = arg.split(maxsplit=1) if arg else []
        source_key = _normalize_rule_source_arg(parts[0]) if parts else ""
        query = parts[1].strip() if (source_key and len(parts) > 1) else ("" if source_key else arg.strip())
        keys = [source_key] if source_key else list(RULE_SOURCE_KEYS)

        lines: list[str] = []
        for key in keys:
            spec = RULE_SOURCE_SPECS[key]
            if query:
                hits = self._rule_store.search_rule_history(key, query)
                if not hits:
                    continue
                lines.append(f"【{spec.label} · 检索 `{query}`（命中 {len(hits)} 条）】")
                for h in hits[:8]:
                    if h["kind"] == "diff":
                        lines.append(f"- {h['version']} [{h['change']}] {h['title']}")
                        if h.get("new"):
                            lines.append(f"  新：{h['new'][:180]}")
                    else:
                        lines.append(f"- {h['version']}（归档 TU）{h.get('excerpt', '')[:180]}")
                        if h.get("pdf_url"):
                            lines.append(f"  PDF：{h['pdf_url']}")
            else:
                timeline = self._rule_store.get_timeline(key)
                current = self._rule_store.get_current(key)
                cur_str = f"{current[0].version} ({current[0].effective_format().upper()})" if current else "尚无基线"
                lines.append(f"【{spec.label} 演变时间线 · 当前：{cur_str}】")
                if not timeline:
                    lines.append("- 暂无版本对比或历史 TU 归档（管理员可执行 /watch_backfill 补齐往期 TU）。")
                for item in timeline[:10]:
                    if item["kind"] == "diff":
                        c = item.get("counts") or {}
                        lines.append(
                            f"- {item['from_version']} → {item['version']}："
                            f"+{c.get('added', 0)} / ~{c.get('modified', 0)} / -{c.get('removed', 0)}"
                        )
                    else:
                        rules = ", ".join((item.get("rule_ids") or [])[:6])
                        tag = "含 AI 摘要" if item.get("has_ai_summary") else "已归档"
                        lines.append(f"- {item['version']} [{tag}] {('规则: ' + rules) if rules else item.get('excerpt', '')[:80]}")

        if not lines:
            yield event.plain_result(f"未在本地规则历史中查到与 `{query}` 相关的变动记录。")
            return
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("watch_backfill")
    async def cmd_watch_backfill(self, event: AstrMessageEvent):
        """（管理员）手动拉取并归档往期全部官方 Team Update PDF：/watch_backfill [ftc|frc|all] [--ai]"""
        arg = _strip_cmd_prefix(event.get_message_str(), ("watch_backfill",))
        tokens = arg.split()
        with_ai = any(t.lower() in ("--ai", "ai") for t in tokens)
        non_flags = [t for t in tokens if t.lower() not in ("--ai", "ai")]
        raw_target = non_flags[0].lower() if non_flags else "all"
        source_key = None if raw_target in ("", "all") else _normalize_rule_source_arg(raw_target)
        if raw_target not in ("", "all") and not source_key:
            yield event.plain_result("用法：/watch_backfill [ftc|frc|all] [--ai]")
            return
        res = await self.backfill_rule_history(source_key=source_key, with_ai=with_ai, umo=event.unified_msg_origin)
        lines = [
            f"历史 TU 回溯完成（静默归档，不刷群）：新增归档 {res['archived']} 期 | "
            f"跳过已有 {res['skipped']} 期 | AI 分析 {res['analyzed']} 期 | 失败 {res['failed']} 期"
        ]
        for key, detail in (res.get("sources") or {}).items():
            comb = "（含 Combined 兜底）" if detail.get("used_combined") else ""
            lines.append(f"- {key}: 新增 {detail['archived']} / 跳过 {detail['skipped']} / 失败 {detail['failed']}{comb}")
        if res.get("errors"):
            lines.append("错误：" + "; ".join(res["errors"][:3]))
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
            f"规则检查 {stats['rule_sources_checked']} 项 | "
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

    @staticmethod
    def _match_subscription_in_list(subs: list[Subscription], identifier: str) -> Subscription | None:
        ident = (identifier or "").strip()
        if not ident:
            return None
        num_str = ident.lstrip("#")
        if num_str.isdigit():
            wanted_id = int(num_str)
            for s in subs:
                if s.id == wanted_id:
                    return s
        low = ident.lower()
        for s in subs:
            if s.source_key.lower() == low or (s.name or "").strip().lower() == low:
                return s
        for s in subs:
            if low in (s.name or "").lower() or low in s.source_key.lower():
                return s
        return None

    async def _find_subscription_in_chat(
        self,
        umo: str,
        identifier: str,
        *,
        allow_cross_chat: bool = False,
    ) -> Subscription | None:
        ident = (identifier or "").strip()
        if not ident:
            return None
        local_subs = await self.store.list_subscriptions(umo=umo)
        hit = self._match_subscription_in_list(local_subs, ident)
        if hit is not None or not allow_cross_chat:
            return hit
        all_subs = await self.store.list_subscriptions()
        return self._match_subscription_in_list(all_subs, ident)

    async def _send_card_or_text_diagnostic(
        self,
        umo: str,
        *,
        card: dict[str, Any],
        text: str,
    ) -> tuple[bool, str]:
        """Deliver a test payload without mutating delivery/seen state; report channel used."""
        lark_info = self._lark_target(umo)
        if lark_info is not None:
            if await self._send_lark_card(lark_info, umo, card):
                return True, "飞书 Card 2.0"
            if await self._send_text(umo, text):
                return True, "纯文本（飞书卡片回退）"
            return False, "飞书 Card 2.0 与纯文本均失败"
        if await self._send_text(umo, text):
            return True, "纯文本"
        return False, "纯文本投递失败"

    @filter.command("watch_status", alias={"watch_doctor"})
    async def cmd_watch_status(self, event: AstrMessageEvent):
        """只读查看更新监控运行状态、规则引擎基线、投递通道与熔断/免打扰健康度：/watch_status [detail]"""
        if not self._initialized:
            await self.initialize()
        arg = _strip_cmd_prefix(event.get_message_str(), ("watch_status", "watch_doctor")).lower()
        show_detail = arg in ("detail", "full", "verbose", "all", "详细")
        umo = event.unified_msg_origin

        enabled = bool(self.config.get("enabled", True))
        interval = _safe_int(self.config.get("poll_interval_minutes", 30), 30, minimum=5, maximum=1440)
        loop_running = bool(self._poll_task is not None and not self._poll_task.done())
        loop_label = "运行中" if loop_running else ("已停用" if not enabled else "待启动/未运行")

        llm_enabled = bool(self.config.get("enable_llm_summary", True))
        provider_id = await self._resolve_rule_provider_id(umo) if llm_enabled else ""
        llm_label = f"开启（模型：{provider_id or '未解析/回退本地摘要'}）" if llm_enabled else "关闭"

        quiet_enabled = bool(self.config.get("quiet_hours_enabled", False))
        quiet_start = str(self.config.get("quiet_hours_start", "23:00") or "23:00")
        quiet_end = str(self.config.get("quiet_hours_end", "07:30") or "07:30")
        quiet_bypass = bool(self.config.get("quiet_hours_bypass_rules", True))
        quiet_now = self._is_quiet_hours()
        total_quiet = await self.store.count_quiet_queue()

        subs = await self.store.list_subscriptions(umo=umo)
        enabled_subs = sum(1 for s in subs if s.enabled)
        chat_sub_ids = {s.id for s in subs}
        chat_quiet_rows = [
            row for row in await self.store.list_quiet_queue()
            if int(row.get("sub_id") or 0) in chat_sub_ids
        ]

        quiet_label = (
            f"开启（{quiet_start}-{quiet_end} UTC+8 | {'当前静默中' if quiet_now else '非静默'} | "
            f"规则绕过:{'开' if quiet_bypass else '关'} | 暂存 本会话 {len(chat_quiet_rows)} / 全局 {total_quiet}）"
            if quiet_enabled
            else f"关闭（暂存队列：{total_quiet}）"
        )

        breaker = await self.store.get_delivery_state(umo)
        if breaker.tripped:
            breaker_label = f"已熔断（连续失败 {breaker.consecutive_failures} 次，管理员可用 /watch_reset 恢复）"
        elif breaker.backoff_until > self._now():
            wait_s = max(1, int(breaker.backoff_until - self._now()))
            breaker_label = f"退避中（失败 {breaker.consecutive_failures} 次，约 {wait_s}s 后重试）"
        else:
            breaker_label = "正常"
        channel_label = "飞书 Card 2.0 可用" if self._lark_target(umo) is not None else "纯文本通道"

        lines = [
            f"【更新监控状态检查 · v{PLUGIN_VERSION}】",
            f"- 调度引擎：{loop_label} | 全局间隔：{interval} 分钟 | 首次静默建基线：{'开' if self.config.get('seed_on_first_run', True) else '关'}",
            f"- LLM 摘要：{llm_label}",
            f"- 免打扰时段：{quiet_label}",
            f"- 当前会话（{_mask_target(umo)}）：{channel_label} | 投递状态：{breaker_label} | 订阅：启用 {enabled_subs} / 共 {len(subs)}",
            "- 规则引擎状态：",
        ]
        for rs in self._rule_status():
            cur_v = rs["current_version"] or "尚无基线"
            cur_fmt = f" ({rs['current_format'].upper()})" if rs["current_format"] else ""
            pending_part = f" | 待投递:{rs['pending_version']}" if rs["pending_version"] else ""
            err_part = f" | 错误:{rs['last_error'][:60]}" if rs["last_error"] else ""
            lines.append(
                f"  · {rs['key']} [{'开' if rs['enabled'] else '关'}]：{cur_v}{cur_fmt}{pending_part} | "
                f"历史 {rs['history_count']} / TU归档 {rs['tu_archive_count']} / 差异 {rs['diff_count']} | "
                f"上次检查：{_format_ts(rs['last_checked_at'])}{err_part}"
            )

        if show_detail:
            all_hist = await self.store.list_delivery_history(50)
            chat_hist = [row for row in all_hist if str(row.get("umo") or "") == umo][:5]
            lines.append(f"- 本会话最近投递（最多 5 条，命中 {len(chat_hist)} 条）：")
            if not chat_hist:
                lines.append("  · 暂无投递记录")
            for row in chat_hist:
                lines.append(
                    f"  · [{_format_ts(row.get('delivered_at'))}] {row.get('sub_name') or row.get('source_key')}："
                    f"{str(row.get('title') or '')[:60]}"
                )
            if chat_quiet_rows:
                lines.append(f"- 本会话免打扰暂存（最多 5 条，共 {len(chat_quiet_rows)} 条）：")
                for qrow in chat_quiet_rows[:5]:
                    payload = qrow.get("payload") or {}
                    lines.append(f"  · #{qrow.get('sub_id')} {str(payload.get('title') or qrow.get('item_id') or '')[:60]}")

        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("watch_test", alias={"watch_ping"})
    async def cmd_watch_test(self, event: AstrMessageEvent):
        """（管理员）向当前会话发送无副作用测试卡片/文本，验证 AI 摘要与渲染通道：/watch_test [ftc|frc|card|编号|名称] [--no-ai]"""
        if not self._initialized:
            await self.initialize()
        umo = event.unified_msg_origin
        raw_arg = _strip_cmd_prefix(event.get_message_str(), ("watch_test", "watch_ping"))
        tokens = raw_arg.split()
        use_ai = not any(t.lower() in ("--no-ai", "no-ai") for t in tokens)
        non_flags = [t for t in tokens if t.lower() not in ("--no-ai", "no-ai")]
        arg = " ".join(non_flags).strip()
        low = arg.lower()

        target_rule_key = ""
        target_sub: Subscription | None = None
        if low in ("", "card", "rule", "ftc", "ftc_rules"):
            target_rule_key = FTC_RULES_KEY
        elif low in ("frc", "frc_rules"):
            target_rule_key = FRC_RULES_KEY
        else:
            target_sub = await self._find_subscription_in_chat(umo, arg, allow_cross_chat=True)
            if target_sub is None:
                yield event.plain_result(
                    f"未找到匹配的订阅 `{arg}`。\n"
                    "用法：/watch_test [ftc|frc|card|订阅编号|名称] [--no-ai]\n"
                    "（默认测试真实 AI 摘要与飞书 Card 2.0 / 纯文本渲染，不写入基线或投递记录）"
                )
                return
            if target_sub.source_type in RULE_SOURCE_KEYS:
                target_rule_key = target_sub.source_type

        if target_rule_key:
            spec = self._get_rule_spec(target_rule_key)
            current = self._rule_store.get_current(spec.key)
            diffs = self._rule_store.list_diffs(spec.key)
            meta = current[0] if current else None
            tu_text = ""
            tu_entry = None
            resolved_tu_url = (meta.tu_pdf_url if meta else "") or ""
            if meta is not None and re.search(r"\d+", meta.version or ""):
                tu_entry = self._rule_store.get_tu_archive(spec.key, normalize_tu_label(meta.version))
                tu_text = str((tu_entry or {}).get("markdown") or "").strip()
                if not resolved_tu_url:
                    resolved_tu_url = str((tu_entry or {}).get("pdf_url") or "")
                # If this source hasn't been backfilled yet (e.g. FRC), fetch only the current single TU PDF read-only.
                if not tu_text:
                    if not resolved_tu_url and hasattr(self._get_fetcher(), "_request_get"):
                        try:
                            disc = await self._discover_rule_manual(spec)
                            resolved_tu_url = disc.tu_pdf_url or resolved_tu_url
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("[%s] 测试推送探测 %s 当期 TU 链接失败：%s", PLUGIN_NAME, spec.key, exc)
                    if resolved_tu_url:
                        tu_text = await self._ensure_tu_archive_text(
                            spec, meta.version, resolved_tu_url, allow_fetch=True, save=False,
                        )

            provider_id = (
                await self._resolve_rule_provider_id(umo)
                if (use_ai and bool(self.config.get("enable_llm_summary", True)))
                else ""
            )
            used_ai = False
            show_ai_fallback_note = True
            if tu_text:
                if diffs:
                    d = diffs[0]
                    old_v, new_v, counts = d["old_version"], d["new_version"], d["counts"]
                else:
                    prev = self._rule_store.get_previous(spec.key)
                    old_v = prev[0].version if prev else "上一版"
                    new_v = meta.version if meta else "当前版"
                    counts = {}
                    d = {"counts": {}, "changes": []}
                if provider_id:
                    summary_text, used_ai = await summarize_rule_diff(
                        self.context,
                        d if diffs else {"counts": {}, "changes": []},
                        source_label=spec.label,
                        old_version=old_v,
                        new_version=new_v,
                        provider_id=provider_id,
                        tu_text=tu_text,
                    )
                else:
                    summary_text = deterministic_rule_summary(d, spec.label, old_v, new_v, tu_text=tu_text)
                    show_ai_fallback_note = use_ai
            elif diffs:
                d = diffs[0]
                old_v, new_v, counts = d["old_version"], d["new_version"], d["counts"]
                if provider_id:
                    summary_text, used_ai = await summarize_rule_diff(
                        self.context, d,
                        source_label=spec.label,
                        old_version=old_v,
                        new_version=new_v,
                        provider_id=provider_id,
                    )
                else:
                    summary_text = deterministic_rule_summary(d, spec.label, old_v, new_v)
                    show_ai_fallback_note = use_ai
            elif current is not None:
                old_v, new_v = "基线", current[0].version
                counts = {}
                show_ai_fallback_note = False
                summary_text = (
                    f"## 一句话重点\n- [测试推送] 当前本地基线为 {current[0].version}（{current[0].effective_format().upper()}），"
                    "尚未抓取到当期 TU 原文或差异，本次仅验证卡片排版与双按钮链接。\n\n"
                    "## 分类变更要点\n- **通道自检**：本次测试不会修改本地基线、已读记录或熔断状态。"
                )
            else:
                old_v, new_v = "TU14", "TU15 (测试)"
                counts = {"added": 1, "modified": 2, "removed": 0}
                show_ai_fallback_note = False
                summary_text = (
                    "## 一句话重点\n- [测试推送] 验证规则更新卡片排版、分类要点与双按钮链接。\n\n"
                    "## 分类变更要点\n- **赛场与比赛规则**：示例条目 G101 得分规则说明。\n"
                    "- **机器人结构**：示例条目 R101 重量/尺寸检录说明。\n\n"
                    "## 关键英文原文对照\n- `Sample Team Update verification clause.` → 示例测试条款（非真实规则变动）。"
                )
            manual_url = (meta.manual_url if meta else "") or spec.page_url
            tu_pdf_url = resolved_tu_url or spec.page_url
            fmt = (meta.effective_format() if meta else "") or "html"
            test_label = f"[测试推送] {spec.label}"
            template = "green" if spec.key == FTC_RULES_KEY else "orange"
            card = build_rule_update_card(
                source_label=test_label,
                old_version=old_v,
                new_version=new_v,
                summary_text=summary_text,
                counts=counts,
                manual_url=manual_url,
                tu_pdf_url=tu_pdf_url,
                source_format=fmt,
                template=template,
                used_ai=used_ai,
                show_ai_fallback_note=show_ai_fallback_note,
            )
            text = build_rule_update_text(
                source_label=test_label,
                old_version=old_v,
                new_version=new_v,
                summary_text=summary_text,
                counts=counts,
                manual_url=manual_url,
                tu_pdf_url=tu_pdf_url,
                source_format=fmt,
                used_ai=used_ai,
                show_ai_fallback_note=show_ai_fallback_note,
            )
            ok, channel = await self._send_card_or_text_diagnostic(umo, card=card, text=text)
            ai_tag = "AI 摘要" if used_ai else "本地摘要"
            if ok:
                yield event.plain_result(
                    f"测试推送已发送：{spec.label} ({old_v} → {new_v})\n"
                    f"通道：{channel} | 摘要：{ai_tag} | 说明：未写入基线、已读或投递历史。"
                )
            else:
                yield event.plain_result(f"测试推送失败（{channel}），请检查机器人发消息权限或 /watch_status。")
            return

        assert target_sub is not None
        if target_sub.source_type not in SUPPORTED_SOURCE_TYPES:
            yield event.plain_result(f"订阅 #{target_sub.id} 类型 `{target_sub.source_type}` 已移除，无法发送测试推送。")
            return
        try:
            result = await self._fetch_for_source(target_sub, use_conditional=False)
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(f"测试抓取失败（{target_sub.name}）：{type(exc).__name__}: {exc}")
            return
        if not result.items:
            yield event.plain_result(f"订阅 #{target_sub.id}（{target_sub.name}）当前未返回任何条目，无法生成测试推送。")
            return
        item = result.items[0]
        want_ai = (
            use_ai
            and bool(self.config.get("enable_llm_summary", True))
            and bool(target_sub.summary_enabled)
        )
        max_source_chars = _safe_int(
            self.config.get("summary_max_source_chars", 5000), 5000, minimum=500, maximum=20000
        )
        summary = await self._summarize_feed_item(
            target_sub,
            item,
            enable_llm=want_ai,
            max_source_chars=max_source_chars,
            allow_cache_read=True,
            save_cache_if_exists=False,
        )
        source_label = f"[测试推送] {target_sub.name or target_sub.source_key}"
        card = build_preview_card(item, summary, source_name=source_label)
        text = build_items_text([(item, summary)], source_name=source_label)
        ok, channel = await self._send_card_or_text_diagnostic(umo, card=card, text=text)
        ai_tag = "AI 摘要" if summary.used_llm else ("本地原文摘录（AI 降级）" if summary.ai_attempted else "原文摘录")
        if ok:
            cross_note = "（跨群预览，仅发至本群）" if target_sub.umo != umo else ""
            yield event.plain_result(
                f"测试推送已发送：#{target_sub.id} {target_sub.name}{cross_note}（最新条目：{item.title[:60]}）\n"
                f"通道：{channel} | 摘要：{ai_tag} | 说明：未写入基线、已读或投递历史。"
            )
        else:
            yield event.plain_result(f"测试推送失败（{channel}），请检查机器人发消息权限。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("watch_probe")
    async def cmd_watch_probe(self, event: AstrMessageEvent):
        """（管理员）只读探测官方规则源、已订阅源或任意 URL 的连通性、解析与关键词过滤结果：/watch_probe <ftc|frc|编号|名称|URL>"""
        if not self._initialized:
            await self.initialize()
        umo = event.unified_msg_origin
        arg = _strip_cmd_prefix(event.get_message_str(), ("watch_probe",))
        if not arg:
            yield event.plain_result(
                "用法：/watch_probe <ftc|frc|订阅编号|名称|URL|github_releases owner/repo>\n"
                "说明：纯只读探测连通性、格式选择与关键词过滤，不写数据库、不改基线、不推送消息。"
            )
            return

        t0 = time.perf_counter()
        rule_key = _normalize_rule_source_arg(arg)
        sub = None if rule_key else await self._find_subscription_in_chat(umo, arg, allow_cross_chat=True)
        if sub is not None and sub.source_type in RULE_SOURCE_KEYS:
            rule_key = sub.source_type

        if rule_key:
            spec = self._get_rule_spec(rule_key)
            try:
                discovery = await self._discover_rule_manual(spec)
                if spec.key == FRC_RULES_KEY:
                    prefer_html = await self._probe_frc_prefer_html(discovery.html_url, discovery.pdf_url)
                    chosen = "HTML（新鲜度匹配）" if prefer_html else "PDF（HTML 缺失或滞后自动回退）"
                else:
                    chosen = "HTML（官方 cm-html）" if discovery.html_url else "PDF（回退）"
            except Exception as exc:  # noqa: BLE001
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                yield event.plain_result(f"探测失败 [{spec.key}]（{elapsed_ms} ms）：{type(exc).__name__}: {exc}")
                return
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            lines = [
                f"【只读探测 · {spec.label}】耗时 {elapsed_ms} ms",
                f"- 判定抓取格式：{chosen}",
                f"- 版本线索：{discovery.version_hint or '（从重定向文件名提取）'}",
                f"- HTML 入口：{discovery.html_url or '无'}",
                f"- PDF 入口：{discovery.pdf_url or '无'}",
                f"- 当期 TU PDF：{discovery.tu_pdf_url or '未识别'}",
                f"- 可回溯往期 TU：{len(discovery.tu_links)} 期 | Combined PDF：{'有' if discovery.combined_tu_url else '无'}",
            ]
            yield event.plain_result("\n".join(lines))
            return

        if sub is not None:
            if sub.source_type not in SUPPORTED_SOURCE_TYPES:
                yield event.plain_result(f"订阅 #{sub.id} 类型 `{sub.source_type}` 已移除，无法探测。")
                return
            try:
                result = await self._fetch_for_source(sub, use_conditional=False)
            except Exception as exc:  # noqa: BLE001
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                yield event.plain_result(f"探测失败 [#{sub.id} {sub.name}]（{elapsed_ms} ms）：{type(exc).__name__}: {exc}")
                return
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            matched = [it for it in result.items if _matches_keywords(it, sub.include_keywords, sub.exclude_keywords)]
            dropped = len(result.items) - len(matched)
            cross_note = " · 跨群" if sub.umo != umo else ""
            lines = [
                f"【只读探测 · #{sub.id} {sub.name}{cross_note}】耗时 {elapsed_ms} ms",
                f"- 类型：{sub.source_type} | HTTP：{result.status_code} | 解析条目：{len(result.items)} 条",
            ]
            if sub.include_keywords or sub.exclude_keywords:
                lines.append(
                    f"- 关键词过滤：命中 {len(matched)} / 拦截 {dropped}"
                    f"（白名单:{','.join(sub.include_keywords) or '无'} | 黑名单:{','.join(sub.exclude_keywords) or '无'}）"
                )
            for it in (matched or result.items)[:3]:
                dt = f" [{it.published_at}]" if it.published_at else ""
                lines.append(f"- {it.title[:70]}{dt}\n  {it.url}")
            if not result.items:
                lines.append("- 当前源返回 0 条记录。")
            yield event.plain_result("\n".join(lines))
            return

        # Ad-hoc URL or GitHub owner/repo probe
        parts = arg.split(maxsplit=1)
        explicit_type = parts[0].lower() if (len(parts) == 2 and parts[0].lower() in ("rss", "json_feed", "github_releases", "webpage")) else ""
        target_raw = parts[1].strip() if explicit_type else arg.strip()
        stype = explicit_type
        if not stype:
            if target_raw.lower().startswith("github:"):
                stype = "github_releases"
                target_raw = target_raw.split(":", 1)[1].strip()
            elif "github.com/" in target_raw.lower() and "/releases" in target_raw.lower():
                stype = "github_releases"
            elif re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", target_raw):
                stype = "github_releases"
            elif target_raw.lower().split("?", 1)[0].endswith(".json"):
                stype = "json_feed"
            elif target_raw.startswith(("http://", "https://")):
                stype = "rss"
            else:
                yield event.plain_result(
                    f"无法识别探测目标 `{arg}`。\n"
                    "可传：`ftc`、`frc`、已订阅编号/名称、`https://...` 或 `owner/repo`。"
                )
                return

        try:
            url = normalize_github_releases_url(target_raw) if stype == "github_releases" else target_raw
            if not url.startswith(("http://", "https://")):
                raise ValueError("URL 必须以 http:// 或 https:// 开头")
            probe_sub = Subscription(
                id=0,
                umo=umo,
                source_key=f"probe:{stype}",
                source_type=stype,
                url=url,
                name="probe",
                css_selector="",
                summary_enabled=False,
                enabled=True,
                baseline_seeded=True,
                last_checked_at=0.0,
                last_error="",
                created_at=0.0,
                updated_at=0.0,
            )
            result = await self._fetch_for_source(probe_sub, use_conditional=False)
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            yield event.plain_result(f"探测失败 [{stype}]（{elapsed_ms} ms）：{type(exc).__name__}: {exc}")
            return

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        lines = [
            f"【只读探测 · {stype}】耗时 {elapsed_ms} ms | HTTP {result.status_code} | 条目 {len(result.items)} 条",
            f"- 目标：{url}",
        ]
        for it in result.items[:3]:
            dt = f" [{it.published_at}]" if it.published_at else ""
            lines.append(f"- {it.title[:70]}{dt}\n  {it.url}")
        if not result.items:
            lines.append("- 未解析到任何条目。")
        yield event.plain_result("\n".join(lines))

    # ---- LLM Tools ----

    @filter.llm_tool(name="check_update_feeds")
    async def check_update_feeds(
        self,
        event: AstrMessageEvent,
        source: str = "all",
        limit: int = 5,
    ) -> str:
        """查询当前会话已订阅更新源（RSS/JSON Feed/GitHub Releases/网页）的最新条目，或 FTC/FRC 规则当前版本状态。

        Args:
            source(string): "all"（全部已订阅源）、"ftc_rules"、"frc_rules" 或具体订阅名称/source_key。
            limit(number): 每个来源最多返回的条目数，默认 5。
        """
        if not self._initialized:
            await self.initialize()
        max_items = _safe_int(limit, 5, minimum=1, maximum=10)
        req = (source or "all").strip()
        umo = event.unified_msg_origin

        rule_key = _normalize_rule_source_arg(req)
        if rule_key:
            st = next((r for r in self._rule_status() if r["key"] == rule_key), None)
            return json.dumps({"ok": True, "rule_source": st}, ensure_ascii=False, indent=2)

        if req.lower() == "all":
            targets = await self.store.list_subscriptions(umo=umo, enabled_only=True)
        else:
            targets = [
                s for s in await self.store.list_subscriptions(umo=umo)
                if s.source_key == req or req.lower() in s.name.lower()
            ]
        targets = [s for s in targets if s.source_type in SUPPORTED_SOURCE_TYPES]
        if not targets:
            return json.dumps({"ok": False, "error": f"未找到匹配的订阅源: {req}"}, ensure_ascii=False)

        output: list[dict[str, Any]] = []
        for sub in targets:
            if sub.source_type in RULE_SOURCE_KEYS:
                st = next((r for r in self._rule_status() if r["key"] == sub.source_type), None)
                output.append({"source_key": sub.source_key, "name": sub.name, "rule_status": st})
                continue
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
                output.append({
                    "source_key": sub.source_key,
                    "name": sub.name,
                    "total_found": len(res.items),
                    "latest_items": items_data,
                })
            except Exception as exc:
                output.append({
                    "source_key": sub.source_key,
                    "name": sub.name,
                    "error": f"{type(exc).__name__}: {exc}",
                })
        return json.dumps({"ok": True, "sources": output}, ensure_ascii=False, indent=2)

    @filter.llm_tool(name="query_rule_history")
    async def query_rule_history(
        self,
        event: AstrMessageEvent,
        source: str = "ftc",
        query: str = "",
        from_version: str = "",
        to_version: str = "",
        season: str = "",
    ) -> str:
        """查询本地保存的 FTC/FRC 规则版本演变时间线、单期 TU 完整原文、指定规则编号（如 G101/R101）历次修改，或对比任意两个版本（如 TU7 到 TU8、TU7 到 TU10）之间的累计变动；也可指定已归档的旧赛季名称只读查阅。

        Args:
            source(string): "ftc" 或 "frc"。
            query(string): 可选。单期查询如 "TU08" 或 "TU8"（返回该期完整原文）；规则编号如 "G101"/"R101"（检索历次变动；与 from_version/to_version 同传时可限定只看该规则在区间内的变动）；留空返回版本时间线。
            from_version(string): 可选。跨版本对比的起始版本（如 "TU07"、"TU7"）。
            to_version(string): 可选。跨版本对比的目标版本（如 "TU10"、"TU8"、"latest"）。
            season(string): 可选。留空查当前赛季；传入已归档旧赛季名（如 "BIOBUZZ"、"frc2027"）可查阅该旧赛季历史。
        """
        key = _normalize_rule_source_arg(source)
        if not key:
            return json.dumps({"ok": False, "error": "source 必须是 ftc 或 frc"}, ensure_ascii=False)
        q = (query or "").strip()
        fv = (from_version or "").strip()
        tv = (to_version or "").strip()
        sn = (season or "").strip()

        # 1) Cross-version comparison (e.g. TU7 -> TU8 or TU7 -> TU10)
        if fv or tv:
            if not fv or not tv:
                return json.dumps(
                    {"ok": False, "error": "跨版本对比需同时提供 from_version 和 to_version（例如 from_version='TU07', to_version='TU10'）。"},
                    ensure_ascii=False,
                )
            res = self._rule_store.compare_versions(key, fv, tv, season=sn, rule_filter=q)
            return json.dumps(res, ensure_ascii=False, indent=2)

        # 2) Single TU full-text read (e.g. query="TU8" / "TU08")
        if q and re.fullmatch(r"(?:TU[-\s]*)?\d{1,3}", q, re.IGNORECASE):
            single = self._rule_store.get_single_tu_detail(key, q, season=sn)
            if single is not None:
                return json.dumps(single, ensure_ascii=False, indent=2)

        # 3) Rule ID or keyword search across diffs & archived TUs
        if q:
            hits = self._rule_store.search_rule_history(key, q, season=sn)
            return json.dumps({"ok": True, "source_key": key, "season": sn or "current", "query": q, "hits": hits[:15]}, ensure_ascii=False, indent=2)

        # 4) Default: version timeline + archived seasons list
        timeline = self._rule_store.get_timeline(key, season=sn)
        archived_seasons = [s["season"] for s in self._rule_store.list_seasons(key)]
        return json.dumps(
            {"ok": True, "source_key": key, "season": sn or "current", "archived_seasons": archived_seasons, "timeline": timeline[:15]},
            ensure_ascii=False,
            indent=2,
        )

    @filter.llm_tool(name="query_feed_history")
    async def query_feed_history(
        self,
        event: AstrMessageEvent,
        source: str = "",
        query: str = "",
        limit: int = 8,
    ) -> str:
        """查询本地保存的非规则订阅源（GitHub Releases / RSS / JSON Feed / 网页变更）历史记录、已缓存的 AI 摘要与原文摘录，便于回答「最近几个 Release 改了什么」或检索历史帖子。

        Args:
            source(string): 可选。订阅名称、source_key 或类型关键词（如 "FtcRobotController"、"FTC论坛"、"github"）；留空则返回当前会话全部非规则订阅源的历史。
            query(string): 可选。按标题、版本号、摘要或正文关键词过滤（如 "AprilTag"、"v12"）。
            limit(number): 每个来源最多返回的历史条目数（1–20，默认 8）。
        """
        if not self._initialized:
            await self.initialize()
        cap = _safe_int(limit, 8, minimum=1, maximum=20)
        req = (source or "").strip().lower()
        q = (query or "").strip()
        umo = event.unified_msg_origin

        chat_subs = [
            s for s in await self.store.list_subscriptions(umo=umo)
            if s.source_type not in RULE_SOURCE_KEYS and s.source_type in SUPPORTED_SOURCE_TYPES
        ]
        if req and req != "all":
            matched = [
                s for s in chat_subs
                if req in s.source_key.lower() or req in s.name.lower() or req == s.source_type.lower()
            ]
        else:
            matched = chat_subs

        if not matched:
            available = [{"name": s.name, "source_type": s.source_type, "source_key": s.source_key} for s in chat_subs]
            return json.dumps(
                {
                    "ok": False,
                    "error": f"当前会话未找到匹配的非规则订阅源：{source or '(空)'}",
                    "available_sources": available,
                },
                ensure_ascii=False,
                indent=2,
            )

        seen_keys: set[str] = set()
        results: list[dict[str, Any]] = []
        for sub in matched:
            if sub.source_key in seen_keys:
                continue
            seen_keys.add(sub.source_key)
            rows = await self.store.list_seen_items(sub.source_key, query=q, limit=cap)
            entries = [
                {
                    "item_id": r["item_id"],
                    "title": r["title"],
                    "version": r["version"],
                    "published_at": r["published_at"],
                    "url": r["url"],
                    "ai_summary": r["ai_summary"],
                    "excerpt": r["excerpt"][:600],
                }
                for r in rows
            ]
            results.append({
                "name": sub.name,
                "source_type": sub.source_type,
                "source_key": sub.source_key,
                "url": sub.url,
                "matched_count": len(entries),
                "items": entries,
            })

        return json.dumps({"ok": True, "query": q, "sources": results}, ensure_ascii=False, indent=2)
