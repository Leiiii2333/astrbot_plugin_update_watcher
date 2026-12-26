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

SUMMARY_SYSTEM_PROMPT_GITHUB = (
    "你是严谨的开源版本更新分析助手。输入为 GitHub Release 发版说明，请用中文严格按以下结构输出：\n"
    "## 一句话重点\n"
    "- 用 1 句话概括本次发版核心目标及是否建议关注/升级；\n"
    "## 核心变动\n"
    "- 按 **新增功能**、**问题修复**、**升级与兼容注意** 分点用 '- ' 列出实质变动（若某项原文未提及则省略该项，严禁编造）；\n"
    "## 关键英文原文对照\n"
    "- 若原文为英文，以 `英文原文短句 → 中文释义` 列出最多 3 条关键改动或 API/版本要求；中文原文可省略本节。\n"
    "硬约束：严格基于给定发版内容，绝不编造未出现的版本号、修复项或破坏性变更；不要输出寒暄或多余开场白。"
)

AI_FALLBACK_NOTE = "（AI 摘要暂不可用，以下为本地原文摘录）"


@dataclass(slots=True)
class SummaryResult:
    """Structured result used by both plain-text and card delivery."""

    text: str
    bullets: str
    used_llm: bool
    system_prompt: str = ""
    ai_attempted: bool = False


def looks_like_english(item: FeedItem) -> bool:
    """Heuristic: an item whose title/excerpt is mostly English letters."""
    sample = f"{item.title} {item.excerpt}"[:2500]
    letters = sum(1 for ch in sample if ch.isascii() and ch.isalpha())
    cjk = sum(1 for ch in sample if "\u4e00" <= ch <= "\u9fff")
    return letters >= 40 and cjk * 20 < (letters + cjk)


def build_system_prompt(item: FeedItem) -> str:
    if item.category == "github_releases":
        return SUMMARY_SYSTEM_PROMPT_GITHUB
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


def format_fallback(item: FeedItem, source_name: str = "", *, ai_attempted: bool = False) -> str:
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
    if ai_attempted:
        lines.append(AI_FALLBACK_NOTE)
    if item.excerpt and item.excerpt.strip() and item.excerpt.strip() != item.title:
        snippet = item.excerpt.strip().replace("\r\n", "\n")
        if len(snippet) > 1200:
            snippet = snippet[:1200].rstrip() + "..."
        lines.append(snippet)
    if item.url:
        lines.append(f"原文：{item.url}")
    return "\n".join(lines)


def build_cached_summary_result(
    item: FeedItem,
    cached_bullets: str,
    *,
    source_name: str = "",
    used_llm: bool = True,
) -> SummaryResult:
    """Reconstruct a ``SummaryResult`` directly from a cached ``seen_items.ai_summary``."""
    clean = (cached_bullets or "").strip()
    if not clean:
        return SummaryResult(format_fallback(item, source_name), "", False, "", False)
    return SummaryResult(
        _format_llm_text(item, source_name, clean),
        clean,
        bool(used_llm),
        "",
        bool(used_llm),
    )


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
    provider_id: str = "",
    max_source_chars: int = 5000,
    timeout_seconds: float = 45.0,
) -> SummaryResult:
    """Generate a summary and return structured fields for text/card renderers."""
    pid = (provider_id or "").strip()
    if not enable_llm:
        return SummaryResult(format_fallback(item, source_name, ai_attempted=False), "", False, "", False)
    if not pid or not hasattr(context, "llm_generate"):
        return SummaryResult(format_fallback(item, source_name, ai_attempted=True), "", False, "", True)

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
            return SummaryResult(format_fallback(item, source_name, ai_attempted=True), "", False, system_prompt, True)
        return SummaryResult(_format_llm_text(item, source_name, completion), completion, True, system_prompt, True)
    except Exception as exc:  # noqa: BLE001 - degraded summary is intentional, but never silent
        logger.warning("[update_watcher] LLM 摘要失败，已降级为标题+链接：%s (%s: %s)", item.title, type(exc).__name__, exc)
        return SummaryResult(format_fallback(item, source_name, ai_attempted=True), "", False, system_prompt, True)


