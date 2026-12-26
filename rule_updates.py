"""FTC/FRC HTML-first rule polling, Markdown extraction, history timeline, and TU backfill."""

from __future__ import annotations

import asyncio
import codecs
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
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Comment, Tag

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
class ManualDiscovery:
    """Discovered manual URLs and official Team Update PDF archive metadata."""

    html_url: str = ""
    pdf_url: str = ""
    version_hint: str = ""
    tu_pdf_url: str = ""
    tu_links: list[tuple[str, str]] = field(default_factory=list)
    combined_tu_url: str = ""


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
    source_format: str = ""
    tu_pdf_url: str = ""
    season: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RuleVersionMeta:
        defaults = cls(source_key="", version="", manual_url="")
        fields = {k: data.get(k, getattr(defaults, k)) for k in cls.__dataclass_fields__}
        fields["source_key"] = str(fields.get("source_key") or "")
        fields["version"] = str(fields.get("version") or "")
        fields["manual_url"] = str(fields.get("manual_url") or "")
        for key in (
            "etag", "last_modified", "sha256", "normalized_sha256",
            "source_page_url", "title", "from_version", "diff_json",
            "diff_markdown", "source_format", "tu_pdf_url", "season",
        ):
            fields[key] = str(fields.get(key) or "")
        counts = fields.get("counts")
        fields["counts"] = {str(k): int(v) for k, v in counts.items()} if isinstance(counts, dict) else {}
        try:
            fields["fetched_at"] = float(fields.get("fetched_at") or 0.0)
        except (TypeError, ValueError):
            fields["fetched_at"] = 0.0
        return cls(**fields)

    def effective_format(self) -> str:
        """Return ``'html'`` or ``'pdf'``; legacy v2.0.0 baselines without format default to ``'pdf'``."""
        fmt = (self.source_format or "").strip().lower()
        if fmt in ("html", "pdf"):
            return fmt
        low_url = (self.manual_url or "").lower().split("?", 1)[0]
        if low_url.endswith((".htm", ".html")) or "cm-html" in low_url:
            return "html"
        return "pdf"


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


def _tu_sort_key(version: str) -> tuple[int, str]:
    m = re.search(r"TU\s*0*(\d+)", str(version or ""), re.I)
    if m:
        return (int(m.group(1)), str(version))
    return (-1, str(version))


def normalize_tu_label(num_or_label: int | str) -> str:
    if isinstance(num_or_label, int):
        return f"TU{num_or_label:02d}"
    m = re.search(r"(\d+)", str(num_or_label or ""))
    if m:
        return f"TU{int(m.group(1)):02d}"
    return str(num_or_label or "UNKNOWN").strip().upper()


_RULE_ID_SCAN_RE = re.compile(r"\b([A-Z]\d{3})\b")


def extract_season_id(source_key: str, manual_url: str, *, title: str = "", text: str = "") -> str:
    """Derive a stable season identifier (e.g. 'frc2027' or 'BIOBUZZ') without hardcoding any season."""
    decoded_url = unquote(manual_url or "")
    head = (text or "")[:2000]
    if source_key == FRC_RULES_KEY:
        m = re.search(r"/frc(20\d{2})/", decoded_url, re.I)
        if m:
            return f"frc{m.group(1)}"
        m = re.search(r"\b(20\d{2})\s*Game\s*Manual\b", f"{decoded_url} {title} {head}", re.I)
        if m:
            return f"frc{m.group(1)}"
        return ""

    # FTC: extract game name prefix from redirected filename, e.g. 'BIOBUZZ Competition Manual - TU15.htm'
    path_name = unquote(urlsplit(manual_url or "").path or "").rsplit("/", 1)[-1]
    m_ftc = re.match(r"^\s*([A-Za-z][A-Za-z0-9 _-]{1,40}?)\s+Competition\s+Manual\b", path_name, re.I)
    if m_ftc:
        cand = _safe_part(m_ftc.group(1).strip())
        if cand and cand.lower() not in ("ftc", "first", "the", "manual", "cm", "cm-html"):
            return cand
    m_yr = re.search(r"\b(20\d{2})\s*[-–]\s*(20\d{2})\b", f"{title}\n{head}")
    if m_yr:
        return f"{m_yr.group(1)}-{m_yr.group(2)}"
    return ""


def is_season_rollover(old_meta: RuleVersionMeta, new_meta: RuleVersionMeta) -> tuple[bool, str]:
    """Detect whether a new manual belongs to a different FTC/FRC season than the current baseline."""
    old_season = (
        old_meta.season or extract_season_id(old_meta.source_key, old_meta.manual_url, title=old_meta.title)
    ).strip()
    new_season = (
        new_meta.season or extract_season_id(new_meta.source_key, new_meta.manual_url, title=new_meta.title)
    ).strip()
    if old_season and new_season and old_season.lower() != new_season.lower():
        return True, f"season changed: {old_season} -> {new_season}"

    old_num, _ = _tu_sort_key(old_meta.version)
    new_num, _ = _tu_sort_key(new_meta.version)
    if old_num >= 3 and 0 <= new_num <= 1 and new_num < old_num:
        return True, f"TU reset: {old_meta.version} -> {new_meta.version}"
    return False, ""


_NO_CHANGE_HEADER_RE = re.compile(
    r"^(?:"
    r"team\s*update\s*\d*.*|"
    r"version\s*:\s*tu\s*\d+.*|"
    r"general|"
    r"game\s*manual|"
    r"competition\s*manual|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2},?\s*\d{4}"
    r")$",
    re.I,
)
_NO_CHANGE_TOKEN_RE = re.compile(r"^(?:n/?a|none|null|no\s+(?:changes?|updates?)|[-–—./:;•*]+)$", re.I)


def is_empty_tu_markdown(text: str) -> bool:
    """Return True when an official Team Update PDF only states N/A / no changes."""
    cleaned = (text or "").strip()
    if not cleaned:
        return True
    if len(cleaned) > 420:
        return False
    meaningful: list[str] = []
    for raw_line in cleaned.splitlines():
        line = re.sub(r"^[#>*\-\s]+", "", raw_line).strip()
        if not line:
            continue
        if _NO_CHANGE_HEADER_RE.match(line):
            continue
        val = re.sub(r"^(?:general|game\s*manual|competition\s*manual)\s*[:：\-]?\s*", "", line, flags=re.I).strip()
        if not val or _NO_CHANGE_TOKEN_RE.match(val):
            continue
        stripped = re.sub(
            r"\b(?:team\s*update\s*\d+|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2},?\s*\d{4}|general|game\s*manual|competition\s*manual|n/?a|none|no\s+(?:changes?|updates?))\b",
            " ",
            val,
            flags=re.I,
        )
        stripped = re.sub(r"[\W_]+", "", stripped)
        if stripped:
            meaningful.append(stripped)
    return not meaningful


def extract_rule_ids(text: str, *, limit: int = 120) -> list[str]:
    """Extract unique sorted FTC/FRC rule IDs (e.g. G101, R101, E102, A203) from text."""
    seen: set[str] = set()
    found: list[str] = []
    for match in _RULE_ID_SCAN_RE.finditer(text or ""):
        rid = match.group(1)
        if rid in seen:
            continue
        seen.add(rid)
        found.append(rid)
        if len(found) >= limit:
            break
    found.sort()
    return found


CURRENT_META_FILENAME = "current.json"


