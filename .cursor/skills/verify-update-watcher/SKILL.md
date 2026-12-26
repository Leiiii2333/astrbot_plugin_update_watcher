---
name: verify-update-watcher
description: "Drive and verify astrbot_plugin_update_watcher v3.0.0 end to end across both user surfaces — IM chat commands (/watch_status, /watch_test, /watch_probe, /watch_add, /watch_history, /watch_backfill, etc.) and the offline Management Console Web UI (views/console/) — against an isolated disposable instance without touching live AstrBot data."
---

# Verify `astrbot_plugin_update_watcher`

This skill drives the real `UpdateWatcherPlugin` v3.0.0 (real AstrBot command/permission registry, real SQLite `WatcherStore` migrations, real `RuleVersionStore`, real Web API handlers, and the offline-built `views/console/` UI) inside a disposable per-run directory so verification never touches `astrbot-dev/app/data/plugin_data/astrbot_plugin_update_watcher/watcher.db` or the live phone instance.

Read [features/README.md](features/README.md) before driving a feature. Every feature file is the maintained recipe for that user journey.

## Launch

Start a fresh isolated verification instance from an empty disposable data directory (runs `plugin.initialize()` SQLite migrations automatically; pass `--seed` to seed baseline FTC HTML `TU14 → TU15` diff, `TU14` archive, and one FTC subscription):

```powershell
$PY = "..\..\..\.venv\Scripts\python.exe"
$CTL = ".cursor\skills\verify-update-watcher\scripts\control_watcher.py"
$RUN = "verify-$(Get-Date -Format 'yyyyMMdd-HHmmss')"

& $PY $CTL launch --run-id $RUN --seed --background
```

- **Ready signal:** `launch --background` waits until `GET /__verify/health` returns `ready: true` and `initialized: true`, then prints JSON with `pid`, `url` (`http://127.0.0.1:<port>`), `data_dir`, `evidence_dir`, `version: "3.0.0"`, and `mode: "stub"`.
- **Live upstream mode:** pass `--live-fetch` to use the real `UpdateFetcher` against FIRST / official RSS / GitHub / JSON Feed / Webpage endpoints instead of the deterministic stub fetcher (still uses disposable `data_dir` and never sends to real Feishu groups).
- **Quiet-hours & immediate-delivery flags:** pass `--quiet-all-day` to configure `00:00`–`23:59` quiet hours for testing `quiet_queue` deferral and Digest Card 2.0 flush; pass `--no-seed-first` when you want the first poll to deliver/enqueue items instead of silently seeding baseline.
- **Isolation:** each `--run-id` gets its own OS-assigned localhost port and disposable directory under `.scratch/.verify-runs/<run_id>` (override via `WATCHER_VERIFY_RUN_ROOT`). Multiple runs can run side by side safely; `launch` refuses to start if `<run_id>` already has a live PID.
- **Teardown:** always run `& $PY $CTL cleanup --run-id $RUN` when done or after any failed run.

## Doctor

Run this single read-only check before driving features or whenever anything looks off:

```powershell
& $PY $CTL doctor --run-id $RUN
```

Doctor exits `0` and prints JSON with `"ok": true` only when ALL of the following hold:
1. The exact `pid` recorded at launch is alive and matches `/__verify/health`'s `pid`.
2. `version == "3.0.0"` and `initialized == true`.
3. `data_dir` is inside `.scratch/.verify-runs/<run_id>` (never the real `astrbot-dev/app/data/plugin_data/`).
4. `GET /api/plugin/astrbot_plugin_update_watcher/state` returns HTTP `200` with `plugin == "astrbot_plugin_update_watcher"`.
5. `GET /` serves `views/console/index.html` with HTTP `200` and zero external CDN URLs (`cdn.jsdelivr.net`, `unpkg.com`, `cdnjs.cloudflare.com`, `fonts.googleapis.com`).
6. SQLite tables `subscriptions`, `seen_items`, `sub_delivered`, `delivery_state`, and `quiet_queue` exist in the disposable `watcher.db`.

Never drive an instance that fails `doctor` or was not started by your run.

## Drive

`astrbot_plugin_update_watcher` has two primary user surfaces:

### 1. IM Chat Commands (AstrBot command & permission registry)

Drive real `@filter.command` and `@filter.permission_type(ADMIN)` handlers via `control_watcher.py im`:

```powershell
# Member read-only status check (Feishu channel with masked oc_ ID)
& $PY $CTL im --run-id $RUN --role member --channel feishu --umo "lark:GroupMessage:oc_demo0001test99990000111122223333" -- "/watch_status detail"

# Verify non-admin is blocked from admin commands
& $PY $CTL im --run-id $RUN --role member --channel feishu -- "/watch_test ftc"

# Admin side-effect-free Feishu Card 2.0 test push
& $PY $CTL im --run-id $RUN --role admin --channel feishu -- "/watch_test ftc"

# Admin read-only connectivity / filter probe
& $PY $CTL im --run-id $RUN --role admin --channel feishu -- "/watch_probe 1"
```

