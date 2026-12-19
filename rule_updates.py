"""FTC/FRC rule-version polling, local version cache, and clause-level diffs."""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import io
import json
import logging
import re
import shutil
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup

try:
    from pypdf import PdfReader  # type: ignore[import-untyped]
except Exception:  # pragma: no cover
    PdfReader = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

FTC_RULES_KEY = "ftc_rules"
FRC_RULES_KEY = "frc_rules"
RULE_SOURCE_KEYS = (FTC_RULES_KEY, FRC_RULES_KEY)
FTC_MANUAL_PAGE_URL = "https://ftc-resources.firstinspires.org/ftc/game"
FRC_MANUAL_PAGE_URL = "https://www.firstinspires.org/resources/library/frc/season-materials"


@dataclass(frozen=True, slots=True)
class RuleSourceSpec:
    key: str
    label: str
    page_url: str
    language: str = "en"


RULE_SOURCE_SPECS: dict[str, RuleSourceSpec] = {
    FTC_RULES_KEY: RuleSourceSpec(FTC_RULES_KEY, "FTC Competition Manual", FTC_MANUAL_PAGE_URL),
    FRC_RULES_KEY: RuleSourceSpec(FRC_RULES_KEY, "FRC Game Manual", FRC_MANUAL_PAGE_URL),
}


@dataclass(slots=True)
class RuleVersionMeta:
    source_key: str
    version: str
    manual_url: str
    etag: str = ""
    last_modified: str = ""
    sha256: str = ""
    normalized_sha256: str = ""
    fetched_at: float = 0.0
    source_page_url: str = ""
    title: str = ""
    from_version: str = ""
    diff_json: str = ""
    diff_markdown: str = ""
    counts: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RuleVersionMeta":
        defaults = cls(source_key="", version="", manual_url="")
        fields = {k: data.get(k, getattr(defaults, k)) for k in cls.__dataclass_fields__}
        fields["source_key"] = str(fields.get("source_key") or "")
        fields["version"] = str(fields.get("version") or "")
        fields["manual_url"] = str(fields.get("manual_url") or "")
        for key in ("etag", "last_modified", "sha256", "normalized_sha256", "source_page_url", "title", "from_version", "diff_json", "diff_markdown"):
            fields[key] = str(fields.get(key) or "")
        counts = fields.get("counts")
        fields["counts"] = {str(k): int(v) for k, v in counts.items()} if isinstance(counts, dict) else {}
        try:
            fields["fetched_at"] = float(fields.get("fetched_at") or 0.0)
        except (TypeError, ValueError):
            fields["fetched_at"] = 0.0
        return cls(**fields)


def _sha256(data: bytes | str) -> str:
    raw = data.encode("utf-8", errors="ignore") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _atomic_write(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    if isinstance(data, str):
        tmp.write_text(data, encoding="utf-8")
    else:
        tmp.write_bytes(data)
    tmp.replace(path)


def _safe_part(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "")).strip("._")
    return cleaned[:80] or "unknown"


