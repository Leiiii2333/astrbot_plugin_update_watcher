"""Feishu Card JSON 2.0 builders and plain-text fallbacks for update digests and rule diffs."""

from __future__ import annotations

import re
from typing import Any

from .fetchers import FeedItem
from .summarizer import AI_FALLBACK_NOTE, SummaryResult


def extract_tu_badge(item: FeedItem) -> str:
    """Return a badge label for Team Updates or GitHub Release tags."""
    haystack = f"{item.title} {item.url}"
    match = re.search(r"(?:/tu-|Team\s+Update\s*|\bTU[-\s]*)(\d+)", haystack, re.IGNORECASE)
    if match:
        return f"TU {int(match.group(1)):02d}"
    if item.category == "github_releases" and item.version:
        return item.version[:24]
    return ""


def template_for_item(item: FeedItem) -> str:
    if item.category == "team_update":
        return "orange"
    if item.category == "rss":
        return "indigo"
    if item.category == "webpage":
        return "green"
    if item.category == "github_releases":
        return "violet"
    if item.category == "json_feed":
        return "wathet"
    return "blue"


def _markdown_excerpt(item: FeedItem, summary: SummaryResult, max_chars: int = 3000) -> str:
    cap = max_chars if summary.used_llm else min(max_chars, 1200)
    body = (summary.bullets or item.excerpt or item.title or "").strip()
    if len(body) > cap:
        body = body[:cap].rstrip() + "..."
    meta: list[str] = []
    if item.version:
        meta.append(f"版本：{item.version}")
    if item.published_at:
        meta.append(f"时间：{item.published_at}")
    lines: list[str] = []
    if summary.ai_attempted and not summary.used_llm:
        lines.append(AI_FALLBACK_NOTE)
    if meta:
        lines.append(" · ".join(meta))
    if body:
        lines.append(body)
    return "\n".join(lines)


def _category_badge(item: FeedItem) -> str:
    mapping = {
        "github_releases": "GitHub Release",
        "rss": "RSS",
        "json_feed": "JSON Feed",
        "webpage": "网页变更",
    }
    return mapping.get(item.category, "")


def _cover_element(cover_image_key: str) -> dict[str, Any] | None:
    if not cover_image_key:
        return None
    return {
        "tag": "img",
        "img_key": cover_image_key,
        "alt": {"tag": "plain_text", "content": "更新封面图"},
        "preview": True,
        "corner_radius": "6px",
    }


def _original_button(url: str, label: str = "查看原文", *, btn_type: str = "primary") -> dict[str, Any] | None:
    if not url or not url.startswith(("http://", "https://")):
        return None
    return {
        "tag": "button",
        "type": btn_type,
        "text": {"tag": "plain_text", "content": label},
        "behaviors": [{"type": "open_url", "default_url": url}],
    }


def build_item_card(
    item: FeedItem,
    summary: SummaryResult,
    *,
    source_name: str = "",
    cover_image_key: str = "",
    remaining: int = 0,
) -> dict[str, Any]:
    """Build a single-update Feishu Card JSON 2.0 payload."""
    title = source_name or item.source_key or "更新通知"
    badge = extract_tu_badge(item) or _category_badge(item)
    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": f"{title} · 更新通知"},
        "subtitle": {"tag": "plain_text", "content": item.title[:120]},
        "template": template_for_item(item),
    }
    tags: list[dict[str, Any]] = []
    if badge:
        tags.append({"tag": "text_tag", "text": {"tag": "plain_text", "content": badge}, "color": "blue"})
    if summary.used_llm:
        tags.append({"tag": "text_tag", "text": {"tag": "plain_text", "content": "AI 摘要"}, "color": "turquoise"})
    else:
        tags.append({"tag": "text_tag", "text": {"tag": "plain_text", "content": "原文摘录"}, "color": "neutral"})
    header["text_tag_list"] = tags[:3]
    elements: list[dict[str, Any]] = []
    cover = _cover_element(cover_image_key)
    if cover is not None:
        elements.append(cover)
    body_md = _markdown_excerpt(item, summary, max_chars=3000)
    if remaining > 0:
        body_md += f"\n\n另有 {remaining} 条更新，将在下次推送。"
    elements.append({"tag": "markdown", "content": body_md})
    btn_label = "查看 Release" if item.category == "github_releases" else "查看原文"
    button = _original_button(item.url, label=btn_label)
    if button is not None:
        elements.append({"tag": "column_set", "flex_mode": "flow", "columns": [{"tag": "column", "width": "auto", "elements": [button]}]})
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "header": header,
        "body": {"elements": elements},
    }