async def summarize_item(
    context: Any,
    item: FeedItem,
    *,
    source_name: str = "",
    enable_llm: bool = True,
    provider_id: str = "",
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


FEED_COMPARE_SYSTEM_PROMPT = (
    "你是严谨的技术与资讯演进分析助手。用户会提供同一监控源（如 GitHub Releases、RSS、JSON Feed 或网页变更）的多条历史更新记录。\n"
    "请用中文输出一份简洁、结构化的演进与对比报告，严格遵循以下结构：\n"
    "## 总体演进趋势\n"
    "- 用 2-3 条概括这段时间/多个版本的核心演进方向；\n"
    "## 分版本 / 条目关键变化\n"
    "- 按时间或版本顺序列出每条记录的实质变化（如新增特性、破坏性变更、重要修复或关键议题）；\n"
    "## 值得关注的事项\n"
    "- 列出需要团队升级适配、回归测试或持续跟进的点（若无则写“暂无特别风险”）。\n"
    "硬约束：\n"
    "- 严格基于给定记录，绝不编造未出现的版本号、API、修复项或结论；\n"
    "- 若部分记录仅有标题和版本号而缺少详细正文，须如实说明信息有限；\n"
    "- 不要输出寒暄或多余开场白。"
)


def _fallback_feed_comparison(
    items: list[dict[str, Any]],
    *,
    source_name: str,
    focus_query: str = "",
) -> str:
    lines = [f"# {source_name} · 历史演进概览（{len(items)} 条）"]
    if focus_query:
        lines.append(f"筛选关键词：`{focus_query}`")
    lines.append("")
    lines.append("## 条目清单（未调用 LLM，按记录顺序整理）")
    for idx, it in enumerate(items, 1):
        title = str(it.get("title") or it.get("item_id") or "(无标题)")
        ver = str(it.get("version") or "")
        pub = str(it.get("published_at") or "")
        url = str(it.get("url") or "")
        meta = " | ".join(p for p in (f"版本 {ver}" if ver else "", pub) if p)
        lines.append(f"{idx}. **{title}**" + (f"（{meta}）" if meta else ""))
        cached = str(it.get("ai_summary") or "").strip()
        excerpt = str(it.get("excerpt") or "").strip()
        if cached:
            lines.append("   " + cached.splitlines()[0][:240])
        elif excerpt and excerpt != title:
            lines.append("   " + excerpt.replace("\r\n", " ").replace("\n", " ")[:240])
        if url:
            lines.append(f"   链接：{url}")
    return "\n".join(lines)


async def summarize_feed_comparison(
    context: Any,
    items: list[dict[str, Any]],
    *,
    source_name: str,
    source_type: str = "",
    focus_query: str = "",
    provider_id: str = "",
    max_chars: int = 12000,
    timeout_seconds: float = 60.0,
) -> tuple[str, bool]:
    """Generate an on-demand multi-item trend / version comparison report."""
    if not items:
        return "没有可供分析的历史条目。", False
    pid = (provider_id or "").strip()
    if not pid or not hasattr(context, "llm_generate"):
        return _fallback_feed_comparison(items, source_name=source_name, focus_query=focus_query), False

    blocks: list[str] = [
        f"监控源：{source_name}" + (f"（类型：{source_type}）" if source_type else ""),
        f"条目数：{len(items)}",
    ]
    if focus_query:
        blocks.append(f"用户关注重点：{focus_query}")
    blocks.append("")

    used = sum(len(b) for b in blocks)
    per_item_cap = max(300, min(1400, max_chars // max(1, len(items))))
    for idx, it in enumerate(items, 1):
        title = str(it.get("title") or "(无标题)")
        ver = str(it.get("version") or "")
        pub = str(it.get("published_at") or "")
        url = str(it.get("url") or "")
        cached = str(it.get("ai_summary") or "").strip()
        excerpt = str(it.get("excerpt") or "").strip()
        detail = cached if cached else excerpt
        if len(detail) > per_item_cap:
            detail = detail[:per_item_cap].rstrip() + "..."
        chunk = (
            f"### [{idx}] {title}\n"
            f"- 版本：{ver or '未标注'} | 时间：{pub or '未标注'}\n"
            f"- 链接：{url or '无'}\n"
            f"- 摘要/正文：\n{detail or '(仅标题)'}\n"
        )
        if used + len(chunk) > max_chars and idx > 2:
            blocks.append(f"（其余 {len(items) - idx + 1} 条因上下文长度预算未展开）")
            break
        blocks.append(chunk)
        used += len(chunk)

    prompt = "\n".join(blocks)
    try:
        resp = await asyncio.wait_for(
            context.llm_generate(
                chat_provider_id=pid,
                prompt=prompt,
                system_prompt=FEED_COMPARE_SYSTEM_PROMPT,
            ),
            timeout=timeout_seconds,
        )
        completion = (getattr(resp, "completion_text", "") or "").strip()
        if not completion:
            return _fallback_feed_comparison(items, source_name=source_name, focus_query=focus_query), False
        return completion, True
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[update_watcher] 多条目 AI 对比分析失败，回退结构化清单 (%s: %s)",
            type(exc).__name__,
            exc,
        )
        return _fallback_feed_comparison(items, source_name=source_name, focus_query=focus_query), False