class RuleVersionStore:
    """Filesystem store keeping current/previous raw copies plus long-term Markdown history, diffs, and TU archives."""

    SLOTS = ("current", "previous", "pending")

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _dir(self, source_key: str) -> Path:
        return self.root / _safe_part(source_key)

    def _scope_dir(self, source_key: str, season: str = "") -> Path:
        base = self._dir(source_key)
        s = (season or "").strip()
        if not s:
            return base
        seasons_root = (base / "seasons").resolve()
        target = (seasons_root / _safe_part(s)).resolve()
        if not target.is_relative_to(seasons_root):
            return seasons_root / "_invalid"
        return target

    def _file(self, source_key: str, slot: str, suffix: str) -> Path:
        return self._dir(source_key) / f"{slot}.{suffix}"

    def _history_dir(self, source_key: str, season: str = "") -> Path:
        return self._scope_dir(source_key, season) / "history"

    def _tu_archive_dir(self, source_key: str, season: str = "") -> Path:
        return self._scope_dir(source_key, season) / "tu_archive"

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

    def save_history_version(self, source_key: str, version: str, text: str, meta: RuleVersionMeta) -> Path:
        """Persist lightweight normalized Markdown text for long-term season history."""
        hist_dir = self._history_dir(source_key)
        md_path = hist_dir / f"{_safe_part(version)}.md"
        meta_path = hist_dir / f"{_safe_part(version)}.json"
        _atomic_write(md_path, text)
        _atomic_write(
            meta_path,
            json.dumps(
                {
                    "version": version,
                    "source_format": meta.effective_format(),
                    "manual_url": meta.manual_url,
                    "tu_pdf_url": meta.tu_pdf_url,
                    "fetched_at": meta.fetched_at or time.time(),
                    "normalized_sha256": meta.normalized_sha256,
                },
                ensure_ascii=False,
                indent=1,
            ),
        )
        return md_path

    def list_history_versions(self, source_key: str, *, season: str = "") -> list[dict[str, Any]]:
        hist_dir = self._history_dir(source_key, season)
        if not hist_dir.is_dir():
            return []
        rows: list[dict[str, Any]] = []
        for md_file in sorted(hist_dir.glob("*.md")):
            ver = md_file.stem
            meta_file = md_file.with_suffix(".json")
            info: dict[str, Any] = {"version": ver, "source_format": "", "fetched_at": md_file.stat().st_mtime}
            if meta_file.is_file():
                try:
                    parsed = json.loads(meta_file.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        info.update(parsed)
                except (OSError, ValueError):
                    pass
            rows.append(info)
        rows.sort(key=lambda r: (_tu_sort_key(str(r.get("version") or "")), float(r.get("fetched_at") or 0.0)), reverse=True)
        return rows

    def save_current(
        self, source_key: str, raw: bytes, text: str, meta: RuleVersionMeta, *, keep_previous: bool = True
    ) -> None:
        """Atomically replace current; optionally move old current to previous; archive lightweight Markdown."""
        if keep_previous and self._load_slot(source_key, "current") is not None:
            old = self._read_meta(source_key, "current")
            if old is None or old.version != meta.version:
                self._copy_slot(source_key, "current", "previous")
        self._write_slot(source_key, "current", raw, text, meta)
        self.save_history_version(source_key, meta.version, text, meta)
        self._clear_slot(source_key, "pending")

    def save_pending(self, source_key: str, raw: bytes, text: str, meta: RuleVersionMeta) -> None:
        self._write_slot(source_key, "pending", raw, text, meta)

    def update_current_meta(self, source_key: str, meta: RuleVersionMeta) -> None:
        """Update current.json metadata in place without rewriting raw/txt files."""
        meta_path = self._file(source_key, "current", "json")
        if meta_path.is_file():
            _atomic_write(meta_path, json.dumps(asdict(meta), ensure_ascii=False, indent=1))

    def promote_pending(self, source_key: str) -> bool:
        pending = self._load_slot(source_key, "pending")
        if pending is None:
            return False
        meta, _text = pending
        current = self.get_current(source_key)
        if current is not None and current[0].version != meta.version:
            self._copy_slot(source_key, "current", "previous")
        try:
            raw = self._file(source_key, "pending", "raw").read_bytes()
            text = self._file(source_key, "pending", "txt").read_text(encoding="utf-8")
        except OSError:
            return False
        self._write_slot(source_key, "current", raw, text, meta)
        self.save_history_version(source_key, meta.version, text, meta)
        self._clear_slot(source_key, "pending")
        return True

    def discard_pending(self, source_key: str) -> None:
        self._clear_slot(source_key, "pending")

    def archive_season(self, source_key: str, season_label: str = "") -> Path:
        """Move current season's history/diffs/tu_archive under ``seasons/<label>/`` so a new season starts clean."""
        base = self._dir(source_key)
        seasons_root = base / "seasons"
        seasons_root.mkdir(parents=True, exist_ok=True)
        safe_label = _safe_part(season_label or f"season_{int(time.time())}")
        dest = seasons_root / safe_label
        if dest.exists():
            dest = seasons_root / f"{safe_label}_{int(time.time())}"
        dest.mkdir(parents=True, exist_ok=True)

        for sub_name in ("history", "diffs", "tu_archive"):
            src = base / sub_name
            if src.exists():
                shutil.move(str(src), str(dest / sub_name))
        cur_meta = self._file(source_key, "current", "json")
        if cur_meta.is_file():
            shutil.copy2(cur_meta, dest / "last_current.json")
        self._clear_slot(source_key, "previous")
        self._clear_slot(source_key, "pending")
        return dest

    def list_seasons(self, source_key: str) -> list[dict[str, Any]]:
        """List archived past seasons stored under ``seasons/``."""
        seasons_root = self._dir(source_key) / "seasons"
        if not seasons_root.is_dir():
            return []
        rows: list[dict[str, Any]] = []
        for entry in sorted(seasons_root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not entry.is_dir():
                continue
            tu_cnt = len(list((entry / "tu_archive").glob("*.json"))) if (entry / "tu_archive").is_dir() else 0
            diff_cnt = len(list((entry / "diffs").glob("*.json"))) if (entry / "diffs").is_dir() else 0
            hist_cnt = len(list((entry / "history").glob("*.md"))) if (entry / "history").is_dir() else 0
            rows.append({
                "season": entry.name,
                "tu_archive_count": tu_cnt,
                "diff_count": diff_cnt,
                "history_count": hist_cnt,
                "archived_at": entry.stat().st_mtime,
            })
        return rows

    def delete_season(self, source_key: str, season: str) -> bool:
        """Delete one archived past season directory safely."""
        s = (season or "").strip()
        if not s:
            return False
        seasons_root = (self._dir(source_key) / "seasons").resolve()
        target = self._scope_dir(source_key, s)
        if not target.is_dir() or target == seasons_root or not target.is_relative_to(seasons_root):
            return False
        shutil.rmtree(target)
        return True

    def save_diff(self, source_key: str, old_version: str, new_version: str, diff: dict[str, Any], report_md: str) -> dict[str, str]:
        diff_dir = self._dir(source_key) / "diffs"
        base = f"{_safe_part(old_version)}_to_{_safe_part(new_version)}"
        json_path = diff_dir / (base + ".json")
        md_path = diff_dir / (base + ".md")
        payload = {
            **diff,
            "source_key": source_key,
            "old_version": old_version,
            "new_version": new_version,
            "saved_at": time.time(),
        }
        _atomic_write(json_path, json.dumps(payload, ensure_ascii=False, indent=1))
        _atomic_write(md_path, report_md)
        try:
            files = sorted(diff_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in files[200:]:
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

    def get_latest_diff_markdown(self, source_key: str, *, filename: str = "", season: str = "") -> dict[str, str] | None:
        """Return the newest (or named) saved diff report for the console."""
        diff_dir = self._scope_dir(source_key, season) / "diffs"
        if filename:
            safe = Path(filename).name
            target = diff_dir / safe
            if target.is_file() and target.suffix == ".md":
                try:
                    return {"filename": target.name, "markdown": target.read_text(encoding="utf-8")}
                except OSError:
                    return None
            return None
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

    # ---- Historical TU PDF archive ----

    def _tu_paths(self, source_key: str, tu_version: str, *, season: str = "") -> tuple[Path, Path]:
        base = _safe_part(normalize_tu_label(tu_version))
        tdir = self._tu_archive_dir(source_key, season)
        return tdir / f"{base}.json", tdir / f"{base}.md"

    def has_tu_archive(self, source_key: str, tu_version: str, *, season: str = "") -> bool:
        json_path, md_path = self._tu_paths(source_key, tu_version, season=season)
        return json_path.is_file() and md_path.is_file()

    def save_tu_archive(
        self,
        source_key: str,
        tu_version: str,
        *,
        pdf_url: str,
        markdown: str,
        rule_ids: list[str] | None = None,
        ai_summary: str = "",
        used_ai: bool = False,
        from_combined: bool = False,
    ) -> dict[str, Any]:
        label = normalize_tu_label(tu_version)
        json_path, md_path = self._tu_paths(source_key, label)
        extracted_rules = rule_ids if rule_ids is not None else extract_rule_ids(markdown)
        record = {
            "source_key": source_key,
            "version": label,
            "pdf_url": pdf_url,
            "rule_ids": extracted_rules,
            "char_count": len(markdown),
            "ai_summary": ai_summary,
            "used_ai": bool(used_ai),
            "from_combined": bool(from_combined),
            "archived_at": time.time(),
            "excerpt": _excerpt(markdown, 260),
        }
        _atomic_write(md_path, markdown)
        _atomic_write(json_path, json.dumps(record, ensure_ascii=False, indent=1))
        return record

    def get_tu_archive(self, source_key: str, tu_version: str, *, season: str = "") -> dict[str, Any] | None:
        json_path, md_path = self._tu_paths(source_key, tu_version, season=season)
        if not json_path.is_file():
            return None
        try:
            meta = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict):
            return None
        markdown = ""
        if md_path.is_file():
            try:
                markdown = md_path.read_text(encoding="utf-8")
            except OSError:
                markdown = ""
        return {**meta, "markdown": markdown, "is_no_change": is_empty_tu_markdown(markdown or str(meta.get("excerpt") or ""))}

    def update_tu_archive_summary(self, source_key: str, tu_version: str, summary: str, *, used_ai: bool = True) -> dict[str, Any] | None:
        existing = self.get_tu_archive(source_key, tu_version)
        if existing is None:
            return None
        json_path, _md_path = self._tu_paths(source_key, tu_version)
        record = {k: v for k, v in existing.items() if k != "markdown"}
        record["ai_summary"] = (summary or "").strip()
        record["used_ai"] = bool(used_ai)
        record["analyzed_at"] = time.time()
        _atomic_write(json_path, json.dumps(record, ensure_ascii=False, indent=1))
        return record

    def list_tu_archives(self, source_key: str, *, season: str = "") -> list[dict[str, Any]]:
        tdir = self._tu_archive_dir(source_key, season)
        if not tdir.is_dir():
            return []
        rows: list[dict[str, Any]] = []
        for path in tdir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                md_path = path.with_suffix(".md")
                md_sample = ""
                if md_path.is_file():
                    try:
                        md_sample = md_path.read_text(encoding="utf-8")[:500]
                    except OSError:
                        md_sample = ""
                data["is_no_change"] = is_empty_tu_markdown(md_sample or str(data.get("excerpt") or ""))
                rows.append(data)
        rows.sort(key=lambda r: _tu_sort_key(str(r.get("version") or "")), reverse=True)
        return rows

    def list_diffs(self, source_key: str, *, season: str = "") -> list[dict[str, Any]]:
        diff_dir = self._scope_dir(source_key, season) / "diffs"
        if not diff_dir.is_dir():
            return []
        rows: list[dict[str, Any]] = []
        for path in diff_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            stem = path.stem
            old_v = str(data.get("old_version") or "")
            new_v = str(data.get("new_version") or "")
            if (not old_v or not new_v) and "_to_" in stem:
                old_v, new_v = stem.split("_to_", 1)
            rows.append({
                "kind": "diff",
                "filename": path.with_suffix(".md").name,
                "old_version": old_v,
                "new_version": new_v,
                "counts": data.get("counts") or {},
                "total": int(data.get("total") or 0),
                "saved_at": float(data.get("saved_at") or path.stat().st_mtime),
                "changes": data.get("changes") or [],
            })
        rows.sort(
            key=lambda r: (_tu_sort_key(str(r.get("new_version") or "")), float(r.get("saved_at") or 0.0)),
            reverse=True,
        )
        return rows

    def get_timeline(self, source_key: str, *, season: str = "") -> list[dict[str, Any]]:
        """Return unified TU evolution timeline combining manual diffs, TU PDF archives, and history versions."""
        entries: list[dict[str, Any]] = []
        for d in self.list_diffs(source_key, season=season):
            entries.append({
                "kind": "diff",
                "version": d["new_version"],
                "from_version": d["old_version"],
                "counts": d["counts"],
                "total": d["total"],
                "diff_filename": d["filename"],
                "timestamp": d["saved_at"],
                "rule_ids": sorted({
                    str(c.get("title") or "").split()[0]
                    for c in (d.get("changes") or [])
                    if isinstance(c, dict) and str(c.get("key") or "").startswith("rule:")
                })[:20],
            })
        for ar in self.list_tu_archives(source_key, season=season):
            entries.append({
                "kind": "tu_archive",
                "version": str(ar.get("version") or ""),
                "from_version": "",
                "pdf_url": str(ar.get("pdf_url") or ""),
                "rule_ids": list(ar.get("rule_ids") or [])[:25],
                "has_ai_summary": bool(ar.get("ai_summary")),
                "ai_summary": str(ar.get("ai_summary") or ""),
                "used_ai": bool(ar.get("used_ai")),
                "from_combined": bool(ar.get("from_combined")),
                "is_no_change": bool(ar.get("is_no_change")),
                "excerpt": str(ar.get("excerpt") or ""),
                "timestamp": float(ar.get("archived_at") or 0.0),
            })
        entries.sort(
            key=lambda e: (_tu_sort_key(str(e.get("version") or "")), 1 if e["kind"] == "diff" else 0, float(e.get("timestamp") or 0.0)),
            reverse=True,
        )
        return entries

    def search_rule_history(self, source_key: str, query: str, *, season: str = "") -> list[dict[str, Any]]:
        """Search rule evolution across diffs and backfilled TU archives by rule ID or TU version."""
        q = (query or "").strip()
        if not q:
            return []
        q_upper = q.upper()
        rule_pat = re.compile(rf"\b{re.escape(q_upper)}\b")
        hits: list[dict[str, Any]] = []

        for d in self.list_diffs(source_key, season=season):
            ver_match = q_upper in str(d.get("new_version") or "").upper() or q_upper in str(d.get("old_version") or "").upper()
            for ch in d.get("changes") or []:
                if not isinstance(ch, dict):
                    continue
                key_str = str(ch.get("key") or "")
                title_str = str(ch.get("title") or "")
                old_str = str(ch.get("old") or "")
                new_str = str(ch.get("new") or "")
                hay = f"{key_str} {title_str} {old_str} {new_str}".upper()
                if ver_match or key_str.upper() == f"RULE:{q_upper}" or rule_pat.search(hay) or q_upper in title_str.upper():
                    hits.append({
                        "kind": "diff",
                        "version": f"{d['old_version']} → {d['new_version']}",
                        "sort_version": d["new_version"],
                        "change": str(ch.get("change") or "modified"),
                        "title": title_str or key_str,
                        "old": _excerpt(old_str, 400),
                        "new": _excerpt(new_str, 400),
                    })

        for ar in self.list_tu_archives(source_key, season=season):
            ver = str(ar.get("version") or "")
            full = self.get_tu_archive(source_key, ver, season=season)
            md = str((full or {}).get("markdown") or "")
            rule_ids = [str(r).upper() for r in (ar.get("rule_ids") or [])]
            if q_upper == ver.upper() or q_upper in rule_ids or rule_pat.search(md.upper()):
                # Extract matching lines around the rule ID when searching by rule ID.
                snippet = str(ar.get("ai_summary") or "")
                if not snippet and q_upper != ver.upper():
                    lines = md.splitlines()
                    matched_chunks: list[str] = []
                    for idx, line in enumerate(lines):
                        if rule_pat.search(line.upper()):
                            window = " ".join(lines[max(0, idx - 1) : min(len(lines), idx + 4)])
                            matched_chunks.append(_excerpt(window, 360))
                            if len(matched_chunks) >= 2:
                                break
                    snippet = " | ".join(matched_chunks)
                if not snippet:
                    snippet = _excerpt(md, 400)
                hits.append({
                    "kind": "tu_archive",
                    "version": ver,
                    "sort_version": ver,
                    "change": "tu_update",
                    "title": f"{ver} 官方 Team Update",
                    "pdf_url": str(ar.get("pdf_url") or ""),
                    "ai_summary": str(ar.get("ai_summary") or ""),
                    "excerpt": snippet,
                })

        hits.sort(key=lambda h: _tu_sort_key(str(h.get("sort_version") or "")), reverse=True)
        return hits[:40]

    def _resolve_version_token(self, source_key: str, raw: str, *, season: str = "") -> tuple[str, int | None]:
        """Normalize 'TU7'/'7'/'TU07'/'latest'/'current' into (label, numeric_tu_or_None)."""
        token = (raw or "").strip()
        if not token:
            return "", None
        if token.lower() in ("latest", "current", "newest", "最新", "当前"):
            cur = self.get_current(source_key) if not season else None
            if cur is not None:
                token = cur[0].version
            else:
                archives = self.list_tu_archives(source_key, season=season)
                if archives:
                    token = str(archives[0].get("version") or "")
        m = re.fullmatch(r"(?:TU[-\s]*)?(\d{1,3})", token, re.IGNORECASE)
        if m:
            num = int(m.group(1))
            return f"TU{num:02d}", num
        return token, None

    @staticmethod
    def _extract_filtered_sections(markdown: str, rule_filter: str, max_chars: int = 3500) -> str:
        """Keep paragraphs/windows matching rule_filter so AI sees focused context."""
        if not rule_filter:
            return markdown[:max_chars]
        pat = re.compile(re.escape(rule_filter.strip()), re.IGNORECASE)
        lines = (markdown or "").splitlines()
        chunks: list[str] = []
        used_idx: set[int] = set()
        for idx, line in enumerate(lines):
            if pat.search(line):
                lo = max(0, idx - 2)
                hi = min(len(lines), idx + 8)
                if idx in used_idx:
                    continue
                for k in range(lo, hi):
                    used_idx.add(k)
                chunks.append("\n".join(lines[lo:hi]).strip())
        joined = "\n---\n".join(c for c in chunks if c)
        return joined[:max_chars]

    def get_single_tu_detail(self, source_key: str, version: str, *, season: str = "", max_chars: int = 10000) -> dict[str, Any] | None:
        """Return full archived Team Update text + metadata + matching diff for one TU."""
        label, _num = self._resolve_version_token(source_key, version, season=season)
        if not label:
            return None
        ar = self.get_tu_archive(source_key, label, season=season)
        diffs = [d for d in self.list_diffs(source_key, season=season) if str(d.get("new_version") or "").upper() == label.upper()]
        hist_file = self._history_dir(source_key, season) / f"{_safe_part(label)}.md"
        if ar is None and not diffs and not hist_file.is_file():
            return None
        md = str((ar or {}).get("markdown") or "").strip()
        truncated = len(md) > max_chars
        return {
            "ok": True,
            "mode": "single_tu",
            "source_key": source_key,
            "season": season or "current",
            "version": label,
            "has_tu_archive": ar is not None,
            "is_no_change": bool((ar or {}).get("is_no_change")),
            "pdf_url": str((ar or {}).get("pdf_url") or ""),
            "rule_ids": list((ar or {}).get("rule_ids") or [])[:40],
            "ai_summary": str((ar or {}).get("ai_summary") or ""),
            "markdown": md[:max_chars],
            "truncated": truncated,
            "total_chars": len(md),
            "has_full_manual_history": hist_file.is_file(),
            "matching_diffs": [
                {
                    "from_version": d["old_version"],
                    "to_version": d["new_version"],
                    "counts": d["counts"],
                    "total": d["total"],
                }
                for d in diffs[:3]
            ],
        }

    def compare_versions(
        self,
        source_key: str,
        from_version: str,
        to_version: str,
        *,
        season: str = "",
        rule_filter: str = "",
        max_chars: int = 12000,
    ) -> dict[str, Any]:
        """Compare any two TU versions via full manual diff (if both saved) or cumulative TU archives (from, to]."""
        from_label, from_num = self._resolve_version_token(source_key, from_version, season=season)
        to_label, to_num = self._resolve_version_token(source_key, to_version, season=season)
        if not from_label or not to_label:
            return {"ok": False, "error": "请提供有效的 from_version 与 to_version（如 TU07 和 TU10）。"}

        swapped = False
        if from_num is not None and to_num is not None and from_num > to_num:
            from_label, to_label = to_label, from_label
            from_num, to_num = to_num, from_num
            swapped = True

        if from_label.upper() == to_label.upper():
            single = self.get_single_tu_detail(source_key, to_label, season=season, max_chars=max_chars)
            if single is None:
                return {
                    "ok": False,
                    "source_key": source_key,
                    "season": season or "current",
                    "from_version": from_label,
                    "to_version": to_label,
                    "error": f"本地未找到 {to_label} 的归档或历史手册，请联系管理员执行 /watch_backfill。",
                }
            single["note"] = "起始版本与目标版本相同，返回该期完整内容。"
            return single

        rf = (rule_filter or "").strip()
        hist_dir = self._history_dir(source_key, season)
        old_hist = hist_dir / f"{_safe_part(from_label)}.md"
        new_hist = hist_dir / f"{_safe_part(to_label)}.md"

        # Collect any archived TUs in (from_num, to_num] as either primary source or supplementary General notices.
        expected_tus: list[str] = []
        if from_num is not None and to_num is not None and (to_num - from_num) <= 50:
            expected_tus = [f"TU{n:02d}" for n in range(from_num + 1, to_num + 1)]

        # Strategy A: Both full manuals exist in history/ -> exact clause-level manual diff + supplementary TU notes.
        if old_hist.is_file() and new_hist.is_file():
            diff = compute_rule_diff(
                old_hist.read_text(encoding="utf-8"),
                new_hist.read_text(encoding="utf-8"),
                max_excerpt_chars=800,
            )
            changes = diff.get("changes") or []
            if rf:
                rf_up = rf.upper()
                changes = [
                    ch for ch in changes
                    if rf_up in f"{ch.get('key', '')} {ch.get('title', '')} {ch.get('old', '')} {ch.get('new', '')}".upper()
                ]
            packed_changes: list[dict[str, Any]] = []
            used = 0
            truncated = False
            for ch in changes:
                item = {
                    "change": ch.get("change"),
                    "title": ch.get("title") or ch.get("key"),
                    "old": ch.get("old", ""),
                    "new": ch.get("new", ""),
                }
                cost = len(item["old"]) + len(item["new"]) + len(str(item["title"])) + 40
                if used + cost > max_chars and packed_changes:
                    truncated = True
                    break
                packed_changes.append(item)
                used += cost
            supp_tus: list[dict[str, Any]] = []
            for lbl in expected_tus:
                ar = self.get_tu_archive(source_key, lbl, season=season)
                if ar:
                    md = str(ar.get("markdown") or "").strip()
                    if rf and rf.lower() not in md.lower():
                        continue
                    supp_tus.append({
                        "version": lbl,
                        "pdf_url": str(ar.get("pdf_url") or ""),
                        "ai_summary": str(ar.get("ai_summary") or ""),
                        "excerpt": _excerpt(md, 600),
                    })
            return {
                "ok": True,
                "mode": "manual_diff",
                "source_key": source_key,
                "from_version": from_label,
                "to_version": to_label,
                "swapped": swapped,
                "rule_filter": rf,
                "counts": diff.get("counts") or {},
                "matched_changes": len(changes),
                "changes": packed_changes,
                "truncated": truncated,
                "supplementary_tus": supp_tus,
            }

        # Strategy B: Cumulative official Team Update archive texts over (from_num, to_num].
        if not expected_tus:
            return {
                "ok": False,
                "source_key": source_key,
                "from_version": from_label,
                "to_version": to_label,
                "error": f"本地缺少 {from_label} 或 {to_label} 的完整手册，且版本号不是标准 TU 编号区间。",
            }

        included: list[str] = []
        missing: list[str] = []
        entries: list[dict[str, Any]] = []
        remaining_budget = max_chars
        truncated = False
        omitted_due_to_budget: list[str] = []

        for lbl in expected_tus:
            ar = self.get_tu_archive(source_key, lbl, season=season)
            if ar is None:
                missing.append(lbl)
                continue
            included.append(lbl)
            raw_md = str(ar.get("markdown") or "").strip()
            body = self._extract_filtered_sections(raw_md, rf, max_chars=max(600, remaining_budget)) if rf else raw_md
            if rf and not body:
                continue
            if remaining_budget <= 200 and entries:
                truncated = True
                omitted_due_to_budget.append(lbl)
                continue
            entry_trunc = len(body) > remaining_budget
            slice_md = body[:remaining_budget] if entry_trunc else body
            if entry_trunc:
                truncated = True
            remaining_budget = max(0, remaining_budget - len(slice_md))
            entries.append({
                "version": lbl,
                "pdf_url": str(ar.get("pdf_url") or ""),
                "rule_ids": list(ar.get("rule_ids") or [])[:30],
                "ai_summary": str(ar.get("ai_summary") or ""),
                "markdown": slice_md,
                "truncated": entry_trunc,
            })

        hint_parts: list[str] = []
        if missing:
            hint_parts.append(
                f"以下期次尚未归档到本地：{', '.join(missing)}。请如实告知用户缺失期次，勿编造内容；管理员可执行 /watch_backfill {'ftc' if source_key == FTC_RULES_KEY else 'frc'} 补齐。"
            )
        if omitted_due_to_budget:
            hint_parts.append(
                f"因单次返回长度限制，{', '.join(omitted_due_to_budget)} 正文未展开，可缩小区间分批查询。"
            )
        if rf and included and not entries:
            hint_parts.append(f"在已归档的 {', '.join(included)} 中均未检索到与 `{rf}` 相关的修改记录。")

        return {
            "ok": bool(included),
            "mode": "tu_range",
            "source_key": source_key,
            "from_version": from_label,
            "to_version": to_label,
            "swapped": swapped,
            "rule_filter": rf,
            "expected_versions": expected_tus,
            "included_versions": included,
            "missing_versions": missing,
            "entries": entries,
            "truncated": truncated,
            "omitted_versions": omitted_due_to_budget,
            "hint": " ".join(hint_parts),
        }

    # ---- Storage inventory & AI cache maintenance ----

    @staticmethod
    def _dir_stats(directory: Path) -> tuple[int, int]:
        if not directory.is_dir():
            return 0, 0
        files = 0
        total_bytes = 0
        for p in directory.rglob("*"):
            if p.is_file():
                files += 1
                try:
                    total_bytes += p.stat().st_size
                except OSError:
                    pass
        return files, total_bytes

    def get_storage_summary(self) -> dict[str, Any]:
        """Summarize disk usage and counts under ``rule_versions/`` for each rule source."""
        sources: list[dict[str, Any]] = []
        total_bytes = 0
        total_files = 0
        total_tu_ai_cache = 0
        for key in RULE_SOURCE_KEYS:
            base = self._dir(key)
            s_files, s_bytes = self._dir_stats(base)
            total_bytes += s_bytes
            total_files += s_files

            tu_archives = self.list_tu_archives(key)
            tu_ai_count = sum(1 for a in tu_archives if str(a.get("ai_summary") or "").strip())
            total_tu_ai_cache += tu_ai_count

            hist_files, hist_bytes = self._dir_stats(base / "history")
            diff_files, diff_bytes = self._dir_stats(base / "diffs")
            tu_files, tu_bytes = self._dir_stats(base / "tu_archive")

            season_rows: list[dict[str, Any]] = []
            for s in self.list_seasons(key):
                sname = str(s.get("season") or "")
                sf, sb = self._dir_stats(base / "seasons" / sname)
                season_rows.append({
                    **s,
                    "files": sf,
                    "bytes": sb,
                })

            cur_slot = self.get_current(key)
            sources.append({
                "source_key": key,
                "label": RULE_SOURCE_SPECS[key].label,
                "current_version": cur_slot[0].version if cur_slot else "",
                "total_files": s_files,
                "total_bytes": s_bytes,
                "history_files": hist_files,
                "history_bytes": hist_bytes,
                "diff_files": diff_files,
                "diff_bytes": diff_bytes,
                "tu_archive_count": len(tu_archives),
                "tu_archive_files": tu_files,
                "tu_archive_bytes": tu_bytes,
                "tu_ai_cache_count": tu_ai_count,
                "seasons": season_rows,
            })

        return {
            "total_files": total_files,
            "total_bytes": total_bytes,
            "total_tu_ai_cache": total_tu_ai_cache,
            "sources": sources,
        }

    def clear_tu_ai_summaries(self, source_key: str | None = None) -> int:
        """Clear cached AI summaries in ``tu_archive/*.json`` while preserving extracted TU text."""
        keys = (source_key,) if (source_key and source_key in RULE_SOURCE_KEYS) else RULE_SOURCE_KEYS
        cleared = 0
        for key in keys:
            tdir = self._tu_archive_dir(key)
            if not tdir.is_dir():
                continue
            for jpath in sorted(tdir.glob("*.json")):
                try:
                    data = json.loads(jpath.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                if str(data.get("ai_summary") or "").strip():
                    data["ai_summary"] = ""
                    data["used_ai"] = False
                    _atomic_write(jpath, json.dumps(data, ensure_ascii=False, indent=1))
                    cleared += 1
        return cleared


# ─── Official page adapters ────────────────────────────────────────────────


def _strip_query(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def derive_frc_html_url(pdf_url: str) -> str:
    """Derive the official Azure Blob HTML manual URL from the FRC PDF manual URL."""
    clean = _strip_query(pdf_url)
    m = re.match(r"^(https?://[^/]+/frc\d+/Manual)/([^/]+)\.pdf$", clean, re.I)
    if not m:
        return ""
    return f"{m.group(1)}/HTML/{m.group(2)}.htm"


def derive_frc_tu_urls(latest_tu_url: str) -> list[tuple[str, str]]:
    """Derive ``[(TU01, url), ..., (TUxx, url)]`` from the latest FRC TeamUpdateXX.pdf URL."""
    clean = _strip_query(latest_tu_url)
    m = re.search(r"^(.*TeamUpdate)(\d{1,2})(\.pdf)$", clean, re.I)
    if not m:
        return []
    prefix, num_str, suffix = m.group(1), m.group(2), m.group(3)
    width = max(2, len(num_str))
    latest_num = int(num_str)
    if latest_num <= 0 or latest_num > 60:
        return []
    return [(f"TU{n:02d}", f"{prefix}{n:0{width}d}{suffix}") for n in range(1, latest_num + 1)]


def discover_ftc_manual(page_html: str, page_url: str = FTC_MANUAL_PAGE_URL) -> ManualDiscovery:
    """Discover FTC HTML manual, PDF fallback, version hint, and all TU PDF links."""
    soup = BeautifulSoup(page_html, "html.parser")
    html_url = ""
    pdf_url = ""
    combined_tu_url = ""
    tu_latest_url = ""
    tu_map: dict[int, str] = {}

    for anchor in soup.find_all("a", href=True):
        text = _norm_ws(anchor.get_text(" ", strip=True))
        href = urljoin(page_url, str(anchor.get("href") or "").strip())
        low_text = text.lower()
        low_href = _strip_query(href).lower()

        if "chatbot" in low_text:
            continue
        if (low_href.endswith("/ftc/game/cm-html") or ("competition manual" in low_text and "html" in low_text)) and not html_url:
            html_url = href
        elif low_href.endswith("/ftc/game/manual") and not pdf_url:
            pdf_url = href
        elif low_href.endswith("/ftc/game/tu-combined") and not combined_tu_url:
            combined_tu_url = href
        elif low_href.endswith("/ftc/game/tu-latest") and not tu_latest_url:
            tu_latest_url = href
        else:
            m_tu = re.search(r"/tu-(\d{1,3})$", low_href)
            if m_tu:
                tu_map[int(m_tu.group(1))] = href

    if not html_url:
        html_url = urljoin(page_url, "/ftc/game/cm-html")
    if not pdf_url:
        pdf_url = urljoin(page_url, "/ftc/game/manual")

    tu_links = [(f"TU{num:02d}", tu_map[num]) for num in sorted(tu_map)]
    page_text = _norm_ws(soup.get_text(" ", strip=True))
    match = re.search(r"Competition Manual\s*-\s*Version\s+([A-Za-z0-9._-]+)", page_text, re.I)
    hint = match.group(1) if match else (tu_links[-1][0] if tu_links else "")
    tu_pdf_url = tu_map[max(tu_map)] if tu_map else tu_latest_url

    return ManualDiscovery(
        html_url=html_url,
        pdf_url=pdf_url,
        version_hint=hint,
        tu_pdf_url=tu_pdf_url,
        tu_links=tu_links,
        combined_tu_url=combined_tu_url,
    )


def discover_frc_manual(page_html: str, page_url: str = FRC_MANUAL_PAGE_URL) -> ManualDiscovery:
    """Discover FRC PDF manual, derived/linked HTML manual, version hint, and TU PDF links."""
    soup = BeautifulSoup(page_html, "html.parser")
    pdf_candidates: list[tuple[int, str]] = []
    explicit_html = ""
    latest_tu_url = ""
    latest_tu_num = -1
    combined_tu_url = ""

    for anchor in soup.find_all("a", href=True):
        text = _norm_ws(anchor.get_text(" ", strip=True))
        href = urljoin(page_url, str(anchor.get("href") or "").strip())
        clean_href = _strip_query(href)
        low_text = text.lower()
        low_href = clean_href.lower()

        if "teamupdate" in low_href and low_href.endswith(".pdf"):
            if "combined" in low_href:
                if not combined_tu_url:
                    combined_tu_url = clean_href
            else:
                m_num = re.search(r"teamupdate(\d{1,2})\.pdf$", low_href)
                if m_num:
                    num = int(m_num.group(1))
                    if num >= latest_tu_num:
                        latest_tu_num = num
                        latest_tu_url = clean_href
            continue

        if low_href.endswith((".htm", ".html")) and "gamemanual" in low_href and not explicit_html:
            explicit_html = clean_href
            continue

        if not low_href.endswith(".pdf") or "translations" in low_href or "teamupdates" in low_href:
            continue
        if "game manual" not in low_text or "translation" in low_text:
            continue
        score = 0 if low_text == "game manual" else (
            1 if low_href.rsplit("/", 1)[-1].startswith(tuple(str(y) for y in range(2020, 2040))) else 2
        )
        pdf_candidates.append((score, clean_href))

    if not pdf_candidates:
        raise ValueError("FRC 官方赛季材料页未找到 Game Manual PDF 链接")
    pdf_candidates.sort(key=lambda pair: pair[0])
    pdf_url = pdf_candidates[0][1]
    html_url = explicit_html or derive_frc_html_url(pdf_url)

    page_text = _norm_ws(soup.get_text(" ", strip=True))
    match = re.search(r"Team Update\s+(\d+)", page_text, re.I)
    if latest_tu_num >= 0:
        hint = f"TU{latest_tu_num:02d}"
    elif match:
        hint = f"TU{int(match.group(1)):02d}"
    else:
        hint = ""

    tu_links = derive_frc_tu_urls(latest_tu_url) if latest_tu_url else []
    return ManualDiscovery(
        html_url=html_url,
        pdf_url=pdf_url,
        version_hint=hint,
        tu_pdf_url=latest_tu_url,
        tu_links=tu_links,
        combined_tu_url=combined_tu_url,
    )


def discover_manual_details(spec: RuleSourceSpec, page_html: str) -> ManualDiscovery:
    if spec.key == FTC_RULES_KEY:
        return discover_ftc_manual(page_html, spec.page_url)
    return discover_frc_manual(page_html, spec.page_url)


def choose_ftc_manual(page_html: str, page_url: str = FTC_MANUAL_PAGE_URL) -> tuple[str, str]:
    """Compatibility helper returning ``(preferred_manual_url, version_hint)``."""
    info = discover_ftc_manual(page_html, page_url)
    return info.html_url or info.pdf_url, info.version_hint


def choose_frc_manual(page_html: str, page_url: str = FRC_MANUAL_PAGE_URL) -> tuple[str, str]:
    """Compatibility helper returning ``(pdf_url, version_hint)``."""
    info = discover_frc_manual(page_html, page_url)
    return info.pdf_url, info.version_hint


def discover_manual(spec: RuleSourceSpec, page_html: str) -> tuple[str, str]:
    info = discover_manual_details(spec, page_html)
    return (info.html_url or info.pdf_url), info.version_hint


# ─── Charset detection & HTML → structured Markdown ────────────────────────


_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?\s*([A-Za-z0-9._-]+)", re.I)
_TOC_CLASS_RE = re.compile(r"^MsoToc\d*$", re.I)


def _valid_codec(name: str) -> str:
    candidate = (name or "").strip().strip("\"'")
    if not candidate:
        return ""
    try:
        codecs.lookup(candidate)
        return candidate
    except LookupError:
        return ""


def detect_html_charset(raw: bytes, content_type: str = "") -> str:
    """Detect HTML charset prioritizing HTTP Content-Type, then HTML meta tags, else UTF-8."""
    if content_type:
        m_ct = _CHARSET_RE.search(content_type)
        if m_ct:
            codec = _valid_codec(m_ct.group(1))
            if codec:
                return codec
    head_ascii = raw[:4096].decode("ascii", errors="ignore")
    m_meta = _CHARSET_RE.search(head_ascii)
    if m_meta:
        codec = _valid_codec(m_meta.group(1))
        if codec:
            return codec
    return "utf-8"


def detect_source_format(raw: bytes, *, content_type: str = "", url: str = "") -> str:
    if raw.startswith(b"%PDF-"):
        return "pdf"
    ct = (content_type or "").lower()
    if "pdf" in ct:
        return "pdf"
    if "html" in ct:
        return "html"
    low_url = _strip_query(url).lower()
    if low_url.endswith(".pdf"):
        return "pdf"
    return "html"


def _render_markdown_table(table_tag: Tag) -> list[str]:
    """Convert an HTML ``<table>`` into Markdown table lines; unwrap 1x1 Word callout boxes."""
    raw_rows: list[list[str]] = []
    for tr in table_tag.find_all("tr", recursive=True):
        # Skip nested sub-tables handled separately or flatten their cells safely.
        if tr.find_parent("table") is not table_tag:
            continue
        cells = list(tr.find_all(["th", "td"], recursive=False))
        if not cells:
            continue
        row_vals = [_norm_ws(c.get_text(" ", strip=True)).replace("|", "\\|") for c in cells]
        if any(row_vals):
            raw_rows.append(row_vals)

    if not raw_rows:
        return []
    max_cols = max(len(r) for r in raw_rows)
    # Word uses 1-column / 1-row bordered tables for rule boxes and callouts.
    if len(raw_rows) == 1 and max_cols == 1:
        lines: list[str] = []
        for p in table_tag.find_all(["p", "li"]):
            txt = _norm_ws(p.get_text(" ", strip=True))
            if txt:
                lines.append(txt)
        return lines if lines else [raw_rows[0][0]]
    if max_cols < 2:
        return [r[0] for r in raw_rows if r and r[0]]

    padded = [r + [""] * (max_cols - len(r)) for r in raw_rows]
    header = "| " + " | ".join(padded[0]) + " |"
    sep = "| " + " | ".join("---" for _ in range(max_cols)) + " |"
    body = ["| " + " | ".join(row) + " |" for row in padded[1:]]
    return [header, sep, *body]


def html_to_markdown(raw: bytes, *, content_type: str = "") -> str:
    """Convert Word-exported or standard HTML manual bytes into clean structured Markdown."""
    charset = detect_html_charset(raw, content_type=content_type)
    html = raw.decode(charset, errors="replace")
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "head"]):
        tag.decompose()
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    root = soup.body or soup
    out: list[str] = []

    def _is_toc_tag(tag: Tag) -> bool:
        classes = tag.get("class") or []
        if isinstance(classes, str):
            classes = [classes]
        return any(_TOC_CLASS_RE.match(str(c)) for c in classes)

    def _walk(node: Tag) -> None:
        for child in node.children:
            if not isinstance(child, Tag):
                continue
            name = (child.name or "").lower()
            if name in ("script", "style", "noscript"):
                continue
            if _is_toc_tag(child):
                continue
            if name in ("h1", "h2", "h3", "h4"):
                txt = _norm_ws(child.get_text(" ", strip=True))
                if txt:
                    level = int(name[1])
                    out.append(f"{'#' * level} {txt}")
            elif name == "table":
                out.extend(_render_markdown_table(child))
            elif name == "p":
                txt = _norm_ws(child.get_text(" ", strip=True))
                if txt:
                    out.append(txt)
            elif name == "li":
                txt = _norm_ws(child.get_text(" ", strip=True))
                if txt:
                    if _RULE_RE.match(txt) or txt.startswith(("- ", "* ")):
                        out.append(txt)
                    else:
                        out.append(f"- {txt}")
            elif name in ("blockquote", "pre"):
                txt = _norm_ws(child.get_text(" ", strip=True))
                if txt:
                    out.append(txt)
            else:
                _walk(child)

    _walk(root)
    if not out:
        return root.get_text("\n", strip=True)
    return "\n".join(out)


def extract_pdf_text(raw: bytes, *, max_pages: int | None = None) -> str:
    """Extract plain text from PDF bytes using pypdf."""
    if PdfReader is None:
        raise ValueError("pypdf 不可用，无法解析 PDF 文档")
    reader = PdfReader(io.BytesIO(raw))
    pages = reader.pages[:max_pages] if max_pages is not None else reader.pages
    parts: list[str] = []
    for page in pages:
        try:
            parts.append(page.extract_text() or "")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[update_watcher] PDF 页面文本提取失败：%s", exc)
    return "\n".join(parts)


def extract_document_text(raw: bytes, *, content_type: str = "") -> str:
    """Extract structured Markdown (HTML) or text (PDF) without performing network I/O."""
    if raw.startswith(b"%PDF-"):
        return extract_pdf_text(raw)
    return html_to_markdown(raw, content_type=content_type)


def extract_version(text: str, *, final_url: str = "", hint: str = "", raw_sha: str = "") -> str:
    """Read version priority: in-body ``Version:`` banner -> redirected URL filename -> index hint -> hash."""
    head = (text or "")[:6000]
    match = re.search(r"(?im)^\s*Version\s*:\s*([A-Za-z0-9._-]+)", head)
    if match:
        return match.group(1).strip()
    match = re.search(r"\bVersion\s*:\s*([A-Za-z0-9._-]+)", head)
    if match:
        return match.group(1).strip()
    if final_url:
        decoded_path = unquote(urlsplit(final_url).path or "")
        m_url = re.search(r"(?:\bTU[-\s_]*|Team[_\s-]*Update[_\s-]*)(\d{1,3})\b", decoded_path, re.I)
        if m_url:
            return f"TU{int(m_url.group(1)):02d}"
    if hint:
        return hint.strip()
    return f"H-{raw_sha[:8]}" if raw_sha else "UNKNOWN"


def split_combined_tu_text(text: str) -> dict[str, str]:
    """Split a Combined Team Update PDF text into ``{'TU01': body, ...}``."""
    normalized = normalize_rule_text(text)
    chunks: dict[str, list[str]] = {}
    current_tu = ""
    header_re = re.compile(r"^(?:#{1,4}\s+)?Team\s+Update\s+(\d{1,2})\b", re.I)
    for line in normalized.splitlines():
        m = header_re.match(line.strip())
        if m:
            current_tu = f"TU{int(m.group(1)):02d}"
            chunks.setdefault(current_tu, []).append(line)
        elif current_tu:
            chunks[current_tu].append(line)
    return {tu: "\n".join(lines).strip() for tu, lines in chunks.items() if lines}


# ─── Rule text normalization and clause-level diff ─────────────────────────

_TOC_LINE_RE = re.compile(r"(?:\.{4,}|\u2026{2,})\s*\d+\s*$")
_PAGE_FOOTER_RE = re.compile(r"^\s*\d+\s+of\s+\d+\s*$", re.I)
_VERSION_LINE_RE = re.compile(r"^\s*Version\s*:\s*\S+\s*$", re.I)
_MD_HEADING_PREFIX_RE = re.compile(r"^(#{1,4})\s+(.*)$")
_HEADING_RE = re.compile(r"^(\d+(?:\.\d+){0,4})\s+(\S.*)$")
_RULE_RE = re.compile(r"^(?:\*\*)?([A-Z]{1,3}\d{2,4})(?:\*\*)?\b\s*(.*)$")


def normalize_rule_text(text: str) -> str:
    """Normalize PDF/HTML/Markdown rule text to reduce formatting-only false diffs."""
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ").replace("\f", "\n")
    normalized = re.sub(r"(?<=\w)-\s*\n\s*(?=[a-z])", "", normalized)
    kept: list[str] = []
    for raw_line in normalized.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            # Preserve Markdown table lines while collapsing inner runs of spaces.
            line = re.sub(r"[ \t]+", " ", stripped)
        else:
            line = _norm_ws(raw_line)
            line = re.sub(r"\s+\d+\s+of\s+\d+\s*$", "", line, flags=re.I).strip()
            # Strip inline PDF running-footer version stamps (e.g. "... Version: TU14").
            line = re.sub(r"\bVersion\s*[:：]\s*(?:TU\s*\d+|\d+(?:\.\d+)*)\b", "", line, flags=re.I).strip()
            line = _norm_ws(line)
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
        md_match = _MD_HEADING_PREFIX_RE.match(line)
        bare = md_match.group(2).strip() if md_match else line
        rule_match = _RULE_RE.match(bare)
        heading_match = _HEADING_RE.match(bare)
        is_heading = False
        if heading_match and not rule_match:
            number, title = heading_match.group(1), heading_match.group(2)
            try:
                top = int(number.split(".", 1)[0])
            except ValueError:
                top = 999
            if top <= 30 and len(bare) <= 150 and not re.search(r"[.!?;]\s*$", bare) and len(title.split()) <= 14:
                is_heading = True
        if rule_match:
            if current is not None:
                blocks.append(current)
            rule_id = rule_match.group(1)
            current = {"key": f"rule:{rule_id}", "title": rule_id, "kind": "rule", "lines": [bare]}
        elif is_heading and heading_match is not None:
            if current is not None:
                blocks.append(current)
            number = heading_match.group(1)
            current = {"key": f"section:{number}", "title": bare, "kind": "section", "lines": [bare]}
        elif md_match and len(bare) <= 120:
            if current is not None:
                blocks.append(current)
            slug = _safe_part(bare.lower())[:40]
            current = {"key": f"heading:{slug}", "title": bare, "kind": "section", "lines": [bare]}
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
        joined = "\n".join(block["lines"]) if any(ln.startswith("|") for ln in block["lines"]) else _norm_ws(" ".join(block["lines"]))
        result.append(RuleBlock(key=key, title=block["title"], kind=block["kind"], text=joined))
    return result


def _excerpt(text: str, limit: int = 900) -> str:
    value = _norm_ws(text)
    return value if len(value) <= limit else value[:limit].rstrip() + "..."


def _focused_diff_pair(old_text: str, new_text: str, limit: int = 1000) -> tuple[str, str]:
    """Slice a modified block around the first actual character change instead of char 0."""
    o = _norm_ws(old_text)
    n = _norm_ws(new_text)
    if len(o) <= limit and len(n) <= limit:
        return o, n
    idx = 0
    end = min(len(o), len(n))
    while idx < end and o[idx] == n[idx]:
        idx += 1
    lead = min(80, max(20, limit // 6))
    start = max(0, idx - lead)
    prefix = "..." if start > 0 else ""

    def _window(s: str) -> str:
        seg = s[start:start + limit].strip()
        suffix = "..." if (start + limit) < len(s) else ""
        return f"{prefix}{seg}{suffix}"

    return _window(o), _window(n)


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
                old_seg, new_seg = _focused_diff_pair(old.text, block.text, max_excerpt_chars)
                changes.append({"change": "modified", "key": block.key, "title": block.title, "old": old_seg, "new": new_seg})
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
            if tag == "delete":
                for p in old_paras[i1:i2]:
                    changes.append({"change": "removed", "key": "paragraph", "title": "paragraph", "old": _excerpt(p, max_excerpt_chars), "new": ""})
    counts = {"added": 0, "removed": 0, "modified": 0}
    for change in changes:
        counts[change["change"]] += 1
    return {"counts": counts, "total": len(changes), "changes": changes, "has_changes": bool(changes)}


def render_diff_markdown(
    diff: dict[str, Any],
    *,
    source_label: str,
    old_version: str,
    new_version: str,
    manual_url: str = "",
    tu_pdf_url: str = "",
    limit: int = 80,
) -> str:
    counts = diff.get("counts") or {}
    lines = [
        f"# {source_label}: {old_version} → {new_version}",
        "",
        f"新增 {counts.get('added', 0)} 条 | 修改 {counts.get('modified', 0)} 条 | 删除 {counts.get('removed', 0)} 条",
    ]
    links: list[str] = []
    if manual_url:
        links.append(f"[新版手册]({manual_url})")
    if tu_pdf_url:
        links.append(f"[当期官方 Team Update PDF]({tu_pdf_url})")
    if links:
        lines.append("参考链接：" + " · ".join(links))
    lines.append("")
    for index, change in enumerate((diff.get("changes") or [])[:limit], 1):
        lines.append(f"## {index}. [{change.get('change')}] {change.get('title') or change.get('key')}")
        if change.get("old"):
            lines.append(f"- 旧：{change['old']}")
        if change.get("new"):
            lines.append(f"- 新：{change['new']}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


# ─── Member-friendly rule diff summarization ───────────────────────────────


RULE_DIFF_SUMMARY_SYSTEM_PROMPT = (
    "你是面向机器人队伍社员和队员的严谨 FTC/FRC 规则变更分析助手。请严格只依据给定内容，用中文输出以下三部分：\n"
    "## 一句话重点\n"
    "- 用一句话说清本版对队伍影响最大的变动。\n"
    "## 分类变更要点\n"
    "- 按影响类别分组（仅输出有变动的类别，例如：赛场与得分 / 机器人结构 / 裁判与判罚 / 赛事与奖项 / 通用公告），每条以 '- ' 开头，保留原规则编号（如 R101、G101、T404），简明说明改了什么及对备赛的影响。\n"
    "## 关键英文原文对照\n"
    "- 最多列出 3 条最关键的新增或修改原文：`英文原文短句 → 中文释义`（英文必须忠实摘自给定内容）。\n"
    "约束：若提供了「官方当期 Team Update 原文」，请以其为首要权威信源（完整涵盖其中的 General 通用公告与条款删改），手册差异仅作补充参考并忽略纯页脚/排版噪音；不得编造未出现的条款、数值或要求；不要输出寒暄或多余解释。"
)

TU_ARCHIVE_SUMMARY_SYSTEM_PROMPT = (
    "你是面向机器人队伍社员和队员的严谨 FTC/FRC Team Update 解读助手。请只依据给定的官方 Team Update 文本，用中文输出：\n"
    "## 一句话重点\n"
    "- 用一句话概括本期 Team Update 的核心变动。\n"
    "## 分类变更要点\n"
    "- 用 3-6 条 '- ' 列表说明主要修改/新增/澄清的规则（保留规则编号如 G101/R101）。\n"
    "## 关键英文原文对照\n"
    "- 最多 3 条：`英文原文短句 → 中文释义`。\n"
    "约束：严禁编造原文中不存在的信息，不要输出寒暄。"
)


def _classify_change(change: dict[str, Any]) -> str:
    key = str(change.get("key") or "")
    title = str(change.get("title") or "").upper()
    if key.startswith("rule:"):
        rid = key.split(":", 1)[1].split("#", 1)[0].upper()
        if rid.startswith("R"):
            return "机器人结构"
        if rid.startswith(("G", "H", "I", "C")):
            return "赛场与比赛规则"
        if rid.startswith(("E", "T", "L")):
            return "裁判与赛事"
        if rid.startswith("A"):
            return "奖项与评审"
    if any(w in title for w in ("ROBOT", "CONSTRUCTION", "INSPECTION")):
        return "机器人结构"
    if any(w in title for w in ("ARENA", "GAME", "SCORING")):
        return "赛场与比赛规则"
    if any(w in title for w in ("AWARD",)):
        return "奖项与评审"
    if any(w in title for w in ("TOURNAMENT", "EVENT", "LEAGUE", "CHAMPIONSHIP")):
        return "裁判与赛事"
    return "其他条款"


def deterministic_rule_summary(
    diff: dict[str, Any],
    source_label: str,
    old_version: str,
    new_version: str,
    *,
    tu_text: str = "",
    limit: int = 8,
) -> str:
    cleaned_tu = (tu_text or "").strip()
    if cleaned_tu:
        rules = extract_rule_ids(cleaned_tu, limit=12)
        paras = [ln.strip() for ln in cleaned_tu.splitlines() if ln.strip()]
        bullets: list[str] = []
        buf: list[str] = []
        for ln in paras:
            buf.append(ln)
            joined = " ".join(buf)
            if len(joined) >= 160:
                bullets.append(_excerpt(joined, 220))
                buf = []
                if len(bullets) >= 4:
                    break
        if buf and len(bullets) < 4:
            bullets.append(_excerpt(" ".join(buf), 220))
        lines = [
            "## 一句话重点",
            f"- {source_label} 更新至 {new_version}（涉及规则：{', '.join(rules) if rules else '通用公告/见官方 TU 原文'}）。",
            "",
            "## 官方 Team Update 摘录",
        ]
        for b in bullets:
            lines.append(f"- {b}")
        return "\n".join(lines)

    counts = diff.get("counts") or {}
    changes = diff.get("changes") or []
    lines = [
        "## 一句话重点",
        f"- {source_label} 从 {old_version} 更新到 {new_version}：新增 {counts.get('added', 0)} 条、修改 {counts.get('modified', 0)} 条、删除 {counts.get('removed', 0)} 条。",
        "",
        "## 分类变更要点",
    ]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for ch in changes[:limit]:
        grouped.setdefault(_classify_change(ch), []).append(ch)
    for cat, items in grouped.items():
        lines.append(f"**{cat}**")
        for change in items:
            change_kind = str(change.get("change") or "")
            label = {"added": "新增", "modified": "修改", "removed": "删除"}.get(change_kind, change_kind)
            title = change.get("title") or change.get("key") or "条款"
            if change.get("change") == "modified" and change.get("old") and change.get("new"):
                old_seg, new_seg = _focused_diff_pair(change["old"], change["new"], 140)
                if old_seg != new_seg:
                    lines.append(f"- [{label}] {title}：{old_seg} → {new_seg}")
                    continue
            snippet = _excerpt(change.get("new") or change.get("old") or "", 180)
            lines.append(f"- [{label}] {title}：{snippet}")
    if len(changes) > limit:
        lines.append(f"- 另有 {len(changes) - limit} 条变更，详见本地差异报告。")
    return "\n".join(lines)


def build_rule_diff_prompt(
    diff: dict[str, Any],
    source_label: str,
    old_version: str,
    new_version: str,
    *,
    tu_text: str = "",
    max_chars: int = 14000,
) -> str:
    counts = diff.get("counts") or {}
    parts = [
        f"来源：{source_label}", f"旧版本：{old_version}", f"新版本：{new_version}",
    ]
    cleaned_tu = (tu_text or "").strip()
    if cleaned_tu:
        parts.extend([
            "",
            "【官方当期 Team Update 原文（首要权威信源）】",
            cleaned_tu[:6500],
        ])
    changes = diff.get("changes") or []
    if changes:
        parts.extend([
            "",
            f"【手册条款级差异补充】新增 {counts.get('added', 0)}，修改 {counts.get('modified', 0)}，删除 {counts.get('removed', 0)}",
        ])
    used = sum(len(p) for p in parts)
    for index, change in enumerate(changes, 1):
        title = change.get("title") or change.get("key")
        if change.get("key") and change.get("key") != title:
            title = f"{title} ({change.get('key')})"
        chunk = [f"[{index}] {change.get('change')} | {_classify_change(change)} | {title}"]
        if change.get("old") and change.get("new"):
            old_seg, new_seg = _focused_diff_pair(change["old"], change["new"], 700)
            chunk.append("旧：" + old_seg)
            chunk.append("新：" + new_seg)
        elif change.get("old"):
            chunk.append("旧：" + _excerpt(change["old"], 700))
        elif change.get("new"):
            chunk.append("新：" + _excerpt(change["new"], 700))
        text = "\n".join(chunk)
        if used + len(text) > max_chars:
            parts.append(f"（其余 {len(changes) - index + 1} 条差异因长度省略，详见本地报告）")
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
    tu_text: str = "",
    timeout_seconds: float = 60.0,
) -> tuple[str, bool]:
    """Ask the selected chat model to summarize a rule diff (preferring official TU text)."""
    fallback = deterministic_rule_summary(diff, source_label, old_version, new_version, tu_text=tu_text)
    pid = (provider_id or "").strip()
    if not pid or not hasattr(context, "llm_generate"):
        return fallback, False
    prompt = build_rule_diff_prompt(diff, source_label, old_version, new_version, tu_text=tu_text)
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


async def summarize_tu_archive_entry(
    context: Any,
    *,
    source_label: str,
    tu_version: str,
    markdown_text: str,
    provider_id: str = "",
    max_source_chars: int = 10000,
    timeout_seconds: float = 60.0,
) -> tuple[str, bool]:
    """Generate an on-demand Chinese summary for one backfilled historical Team Update."""
    rules = extract_rule_ids(markdown_text, limit=15)
    fallback_lines = [
        f"## {source_label} {tu_version} 本地摘录",
        f"- 涉及规则编号：{', '.join(rules) if rules else '未识别到显式规则编号'}",
        f"- 摘要摘录：{_excerpt(markdown_text, 400)}",
    ]
    fallback = "\n".join(fallback_lines)
    pid = (provider_id or "").strip()
    if not pid or not hasattr(context, "llm_generate"):
        return fallback, False
    prompt = (
        f"来源：{source_label}\n"
        f"期次：{tu_version}\n"
        f"涉及规则编号：{', '.join(rules) if rules else '未知'}\n\n"
        f"Team Update 原文：\n{(markdown_text or '').strip()[:max_source_chars]}"
    )
    try:
        resp = await asyncio.wait_for(
            context.llm_generate(chat_provider_id=pid, prompt=prompt, system_prompt=TU_ARCHIVE_SUMMARY_SYSTEM_PROMPT),
            timeout=timeout_seconds,
        )
        completion = (getattr(resp, "completion_text", "") or "").strip()
        if not completion:
            logger.warning("[update_watcher] 历史 TU AI 分析返回空内容，使用本地摘录：%s %s", source_label, tu_version)
            return fallback, False
        return completion, True
    except Exception as exc:  # noqa: BLE001
        logger.warning("[update_watcher] 历史 TU AI 分析失败，使用本地摘录：%s %s (%s: %s)", source_label, tu_version, type(exc).__name__, exc)
        return fallback, False