class RuleVersionStore:
    """Filesystem store keeping exactly current/previous copies plus diffs."""

    SLOTS = ("current", "previous", "pending")

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _dir(self, source_key: str) -> Path:
        return self.root / _safe_part(source_key)

    def _file(self, source_key: str, slot: str, suffix: str) -> Path:
        return self._dir(source_key) / f"{slot}.{suffix}"

    def _read_meta(self, source_key: str, slot: str) -> RuleVersionMeta | None:
        meta_path = self._file(source_key, slot, "json")
        if not meta_path.is_file():
            return None
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        try:
            return RuleVersionMeta.from_dict(raw)
        except TypeError:
            return None

    def _load_slot(self, source_key: str, slot: str) -> tuple[RuleVersionMeta, str] | None:
        meta = self._read_meta(source_key, slot)
        raw_path = self._file(source_key, slot, "raw")
        text_path = self._file(source_key, slot, "txt")
        if meta is None or not raw_path.is_file() or not text_path.is_file():
            return None
        try:
            text = text_path.read_text(encoding="utf-8")
        except OSError:
            return None
        return meta, text

    def get_current(self, source_key: str) -> tuple[RuleVersionMeta, str] | None:
        return self._load_slot(source_key, "current")

    def get_previous(self, source_key: str) -> tuple[RuleVersionMeta, str] | None:
        return self._load_slot(source_key, "previous")

    def get_pending(self, source_key: str) -> tuple[RuleVersionMeta, str] | None:
        return self._load_slot(source_key, "pending")

    def _write_slot(self, source_key: str, slot: str, raw: bytes, text: str, meta: RuleVersionMeta) -> None:
        _atomic_write(self._file(source_key, slot, "raw"), raw)
        _atomic_write(self._file(source_key, slot, "txt"), text)
        _atomic_write(self._file(source_key, slot, "json"), json.dumps(asdict(meta), ensure_ascii=False, indent=1))

    def _copy_slot(self, source_key: str, src: str, dst: str) -> bool:
        loaded = self._load_slot(source_key, src)
        if loaded is None:
            return False
        meta, _text = loaded
        try:
            raw = self._file(source_key, src, "raw").read_bytes()
            text = self._file(source_key, src, "txt").read_text(encoding="utf-8")
        except OSError:
            return False
        self._write_slot(source_key, dst, raw, text, meta)
        return True

    def _clear_slot(self, source_key: str, slot: str) -> None:
        for suffix in ("json", "raw", "txt"):
            try:
                self._file(source_key, slot, suffix).unlink(missing_ok=True)
            except OSError:
                pass

    def save_current(
        self, source_key: str, raw: bytes, text: str, meta: RuleVersionMeta, *, keep_previous: bool = True
    ) -> None:
        """Atomically replace current; optionally move the old current to previous."""
        if keep_previous and self._load_slot(source_key, "current") is not None:
            old = self._read_meta(source_key, "current")
            if old is None or old.version != meta.version:
                self._copy_slot(source_key, "current", "previous")
        self._write_slot(source_key, "current", raw, text, meta)
        self._clear_slot(source_key, "pending")

    def save_pending(self, source_key: str, raw: bytes, text: str, meta: RuleVersionMeta) -> None:
        self._write_slot(source_key, "pending", raw, text, meta)

    def promote_pending(self, source_key: str) -> bool:
        pending = self._load_slot(source_key, "pending")
        if pending is None:
            return False
        meta, _text = pending
        current = self.get_current(source_key)
        if current is not None and current[0].version != meta.version:
            self._copy_slot(source_key, "current", "previous")
        # promote by copying pending bytes/text; then clear pending
        try:
            raw = self._file(source_key, "pending", "raw").read_bytes()
            text = self._file(source_key, "pending", "txt").read_text(encoding="utf-8")
        except OSError:
            return False
        self._write_slot(source_key, "current", raw, text, meta)
        self._clear_slot(source_key, "pending")
        return True

    def discard_pending(self, source_key: str) -> None:
        self._clear_slot(source_key, "pending")

    def save_diff(self, source_key: str, old_version: str, new_version: str, diff: dict[str, Any], report_md: str) -> dict[str, str]:
        diff_dir = self._dir(source_key) / "diffs"
        base = f"{_safe_part(old_version)}_to_{_safe_part(new_version)}"
        json_path = diff_dir / (base + ".json")
        md_path = diff_dir / (base + ".md")
        _atomic_write(json_path, json.dumps(diff, ensure_ascii=False, indent=1))
        _atomic_write(md_path, report_md)
        try:
            files = sorted(diff_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in files[50:]:
                old.unlink(missing_ok=True)
                old.with_suffix(".md").unlink(missing_ok=True)
        except OSError:
            pass
        return {"json": str(json_path), "markdown": str(md_path)}

    def get_state(self, source_key: str) -> dict[str, Any]:
        path = self._file(source_key, "state", "json")
        if not path.is_file():
            return {"last_checked_at": None, "last_error": "", "last_status": None}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"last_checked_at": None, "last_error": "", "last_status": None}
        return data if isinstance(data, dict) else {"last_checked_at": None, "last_error": "", "last_status": None}

    def get_latest_diff_markdown(self, source_key: str) -> dict[str, str] | None:
        """Return the newest saved diff report for the console."""
        diff_dir = self._dir(source_key) / "diffs"
        try:
            files = sorted(diff_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return None
        if not files:
            return None
        try:
            text = files[0].read_text(encoding="utf-8")
        except OSError:
            return None
        return {"filename": files[0].name, "markdown": text}

    def save_state(self, source_key: str, **updates: Any) -> None:
        state = self.get_state(source_key)
        state.update(updates)
        _atomic_write(self._file(source_key, "state", "json"), json.dumps(state, ensure_ascii=False, indent=1))


# ─── Official page adapters ────────────────────────────────────────────────


def choose_ftc_manual(page_html: str, page_url: str = FTC_MANUAL_PAGE_URL) -> tuple[str, str]:
    """Return ``(manual_pdf_url, version_hint)`` from the official FTC page."""
    soup = BeautifulSoup(page_html, "html.parser")
    found = ""
    for anchor in soup.find_all("a", href=True):
        text = _norm_ws(anchor.get_text(" ", strip=True))
        href = urljoin(page_url, str(anchor.get("href") or "").strip())
        low_text = text.lower()
        low_href = href.lower()
        if "competition manual" not in low_text or "chatbot" in low_text or "html" in low_text:
            continue
        if low_href.endswith("/ftc/game/manual"):
            found = href
            break
    if not found:
        found = urljoin(page_url, "/ftc/game/manual")
    page_text = _norm_ws(soup.get_text(" ", strip=True))
    match = re.search(r"Competition Manual\s*-\s*Version\s+([A-Za-z0-9._-]+)", page_text, re.I)
    hint = match.group(1) if match else ""
    return found, hint


def choose_frc_manual(page_html: str, page_url: str = FRC_MANUAL_PAGE_URL) -> tuple[str, str]:
    """Return ``(manual_pdf_url, version_hint)`` from the official FRC season-materials page."""
    soup = BeautifulSoup(page_html, "html.parser")
    candidates: list[tuple[int, str]] = []
    for anchor in soup.find_all("a", href=True):
        text = _norm_ws(anchor.get_text(" ", strip=True))
        href = urljoin(page_url, str(anchor.get("href") or "").strip())
        low_text = text.lower()
        low_href = href.lower()
        if not low_href.endswith(".pdf") or "translations" in low_href or "teamupdates" in low_href:
            continue
        if "game manual" not in low_text or "translation" in low_text:
            continue
        # Exact “Game Manual” links are most reliable; season-named links also match.
        score = 0 if low_text == "game manual" else (1 if low_href.rsplit("/", 1)[-1].lower().startswith(tuple(str(y) for y in range(2020, 2040))) else 2)
        candidates.append((score, href))
    if not candidates:
        raise ValueError("FRC 官方赛季材料页未找到 Game Manual PDF 链接")
    candidates.sort(key=lambda pair: pair[0])
    page_text = _norm_ws(soup.get_text(" ", strip=True))
    match = re.search(r"Team Update\s+(\d+)", page_text, re.I)
    hint = f"TU{int(match.group(1)):02d}" if match else ""
    return candidates[0][1], hint


def discover_manual(spec: RuleSourceSpec, page_html: str) -> tuple[str, str]:
    if spec.key == FTC_RULES_KEY:
        return choose_ftc_manual(page_html, spec.page_url)
    return choose_frc_manual(page_html, spec.page_url)


def extract_document_text(raw: bytes) -> str:
    """Extract text from a PDF or HTML manual without performing network I/O."""
    if raw.startswith(b"%PDF-"):
        if PdfReader is None:
            raise ValueError("pypdf 不可用，无法解析 PDF 手册")
        reader = PdfReader(io.BytesIO(raw))
        parts: list[str] = []
        for page in reader.pages:
            try:
                parts.append(page.extract_text() or "")
            except Exception as exc:  # noqa: BLE001
                logger.warning("[update_watcher] PDF 页面文本提取失败：%s", exc)
        return "\n".join(parts)
    html = raw.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return soup.get_text("\n", strip=True)


def extract_version(text: str, hint: str = "", raw_sha: str = "") -> str:
    """Read the manual's own version banner; never guess from file names alone."""
    head = (text or "")[:6000]
    match = re.search(r"(?im)^\s*Version\s*:\s*([A-Za-z0-9._-]+)", head)
    if match:
        return match.group(1).strip()
    match = re.search(r"\bVersion\s*:\s*([A-Za-z0-9._-]+)", head)
    if match:
        return match.group(1).strip()
    if hint:
        return hint.strip()
    return f"H-{raw_sha[:8]}" if raw_sha else "UNKNOWN"


# ─── Rule text normalization and clause-level diff ─────────────────────────

_TOC_LINE_RE = re.compile(r"(?:\.{4,}|\u2026{2,})\s*\d+\s*$")
_PAGE_FOOTER_RE = re.compile(r"^\s*\d+\s+of\s+\d+\s*$", re.I)
_VERSION_LINE_RE = re.compile(r"^\s*Version\s*:\s*\S+\s*$", re.I)
_HEADING_RE = re.compile(r"^(\d+(?:\.\d+){0,4})\s+(\S.*)$")
_RULE_RE = re.compile(r"^([A-Z]{1,3}\d{2,4})\b\s*(.*)$")


def normalize_rule_text(text: str) -> str:
    """Normalize PDF/HTML rule text to reduce formatting-only false diffs."""
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ").replace("\f", "\n")
    normalized = re.sub(r"(?<=\w)-\s*\n\s*(?=[a-z])", "", normalized)
    kept: list[str] = []
    for raw_line in normalized.splitlines():
        line = _norm_ws(raw_line)
        line = re.sub(r"\s+\d+\s+of\s+\d+\s*$", "", line, flags=re.I).strip()
        if not line:
            continue
        if _PAGE_FOOTER_RE.match(line) or _VERSION_LINE_RE.match(line) or _TOC_LINE_RE.search(line):
            continue
        kept.append(line)
    return "\n".join(kept)


@dataclass(slots=True)
class RuleBlock:
    key: str
    title: str
    kind: str
    text: str


def parse_rule_blocks(normalized_text: str) -> list[RuleBlock]:
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in (normalized_text or "").splitlines():
        rule_match = _RULE_RE.match(line)
        heading_match = _HEADING_RE.match(line)
        is_heading = False
        if heading_match and not rule_match:
            number, title = heading_match.group(1), heading_match.group(2)
            try:
                top = int(number.split(".", 1)[0])
            except ValueError:
                top = 999
            if top <= 30 and len(line) <= 150 and not re.search(r"[.!?;]\s*$", line) and len(title.split()) <= 14:
                is_heading = True
        if rule_match:
            if current is not None:
                blocks.append(current)
            rule_id = rule_match.group(1)
            current = {"key": f"rule:{rule_id}", "title": rule_id, "kind": "rule", "lines": [line]}
        elif is_heading:
            if current is not None:
                blocks.append(current)
            number = heading_match.group(1)
            current = {"key": f"section:{number}", "title": line, "kind": "section", "lines": [line]}
        elif current is not None:
            current["lines"].append(line)
        else:
            current = {"key": "preamble", "title": "preamble", "kind": "preamble", "lines": [line]}
    if current is not None:
        blocks.append(current)
    result: list[RuleBlock] = []
    seen: dict[str, int] = {}
    for block in blocks:
        key = block["key"]
        count = seen.get(key, 0) + 1
        seen[key] = count
        if count > 1:
            key = f"{key}#{count}"
        result.append(RuleBlock(key=key, title=block["title"], kind=block["kind"], text=_norm_ws(" ".join(block["lines"]))))
    return result


def _excerpt(text: str, limit: int = 900) -> str:
    value = _norm_ws(text)
    return value if len(value) <= limit else value[:limit].rstrip() + "..."


def compute_rule_diff(old_text: str, new_text: str, *, max_excerpt_chars: int = 1000) -> dict[str, Any]:
    """Compare two rule manuals by section/rule blocks; fall back to paragraphs."""
    old_blocks = parse_rule_blocks(normalize_rule_text(old_text))
    new_blocks = parse_rule_blocks(normalize_rule_text(new_text))
    changes: list[dict[str, Any]] = []
    if len(old_blocks) >= 3 or len(new_blocks) >= 3:
        old_map = {b.key: b for b in old_blocks}
        new_map = {b.key: b for b in new_blocks}
        for block in new_blocks:
            old = old_map.get(block.key)
            if old is None:
                changes.append({"change": "added", "key": block.key, "title": block.title, "old": "", "new": _excerpt(block.text, max_excerpt_chars)})
            elif old.text != block.text:
                changes.append({"change": "modified", "key": block.key, "title": block.title, "old": _excerpt(old.text, max_excerpt_chars), "new": _excerpt(block.text, max_excerpt_chars)})
        for old in old_blocks:
            if old.key not in new_map:
                changes.append({"change": "removed", "key": old.key, "title": old.title, "old": _excerpt(old.text, max_excerpt_chars), "new": ""})
    else:
        old_paras = [p for p in re.split(r"\n\s*\n|\n", normalize_rule_text(old_text)) if p.strip()]
        new_paras = [p for p in re.split(r"\n\s*\n|\n", normalize_rule_text(new_text)) if p.strip()]
        matcher = difflib.SequenceMatcher(a=old_paras, b=new_paras, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            if tag in ("insert", "replace"):
                for p in new_paras[j1:j2]:
                    changes.append({"change": "added" if tag == "insert" else "modified", "key": "paragraph", "title": "paragraph", "old": _excerpt(" ".join(old_paras[i1:i2]), max_excerpt_chars) if tag == "replace" else "", "new": _excerpt(p, max_excerpt_chars)})
            if tag in ("delete", "replace"):
                if tag == "delete":
                    for p in old_paras[i1:i2]:
                        changes.append({"change": "removed", "key": "paragraph", "title": "paragraph", "old": _excerpt(p, max_excerpt_chars), "new": ""})
    counts = {"added": 0, "removed": 0, "modified": 0}
    for change in changes:
        counts[change["change"]] += 1
    return {"counts": counts, "total": len(changes), "changes": changes, "has_changes": bool(changes)}


def render_diff_markdown(diff: dict[str, Any], *, source_label: str, old_version: str, new_version: str, limit: int = 60) -> str:
    counts = diff.get("counts") or {}
    lines = [
        f"# {source_label}: {old_version} → {new_version}",
        "",
        f"新增 {counts.get('added', 0)} 条 | 修改 {counts.get('modified', 0)} 条 | 删除 {counts.get('removed', 0)} 条",
        "",
    ]
    for index, change in enumerate((diff.get("changes") or [])[:limit], 1):
        lines.append(f"## {index}. [{change.get('change')}] {change.get('title') or change.get('key')}")
        if change.get("old"):
            lines.append(f"- 旧：{change['old']}")
        if change.get("new"):
            lines.append(f"- 新：{change['new']}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


RULE_DIFF_SUMMARY_SYSTEM_PROMPT = (
    "你是严谨的 FTC/FRC 规则变更分析助手。请只根据提供的版本差异，用中文输出：\n"
    "1. 先用一句话概括本次版本最重要的变化；\n"
    "2. 再用 3-8 条 '- ' 列表列出需要队伍关注的新增、修改或删除条款；涉及规则编号时保留原编号；\n"
    "3. 不要编造差异中未出现的内容，不要输出寒暄或多余解释。"
)


def deterministic_rule_summary(diff: dict[str, Any], source_label: str, old_version: str, new_version: str, *, limit: int = 8) -> str:
    counts = diff.get("counts") or {}
    changes = diff.get("changes") or []
    lines = [f"{source_label} 从 {old_version} 更新到 {new_version}：新增 {counts.get('added', 0)} 条、修改 {counts.get('modified', 0)} 条、删除 {counts.get('removed', 0)} 条。"]
    for change in changes[:limit]:
        label = {"added": "新增", "modified": "修改", "removed": "删除"}.get(change.get("change"), change.get("change"))
        title = change.get("title") or change.get("key") or "条款"
        snippet = _excerpt(change.get("new") or change.get("old") or "", 180)
        lines.append(f"- [{label}] {title}：{snippet}")
    if len(changes) > limit:
        lines.append(f"- 另有 {len(changes) - limit} 条变更，详见本地差异报告。")
    return "\n".join(lines)


def build_rule_diff_prompt(diff: dict[str, Any], source_label: str, old_version: str, new_version: str, *, max_chars: int = 14000) -> str:
    counts = diff.get("counts") or {}
    parts = [
        f"来源：{source_label}", f"旧版本：{old_version}", f"新版本：{new_version}",
        f"差异统计：新增 {counts.get('added', 0)}，修改 {counts.get('modified', 0)}，删除 {counts.get('removed', 0)}",
        "", "逐条差异（旧→新）：",
    ]
    used = sum(len(p) for p in parts)
    for index, change in enumerate(diff.get("changes") or [], 1):
        title = change.get('title') or change.get('key')
        if change.get('key') and change.get('key') != title:
            title = f"{title} ({change.get('key')})"
        chunk = [f"[{index}] {change.get('change')} | {title}"]
        if change.get("old"):
            chunk.append("旧：" + _excerpt(change["old"], 700))
        if change.get("new"):
            chunk.append("新：" + _excerpt(change["new"], 700))
        text = "\n".join(chunk)
        if used + len(text) > max_chars:
            parts.append(f"（其余 {len(diff.get('changes') or []) - index + 1} 条差异因长度省略，详见本地报告）")
            break
        parts.append(text + "\n")
        used += len(text) + 1
    return "\n".join(parts)


async def summarize_rule_diff(
    context: Any,
    diff: dict[str, Any],
    *,
    source_label: str,
    old_version: str,
    new_version: str,
    provider_id: str = "",
    timeout_seconds: float = 60.0,
) -> tuple[str, bool]:
    """Ask the selected chat model to summarize a rule diff; always returns usable text."""
    fallback = deterministic_rule_summary(diff, source_label, old_version, new_version)
    pid = (provider_id or "").strip()
    if not pid or not hasattr(context, "llm_generate"):
        return fallback, False
    prompt = build_rule_diff_prompt(diff, source_label, old_version, new_version)
    try:
        resp = await asyncio.wait_for(
            context.llm_generate(chat_provider_id=pid, prompt=prompt, system_prompt=RULE_DIFF_SUMMARY_SYSTEM_PROMPT),
            timeout=timeout_seconds,
        )
        completion = (getattr(resp, "completion_text", "") or "").strip()
        if not completion:
            logger.warning("[update_watcher] 规则差异 AI 摘要返回空内容，使用本地确定性摘要：%s %s→%s", source_label, old_version, new_version)
            return fallback, False
        return completion, True
    except Exception as exc:  # noqa: BLE001 - degrade with warning, never drop the notification
        logger.warning("[update_watcher] 规则差异 AI 摘要失败，使用本地确定性摘要：%s %s→%s (%s: %s)", source_label, old_version, new_version, type(exc).__name__, exc)
        return fallback, False
