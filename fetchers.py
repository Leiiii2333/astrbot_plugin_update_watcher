"""Async feed fetchers for RSS/Atom, JSON Feed, GitHub Releases, and webpages."""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import ipaddress
import json
import logging
import re
import socket
import struct
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import feedparser
import httpx
from bs4 import BeautifulSoup

DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; AstrBotUpdateWatcher/3.0)"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024  # streaming cap for HTML/RSS/JSON responses
MAX_REDIRECTS = 5
logger = logging.getLogger(__name__)

_UTC8 = timezone(timedelta(hours=8))
_ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})
_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
        "metadata.goog",
    }
)
_BLOCKED_HOST_SUFFIXES: tuple[str, ...] = (".localhost", ".local", ".internal")
_BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)
# RFC 2544 space used by Clash/Mihomo fake-ip TUN DNS; allowed only for DNS results, never raw IP literals.
_FAKE_IP_DNS_NETWORK = ipaddress.ip_network("198.18.0.0/15")


class SSRFBlockedError(ValueError):
    """Raised when a watched URL violates the SSRF security policy."""


class ResponseTooLargeError(ValueError):
    """Raised when a response body exceeds the streaming size limit."""


def _normalize_host(raw_host: str) -> str:
    host = (raw_host or "").strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host.rstrip(".")


def _is_blocked_hostname(host: str) -> bool:
    return host in _BLOCKED_HOSTNAMES or any(host.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES)


def _try_parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


_TRACKING_PARAMS = frozenset({
    "spm", "from", "share_token", "vd_source", "fbclid", "gclid", "yclid",
    "mc_cid", "mc_eid", "ref", "ref_src", "source", "feature", "si", "igshid",
    "_hsenc", "_hsmi", "mkt_tok", "scm", "nsukey", "wxshare_count",
    "share_source", "share_medium", "share_plat", "share_tag", "timestamp",
})
_TRACKING_PREFIXES = ("utm_", "pk_", "mtm_")

MIN_COVER_WIDTH = 320
MIN_COVER_HEIGHT = 120
_LOW_QUALITY_COVER_HOSTS: frozenset[str] = frozenset({
    "avatars.githubusercontent.com",
    "gravatar.com",
    "www.gravatar.com",
    "secure.gravatar.com",
    "img.shields.io",
    "shields.io",
    "badgen.net",
    "codecov.io",
})
_LOW_QUALITY_COVER_PATH_HINTS: tuple[str, ...] = (
    "/avatar/",
    "/avatars/",
    "/favicon",
    "/emoji/",
    "/badges/",
    "badge.svg",
)


def _parse_positive_int(raw: Any) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip().lower().removesuffix("px")
    if not text.isdigit():
        return None
    val = int(text)
    return val if val > 0 else None


def is_low_quality_cover_url(url: str, *, width: Any = None, height: Any = None) -> bool:
    """Return True for avatars, tiny thumbnails, badges, and vector/icon URLs unsuitable as card covers."""
    raw = (url or "").strip()
    if not raw:
        return True
    parsed = urlsplit(raw)
    host = _normalize_host(parsed.hostname or "")
    path_lower = (parsed.path or "").lower()
    if host in _LOW_QUALITY_COVER_HOSTS:
        return True
    if path_lower.endswith((".svg", ".ico")):
        return True
    if any(hint in path_lower for hint in _LOW_QUALITY_COVER_PATH_HINTS):
        return True
    w = _parse_positive_int(width)
    h = _parse_positive_int(height)
    if (w is not None and w < MIN_COVER_WIDTH) or (h is not None and h < MIN_COVER_HEIGHT):
        return True
    return False


