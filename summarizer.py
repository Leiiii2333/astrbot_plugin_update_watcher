"""LLM-powered Chinese update summarizer with deterministic fallback."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from .fetchers import FeedItem

logger = logging.getLogger(__name__)

SUMMARY_SYSTEM_PROMPT = (
    "你是严谨、简洁的更新摘要助手。请根据提供的更新内容，用中文总结出 3-5 条核心变动要点：\n"
    "- 每条使用 '- ' 开头，简明扼要，直接说改了什么规则或内容；\n"
    "- 严格基于给定内容，不要编造未出现的条款或数字；\n"
    "- 不要输出寒暄、开场白或多余解释；\n"
    "- 如果内容非常简短（只有标题和版本号），如实总结可见信息即可。"
)

SUMMARY_SYSTEM_PROMPT_EN = (
    "你是严谨的更新摘要助手。输入为英文更新，请用中文输出以下两部分：\n"
    "## 中文要点\n"
    "- 用 3-5 条 '- ' 列表概括核心变动，直接说改了什么；\n"
    "## 关键条款对照\n"
    "- 以 `英文原文短句 → 中文释义` 的形式列出最多 3 条关键条款或术语；英文短句必须忠实引用原文；\n"
    "- 严格基于给定内容，不要编造未出现的条款、数字或要求；\n"
    "- 不要输出寒暄、开场白或多余解释。"
)


@dataclass(slots=True)
class SummaryResult:
    """Structured result used by both plain-text and card delivery."""

    text: str
    bullets: str
    used_llm: bool
    system_prompt: str = ""


def looks_like_english(item: FeedItem) -> bool:
    """Heuristic: an item whose title/excerpt is mostly English letters."""
    sample = f"{item.title} {item.excerpt}"[:2500]
    letters = sum(1 for ch in sample if ch.isascii() and ch.isalpha())
    cjk = sum(1 for ch in sample if "\u4e00" <= ch <= "\u9fff")
    return letters >= 40 and cjk * 20 < (letters + cjk)


def build_system_prompt(item: FeedItem) -> str:
    return SUMMARY_SYSTEM_PROMPT_EN if looks_like_english(item) else SUMMARY_SYSTEM_PROMPT


def format_fallback_body(item: FeedItem) -> str:
    """Body without header: version/date line, short excerpt, original link."""
    meta_parts: list[str] = []
    if item.version:
        meta_parts.append(f"版本：{item.version}")
    if item.published_at:
        meta_parts.append(f"日期：{item.published_at}")
    lines: list[str] = []
    if meta_parts:
        lines.append(" | ".join(meta_parts))
    if item.excerpt and item.excerpt.strip() and item.excerpt.strip() != item.title:
        snippet = item.excerpt.strip().replace("\r\n", "\n")
        if len(snippet) > 300:
            snippet = snippet[:300].rstrip() + "..."
        lines.append(snippet)
    if item.url:
        lines.append(f"原文：{item.url}")
    return "\n".join(lines)


def format_fallback(item: FeedItem, source_name: str = "") -> str:
    """Format a clean title + metadata + link notification without LLM."""
    header = f"【更新通知】{source_name or item.source_key}"
    meta_parts: list[str] = []
    if item.version:
        meta_parts.append(f"版本：{item.version}")
    if item.published_at:
        meta_parts.append(f"时间：{item.published_at}")
    lines = [header, item.title]
    if meta_parts:
        lines.append(" | ".join(meta_parts))
    if item.excerpt and item.excerpt.strip() and item.excerpt.strip() != item.title:
        snippet = item.excerpt.strip().replace("\r\n", "\n")
        if len(snippet) > 300:
            snippet = snippet[:300].rstrip() + "..."
        lines.append(snippet)
    if item.url:
        lines.append(f"原文：{item.url}")
    return "\n".join(lines)


def _format_llm_text(item: FeedItem, source_name: str, completion: str) -> str:
    meta_parts: list[str] = []
    if item.version:
        meta_parts.append(f"版本：{item.version}")
    if item.published_at:
        meta_parts.append(f"日期：{item.published_at}")
    lines = [f"【更新通知】{source_name or item.source_key}", item.title]
    if meta_parts:
        lines.append(" | ".join(meta_parts))
    lines.append("")
    lines.append(completion)
    if item.url:
        lines.append("")
        lines.append(f"原文：{item.url}")
    return "\n".join(lines)


async def summarize_item_structured(
    context: Any,
    item: FeedItem,
    *,
    source_name: str = "",
    enable_llm: bool = True,
    provider_id: str = "deepseek/deepseek-flash",
    max_source_chars: int = 5000,
    timeout_seconds: float = 45.0,
) -> SummaryResult:
    """Generate a summary and return structured fields for text/card renderers."""
    pid = (provider_id or "").strip()
    if not enable_llm or not pid or not hasattr(context, "llm_generate"):
        return SummaryResult(format_fallback(item, source_name), "", False, "")

    system_prompt = build_system_prompt(item)
    source_text = (item.excerpt or "").strip()[: max(200, int(max_source_chars))]
    prompt = (
        f"来源：{source_name or item.source_key}\n"
        f"标题：{item.title}\n"
        f"版本：{item.version or '未标注'}\n"
        f"日期：{item.published_at or '未标注'}\n"
        f"链接：{item.url}\n\n"
        f"更新内容：\n{source_text or item.title}"
    )
    try:
        resp = await asyncio.wait_for(
            context.llm_generate(
                chat_provider_id=pid,
                prompt=prompt,
                system_prompt=system_prompt,
            ),
            timeout=timeout_seconds,
        )
        completion = (getattr(resp, "completion_text", "") or "").strip()
        if not completion:
            logger.warning("[update_watcher] LLM 摘要返回空内容，已降级为标题+链接：%s", item.title)
            return SummaryResult(format_fallback(item, source_name), "", False, system_prompt)
        return SummaryResult(_format_llm_text(item, source_name, completion), completion, True, system_prompt)
    except Exception as exc:  # noqa: BLE001 - degraded summary is intentional, but never silent
        logger.warning("[update_watcher] LLM 摘要失败，已降级为标题+链接：%s (%s: %s)", item.title, type(exc).__name__, exc)
        return SummaryResult(format_fallback(item, source_name), "", False, system_prompt)


async def summarize_item(
    context: Any,
    item: FeedItem,
    *,
    source_name: str = "",
    enable_llm: bool = True,
    provider_id: str = "deepseek/deepseek-flash",
    max_source_chars: int = 5000,
    timeout_seconds: float = 45.0,
) -> tuple[str, bool]:
    """Generate a concise Chinese bullet summary via ``context.llm_generate``.

    Returns ``(message_text, used_llm)``. Always falls back cleanly to title +
    metadata + link when LLM summarization is disabled or fails.
    """
    result = await summarize_item_structured(
        context, item, source_name=source_name, enable_llm=enable_llm,
        provider_id=provider_id, max_source_chars=max_source_chars,
        timeout_seconds=timeout_seconds,
    )
    return result.text, result.used_llm
