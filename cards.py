"""Feishu Card JSON 2.0 builders and plain-text fallbacks for update digests."""

from __future__ import annotations

import re
from typing import Any

from .fetchers import FeedItem
from .summarizer import SummaryResult


def extract_tu_badge(item: FeedItem) -> str:
    """Return an FTC ``TU NN`` badge label when the item is a Team Update."""
    haystack = f"{item.title} {item.url}"
    match = re.search(r"(?:/tu-|Team\s+Update\s*|\bTU[-\s]*)(\d+)", haystack, re.IGNORECASE)
    if not match:
        return ""
    return f"TU {int(match.group(1)):02d}"


def template_for_item(item: FeedItem) -> str:
    if item.category == "team_update":
        return "orange"
    if item.category == "rss":
        return "indigo"
    if item.category == "webpage":
        return "green"
    return "blue"


def _markdown_excerpt(item: FeedItem, summary: SummaryResult, max_chars: int = 1200) -> str:
    body = (summary.bullets or item.excerpt or item.title or "").strip()
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "..."
    meta: list[str] = []
    if item.version:
        meta.append(f"版本：{item.version}")
    if item.published_at:
        meta.append(f"时间：{item.published_at}")
    prefix = (" · ".join(meta) + "\n") if meta else ""
    return prefix + body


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


def _original_button(url: str, label: str = "查看原文") -> dict[str, Any] | None:
    if not url or not url.startswith(("http://", "https://")):
        return None
    return {
        "tag": "button",
        "type": "primary",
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
    badge = extract_tu_badge(item)
    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": f"{title} · 更新通知"},
        "subtitle": {"tag": "plain_text", "content": item.title[:120]},
        "template": template_for_item(item),
    }
    if badge:
        header["text_tag_list"] = [
            {"tag": "text_tag", "text": {"tag": "plain_text", "content": badge}, "color": "blue"}
        ]
    elements: list[dict[str, Any]] = []
    cover = _cover_element(cover_image_key)
    if cover is not None:
        elements.append(cover)
    body_md = _markdown_excerpt(item, summary)
    if remaining > 0:
        body_md += f"\n\n另有 {remaining} 条更新，将在下次推送。"
    elements.append({"tag": "markdown", "content": body_md})
    button = _original_button(item.url)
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
) -> dict[str, Any]:
    """Build one Feishu Card JSON 2.0 digest containing multiple updates."""
    title = source_name or (rows[0][0].source_key if rows else "更新通知")
    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": f"{title} · 更新摘要（{len(rows)} 条）"},
        "template": "blue",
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
    template: str = "blue",
    used_ai: bool = True,
) -> dict[str, Any]:
    """Feishu Card JSON 2.0 notification for a comparable FTC/FRC manual update."""
    added = int(counts.get("added") or 0)
    modified = int(counts.get("modified") or 0)
    removed = int(counts.get("removed") or 0)
    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": f"{source_label} · 规则更新"},
        "subtitle": {"tag": "plain_text", "content": f"{old_version} → {new_version}"},
        "template": template,
        "text_tag_list": [
            {"tag": "text_tag", "text": {"tag": "plain_text", "content": f"+{added} 新增"}, "color": "green"},
            {"tag": "text_tag", "text": {"tag": "plain_text", "content": f"{modified} 修改"}, "color": "blue"},
            {"tag": "text_tag", "text": {"tag": "plain_text", "content": f"{removed} 删除"}, "color": "red"},
        ],
    }
    body = (summary_text or "").strip()[:5000]
    if not used_ai:
        body = "（AI 摘要暂不可用，以下为本地确定性摘要）\n" + body
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": body},
    ]
    if manual_url and manual_url.startswith(("http://", "https://")):
        elements.append({"tag": "column_set", "flex_mode": "flow", "columns": [{"tag": "column", "width": "auto", "elements": [{"tag": "button", "type": "primary", "text": {"tag": "plain_text", "content": "查看新版规则"}, "behaviors": [{"type": "open_url", "default_url": manual_url}]}]}]})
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
    used_ai: bool = True,
) -> str:
    lines = [
        f"【规则更新】{source_label} {old_version} → {new_version}",
        f"新增 {counts.get('added', 0)} 条 | 修改 {counts.get('modified', 0)} 条 | 删除 {counts.get('removed', 0)} 条",
    ]
    if not used_ai:
        lines.append("（AI 摘要暂不可用，以下为本地确定性摘要）")
    lines.append(""); lines.append((summary_text or "").strip())
    if manual_url:
        lines.append(""); lines.append(f"新版规则：{manual_url}")
    return "\n".join(lines)