def probe_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Inspect PNG/JPEG/GIF/WebP header bytes and return ``(width, height)`` without external dependencies."""
    if not data or len(data) < 10:
        return None
    # PNG
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return (w, h) if w > 0 and h > 0 else None
    # GIF
    if data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        return (w, h) if w > 0 and h > 0 else None
    # WebP
    if data[:4] == b"RIFF" and len(data) >= 30 and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X":
            w = int.from_bytes(data[24:27], "little") + 1
            h = int.from_bytes(data[27:30], "little") + 1
            return (w, h) if w > 0 and h > 0 else None
        if chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
            h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
            return (w, h) if w > 0 and h > 0 else None
        if chunk == b"VP8L" and data[20] == 0x2F:
            bits = struct.unpack("<I", data[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return (w, h) if w > 0 and h > 0 else None
        return None
    # JPEG
    if data[:2] == b"\xff\xd8":
        pos = 2
        total = len(data)
        while pos + 4 <= total:
            while pos < total and data[pos] != 0xFF:
                pos += 1
            while pos < total and data[pos] == 0xFF:
                pos += 1
            if pos >= total:
                break
            marker = data[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if pos + 2 > total:
                break
            seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > total:
                break
            if (0xC0 <= marker <= 0xCF) and marker not in (0xC4, 0xC8, 0xCC):
                if seg_len >= 7:
                    h, w = struct.unpack(">HH", data[pos + 3 : pos + 7])
                    return (w, h) if w > 0 and h > 0 else None
                break
            pos += seg_len
    return None


def clean_tracking_params(url: str) -> str:
    """Strip common tracking query parameters (utm_*/spm/fbclid/...) from a URL."""
    text = (url or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if not parts.query:
        return text
    kept: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        low = key.lower()
        if low in _TRACKING_PARAMS or low.startswith(_TRACKING_PREFIXES):
            continue
        kept.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))


def validate_css_selector(selector: str) -> str:
    """Validate and normalize a CSS selector for webpage subscriptions."""
    text = (selector or "").strip()
    if len(text) > 200:
        raise ValueError("CSS 选择器过长（最多 200 字符）。")
    if text:
        try:
            BeautifulSoup("<div></div>", "html.parser").select(text)
        except Exception as exc:  # noqa: BLE001 - soupsieve raises several error types
            raise ValueError(f"无效的 CSS 选择器: {exc}") from exc
    return text


_GITHUB_SLUG_PART_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def parse_github_repo(url_or_slug: str) -> tuple[str, str]:
    """Parse ``owner/repo`` or a GitHub repo/releases URL into ``(owner, repo)``."""
    raw = (url_or_slug or "").strip()
    if not raw:
        raise ValueError("请提供 GitHub 仓库地址或 owner/repo。")
    if "://" in raw:
        parts = urlsplit(raw)
        host = _normalize_host(parts.hostname or "")
        segments = [seg for seg in (parts.path or "").split("/") if seg]
        if host in ("github.com", "www.github.com") and len(segments) >= 2:
            owner, repo = segments[0], segments[1]
        elif host == "api.github.com" and len(segments) >= 3 and segments[0].lower() == "repos":
            owner, repo = segments[1], segments[2]
        else:
            raise ValueError("GitHub Releases 仅支持 github.com/<owner>/<repo> 或 owner/repo 格式。")
    else:
        segments = [seg for seg in raw.strip("/").split("/") if seg]
        if len(segments) < 2:
            raise ValueError("GitHub Releases 格式应为 owner/repo 或 https://github.com/owner/repo。")
        owner, repo = segments[0], segments[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo or not _GITHUB_SLUG_PART_RE.match(owner) or not _GITHUB_SLUG_PART_RE.match(repo):
        raise ValueError("GitHub owner/repo 名称格式无效。")
    return owner, repo


def normalize_github_releases_url(url_or_slug: str) -> str:
    """Return canonical ``https://github.com/<owner>/<repo>/releases`` URL."""
    owner, repo = parse_github_repo(url_or_slug)
    return f"https://github.com/{owner}/{repo}/releases"