def build_digest_card(
    rows: list[tuple[FeedItem, SummaryResult]],
    *,
    source_name: str = "",
    remaining: int = 0,
    cover_image_key: str = "",
    title_suffix: str = "更新摘要",
) -> dict[str, Any]:
    """Build one Feishu Card JSON 2.0 digest containing multiple updates."""
    title = source_name or (rows[0][0].source_key if rows else "更新通知")
    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": f"{title} · {title_suffix}（{len(rows)} 条）"},
        "template": template_for_item(rows[0][0]) if rows else "blue",
    }
    elements: list[dict[str, Any]] = []
    cover = _cover_element(cover_image_key)
    if cover is not None:
        elements.append(cover)
    buttons: list[dict[str, Any]] = []
    for index, (item, summary) in enumerate(rows, 1):
        badge = extract_tu_badge(item)
        heading = f"**{index}. {item.title}**" + (f"  `{badge}`" if badge else "")
        body_md = _markdown_excerpt(item, summary, max_chars=700)
        elements.append({"tag": "markdown", "content": heading + "\n" + body_md})
        button = _original_button(item.url, label=f"原文 {index}")
        if button is not None:
            buttons.append({"tag": "column", "width": "auto", "elements": [button]})
    if remaining > 0:
        elements.append({"tag": "markdown", "content": f"另有 **{remaining}** 条更新未在本条展示，将在下次推送。"})
    if buttons:
        elements.append({"tag": "column_set", "flex_mode": "flow", "horizontal_spacing": "8px", "columns": buttons})
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "header": header,
        "body": {"elements": elements},
    }


def build_items_text(
    rows: list[tuple[FeedItem, SummaryResult]],
    *,
    source_name: str = "",
    remaining: int = 0,
) -> str:
    """Plain-text fallback used on non-Lark platforms or when card creation fails."""
    chunks = [summary.text for _, summary in rows]
    text = "\n\n──────────\n\n".join(chunk for chunk in chunks if chunk.strip())
    if remaining > 0:
        text += f"\n\n另有 {remaining} 条更新，将在下次推送。"
    return text


def build_preview_card(item: FeedItem, summary: SummaryResult, *, source_name: str = "") -> dict[str, Any]:
    return build_item_card(item, summary, source_name=source_name)