- `--role` accepts `admin` or `member` (enforced directly against AstrBot's live `star_handlers_registry` `PermissionTypeFilter`).
- `--channel` accepts `feishu` (captures exact Feishu Card 2.0 JSON in `sent_cards`) or `plain` (captures plain-text fallback in `sent_texts`).

### 2. Offline Management Console Web UI & Plugin Web APIs

- **Browser driving:** open `url` from `launch` (`http://127.0.0.1:<port>/`) and interact using the real accessible labels from `views/console/`:
  - Top toolbar buttons: `刷新`, `新增订阅`
  - Tabs: `监控总览`, `订阅管理`, `投递状态与历史`, `本地存储`
  - Rule source actions: `时间线与规则搜索`, `最近差异`, `回溯往期 TU`, `立即检查`
  - Feed source card actions: `历史与 AI 分析`, `预览飞书卡片`, `立即检查`, `编辑订阅`
  - Subscription row icon titles: `编辑`, `预览飞书卡片`, `立即检查并推送`, `复位该目标熔断/退避`, `删除`
  - Dialog actions: `保存`, `取消`, `删除`, `检索`, `AI 分析`, `AI 摘要`, `对比选中项`, `总结最近 5 条演进`, `查看完整差异`, `确认执行`, `关闭`
- **Direct Web API driving (same endpoints the Vue console calls):**

```powershell
& $PY $CTL api --run-id $RUN GET state
& $PY $CTL api --run-id $RUN GET rule_timeline --query "source_key=ftc_rules&query=R101"
& $PY $CTL api --run-id $RUN POST preview --json '{"id": 1}'
```

### 3. Scheduled Poll & Read-only DB / File Side-Effect Inspection

Trigger a real `plugin.poll_once()` cycle (without `--force` to test scheduled polling and quiet-hours queueing, or with `--force` to test forced refresh & quiet-queue flush) and verify database rows / `rule_versions/` / `seasons/` directly on disk:

```powershell
& $PY $CTL poll --run-id $RUN --channel feishu
& $PY $CTL db --run-id $RUN
```

### 4. Live Feishu Test Group Surface

To verify real Feishu Open Platform Card 2.0 rendering and target-host network reachability (closing the mock `lark_api` stand-in gap), follow [features/live-feishu-test-group.md](features/live-feishu-test-group.md) against a dedicated non-production Feishu test group with explicit user permission.

## Evidence

Store all proof artifacts under the dedicated evidence directory printed by `launch`:
`.scratch/verify-evidence/<run_id>/` (override via `WATCHER_VERIFY_EVIDENCE_ROOT`; separate from `.scratch/.verify-runs/<run_id>` so `cleanup` never deletes proof).

Pass `--save-evidence <filename>` (relative filenames resolve inside `.scratch/verify-evidence/<run_id>/`) to `doctor`, `im`, `api`, or `db` (or save browser screenshots/ARIA snapshots into the same folder).

Proof standards:
- **Exercise the real user path:** drive registered IM commands (`im`), real Web APIs (`api`), or the real Console UI in a browser — never mutate SQLite directly to fabricate a passing result.
- **Capture action + resulting state:** record command input, stdout/JSON response, exit code, and for mutations a read-only second view (`/watch_list`, `GET state`, or `db`) confirming persistence.
- **Verify zero side effects on read-only / test commands:** for `/watch_status`, `/watch_test`, and `/watch_probe`, run `db` before and after to prove `seen_items`, `sub_delivered`, `delivery_state`, and `rule_versions/` did not change.
- **Respect redaction:** never save or print unmasked `oc_<32 hex>` / `ou_<32 hex>` IDs or secrets in proof summaries (the harness automatically masks IDs in `db` output and `/watch_status` output).
- **Stub vs live boundary:** default `mode: "stub"` stubs only outbound network fetches (`UpdateFetcher`) and LLM completions (`llm_generate`), and captures Feishu cards via a mock `lark_api` transport boundary. When proving live official FIRST/RSS reachability, launch with `--live-fetch` and verify the response came from real HTTP status/headers (and verify that `/watch_probe` did not write any files under `rule_versions/`).

## Cleanup

Tear down ONLY the exact instance started by this run:

```powershell
& $PY $CTL cleanup --run-id $RUN
```

- Kills ONLY the exact `pid` stored in `.scratch/.verify-runs/<run_id>/instance.json` (never kills by process name such as `python.exe`).
- Removes `.scratch/.verify-runs/<run_id>` (disposable `watcher.db`, `rule_versions/`, `server.log`).
- **Preserves** `.scratch/verify-evidence/<run_id>` intact. After cleanup, verify the evidence files still exist on disk.

## Helpers

- `scripts/control_watcher.py` — self-contained executable CLI harness supporting `launch`, `doctor`, `im`, `api`, `poll`, `db`, and `cleanup`. Run `& $PY $CTL --help` for full flags.
  - Requires `astrbot-dev/app/.venv/Scripts/python.exe` (which provides `astrbot`, `aiohttp`, `aiosqlite`, `httpx`, `feedparser`, `beautifulsoup4`, `pypdf`).

## Stand-in differences (local harness vs live phone AstrBot)

The local verification harness runs the real `UpdateWatcherPlugin`, real AstrBot `star_handlers_registry`, real `WatcherStore` / `RuleVersionStore`, and real offline `views/console/` bundle, with these documented stand-in boundaries:
1. **Feishu transport (`--channel feishu`):** captures exact Card 2.0 JSON via a mock `lark_api` (`cardkit.v1.card.acreate` + `im.v1.message.acreate`) instead of calling Feishu Open Platform over the internet. Real Feishu group rendering and app permissions (`im:message`, CardKit scopes) remain unverified until run against the live bot in a Feishu group.
2. **Stub fetcher (default without `--live-fetch`):** substitutes `UpdateFetcher` and `llm_generate` for deterministic offline repeatability. Use `--live-fetch` for real FIRST / Discourse / GitHub HTTP verification.
3. **Host OS & runtime:** runs on local dev Python 3.12 (`astrbot-dev/app/.venv`), whereas production may run on Linux / Android Termux/proot or Docker hosts. Startup under real AstrBot WebUI auth middleware and host proxy/network routing are outside this local stand-in.