def parse_http_datetime(raw: str) -> datetime | None:
    """Parse an HTTP-date header (e.g. ``Last-Modified``) to an aware UTC datetime."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_published_utc8(parsed_time: Any) -> tuple[str, float | None]:
    """Return ``(UTC+8 formatted string, UTC timestamp)`` for feedparser time tuples."""
    if not parsed_time:
        return "", None
    try:
        stamp = float(calendar.timegm(tuple(parsed_time)[:9]))
        formatted = datetime.fromtimestamp(stamp, tz=_UTC8).strftime("%Y-%m-%d %H:%M")
        return formatted, stamp
    except (TypeError, ValueError, OverflowError):
        return "", None


def _format_iso_utc8(raw_date: str) -> tuple[str, float | None]:
    """Parse an ISO-8601 / RFC-3339 date string into ``(UTC+8 formatted, UTC stamp)``."""
    text = (raw_date or "").strip()
    if not text:
        return "", None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        dt_http = parse_http_datetime(raw_date)
        if dt_http is None:
            return "", None
        dt = dt_http
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    stamp = dt.timestamp()
    formatted = dt.astimezone(_UTC8).strftime("%Y-%m-%d %H:%M")
    return formatted, stamp


def _is_blocked_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_fake_ip_dns: bool = False,
) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_ip(ip.ipv4_mapped, allow_fake_ip_dns=allow_fake_ip_dns)
    if allow_fake_ip_dns and ip.version == 4 and ip in _FAKE_IP_DNS_NETWORK:
        return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    return any(ip.version == net.version and ip in net for net in _BLOCKED_NETWORKS)


async def _resolve_host_ips(
    host: str,
    *,
    timeout_seconds: float = 5.0,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, None, type=socket.SOCK_STREAM),
            timeout=timeout_seconds,
        )
    except TimeoutError as exc:
        raise SSRFBlockedError(f"DNS 解析超时，已拒绝访问: {host}") from exc
    except OSError as exc:
        raise SSRFBlockedError(f"DNS 解析失败，已拒绝访问: {host} ({exc})") from exc

    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0])
        if "%" in raw_ip:
            raw_ip = raw_ip.split("%", 1)[0]
        if raw_ip in seen:
            continue
        seen.add(raw_ip)
        parsed = _try_parse_ip(raw_ip)
        if parsed is not None:
            ips.append(parsed)
    if not ips:
        raise SSRFBlockedError(f"域名未返回有效 IP，已拒绝访问: {host}")
    return ips


async def validate_url(
    url: str,
    *,
    resolver: Callable[[str], Any] | None = None,
) -> str:
    """Validate that a URL uses http/https and resolves only to allowed IPs."""
    cleaned = (url or "").strip()
    if not cleaned:
        raise SSRFBlockedError("URL 不能为空。")
    parts = urlsplit(cleaned)
    scheme = (parts.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise SSRFBlockedError(f"仅允许 http/https 协议，已拦截: {scheme or 'unknown'}://")
    if parts.username is not None or parts.password is not None:
        raise SSRFBlockedError("禁止使用包含用户名或密码的 URL。")
    host = _normalize_host(parts.hostname or "")
    if not host:
        raise SSRFBlockedError("URL 缺少有效主机名。")
    if _is_blocked_hostname(host):
        raise SSRFBlockedError(f"已拦截受保护的本地/内网主机名: {host}")

    literal_ip = _try_parse_ip(host)
    if literal_ip is not None:
        if _is_blocked_ip(literal_ip, allow_fake_ip_dns=False):
            raise SSRFBlockedError(f"已拦截内网/保留 IP 地址: {literal_ip}")
        return cleaned

    if resolver is not None:
        resolved_raw = await resolver(host)
        ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for item in resolved_raw:
            parsed = (
                item
                if isinstance(item, (ipaddress.IPv4Address, ipaddress.IPv6Address))
                else _try_parse_ip(str(item))
            )
            if parsed is not None:
                ips.append(parsed)
        if not ips:
            raise SSRFBlockedError(f"域名未返回有效 IP，已拒绝访问: {host}")
    else:
        ips = await _resolve_host_ips(host)

    for ip in ips:
        if _is_blocked_ip(ip, allow_fake_ip_dns=True):
            raise SSRFBlockedError(f"域名 {host} 解析到受保护地址 {ip}，已拦截。")
    return cleaned


_SPACE_RE = re.compile(r"\s+")


@dataclass(slots=True)
class FeedItem:
    """Normalized update entry across all fetcher types."""

    source_key: str
    item_id: str
    title: str
    url: str
    version: str = ""
    published_at: str = ""
    content_hash: str = ""
    excerpt: str = ""
    category: str = ""
    image_url: str = ""


@dataclass(slots=True)
class FetchResult:
    """Result of fetching a feed/page source."""

    items: list[FeedItem]
    not_modified: bool = False
    etag: str = ""
    last_modified: str = ""
    content_hash: str = ""
    status_code: int = 200
    final_url: str = ""


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


def _collapse_ws(text: str) -> str:
    return _SPACE_RE.sub(" ", (text or "").strip())


def _html_to_text(raw_html: str, max_chars: int = 5000) -> str:
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = _collapse_ws(soup.get_text(" ", strip=True))
    return text[:max_chars]


def resolve_proxy(plugin_proxy: str = "", data_dir: Path | None = None) -> str:
    """Resolve effective HTTP proxy: explicit plugin setting else AstrBot cmd_config.json."""
    explicit = (plugin_proxy or "").strip()
    if explicit:
        return explicit
    candidates: list[Path] = []
    if data_dir is not None:
        candidates.append(Path(data_dir) / "cmd_config.json")
    candidates.append(Path("data") / "cmd_config.json")
    for cfg_path in candidates:
        if not cfg_path.is_file():
            continue
        try:
            obj = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            global_proxy = str(obj.get("http_proxy", "") or "").strip()
            if global_proxy:
                return global_proxy
        except (OSError, ValueError, TypeError):
            continue
    return ""


def parse_rss_feed(
    content: bytes,
    *,
    url: str,
    source_key: str,
    max_excerpt_chars: int = 2000,
    category: str = "rss",
) -> FetchResult:
    """Parse RSS/Atom bytes (sync; call via ``asyncio.to_thread`` from async code)."""
    parsed = feedparser.parse(content)
    if getattr(parsed, "bozo", False):
        logger.warning("RSS 解析告警（bozo）%s: %s", url, getattr(parsed, "bozo_exception", ""))
    feed_title = _collapse_ws(getattr(parsed.feed, "title", "") or "")
    rows: list[tuple[float, int, FeedItem]] = []
    seen_ids: set[str] = set()
    seen_links: set[str] = set()
    for order, entry in enumerate(parsed.entries):
        title = _collapse_ws(str(entry.get("title", "") or "(无标题)"))
        link = clean_tracking_params(str(entry.get("link", "") or url).strip()) or url
        parsed_time = entry.get("published_parsed") or entry.get("updated_parsed")
        formatted, stamp = _format_published_utc8(parsed_time)
        published = formatted or _collapse_ws(str(entry.get("published") or entry.get("updated") or ""))
        raw_id = str(entry.get("id") or entry.get("guid") or link).strip()
        if not raw_id:
            raw_id = f"{title}|{published}"
        prefix = "ghrel" if category == "github_releases" else "rss"
        item_id = f"{prefix}:{_sha256_hex(raw_id)[:16]}"
        if item_id in seen_ids or (link and link in seen_links):
            continue
        seen_ids.add(item_id)
        if link:
            seen_links.add(link)
        raw_summary = ""
        if entry.get("summary"):
            raw_summary = str(entry.get("summary"))
        elif entry.get("content"):
            content_list = entry.get("content")
            if isinstance(content_list, list) and content_list:
                raw_summary = str(content_list[0].get("value", ""))
        excerpt = _html_to_text(raw_summary, max_chars=max_excerpt_chars)
        image_url = ""
        # GitHub releases.atom attaches 30x30/60x60 author avatars in media:thumbnail;
        # skip media_thumbnail for github_releases so avatars are never stretched into covers.
        media_keys = ("media_content",) if category == "github_releases" else ("media_content", "media_thumbnail")
        for media_key in media_keys:
            media = entry.get(media_key)
            if isinstance(media, list):
                for candidate in media:
                    if isinstance(candidate, dict) and candidate.get("url"):
                        cand_url = urljoin(link, str(candidate["url"]).strip())
                        if not is_low_quality_cover_url(
                            cand_url,
                            width=candidate.get("width"),
                            height=candidate.get("height"),
                        ):
                            image_url = cand_url
                            break
            if image_url:
                break
        if not image_url:
            for enc in entry.get("enclosures") or []:
                if isinstance(enc, dict) and str(enc.get("type") or "").startswith("image/") and enc.get("href"):
                    cand_url = urljoin(link, str(enc["href"]).strip())
                    if not is_low_quality_cover_url(cand_url):
                        image_url = cand_url
                        break
        if not image_url:
            for img_tag in re.finditer(r"<img\b[^>]*>", raw_summary, re.IGNORECASE):
                tag_str = img_tag.group(0)
                src_m = re.search(r"""\bsrc=["']([^"']+)["']""", tag_str, re.IGNORECASE)
                if not src_m:
                    continue
                w_m = re.search(r"""\bwidth=["']?(\d+)""", tag_str, re.IGNORECASE)
                h_m = re.search(r"""\bheight=["']?(\d+)""", tag_str, re.IGNORECASE)
                cand_url = urljoin(link, src_m.group(1).strip())
                if not is_low_quality_cover_url(
                    cand_url,
                    width=w_m.group(1) if w_m else None,
                    height=h_m.group(1) if h_m else None,
                ):
                    image_url = cand_url
                    break
        content_hash = _sha256_hex(f"{title}|{link}|{published}|{excerpt[:300]}")
        rows.append((
            stamp if stamp is not None else -1.0,
            order,
            FeedItem(
                source_key=source_key,
                item_id=item_id,
                title=title,
                url=link,
                version=feed_title,
                published_at=published,
                content_hash=content_hash,
                excerpt=excerpt,
                category=category,
                image_url=image_url,
            ),
        ))
    rows.sort(key=lambda row: (row[0], -row[1]), reverse=True)
    items = [row[2] for row in rows]
    return FetchResult(
        items=items,
        not_modified=False,
        content_hash=_sha256_hex("|".join(i.content_hash for i in items)),
        status_code=200,
    )


