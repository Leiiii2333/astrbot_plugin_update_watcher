#!/usr/bin/env python3
"""Isolated end-to-end verification harness for astrbot_plugin_update_watcher v3.0.0.

Drives both user surfaces against a disposable per-run directory without touching
live AstrBot data or the phone instance:
  - Real IM commands via AstrBot's live star_handlers_registry (commands + ADMIN filters)
  - Real offline Management Console Web UI (views/console/) and Plugin Web APIs
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

PLUGIN_DIR = Path(__file__).resolve().parents[4]
APP_DIR = PLUGIN_DIR.parents[2]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from data.plugins.astrbot_plugin_update_watcher.rule_updates import (  # noqa: E402
    CURRENT_META_FILENAME,
    FRC_RULES_KEY,
    FTC_RULES_KEY,
)
from data.plugins.astrbot_plugin_update_watcher.store import (  # noqa: E402
    REQUIRED_TABLES,
    TABLE_DELIVERY_STATE,
    TABLE_QUIET_QUEUE,
    TABLE_SEEN_ITEMS,
    TABLE_SUB_DELIVERED,
    TABLE_SUBSCRIPTIONS,
)

CONSOLE_DIR = PLUGIN_DIR / "views" / "console"
PLUGIN_NAME = "astrbot_plugin_update_watcher"
RUN_ROOT = Path(os.environ.get("WATCHER_VERIFY_RUN_ROOT") or (PLUGIN_DIR / ".scratch" / ".verify-runs"))
EVIDENCE_ROOT = Path(os.environ.get("WATCHER_VERIFY_EVIDENCE_ROOT") or (PLUGIN_DIR / ".scratch" / "verify-evidence"))

CDN_PATTERNS = (
    "cdn.jsdelivr.net",
    "unpkg.com",
    "cdnjs.cloudflare.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
)
RE_RAW_FEISHU_ID = re.compile(r"\b(o[cu]_[0-9a-zA-Z]{6})([0-9a-zA-Z]+)([0-9a-zA-Z]{4})\b")

BRIDGE_SDK_JS = """
window.AstrBotPluginView = {
  ready: async () => ({ isDark: false, themeColors: { primary: '#1976d2' } }),
  getContext: () => ({ isDark: false, themeColors: { primary: '#1976d2' } }),
  onContext: (fn) => () => {},
  apiGet: async (endpoint, params) => {
    const u = new URL('/api/plugin/astrbot_plugin_update_watcher/' + endpoint, window.location.origin);
    if (params) {
      Object.entries(params).forEach(([k, v]) => {
        if (v !== undefined && v !== null) u.searchParams.set(k, String(v));
      });
    }
    const r = await fetch(u.toString());
    const data = await r.json();
    if (!r.ok) throw new Error(data.message || ('HTTP ' + r.status));
    return data;
  },
  apiPost: async (endpoint, body) => {
    const r = await fetch('/api/plugin/astrbot_plugin_update_watcher/' + endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.message || ('HTTP ' + r.status));
    return data;
  },
};
"""


def _mask_ids(text: str) -> str:
    return RE_RAW_FEISHU_ID.sub(r"\1...\3", text)


def _run_dir(run_id: str) -> Path:
    if not re.match(r"^[A-Za-z0-9._-]+$", run_id):
        raise SystemExit(f"Invalid --run-id: {run_id!r}")
    return RUN_ROOT / run_id


def _evidence_dir(run_id: str) -> Path:
    return EVIDENCE_ROOT / run_id


def _state_path(run_id: str) -> Path:
    return _run_dir(run_id) / "instance.json"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        out = (res.stdout or "").strip()
        return bool(out and not out.startswith("INFO:") and f'"{pid}"' in out)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


def _http_text(url: str, timeout: float = 10.0) -> tuple[int, str]:
    req = Request(url, method="GET")
    with urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def _save_json(path_str: str | None, data: Any, *, run_id: str | None = None) -> None:
    if not path_str:
        return
    out = Path(path_str)
    if not out.is_absolute() and run_id:
        out = _evidence_dir(run_id) / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _pick_free_port(requested: int) -> int:
    if requested > 0:
        return requested
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _load_instance(run_id: str) -> dict[str, Any]:
    sp = _state_path(run_id)
    if not sp.is_file():
        raise SystemExit(f"No running instance state found for run_id={run_id!r} ({sp})")
    return json.loads(sp.read_text(encoding="utf-8"))


# ---------------- Server Runtime ----------------

async def _run_server(args: argparse.Namespace) -> None:
    from aiohttp import web

    sys.path.insert(0, str(APP_DIR))
    from astrbot.core.star.star_handler import star_handlers_registry  # noqa: E402
    from data.plugins.astrbot_plugin_update_watcher import (  # noqa: E402
        fetchers,
        rule_updates,
    )
    from data.plugins.astrbot_plugin_update_watcher import (
        main as plugin_mod,
    )

    run_dir = _run_dir(args.run_id)
    data_dir = run_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    evidence_dir = _evidence_dir(args.run_id)

    class _MockLarkResp:
        def __init__(self, card_id: str = "om_verify_card_001") -> None:
            self.code = 0
            self.msg = "ok"
            self.data = types.SimpleNamespace(card_id=card_id, message_id="om_verify_msg_001")

        def success(self) -> bool:
            return True

    class _MockLarkPlatform:
        def __init__(self, sink: list[dict[str, Any]]) -> None:
            self._sink = sink
            self._pending_cards: dict[str, dict[str, Any]] = {}
            self._seq = 0

            async def card_acreate(req):
                self._seq += 1
                cid = f"om_verify_card_{self._seq:03d}"
                raw = getattr(getattr(req, "request_body", None), "data", "{}")
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = {"raw": raw}
                self._pending_cards[cid] = parsed
                return _MockLarkResp(cid)

            async def msg_acreate(req):
                body = getattr(req, "request_body", None)
                receive_id = getattr(body, "receive_id", "")
                raw_content = getattr(body, "content", "{}")
                try:
                    cobj = json.loads(raw_content)
                except ValueError:
                    cobj = {}
                cid = (cobj.get("data") or {}).get("card_id", "") if isinstance(cobj, dict) else ""
                card_payload = self._pending_cards.get(cid, {}) if cid else (cobj if isinstance(cobj, dict) else {})
                self._sink.append({
                    "receive_id_masked": _mask_ids(str(receive_id)),
                    "card_id": cid or "direct_interactive",
                    "card": card_payload,
                })
                return _MockLarkResp(cid or "direct_interactive")

            self.lark_api = types.SimpleNamespace(
                cardkit=types.SimpleNamespace(v1=types.SimpleNamespace(card=types.SimpleNamespace(acreate=card_acreate))),
                im=types.SimpleNamespace(v1=types.SimpleNamespace(message=types.SimpleNamespace(acreate=msg_acreate))),
            )

        def meta(self):
            return types.SimpleNamespace(name="lark")

    class HarnessContext:
        def __init__(self) -> None:
            self.routes: dict[tuple[str, str], Any] = {}
            self.active_channel: str = "feishu"
            self.sent_cards: list[dict[str, Any]] = []
            self.sent_texts: list[dict[str, Any]] = []
            self._lark_platform = _MockLarkPlatform(self.sent_cards)

        def register_web_api(self, route: str, handler, methods, desc=""):
            for m in methods:
                self.routes[(m.upper(), route)] = handler

        def get_platform_inst(self, pid: str):
            if self.active_channel == "feishu" and pid in ("lark", "feishu"):
                return self._lark_platform
            return None

        async def send_message(self, umo: str, chain: Any) -> bool:
            parts = []
            for comp in getattr(chain, "chain", []) or []:
                txt = getattr(comp, "text", None)
                if txt is not None:
                    parts.append(str(txt))
            text = "".join(parts) or str(getattr(chain, "text", "") or "")
            self.sent_texts.append({"umo_masked": _mask_ids(umo), "text": text})
            return True

        async def get_current_chat_provider_id(self, umo=None):
            return "verify/mock-model"

        async def llm_generate(self, **kwargs):
            return types.SimpleNamespace(
                completion_text=(
                    "## 一句话重点\n- G101 赛场得分与 R101 机器人重量上限均有明确调整。\n\n"
                    "## 分类变更要点\n- **赛场与比赛规则**：G101 更新了自动阶段加分判定。\n"
                    "- **机器人结构**：R101 重量上限调整为 45 lbs。\n\n"
                    "## 关键英文原文对照\n- `Maximum robot weight is 45 lbs.` → 机器人最大重量为 45 磅。"
                )
            )

    class StubFetcher:
        async def fetch_rss(self, url, **kwargs):
            return fetchers.FetchResult(
                items=[
                    fetchers.FeedItem(
                        source_key=kwargs.get("source_key", "rss:stub"),
                        item_id="rss:verify1",
                        title="FTC Team Update 15 Discussion & Rule Clarifications",
                        url="https://ftc-community.firstinspires.org/t/demo/1",
                        version="FTC Community",
                        published_at="2026-12-25 20:00",
                        content_hash="verify1",
                        excerpt="Discussion covering G101 scoring and R101 inspection updates.",
                        category="rss",
                    ),
                    fetchers.FeedItem(
                        source_key=kwargs.get("source_key", "rss:stub"),
                        item_id="rss:verify2",
                        title="Off-topic spam post",
                        url="https://ftc-community.firstinspires.org/t/demo/2",
                        version="FTC Community",
                        published_at="2026-12-25 19:00",
                        content_hash="verify2",
                        excerpt="Unrelated chatter.",
                        category="rss",
                    ),
                ],
                content_hash="verify-rss",
                status_code=200,
            )

        async def fetch_json_feed(self, url, **kwargs):
            return fetchers.FetchResult(
                items=[
                    fetchers.FeedItem(
                        source_key=kwargs.get("source_key", "json_feed:stub"),
                        item_id="jf:verify1",
                        title="JSON Feed Release Notes: G101 Telemetry Schema",
                        url="https://www.jsonfeed.org/2026/12/g101-telemetry",
                        version="1.1",
                        published_at="2026-12-25 21:00",
                        content_hash="jf-verify1",
                        excerpt="JSON Feed item covering G101 scoring telemetry fields.",
                        category="json_feed",
                    ),
                    fetchers.FeedItem(
                        source_key=kwargs.get("source_key", "json_feed:stub"),
                        item_id="jf:verify2",
                        title="Unrelated newsletter spam",
                        url="https://www.jsonfeed.org/2026/12/spam",
                        version="1.1",
                        published_at="2026-12-25 18:00",
                        content_hash="jf-verify2",
                        excerpt="Off-topic marketing blurb.",
                        category="json_feed",
                    ),
                ],
                content_hash="verify-json-feed",
                status_code=200,
            )

        async def fetch_github_releases(self, url, **kwargs):
            return fetchers.FetchResult(
                items=[
                    fetchers.FeedItem(
                        source_key=kwargs.get("source_key", "github_releases:stub"),
                        item_id="ghrel:v1020",
                        title="FTC SDK v10.2.0",
                        url="https://github.com/FIRST-Tech-Challenge/FtcRobotController/releases/tag/v10.2.0",
                        version="v10.2.0",
                        published_at="2026-12-24 12:00",
                        content_hash="gh1020",
                        excerpt="Improved AprilTag pipeline and telemetry stability.",
                        category="github_releases",
                    )
                ],
                content_hash="gh1020",
                status_code=200,
            )

        async def fetch_webpage(self, url, **kwargs):
            selector = str(kwargs.get("css_selector") or "").strip()
            last_hash = str(kwargs.get("last_content_hash") or "").strip()
            cur_hash = f"wp-verify-v1:{selector}"
            if last_hash and last_hash == cur_hash:
                return fetchers.FetchResult(
                    items=[],
                    not_modified=True,
                    content_hash=cur_hash,
                    status_code=200,
                )
            sel_note = f" [{selector}]" if selector else ""
            return fetchers.FetchResult(
                items=[
                    fetchers.FeedItem(
                        source_key=kwargs.get("source_key", "webpage:stub"),
                        item_id=f"wp:{cur_hash}",
                        title=f"FTC Game Materials Page Updated{sel_note}",
                        url=str(url),
                        version=cur_hash[:12],
                        published_at="2026-12-25 22:00",
                        content_hash=cur_hash,
                        excerpt=f"Detected HTML snapshot change{sel_note}: G101 handbook link refreshed.",
                        category="webpage",
                    )
                ],
                content_hash=cur_hash,
                status_code=200,
            )

        async def _request_get(self, url, **kwargs):
            u = str(url)
            if "ftc-resources.firstinspires.org/ftc/game" in u and u.rstrip("/").endswith("/game"):
                html = (
                    '<html><body>'
                    '<a href="https://ftc-resources.firstinspires.org/ftc/game/cm-html/BIOBUZZ%20Competition%20Manual%20-%20TU15.htm">Competition Manual HTML</a>'
                    '<a href="https://ftc-resources.firstinspires.org/ftc/game/tu-15">Team Update 15</a>'
                    '</body></html>'
                )
                return types.SimpleNamespace(status_code=200, text=html, content=html.encode("utf-8"), headers={}, url=u, raise_for_status=lambda: None)
            if "season-materials" in u:
                html = (
                    '<html><body>'
                    '<a href="https://firstfrc.blob.core.windows.net/frc2026/Manual/2026GameManual.pdf">2026 Game Manual</a>'
                    '<a href="https://firstfrc.blob.core.windows.net/frc2026/Manual/TeamUpdates/TeamUpdate22.pdf">Team Update 22</a>'
                    '</body></html>'
                )
                return types.SimpleNamespace(status_code=200, text=html, content=html.encode("utf-8"), headers={}, url=u, raise_for_status=lambda: None)
            body = "<html><body><h1>12 Robot Rules</h1><p>R101 Maximum robot weight is 45 lbs.</p><p>G101 Autonomous bonus is 15 points.</p><p>R103 Battery must be secured.</p></body></html>"
            return types.SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"), headers={}, url=u, raise_for_status=lambda: None)

        async def close(self):
            return None

    ctx = HarnessContext()
    fetcher = None if args.live_fetch else StubFetcher()
    quiet_start = "00:00" if args.quiet_all_day else "23:00"
    quiet_end = "23:59" if args.quiet_all_day else "07:30"
    plugin = plugin_mod.UpdateWatcherPlugin(
        ctx,
        {
            "enabled": False,
            "ftc_rules_enabled": True,
            "frc_rules_enabled": True,
            "enable_llm_summary": True,
            "seed_on_first_run": not bool(args.no_seed_first),
            "quiet_hours_enabled": True,
            "quiet_hours_start": quiet_start,
            "quiet_hours_end": quiet_end,
            "quiet_hours_bypass_rules": True,
        },
        data_dir=data_dir,
        fetcher=fetcher,
    )
    await plugin.initialize()

    if args.seed:
        # Seed an archived past FTC season first so cross-season browsing & deletion can be verified.
        old_season_meta = rule_updates.RuleVersionMeta(
            source_key="ftc_rules",
            version="TU10",
            manual_url="https://ftc-resources.firstinspires.org/ftc/game/cm-html/INTO_THE_DEEP%20Competition%20Manual%20-%20TU10.htm",
            source_format="html",
            tu_pdf_url="https://ftc-resources.firstinspires.org/ftc/game/tu-10",
            fetched_at=1760000000.0,
        )
        plugin._rule_store.save_current(
            "ftc_rules",
            b"<html>into_the_deep_v10</html>",
            "# INTO THE DEEP\nG201 Submersible zone scoring rules.",
            old_season_meta,
            keep_previous=False,
        )
        plugin._rule_store.save_tu_archive(
            "ftc_rules",
            "TU10",
            pdf_url="https://ftc-resources.firstinspires.org/ftc/game/tu-10",
            markdown="Team Update 10 (INTO THE DEEP)\nG201 Clarified submersible climb points.",
        )
        plugin._rule_store.archive_season("ftc_rules", "INTO_THE_DEEP")

        v14 = "# 12 Robot Rules\nR101 Maximum robot weight is 42 lbs.\nG101 Autonomous bonus is 10 points."
        v15 = "# 12 Robot Rules\nR101 Maximum robot weight is 45 lbs.\nG101 Autonomous bonus is 15 points.\nR103 Battery must be secured."
        m14 = rule_updates.RuleVersionMeta(
            source_key="ftc_rules",
            version="TU14",
            manual_url="https://ftc-resources.firstinspires.org/ftc/game/cm-html/BIOBUZZ%20Competition%20Manual%20-%20TU14.htm",
            source_format="html",
            tu_pdf_url="https://ftc-resources.firstinspires.org/ftc/game/tu-14",
            fetched_at=1797600000.0,
        )
        m15 = rule_updates.RuleVersionMeta(
            source_key="ftc_rules",
            version="TU15",
            manual_url="https://ftc-resources.firstinspires.org/ftc/game/cm-html/BIOBUZZ%20Competition%20Manual%20-%20TU15.htm",
            source_format="html",
            tu_pdf_url="https://ftc-resources.firstinspires.org/ftc/game/tu-15",
            fetched_at=1798200000.0,
        )
        plugin._rule_store.save_current("ftc_rules", b"<html>v14</html>", v14, m14, keep_previous=False)
        diff = rule_updates.compute_rule_diff(v14, v15)
        report = rule_updates.render_diff_markdown(
            diff,
            source_label="FTC Competition Manual",
            old_version="TU14",
            new_version="TU15",
            manual_url=m15.manual_url,
            tu_pdf_url=m15.tu_pdf_url,
        )
        plugin._rule_store.save_diff("ftc_rules", "TU14", "TU15", diff, report)
        plugin._rule_store.save_current("ftc_rules", b"<html>v15</html>", v15, m15, keep_previous=True)
        plugin._rule_store.save_tu_archive(
            "ftc_rules",
            "TU14",
            pdf_url="https://ftc-resources.firstinspires.org/ftc/game/tu-14",
            markdown="Team Update 14\nR101 Robot weight clarification.\nG101 Scoring details.",
        )

        # Seed FRC baseline-only TU22 (no prior full manual diff -> exercises official_tu fallback)
        # plus an official no-change TU21 (General: N/A / Game Manual: N/A -> exercises no_change badge).
        frc_m22 = rule_updates.RuleVersionMeta(
            source_key="frc_rules",
            version="TU22",
            manual_url="https://firstfrc.blob.core.windows.net/frc2026/Manual/2026GameManual.pdf",
            source_format="pdf",
            tu_pdf_url="https://firstfrc.blob.core.windows.net/frc2026/Manual/TeamUpdates/TeamUpdate22.pdf",
            fetched_at=1798200000.0,
        )
        plugin._rule_store.save_current(
            "frc_rules",
            b"%PDF-1.4 frc22",
            "# FRC 2026 Game Manual\nG401 Bumper zone protection rules updated in TU22.",
            frc_m22,
            keep_previous=False,
        )
        plugin._rule_store.save_tu_archive(
            "frc_rules",
            "TU21",
            pdf_url="https://firstfrc.blob.core.windows.net/frc2026/Manual/TeamUpdates/TeamUpdate21.pdf",
            markdown="Team Update 21\nApril 14, 2026\nGeneral\nN/A\nGame Manual\nN/A",
        )
        plugin._rule_store.save_tu_archive(
            "frc_rules",
            "TU22",
            pdf_url="https://firstfrc.blob.core.windows.net/frc2026/Manual/TeamUpdates/TeamUpdate22.pdf",
            markdown="Team Update 22\nG401 Clarified bumper inspection tolerance for championship events.",
        )

        await plugin.store.upsert_subscription(
            umo="lark:GroupMessage:oc_demo0001test99990000111122223333",
            source_type="ftc_rules",
            url=rule_updates.FTC_MANUAL_PAGE_URL,
            name="FTC 规则主群推送",
        )

    # Build command dispatch table directly from AstrBot's live star_handlers_registry.
    command_table: dict[str, tuple[str, bool]] = {}
    for h in star_handlers_registry:
        if "update_watcher" not in (getattr(h, "handler_module_path", "") or ""):
            continue
        names: list[str] = []
        requires_admin = False
        for flt in getattr(h, "event_filters", []) or []:
            cname = getattr(flt, "command_name", None)
            if cname:
                names.append(str(cname).lower())
            for alias in getattr(flt, "alias", None) or ():
                names.append(str(alias).lower())
            ptype = getattr(flt, "permission_type", None)
            if ptype is not None and "ADMIN" in str(ptype).upper():
                requires_admin = True
        for n in names:
            command_table[n] = (h.handler_name, requires_admin)

    im_lock = asyncio.Lock()

    class _VerifyEvent:
        def __init__(self, text: str, umo: str, role: str) -> None:
            self._text = text
            self.unified_msg_origin = umo
            self.role = role

        def get_message_str(self) -> str:
            return self._text

        def plain_result(self, text: str) -> str:
            return str(text)

    class _AdapterReq:
        def __init__(self, body_dict: dict[str, Any], query_dict: dict[str, str]) -> None:
            self.username = "verify_harness"
            self._body = body_dict
            self.query = query_dict

        async def json(self, default=None):
            return self._body

    async def handle_health(_req: web.Request) -> web.Response:
        return web.json_response({
            "ready": True,
            "initialized": bool(plugin._initialized),
            "pid": os.getpid(),
            "run_id": args.run_id,
            "version": "3.0.0",
            "mode": "live" if args.live_fetch else "stub",
            "seeded": bool(args.seed),
            "data_dir": str(data_dir),
            "commands_registered": sorted(command_table.keys()),
        })

    async def handle_im(req: web.Request) -> web.Response:
        body = await req.json()
        raw_cmd = str(body.get("command") or "").strip()
        umo = str(body.get("umo") or "lark:GroupMessage:oc_demo0001test99990000111122223333").strip()
        role = str(body.get("role") or "admin").strip().lower()
        channel = str(body.get("channel") or "feishu").strip().lower()

        token = raw_cmd.split(maxsplit=1)[0].lstrip("/").lower() if raw_cmd else ""
        entry = command_table.get(token)
        if entry is None:
            return web.json_response(
                {
                    "ok": False,
                    "allowed": False,
                    "error": f"Unknown command: {token!r}",
                    "available": sorted(command_table.keys()),
                },
                status=404,
            )
        handler_name, requires_admin = entry
        if requires_admin and role != "admin":
            return web.json_response({
                "ok": True,
                "allowed": False,
                "command": raw_cmd,
                "handler": handler_name,
                "role": role,
                "channel": channel,
                "replies": ["[权限拒绝] 该指令仅限管理员执行（PermissionType.ADMIN）。"],
                "sent_cards": [],
                "sent_texts": [],
            })

        async with im_lock:
            ctx.active_channel = channel
            ctx.sent_cards.clear()
            ctx.sent_texts.clear()
            ev = _VerifyEvent(raw_cmd, umo, role)
            fn = getattr(plugin, handler_name)
            replies: list[str] = []
            async for chunk in fn(ev):
                replies.append(str(chunk))
            cards_copy = list(ctx.sent_cards)
            texts_copy = list(ctx.sent_texts)

        return web.json_response({
            "ok": True,
            "allowed": True,
            "command": raw_cmd,
            "handler": handler_name,
            "role": role,
            "channel": channel,
            "replies": replies,
            "sent_cards": cards_copy,
            "sent_texts": texts_copy,
        })

    async def handle_api(req: web.Request) -> web.Response:
        endpoint = req.match_info["endpoint"]
        route = f"/{PLUGIN_NAME}/{endpoint}"
        handler = ctx.routes.get((req.method.upper(), route))
        if handler is None:
            return web.json_response({"status": "error", "message": f"Not found: {route}"}, status=404)
        body: Any = {}
        if req.method.upper() == "POST":
            try:
                body = await req.json()
            except Exception:
                body = {}
        query = dict(req.query.items())
        orig_req = plugin_mod.request
        plugin_mod.request = _AdapterReq(body, query)
        try:
            resp = await handler()
        finally:
            plugin_mod.request = orig_req
        status = getattr(resp, "status_code", 200)
        raw = getattr(resp, "body", b"{}")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        return web.Response(text=raw, status=status, content_type="application/json")

    async def handle_index(_req: web.Request) -> web.Response:
        html = (CONSOLE_DIR / "index.html").read_text(encoding="utf-8")
        inject = f"<script>{BRIDGE_SDK_JS}</script>"
        html = html.replace("</head>", inject + "\n</head>", 1)
        return web.Response(text=html, content_type="text/html")

    async def handle_poll(req: web.Request) -> web.Response:
        body = await req.json()
        umo = str(body.get("umo") or "").strip() or None
        source_key = str(body.get("source_key") or "").strip() or None
        force_fetch = bool(body.get("force_fetch", False))
        channel = str(body.get("channel") or "feishu").strip().lower()
        async with im_lock:
            ctx.active_channel = channel
            ctx.sent_cards.clear()
            ctx.sent_texts.clear()
            stats = await plugin.poll_once(umo=umo, source_key=source_key, force_fetch=force_fetch)
            cards_copy = list(ctx.sent_cards)
            texts_copy = list(ctx.sent_texts)
        public_stats = plugin._public_stats(stats)
        return web.json_response({
            "ok": True,
            "force_fetch": force_fetch,
            "channel": channel,
            "stats": public_stats,
            "sent_cards": cards_copy,
            "sent_texts": texts_copy,
        })

    app = web.Application()
    app.router.add_get("/__verify/health", handle_health)
    app.router.add_post("/__verify/im", handle_im)
    app.router.add_post("/__verify/poll", handle_poll)
    app.router.add_route("*", f"/api/plugin/{PLUGIN_NAME}/{{endpoint:.*}}", handle_api)
    app.router.add_get("/", handle_index)
    app.router.add_static("/assets", CONSOLE_DIR / "assets")

    port = _pick_free_port(args.port)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()

    info = {
        "run_id": args.run_id,
        "pid": os.getpid(),
        "port": port,
        "url": f"http://127.0.0.1:{port}",
        "data_dir": str(data_dir),
        "evidence_dir": str(evidence_dir),
        "version": "3.0.0",
        "mode": "live" if args.live_fetch else "stub",
        "seeded": bool(args.seed),
        "started_at": time.time(),
    }
    _state_path(args.run_id).write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(info, ensure_ascii=False), flush=True)

    stop_event = asyncio.Event()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                asyncio.get_running_loop().add_signal_handler(sig, stop_event.set)
            except (NotImplementedError, RuntimeError):
                pass
    try:
        await stop_event.wait()
    finally:
        await plugin.terminate()
        await runner.cleanup()


# ---------------- CLI Commands ----------------

def cmd_launch(args: argparse.Namespace) -> int:
    run_dir = _run_dir(args.run_id)
    sp = _state_path(args.run_id)
    if sp.is_file():
        existing = json.loads(sp.read_text(encoding="utf-8"))
        if _pid_alive(int(existing.get("pid") or 0)):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": f"run_id={args.run_id!r} already running with pid={existing.get('pid')}; refuse to double-drive",
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2

    run_dir.mkdir(parents=True, exist_ok=True)
    _evidence_dir(args.run_id).mkdir(parents=True, exist_ok=True)

    if not args.background:
        asyncio.run(_run_server(args))
        return 0

    log_path = run_dir / "server.log"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "_serve",
        "--run-id",
        args.run_id,
        "--port",
        str(args.port),
    ]
    if args.seed:
        cmd.append("--seed")
    if args.live_fetch:
        cmd.append("--live-fetch")
    if args.quiet_all_day:
        cmd.append("--quiet-all-day")
    if args.no_seed_first:
        cmd.append("--no-seed-first")

    popen_kwargs: dict[str, Any] = {"cwd": str(run_dir)}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        popen_kwargs["start_new_session"] = True

    with log_path.open("w", encoding="utf-8") as logf:
        proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, **popen_kwargs)

    deadline = time.time() + 35.0
    last_err = "timed out waiting for instance.json"
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
            print(json.dumps({"ok": False, "error": "server exited early", "log_tail": tail}, ensure_ascii=False), file=sys.stderr)
            return 1
        if sp.is_file():
            try:
                info = json.loads(sp.read_text(encoding="utf-8"))
                status, health = _http_json("GET", f"{info['url']}/__verify/health", timeout=3.0)
                if status == 200 and isinstance(health, dict) and health.get("ready") and health.get("initialized"):
                    print(json.dumps({"ok": True, **info, "commands_registered": health.get("commands_registered", [])}, ensure_ascii=False, indent=2))
                    return 0
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
        time.sleep(0.25)

    print(json.dumps({"ok": False, "error": last_err, "pid": proc.pid}, ensure_ascii=False), file=sys.stderr)
    return 1


def cmd_doctor(args: argparse.Namespace) -> int:
    info = _load_instance(args.run_id)
    checks: dict[str, Any] = {}
    ok = True

    pid = int(info.get("pid") or 0)
    checks["pid_alive"] = _pid_alive(pid)
    ok = ok and checks["pid_alive"]

    url = str(info.get("url") or "")
    try:
        h_status, health = _http_json("GET", f"{url}/__verify/health", timeout=5.0)
        checks["health_http"] = h_status
        checks["pid_matches_server"] = isinstance(health, dict) and int(health.get("pid") or -1) == pid
        checks["initialized"] = isinstance(health, dict) and bool(health.get("initialized"))
        checks["version_ok"] = isinstance(health, dict) and health.get("version") == "3.0.0"
        real_prod_dir = str((APP_DIR / "data" / "plugin_data" / PLUGIN_NAME).resolve()).lower()
        reported_dir = str(Path(health.get("data_dir") or "").resolve()).lower() if isinstance(health, dict) else ""
        checks["isolated_data_dir"] = bool(reported_dir) and (reported_dir != real_prod_dir) and (str(_run_dir(args.run_id).resolve()).lower() in reported_dir)
    except Exception as exc:
        checks["health_error"] = f"{type(exc).__name__}: {exc}"
        ok = False

    try:
        s_status, state = _http_json("GET", f"{url}/api/plugin/{PLUGIN_NAME}/state", timeout=5.0)
        checks["api_state_ok"] = s_status == 200 and isinstance(state, dict) and state.get("plugin") == PLUGIN_NAME and state.get("version") == "3.0.0"
    except Exception as exc:
        checks["api_state_error"] = f"{type(exc).__name__}: {exc}"
        checks["api_state_ok"] = False

    try:
        idx_status, html = _http_text(f"{url}/", timeout=5.0)
        cdn_hits = [p for p in CDN_PATTERNS if p in html]
        checks["console_index_ok"] = idx_status == 200 and not cdn_hits
        checks["cdn_hits"] = cdn_hits
    except Exception as exc:
        checks["console_index_error"] = f"{type(exc).__name__}: {exc}"
        checks["console_index_ok"] = False

    db_path = Path(info["data_dir"]) / "plugin_data" / PLUGIN_NAME / "watcher.db"
    if db_path.is_file():
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        finally:
            conn.close()
        missing = sorted(REQUIRED_TABLES - tables)
        checks["db_tables_ok"] = not missing
        checks["db_missing_tables"] = missing
    else:
        checks["db_tables_ok"] = False

    for k in ("pid_alive", "pid_matches_server", "initialized", "version_ok", "isolated_data_dir", "api_state_ok", "console_index_ok", "db_tables_ok"):
        if not checks.get(k):
            ok = False

    report = {
        "ok": ok,
        "run_id": args.run_id,
        "pid": pid,
        "url": url,
        "data_dir": info.get("data_dir"),
        "evidence_dir": info.get("evidence_dir"),
        "mode": info.get("mode"),
        "checks": checks,
    }
    _save_json(args.save_evidence, report, run_id=args.run_id)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def cmd_im(args: argparse.Namespace) -> int:
    info = _load_instance(args.run_id)
    cmd_text = " ".join(args.command).strip()
    if not cmd_text:
        raise SystemExit('Provide a command after --, e.g. -- "/watch_status"')
    status, data = _http_json(
        "POST",
        f"{info['url']}/__verify/im",
        {
            "command": cmd_text,
            "umo": args.umo,
            "role": args.role,
            "channel": args.channel,
        },
        timeout=60.0,
    )
    out = {"http_status": status, **(data if isinstance(data, dict) else {"body": data})}
    _save_json(args.save_evidence, out, run_id=args.run_id)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if status == 200 and out.get("ok") else 1


def cmd_api(args: argparse.Namespace) -> int:
    info = _load_instance(args.run_id)
    endpoint = args.endpoint.lstrip("/")
    url = f"{info['url']}/api/plugin/{PLUGIN_NAME}/{endpoint}"
    if args.query:
        url = f"{url}?{args.query.lstrip('?')}"
    payload = json.loads(args.json_body) if args.json_body else (None if args.method.upper() == "GET" else {})
    status, data = _http_json(args.method.upper(), url, payload, timeout=60.0)
    out = {"http_status": status, "method": args.method.upper(), "endpoint": endpoint, "data": data}
    _save_json(args.save_evidence, out, run_id=args.run_id)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if 200 <= status < 300 else 1


def cmd_poll(args: argparse.Namespace) -> int:
    info = _load_instance(args.run_id)
    status, data = _http_json(
        "POST",
        f"{info['url']}/__verify/poll",
        {
            "umo": args.umo or "",
            "source_key": args.source_key or "",
            "force_fetch": bool(args.force),
            "channel": args.channel,
        },
        timeout=90.0,
    )
    out = {"http_status": status, **(data if isinstance(data, dict) else {"body": data})}
    _save_json(args.save_evidence, out, run_id=args.run_id)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if status == 200 and out.get("ok") else 1


def cmd_db(args: argparse.Namespace) -> int:
    info = _load_instance(args.run_id)
    pdir = Path(info["data_dir"]) / "plugin_data" / PLUGIN_NAME
    db_path = pdir / "watcher.db"
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        subs = []
        for r in conn.execute(f"SELECT id, umo, source_key, source_type, name, enabled, summary_enabled, baseline_seeded, include_keywords, exclude_keywords, poll_interval_minutes FROM {TABLE_SUBSCRIPTIONS} ORDER BY id").fetchall():
            d = dict(r)
            d["umo_masked"] = _mask_ids(str(d.pop("umo") or ""))
            subs.append(d)
        counts = {
            TABLE_SUBSCRIPTIONS: len(subs),
            TABLE_SEEN_ITEMS: conn.execute(f"SELECT COUNT(*) FROM {TABLE_SEEN_ITEMS}").fetchone()[0],
            TABLE_SUB_DELIVERED: conn.execute(f"SELECT COUNT(*) FROM {TABLE_SUB_DELIVERED}").fetchone()[0],
            TABLE_DELIVERY_STATE: conn.execute(f"SELECT COUNT(*) FROM {TABLE_DELIVERY_STATE}").fetchone()[0],
            TABLE_QUIET_QUEUE: conn.execute(f"SELECT COUNT(*) FROM {TABLE_QUIET_QUEUE}").fetchone()[0],
        }
    finally:
        conn.close()

    rules: dict[str, Any] = {}
    rv_root = pdir / "rule_versions"
    for key in (FTC_RULES_KEY, FRC_RULES_KEY):
        kd = rv_root / key
        cur_meta = kd / CURRENT_META_FILENAME
        meta_obj = json.loads(cur_meta.read_text(encoding="utf-8")) if cur_meta.is_file() else None
        rules[key] = {
            "current_version": meta_obj.get("version") if meta_obj else "",
            "current_format": meta_obj.get("source_format") if meta_obj else "",
            "diffs": sorted(p.name for p in (kd / "diffs").glob("*.json")) if (kd / "diffs").is_dir() else [],
            "history": sorted(p.name for p in (kd / "history").glob("*.md")) if (kd / "history").is_dir() else [],
            "tu_archive": sorted(p.name for p in (kd / "tu_archive").glob("*.json")) if (kd / "tu_archive").is_dir() else [],
            "seasons": sorted(p.name for p in (kd / "seasons").iterdir() if p.is_dir()) if (kd / "seasons").is_dir() else [],
        }

    out = {"run_id": args.run_id, "counts": counts, "subscriptions": subs, "rule_versions": rules}
    _save_json(args.save_evidence, out, run_id=args.run_id)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    run_dir = _run_dir(args.run_id)
    ev_dir = _evidence_dir(args.run_id)
    sp = _state_path(args.run_id)
    stopped_pid = 0
    if sp.is_file():
        info = json.loads(sp.read_text(encoding="utf-8"))
        pid = int(info.get("pid") or 0)
        if pid > 0 and _pid_alive(pid):
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            else:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            for _ in range(25):
                if not _pid_alive(pid):
                    break
                time.sleep(0.1)
            stopped_pid = pid

    removed = False
    if run_dir.exists():
        for _ in range(10):
            try:
                shutil.rmtree(run_dir)
                removed = True
                break
            except OSError:
                time.sleep(0.15)

    ev_files = sorted(p.name for p in ev_dir.rglob("*") if p.is_file()) if ev_dir.exists() else []
    report = {
        "ok": removed or not run_dir.exists(),
        "run_id": args.run_id,
        "stopped_pid": stopped_pid,
        "removed_run_dir": removed,
        "evidence_dir": str(ev_dir),
        "evidence_preserved": ev_dir.exists(),
        "evidence_files": ev_files,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Verification control harness for astrbot_plugin_update_watcher.")
    sub = p.add_subparsers(dest="cmd", required=True)

    for name in ("launch", "_serve"):
        s = sub.add_parser(name)
        s.add_argument("--run-id", required=True)
        s.add_argument("--port", type=int, default=0)
        s.add_argument("--seed", action="store_true")
        s.add_argument("--live-fetch", action="store_true")
        s.add_argument("--quiet-all-day", action="store_true")
        s.add_argument("--no-seed-first", action="store_true")
        if name == "launch":
            s.add_argument("--background", action="store_true")

    s_doc = sub.add_parser("doctor")
    s_doc.add_argument("--run-id", required=True)
    s_doc.add_argument("--save-evidence", default=None)

    s_im = sub.add_parser("im")
    s_im.add_argument("--run-id", required=True)
    s_im.add_argument("--umo", default="lark:GroupMessage:oc_demo0001test99990000111122223333")
    s_im.add_argument("--role", choices=("admin", "member"), default="admin")
    s_im.add_argument("--channel", choices=("feishu", "plain"), default="feishu")
    s_im.add_argument("--save-evidence", default=None)
    s_im.add_argument("command", nargs=argparse.REMAINDER)

    s_api = sub.add_parser("api")
    s_api.add_argument("--run-id", required=True)
    s_api.add_argument("method", choices=("GET", "POST", "get", "post"))
    s_api.add_argument("endpoint")
    s_api.add_argument("--json", dest="json_body", default=None)
    s_api.add_argument("--query", default=None)
    s_api.add_argument("--save-evidence", default=None)

    s_poll = sub.add_parser("poll")
    s_poll.add_argument("--run-id", required=True)
    s_poll.add_argument("--umo", default="")
    s_poll.add_argument("--source-key", default="")
    s_poll.add_argument("--force", action="store_true")
    s_poll.add_argument("--channel", choices=("feishu", "plain"), default="feishu")
    s_poll.add_argument("--save-evidence", default=None)

    s_db = sub.add_parser("db")
    s_db.add_argument("--run-id", required=True)
    s_db.add_argument("--save-evidence", default=None)

    s_cln = sub.add_parser("cleanup")
    s_cln.add_argument("--run-id", required=True)
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.cmd == "_serve":
        asyncio.run(_run_server(args))
        return 0
    if args.cmd == "launch":
        return cmd_launch(args)
    if args.cmd == "doctor":
        return cmd_doctor(args)
    if args.cmd == "im":
        # Strip leading '--' if argparse kept it in REMAINDER
        if args.command and args.command[0] == "--":
            args.command = args.command[1:]
        return cmd_im(args)
    if args.cmd == "api":
        return cmd_api(args)
    if args.cmd == "poll":
        return cmd_poll(args)
    if args.cmd == "db":
        return cmd_db(args)
    if args.cmd == "cleanup":
        return cmd_cleanup(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