def build_rule_update_card(
    *,
    source_label: str,
    old_version: str,
    new_version: str,
    summary_text: str,
    counts: dict[str, Any],
    manual_url: str = "",
    tu_pdf_url: str = "",
    source_format: str = "",
    template: str = "blue",
    used_ai: bool = True,
    show_ai_fallback_note: bool = True,
) -> dict[str, Any]:
    """Member-friendly Feishu Card JSON 2.0 notification with dual official links."""
    added = int(counts.get("added") or 0)
    modified = int(counts.get("modified") or 0)
    removed = int(counts.get("removed") or 0)
    fmt = (source_format or "").strip().upper()
    tags: list[dict[str, Any]] = []
    if fmt in ("HTML", "PDF"):
        tags.append({"tag": "text_tag", "text": {"tag": "plain_text", "content": fmt}, "color": "turquoise"})
    if used_ai:
        tags.append({"tag": "text_tag", "text": {"tag": "plain_text", "content": "AI 摘要"}, "color": "blue"})
    if added + modified + removed > 0:
        parts: list[str] = []
        if added > 0:
            parts.append(f"+{added} 新增")
        if modified > 0:
            parts.append(f"~{modified} 修改")
        if removed > 0:
            parts.append(f"-{removed} 删除")
        if len(tags) + len(parts) <= 3:
            if added > 0:
                tags.append({"tag": "text_tag", "text": {"tag": "plain_text", "content": f"+{added} 新增"}, "color": "green"})
            if modified > 0:
                tags.append({"tag": "text_tag", "text": {"tag": "plain_text", "content": f"{modified} 修改"}, "color": "blue"})
            if removed > 0:
                tags.append({"tag": "text_tag", "text": {"tag": "plain_text", "content": f"{removed} 删除"}, "color": "red"})
        else:
            tags.append({"tag": "text_tag", "text": {"tag": "plain_text", "content": " ".join(parts)}, "color": "green"})
    elif not used_ai:
        tags.append({"tag": "text_tag", "text": {"tag": "plain_text", "content": "当前基线"}, "color": "blue"})

    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": f"{source_label} · 规则更新"},
        "subtitle": {"tag": "plain_text", "content": f"{old_version} → {new_version}"},
        "template": template,
        "text_tag_list": tags[:3],
    }
    body = (summary_text or "").strip()[:5000]
    if not used_ai and show_ai_fallback_note:
        body = "（AI 摘要暂不可用，以下为本地分类摘要）\n" + body
    if added + modified + removed > 0:
        body = f"{body}\n\n**变更统计**：新增 {added} 条 · 修改 {modified} 条 · 删除 {removed} 条"
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": body},
    ]

    btn_columns: list[dict[str, Any]] = []
    manual_label = f"查看新版手册 ({fmt})" if fmt in ("HTML", "PDF") else "查看新版手册"
    btn_manual = _original_button(manual_url, label=manual_label, btn_type="primary")
    if btn_manual is not None:
        btn_columns.append({"tag": "column", "width": "auto", "elements": [btn_manual]})
    btn_tu = _original_button(tu_pdf_url, label="当期官方 Team Update PDF", btn_type="default")
    if btn_tu is not None:
        btn_columns.append({"tag": "column", "width": "auto", "elements": [btn_tu]})
    if btn_columns:
        elements.append({
            "tag": "column_set",
            "flex_mode": "flow",
            "horizontal_spacing": "8px",
            "columns": btn_columns,
        })

    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "header": header,
        "body": {"elements": elements},
    }


def build_rule_update_text(
    *,
    source_label: str,
    old_version: str,
    new_version: str,
    summary_text: str,
    counts: dict[str, Any],
    manual_url: str = "",
    tu_pdf_url: str = "",
    source_format: str = "",
    used_ai: bool = True,
    show_ai_fallback_note: bool = True,
) -> str:
    fmt_tag = f" [{source_format.upper()}]" if source_format else ""
    added = int(counts.get("added") or 0)
    modified = int(counts.get("modified") or 0)
    removed = int(counts.get("removed") or 0)
    lines = [
        f"【规则更新】{source_label}{fmt_tag} {old_version} → {new_version}",
    ]
    if added + modified + removed > 0:
        lines.append(f"新增 {added} 条 | 修改 {modified} 条 | 删除 {removed} 条")
    if not used_ai and show_ai_fallback_note:
        lines.append("（AI 摘要暂不可用，以下为本地分类摘要）")
    lines.append("")
    lines.append((summary_text or "").strip())
    if manual_url:
        lines.append("")
        lines.append(f"新版手册：{manual_url}")
    if tu_pdf_url:
        lines.append(f"官方 Team Update PDF：{tu_pdf_url}")
    return "\n".join(lines)