def parse_json_feed(
    content: bytes,
    *,
    url: str,
    source_key: str,
    max_excerpt_chars: int = 2000,
) -> FetchResult:
    """Parse JSON Feed 1.0/1.1 bytes into normalized ``FetchResult``."""
    try:
        data = json.loads(content.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise ValueError(f"JSON Feed 解析失败: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("JSON Feed 缺少有效的 items 数组。")

    feed_title = _collapse_ws(str(data.get("title") or ""))
    home_url = str(data.get("home_page_url") or url).strip() or url
    rows: list[tuple[float, int, FeedItem]] = []
    seen_ids: set[str] = set()
    seen_links: set[str] = set()

    for order, entry in enumerate(data.get("items") or []):
        if not isinstance(entry, dict):
            continue
        raw_link = str(entry.get("url") or entry.get("external_url") or home_url).strip()
        link = clean_tracking_params(urljoin(home_url, raw_link)) or url
        title = _collapse_ws(str(entry.get("title") or ""))
        content_text = str(entry.get("content_text") or "").strip()
        content_html = str(entry.get("content_html") or "").strip()
        summary = str(entry.get("summary") or "").strip()
        if content_text:
            excerpt = _collapse_ws(content_text)[:max_excerpt_chars]
        elif content_html:
            excerpt = _html_to_text(content_html, max_chars=max_excerpt_chars)
        else:
            excerpt = _collapse_ws(summary)[:max_excerpt_chars]
        if not title:
            title = (excerpt[:80] or "(无标题)").strip()

        raw_date = str(entry.get("date_published") or entry.get("date_modified") or "").strip()
        formatted, stamp = _format_iso_utc8(raw_date)
        published = formatted or raw_date

        raw_id = str(entry.get("id") or link or f"{title}|{published}").strip()
        item_id = f"jf:{_sha256_hex(raw_id)[:16]}"
        if item_id in seen_ids or (link and link != home_url and link in seen_links):
            continue
        seen_ids.add(item_id)
        if link:
            seen_links.add(link)

        raw_image = str(entry.get("image") or entry.get("banner_image") or "").strip()
        cand_image = urljoin(link, raw_image) if raw_image else ""
        image_url = "" if is_low_quality_cover_url(cand_image) else cand_image
        content_hash = _sha256_hex(f"{title}|{link}|{published}|{excerpt[:300]}")
        rows.append((
            stamp if stamp is not None else -1.0,
            order,
            FeedItem(
                source_key=source_key,
                item_id=item_id,
                title=title,
                url=link,
                version=feed_title,
                published_at=published,
                content_hash=content_hash,
                excerpt=excerpt,
                category="json_feed",
                image_url=image_url,
            ),
        ))

    rows.sort(key=lambda row: (row[0], -row[1]), reverse=True)
    items = [row[2] for row in rows]
    return FetchResult(
        items=items,
        not_modified=False,
        content_hash=_sha256_hex("|".join(i.content_hash for i in items)),
        status_code=200,
    )


def parse_github_releases_json(
    content: bytes,
    *,
    owner: str,
    repo: str,
    source_key: str,
    max_excerpt_chars: int = 2000,
) -> FetchResult:
    """Parse GitHub REST API ``/repos/{owner}/{repo}/releases`` JSON array."""
    try:
        data = json.loads(content.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise ValueError(f"GitHub Releases JSON 解析失败: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError("GitHub Releases 响应不是列表。")

    rows: list[tuple[float, int, FeedItem]] = []
    seen_ids: set[str] = set()
    repo_label = f"{owner}/{repo}"
    default_url = f"https://github.com/{owner}/{repo}/releases"

    for order, rel in enumerate(data):
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        name = _collapse_ws(str(rel.get("name") or tag or "(未命名版本)"))
        if tag and tag.lower() not in name.lower():
            title = f"{name} ({tag})"
        else:
            title = name
        if rel.get("prerelease"):
            title = f"[Pre-release] {title}"
        link = clean_tracking_params(str(rel.get("html_url") or default_url).strip()) or default_url
        raw_date = str(rel.get("published_at") or rel.get("created_at") or "").strip()
        formatted, stamp = _format_iso_utc8(raw_date)
        published = formatted or raw_date
        body = str(rel.get("body") or "").strip()
        excerpt = _collapse_ws(body)[:max_excerpt_chars]
        rel_id = str(rel.get("id") or tag or link).strip()
        item_id = f"ghrel:{_sha256_hex(f'{repo_label}:{rel_id}')[:16]}"
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)
        content_hash = _sha256_hex(f"{title}|{tag}|{link}|{published}|{excerpt[:300]}")
        rows.append((
            stamp if stamp is not None else -1.0,
            order,
            FeedItem(
                source_key=source_key,
                item_id=item_id,
                title=title,
                url=link,
                version=tag or repo_label,
                published_at=published,
                content_hash=content_hash,
                excerpt=excerpt,
                category="github_releases",
            ),
        ))

    rows.sort(key=lambda row: (row[0], -row[1]), reverse=True)
    items = [row[2] for row in rows]
    return FetchResult(
        items=items,
        not_modified=False,
        content_hash=_sha256_hex("|".join(i.content_hash for i in items)),
        status_code=200,
    )


def _extract_webpage_snapshot(raw_html: str, page_url: str, css_selector: str = "") -> tuple[str, str, list[str]]:
    """Blocking BeautifulSoup extraction for one webpage (run in a worker thread)."""
    soup = BeautifulSoup(raw_html, "html.parser")
    page_title = _collapse_ws(soup.title.get_text(" ", strip=True)) if soup.title else page_url
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    selector = validate_css_selector(css_selector)
    links: list[str] = []
    if selector:
        matched = soup.select(selector)
        parts: list[str] = []
        for el in matched:
            parts.append(_collapse_ws(el.get_text(" ", strip=True)))
            for a in el.find_all("a", href=True):
                links.append(urljoin(page_url, str(a["href"])))
        extracted = "\n".join(p for p in parts if p).strip()
    else:
        root = soup.find("main") or soup.find("article") or soup.body or soup
        extracted = _collapse_ws(root.get_text(" ", strip=True))
    return page_title, extracted, links


class UpdateFetcher:
    """Reusable async HTTP fetcher supporting proxy fallback, retries, and MockTransport."""

    def __init__(
        self,
        *,
        proxy: str = "",
        timeout_seconds: float = 20.0,
        request_attempts: int = 2,
        user_agent: str = DEFAULT_USER_AGENT,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Callable[[str], Any] | None = None,
    ) -> None:
        self.proxy = (proxy or "").strip()
        self.timeout_seconds = max(5.0, float(timeout_seconds))
        self.request_attempts = max(1, min(5, int(request_attempts)))
        self.user_agent = user_agent or DEFAULT_USER_AGENT
        self._transport = transport
        self._resolver = resolver
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            kwargs: dict[str, Any] = {
                "follow_redirects": False,
                "timeout": httpx.Timeout(self.timeout_seconds),
                "headers": {"User-Agent": self.user_agent},
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            elif self.proxy:
                kwargs["proxy"] = self.proxy
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def close(self) -> None:
        """Close the underlying ``httpx.AsyncClient``."""
        client = self._client
        self._client = None
        if client is not None and not client.is_closed:
            await client.aclose()

    @staticmethod
    async def _read_limited(raw: httpx.Response, max_bytes: int = MAX_RESPONSE_BYTES) -> httpx.Response:
        """Read a streaming response into memory with a hard byte cap."""
        content_length = raw.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > max_bytes:
            raise ResponseTooLargeError(f"响应体超过上限 {max_bytes} 字节（content-length={content_length}）。")
        buf = bytearray()
        async for chunk in raw.aiter_bytes():
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ResponseTooLargeError(f"响应体超过上限 {max_bytes} 字节，已中止读取。")
        # ``aiter_bytes`` already decoded Content-Encoding. Drop those headers so
        # the reconstructed Response is not decoded a second time (gzip/br).
        headers = [
            (key, value)
            for key, value in raw.headers.raw
            if key.lower() not in (b"content-encoding", b"content-length")
        ]
        return httpx.Response(
            status_code=raw.status_code,
            headers=headers,
            content=bytes(buf),
            request=raw.request,
            extensions=raw.extensions,
        )

    async def _request_head(
        self,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """HEAD with SSRF-safe manual redirects and transient retries (does not raise on 4xx)."""
        client = self._get_client()
        headers = dict(extra_headers or {})
        last_exc: Exception | None = None
        for attempt in range(1, self.request_attempts + 1):
            try:
                current = await validate_url(url, resolver=self._resolver)
                resp: httpx.Response | None = None
                retry_status = False
                for _ in range(MAX_REDIRECTS + 1):
                    await validate_url(current, resolver=self._resolver)
                    raw = await client.head(current, headers=headers, follow_redirects=False)
                    if raw.status_code in _REDIRECT_STATUSES:
                        loc = (raw.headers.get("location") or "").strip()
                        if not loc:
                            raise SSRFBlockedError("重定向响应缺少 Location。")
                        current = await validate_url(urljoin(current, loc), resolver=self._resolver)
                        continue
                    if raw.status_code >= 500 and attempt < self.request_attempts:
                        retry_status = True
                    else:
                        resp = raw
                    break
                if retry_status:
                    await asyncio.sleep(0.5 * attempt)
                    continue
                if resp is None:
                    raise SSRFBlockedError(f"重定向次数超过上限 ({MAX_REDIRECTS})。")
                return resp
            except SSRFBlockedError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self.request_attempts:
                    await asyncio.sleep(0.5 * attempt)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    async def _request_get(
        self,
        url: str,
        *,
        etag: str = "",
        last_modified: str = "",
        max_bytes: int = MAX_RESPONSE_BYTES,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """GET with SSRF-safe manual redirects, retries, and a streaming size cap."""
        client = self._get_client()
        headers: dict[str, str] = dict(extra_headers or {})
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        last_exc: Exception | None = None
        for attempt in range(1, self.request_attempts + 1):
            try:
                current = await validate_url(url, resolver=self._resolver)
                built: httpx.Response | None = None
                retry_status = False
                for _ in range(MAX_REDIRECTS + 1):
                    await validate_url(current, resolver=self._resolver)
                    async with client.stream("GET", current, headers=headers, follow_redirects=False) as raw:
                        if raw.status_code in _REDIRECT_STATUSES:
                            loc = (raw.headers.get("location") or "").strip()
                            if not loc:
                                raise SSRFBlockedError("重定向响应缺少 Location。")
                            current = await validate_url(urljoin(current, loc), resolver=self._resolver)
                            continue
                        if raw.status_code >= 500 and attempt < self.request_attempts:
                            retry_status = True
                        else:
                            built = await self._read_limited(raw, max_bytes)
                    break
                if retry_status:
                    await asyncio.sleep(0.5 * attempt)
                    continue
                if built is None:
                    raise SSRFBlockedError(f"重定向次数超过上限 ({MAX_REDIRECTS})。")
                if built.status_code != 304:
                    built.raise_for_status()
                return built
            except SSRFBlockedError:
                raise
            except ResponseTooLargeError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self.request_attempts:
                    await asyncio.sleep(0.5 * attempt)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    async def fetch_rss(
        self,
        url: str,
        *,
        source_key: str,
        etag: str = "",
        last_modified: str = "",
        max_excerpt_chars: int = 2000,
    ) -> FetchResult:
        """Fetch and parse an RSS 2.0 or Atom 1.0 feed."""
        resp = await self._request_get(url, etag=etag, last_modified=last_modified)
        if resp.status_code == 304:
            return FetchResult(
                items=[],
                not_modified=True,
                etag=resp.headers.get("etag", etag),
                last_modified=resp.headers.get("last-modified", last_modified),
                status_code=304,
                final_url=str(resp.url),
            )
        result = await asyncio.to_thread(
            parse_rss_feed,
            resp.content,
            url=str(resp.url),
            source_key=source_key,
            max_excerpt_chars=max_excerpt_chars,
        )
        result.etag = resp.headers.get("etag", "")
        result.last_modified = resp.headers.get("last-modified", "")
        result.status_code = resp.status_code
        result.final_url = str(resp.url)
        return result

    async def fetch_json_feed(
        self,
        url: str,
        *,
        source_key: str,
        etag: str = "",
        last_modified: str = "",
        max_excerpt_chars: int = 2000,
    ) -> FetchResult:
        """Fetch and parse a JSON Feed 1.0/1.1 endpoint."""
        resp = await self._request_get(
            url,
            etag=etag,
            last_modified=last_modified,
            extra_headers={"Accept": "application/feed+json, application/json;q=0.9"},
        )
        if resp.status_code == 304:
            return FetchResult(
                items=[],
                not_modified=True,
                etag=resp.headers.get("etag", etag),
                last_modified=resp.headers.get("last-modified", last_modified),
                status_code=304,
                final_url=str(resp.url),
            )
        result = await asyncio.to_thread(
            parse_json_feed,
            resp.content,
            url=str(resp.url),
            source_key=source_key,
            max_excerpt_chars=max_excerpt_chars,
        )
        result.etag = resp.headers.get("etag", "")
        result.last_modified = resp.headers.get("last-modified", "")
        result.status_code = resp.status_code
        result.final_url = str(resp.url)
        return result

    async def fetch_github_releases(
        self,
        url_or_slug: str,
        *,
        source_key: str,
        etag: str = "",
        last_modified: str = "",
        max_excerpt_chars: int = 2000,
    ) -> FetchResult:
        """Fetch GitHub Releases via public REST API (with ETag) and fall back to ``.atom``."""
        owner, repo = parse_github_repo(url_or_slug)
        api_url = f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=10"
        atom_url = f"https://github.com/{owner}/{repo}/releases.atom"
        try:
            resp = await self._request_get(
                api_url,
                etag=etag,
                last_modified=last_modified,
                extra_headers={"Accept": "application/vnd.github+json"},
            )
            if resp.status_code == 304:
                return FetchResult(
                    items=[],
                    not_modified=True,
                    etag=resp.headers.get("etag", etag),
                    last_modified=resp.headers.get("last-modified", last_modified),
                    status_code=304,
                    final_url=str(resp.url),
                )
            result = await asyncio.to_thread(
                parse_github_releases_json,
                resp.content,
                owner=owner,
                repo=repo,
                source_key=source_key,
                max_excerpt_chars=max_excerpt_chars,
            )
            result.etag = resp.headers.get("etag", "")
            result.last_modified = resp.headers.get("last-modified", "")
            result.status_code = resp.status_code
            result.final_url = str(resp.url)
            return result
        except SSRFBlockedError:
            raise
        except Exception as exc:  # noqa: BLE001 - intentional fallback to public Atom feed
            logger.warning(
                "GitHub Releases API 获取 %s/%s 失败，回退 releases.atom (%s: %s)",
                owner,
                repo,
                type(exc).__name__,
                exc,
            )

        atom_resp = await self._request_get(atom_url)
        result = await asyncio.to_thread(
            parse_rss_feed,
            atom_resp.content,
            url=str(atom_resp.url),
            source_key=source_key,
            max_excerpt_chars=max_excerpt_chars,
            category="github_releases",
        )
        result.etag = atom_resp.headers.get("etag", "")
        result.last_modified = atom_resp.headers.get("last-modified", "")
        result.status_code = atom_resp.status_code
        result.final_url = str(atom_resp.url)
        return result

    async def fetch_image_bytes(self, url: str, max_bytes: int = 3 * 1024 * 1024) -> bytes:
        """SSRF-safe bounded image download used for the optional card cover."""
        resp = await self._request_get(url, max_bytes=max_bytes)
        content_type = (resp.headers.get("content-type") or "").lower()
        if content_type and not content_type.startswith("image/"):
            raise ValueError(f"封面资源不是图片（content-type={content_type}）")
        return resp.content

    async def fetch_webpage(
        self,
        url: str,
        *,
        source_key: str,
        css_selector: str = "",
        etag: str = "",
        last_modified: str = "",
        last_content_hash: str = "",
        max_excerpt_chars: int = 5000,
    ) -> FetchResult:
        """Fetch a webpage and detect changes via ETag/Last-Modified and content hash."""
        resp = await self._request_get(url, etag=etag, last_modified=last_modified)
        if resp.status_code == 304:
            return FetchResult(
                items=[],
                not_modified=True,
                etag=resp.headers.get("etag", etag),
                last_modified=resp.headers.get("last-modified", last_modified),
                content_hash=last_content_hash,
                status_code=304,
                final_url=str(resp.url),
            )
        selector = validate_css_selector(css_selector)
        page_title, extracted, links = await asyncio.to_thread(
            _extract_webpage_snapshot, resp.text, str(resp.url), selector
        )
        fingerprint = extracted + ("\n" + "\n".join(links[:20]) if links else "")
        content_hash = _sha256_hex(fingerprint)
        new_etag = resp.headers.get("etag", "")
        new_lm = resp.headers.get("last-modified", "")

        if last_content_hash and content_hash == last_content_hash:
            return FetchResult(
                items=[],
                not_modified=True,
                etag=new_etag,
                last_modified=new_lm,
                content_hash=content_hash,
                status_code=resp.status_code,
                final_url=str(resp.url),
            )

        url_hash = _sha256_hex(source_key)[:8]
        item = FeedItem(
            source_key=source_key,
            item_id=f"web:{url_hash}:{content_hash[:12]}",
            title=page_title or str(resp.url),
            url=str(resp.url),
            published_at=new_lm,
            content_hash=content_hash,
            excerpt=extracted[:max_excerpt_chars],
            category="webpage",
        )
        return FetchResult(
            items=[item],
            not_modified=False,
            etag=new_etag,
            last_modified=new_lm,
            content_hash=content_hash,
            status_code=resp.status_code,
            final_url=str(resp.url),
        )
