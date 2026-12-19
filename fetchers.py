"""Async feed fetchers for FTC Competition Manual, RSS/Atom, and generic webpages."""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import io
import ipaddress
import json
import logging
import re
import socket
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import feedparser
import httpx
from bs4 import BeautifulSoup

try:
    from pypdf import PdfReader  # type: ignore[import-untyped]
except Exception:  # pragma: no cover - optional runtime dependency
    PdfReader = None  # type: ignore[assignment]

FTC_GAME_URL = "https://ftc-resources.firstinspires.org/ftc/game"
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; AstrBotUpdateWatcher/1.0)"
MAX_FTC_PDF_BYTES = 8 * 1024 * 1024  # 8 MB cap for Team Update PDF excerpts
DEFAULT_FTC_PDF_MAX_PAGES = 10
MAX_RESPONSE_BYTES = 8 * 1024 * 1024  # streaming cap for HTML/RSS responses
MAX_REDIRECTS = 5
logger = logging.getLogger(__name__)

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


def _format_published_utc8(parsed_time: Any) -> tuple[str, float | None]:
    """Return ``(UTC+8 formatted string, UTC timestamp)`` for feedparser time tuples."""
    if not parsed_time:
        return "", None
    try:
        stamp = float(calendar.timegm(tuple(parsed_time)[:9]))
        formatted = datetime.fromtimestamp(stamp, tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
        return formatted, stamp
    except (TypeError, ValueError, OverflowError):
        return "", None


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
    except asyncio.TimeoutError as exc:
        raise SSRFBlockedError(f"DNS 解析超时，已拒绝访问: {host}") from exc
    except OSError as exc:
        raise SSRFBlockedError(f"DNS 解析失败，已拒绝访问: {host} ({exc})") from exc

    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = sockaddr[0]
        if isinstance(raw_ip, str) and "%" in raw_ip:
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

_VERSION_DATE_RE = re.compile(
    r"Version\s+([A-Za-z0-9._-]+(?:\s*-\s*v\d+)?)\s*\(\s*updated\s+([^)]+)\)",
    re.IGNORECASE,
)
_TU_NUM_RE = re.compile(r"(?:/tu-(\d+)|Team\s+Update\s+(\d+))", re.IGNORECASE)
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


def _extract_li_version_date(li_tag: Any) -> tuple[str, str]:
    """Extract ``(version, updated_date)`` from the direct text inside a ``<li>`` tag."""
    parts: list[str] = []
    for child in li_tag.children:
        if getattr(child, "name", None) in ("ul", "details"):
            break
        if isinstance(child, str):
            parts.append(child)
        else:
            parts.append(child.get_text(" ", strip=True))
    line = _collapse_ws(" ".join(parts))
    m = _VERSION_DATE_RE.search(line)
    if m:
        return _collapse_ws(m.group(1)), _collapse_ws(m.group(2))
    return "", ""


def _parse_tu_number(title: str, href: str) -> int | None:
    for text in (href, title):
        m = _TU_NUM_RE.search(text or "")
        if m:
            num_str = m.group(1) or m.group(2)
            if num_str and num_str.isdigit():
                return int(num_str)
    return None


def parse_ftc_game_html(
    html: str,
    *,
    base_url: str = FTC_GAME_URL,
    source_key: str = "ftc_gm",
) -> list[FeedItem]:
    """Parse live ``https://ftc-resources.firstinspires.org/ftc/game`` HTML.

    Verified against live server-rendered JTE HTML structure:
    ``table.resources-table`` rows where ``td[0]`` is the category label
    (``Competition Manual`` / ``Team Updates``) and ``td[1]`` holds nested
    ``<ul><li><a href=...>Title</a> - Version X (updated Mon D, YYYY)</li></ul>``.
    """
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", class_="resources-table")
    if table is None:
        return []

    manual_items: list[FeedItem] = []
    tu_items: list[tuple[int, FeedItem]] = []
    seen_ids: set[str] = set()

    for tr in table.find_all("tr"):
        tds = tr.find_all(["th", "td"], recursive=False)
        if len(tds) < 2:
            continue
        category = _collapse_ws(tds[0].get_text(" ", strip=True)).lower()
        body_td = tds[1]

        if category == "competition manual":
            for li in body_td.find_all("li"):
                a = li.find("a", href=True, recursive=False)
                if a is None:
                    continue
                href = str(a.get("href", "")).strip()
                title = _collapse_ws(a.get_text(" ", strip=True))
                if not href or ("/ftc/game/manual" not in href and "/ftc/game/cm-html" not in href):
                    continue
                version, updated_at = _extract_li_version_date(li)
                if not version:
                    continue
                full_url = urljoin(base_url, href)
                slug = href.rstrip("/").rsplit("/", 1)[-1]
                item_id = f"ftc:manual:{slug}:{_collapse_ws(version).replace(' ', '')}"
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                manual_items.append(
                    FeedItem(
                        source_key=source_key,
                        item_id=item_id,
                        title=title,
                        url=full_url,
                        version=version,
                        published_at=updated_at,
                        content_hash=_sha256_hex(f"{item_id}|{updated_at}|{full_url}"),
                        excerpt=f"{title} — Version {version}" + (f" (updated {updated_at})" if updated_at else ""),
                        category="manual",
                    )
                )

        elif category == "team updates":
            # Prefer the complete ``All Updates`` list inside <details> to avoid
            # duplicate entries for Latest Team Update / Combined Team Update.
            details_ul = None
            details = body_td.find("details")
            if details is not None:
                details_ul = details.find("ul")
            candidate_lis = details_ul.find_all("li", recursive=False) if details_ul is not None else body_td.find_all("li")
            for li in candidate_lis:
                a = li.find("a", href=True, recursive=False)
                if a is None:
                    continue
                href = str(a.get("href", "")).strip()
                title = _collapse_ws(a.get_text(" ", strip=True))
                if not href or "/ftc/game/tu-" not in href:
                    continue
                if "tu-combined" in href or "tu-latest" in href:
                    if details_ul is not None:
                        continue
                version, updated_at = _extract_li_version_date(li)
                if not version:
                    continue
                full_url = urljoin(base_url, href)
                slug = href.rstrip("/").rsplit("/", 1)[-1]
                norm_ver = _collapse_ws(version).replace(" ", "")
                item_id = f"ftc:tu:{slug}:{norm_ver}"
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                tu_num = _parse_tu_number(title, href)
                sort_key = tu_num if tu_num is not None else -1
                tu_items.append(
                    (
                        sort_key,
                        FeedItem(
                            source_key=source_key,
                            item_id=item_id,
                            title=title,
                            url=full_url,
                            version=version,
                            published_at=updated_at,
                            content_hash=_sha256_hex(f"{item_id}|{updated_at}|{full_url}"),
                            excerpt=f"{title} — Version {version}" + (f" (updated {updated_at})" if updated_at else ""),
                            category="team_update",
                        ),
                    )
                )

    # Sort Team Updates newest-first by numeric TU index
    tu_items.sort(key=lambda pair: pair[0], reverse=True)
    return manual_items + [item for _, item in tu_items]


def extract_pdf_excerpt(
    pdf_bytes: bytes,
    *,
    max_pages: int = DEFAULT_FTC_PDF_MAX_PAGES,
    max_chars: int = 5000,
) -> str:
    """Extract clean text excerpt from a PDF using ``pypdf`` if available."""
    if PdfReader is None:
        logger.warning("pypdf 不可用，无法提取 PDF 正文。")
        return ""
    if not pdf_bytes:
        return ""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        chunks: list[str] = []
        total = 0
        for page in reader.pages[: max(1, max_pages)]:
            txt = (page.extract_text() or "").strip()
            if not txt:
                continue
            chunks.append(txt)
            total += len(txt)
            if total >= max_chars:
                break
        return "\n\n".join(chunks).strip()[:max_chars]
    except Exception as exc:  # noqa: BLE001 - malformed PDFs vary widely
        logger.warning("PDF 文本提取失败: %s", exc)
        return ""


def parse_rss_feed(
    content: bytes,
    *,
    url: str,
    source_key: str,
    max_excerpt_chars: int = 2000,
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
        item_id = f"rss:{_sha256_hex(raw_id)[:16]}"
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
        for media_key in ("media_content", "media_thumbnail"):
            media = entry.get(media_key)
            if isinstance(media, list):
                for candidate in media:
                    if isinstance(candidate, dict) and candidate.get("url"):
                        image_url = urljoin(link, str(candidate["url"]).strip())
                        break
            if image_url:
                break
        if not image_url:
            for enc in entry.get("enclosures") or []:
                if isinstance(enc, dict) and str(enc.get("type") or "").startswith("image/") and enc.get("href"):
                    image_url = urljoin(link, str(enc["href"]).strip())
                    break
        if not image_url:
            img_match = re.search(r"<img[^>]+src=[\"']([^\"']+)", raw_summary, re.IGNORECASE)
            if img_match:
                image_url = urljoin(link, img_match.group(1))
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
                category="rss",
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

    async def _request_get(
        self,
        url: str,
        *,
        etag: str = "",
        last_modified: str = "",
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> httpx.Response:
        """GET with SSRF-safe manual redirects, retries, and a streaming size cap."""
        client = self._get_client()
        headers: dict[str, str] = {}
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

    async def fetch_ftc_gm(
        self,
        url: str = FTC_GAME_URL,
        *,
        source_key: str = "ftc_gm",
        etag: str = "",
        last_modified: str = "",
    ) -> FetchResult:
        """Fetch and parse the FTC Current Game and Season Materials page."""
        target = (url or "").strip() or FTC_GAME_URL
        resp = await self._request_get(target, etag=etag, last_modified=last_modified)
        if resp.status_code == 304:
            return FetchResult(
                items=[],
                not_modified=True,
                etag=resp.headers.get("etag", etag),
                last_modified=resp.headers.get("last-modified", last_modified),
                status_code=304,
                final_url=str(resp.url),
            )
        items = await asyncio.to_thread(
            parse_ftc_game_html,
            resp.text,
            base_url=str(resp.url),
            source_key=source_key,
        )
        return FetchResult(
            items=items,
            not_modified=False,
            etag=resp.headers.get("etag", ""),
            last_modified=resp.headers.get("last-modified", ""),
            content_hash=_sha256_hex("|".join(i.item_id for i in items)),
            status_code=resp.status_code,
            final_url=str(resp.url),
        )

    async def fetch_ftc_pdf_excerpt(
        self,
        url: str,
        *,
        max_bytes: int = MAX_FTC_PDF_BYTES,
        max_pages: int = DEFAULT_FTC_PDF_MAX_PAGES,
        max_chars: int = 5000,
    ) -> str:
        """Download a Team Update PDF (<=8 MB, <=10 pages) and extract text excerpt."""
        client = self._get_client()
        try:
            current = await validate_url(url, resolver=self._resolver)
            for _ in range(MAX_REDIRECTS + 1):
                await validate_url(current, resolver=self._resolver)
                async with client.stream("GET", current, follow_redirects=False) as resp:
                    if resp.status_code in _REDIRECT_STATUSES:
                        loc = (resp.headers.get("location") or "").strip()
                        if not loc:
                            logger.warning("PDF 下载重定向缺少 Location: %s", current)
                            return ""
                        current = await validate_url(urljoin(current, loc), resolver=self._resolver)
                        continue
                    resp.raise_for_status()
                    ct = (resp.headers.get("content-type") or "").lower()
                    if ct and "pdf" not in ct and "octet-stream" not in ct:
                        logger.warning("FTC Team Update 链接不是 PDF（content-type=%s）: %s", ct, current)
                        return ""
                    cl = resp.headers.get("content-length")
                    if cl and cl.isdigit() and int(cl) > max_bytes:
                        logger.warning("FTC PDF 超过 %d 字节上限（content-length=%s），跳过: %s", max_bytes, cl, current)
                        return ""
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            logger.warning("FTC PDF 超过 %d 字节上限，已中止读取: %s", max_bytes, current)
                            return ""
                payload = bytes(buf)
                if not payload.startswith(b"%PDF-"):
                    logger.warning("FTC PDF 下载内容缺少 %%PDF- 魔数（content-type=%s），跳过: %s", ct, current)
                    return ""
                return await asyncio.to_thread(
                    extract_pdf_excerpt, payload, max_pages=max_pages, max_chars=max_chars
                )
            logger.warning("PDF 下载重定向次数超过上限 (%d): %s", MAX_REDIRECTS, url)
            return ""
        except Exception as exc:  # noqa: BLE001 - one bad PDF must not break the poll
            logger.warning("FTC PDF 下载/提取失败 %s: %s", url, exc)
            return ""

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
