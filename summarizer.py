"""LLM-powered Chinese update summarizer with deterministic fallback."""

from __future__ import annotations

import asyncio
from typing import Any

from .fetchers import FeedItem

SUMMARY_SYSTEM_PROMPT = (
    "你是严谨、简洁的更新摘要助手。请根据提供的更新内容，用中文总结出 3-5 条核心变动要点：\n"
    "- 每条使用 '- ' 开头，简明扼要，直接说改了什么规则或内容；\n"
    "- 严格基于给定内容，不要编造未出现的条款或数字；\n"
    "- 不要输出寒暄、开场白或多余解释；\n"
    "- 如果内容非常简短（只有标题和版本号），如实总结可见信息即可。"
)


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
    pid = (provider_id or "").strip()
    if not enable_llm or not pid or not hasattr(context, "llm_generate"):
        return format_fallback(item, source_name), False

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
                system_prompt=SUMMARY_SYSTEM_PROMPT,
            ),
            timeout=timeout_seconds,
        )
        completion = (getattr(resp, "completion_text", "") or "").strip()
        if not completion:
            return format_fallback(item, source_name), False
        meta_parts: list[str] = []
        if item.version:
            meta_parts.append(f"版本：{item.version}")
        if item.published_at:
            meta_parts.append(f"日期：{item.published_at}")
        lines = [
            f"【更新通知】{source_name or item.source_key}",
            item.title,
        ]
        if meta_parts:
            lines.append(" | ".join(meta_parts))
        lines.append("")
        lines.append(completion)
        if item.url:
            lines.append("")
            lines.append(f"原文：{item.url}")
        return "\n".join(lines), True
    except Exception:
        return format_fallback(item, source_name), False
