# Offline management console UI

The offline Vue/Vuetify console (`views/console/`) lets admins manage subscriptions with quick presets, inspect FTC/FRC rule baselines and diffs, preview Feishu Card 2.0 payloads, and monitor circuit breakers and delivery history without any external CDN requests.

## Sub-features

- `console-offline-load` loads `views/console/index.html` with `v3.0.0` badge, zero CDN requests, and zero JS console errors.
- `console-presets-and-crud` creates a subscription from built-in presets (confirming legacy `ftc_gm` is absent) with keyword filters and custom interval, then verifies persistence on reload.
- `console-card-preview` renders the Feishu Card 2.0 preview dialog with both `查看新版手册 (HTML)` and `当期官方 Team Update PDF` buttons.
- `console-diff-and-health` opens the rule diff dialog (including FRC `official_tu` fallback and `基线版（待下期更新）` card state), inspects the `官方无变更 (N/A)` chip on `TU21`, switches/deletes archived past seasons (`INTO_THE_DEEP`), and switches to `投递状态与历史` tab.
- `console-feed-cards-and-storage` displays non-rule `feed_sources` cards under `监控总览`, opens `历史与 AI 分析` for per-item cached AI summary & multi-item comparison, and drives the `本地存储` tab (`GET storage` + confirmed `POST storage/action`).

## How to get to it (user POV)

- Open the AstrBot WebUI plugin console pane for `astrbot_plugin_update_watcher` (or the local harness URL `http://127.0.0.1:<port>/` during isolated verification).
- Switch among tabs `监控总览`, `订阅管理`, `投递状态与历史`, and `本地存储`.

## Driving it with control_watcher.py

Preconditions:

- Isolated instance launched with `--seed --background` and passing `doctor` (note `url` from `launch` output).

- **Verify state payload & offline index.** Run `& $PY $CTL api --run-id $RUN GET state`. Response has `"version": "3.0.0"`, `presets` list without `ftc_gm`, and `rule_sources` with `ftc_rules` at `TU15` (`html`).
- **Drive browser console (tabs & timeline).** Open `url` in a browser, verify heading shows `v3.0.0`, click `时间线与规则搜索`, enter `R101` in `按规则编号或 TU 期次搜索（如 G101、R101、TU15）`, click `检索`, then click `AI 分析` and `关闭`. Zero JS console errors and all `/api/plugin/astrbot_plugin_update_watcher/*` requests return `200`.
- **Create subscription via `新增订阅`.** Click `新增订阅`, confirm `订阅类型` options do not include `ftc_gm`, pick preset `FTC 官方论坛最新帖子（Discourse RSS）`, fill `目标 UMO`, `关键词白名单（逗号分隔，留空不过滤）` (`G101,rules`), and `独立轮询间隔（分钟，5–1440，留空继承全局）` (`45`), then click `保存`. Switch to `订阅管理` and confirm the new row appears with filter/interval chips.
- **Preview dual-button Card 2.0.** On the `FTC 规则主群推送` row, click icon button `预览飞书卡片` (or run `& $PY $CTL api --run-id $RUN POST preview --json '{"id": 1}'`). Preview dialog shows `查看新版手册 (HTML)` and `当期官方 Team Update PDF` buttons.
- **Verify FRC `official_tu` diff fallback, `N/A` chip, and archived seasons.** On the `FRC Game Manual` card, confirm `上一版：基线版（待下期更新）`, click `最近差异` (shows `TU22 官方 Team Update`), click `时间线与规则搜索` (confirms `TU21` displays `官方无变更 (N/A)`). On the `FTC Competition Manual` timeline dialog, select archived season `INTO_THE_DEEP` to confirm read-only `TU10` display.
- **Verify feed source cards, history/AI compare, and local storage APIs.** After adding non-rule sources and polling, verify `GET state` returns `feed_sources` with `item_count > 0`, `GET feed_history` returns stored items, `POST feed_analyze_item` caches `ai_summary` in `seen_items`, `POST feed_compare` returns a multi-item report, and `GET storage` + `POST storage/action` (`clear_feed_ai_cache`, `vacuum`) succeed without touching active subscriptions or rule baselines.
- **Confirm persistence.** Run `& $PY $CTL db --run-id $RUN` (and click `刷新` in the browser). Both views confirm the created subscription persisted in SQLite.

## Gotchas

- Never load external fonts or scripts in `views/console/index.html`; `doctor` explicitly fails if CDN links appear after a frontend rebuild.
- When running inside real AstrBot WebUI, Vue reactive proxies must be unwrapped (`toRaw` / `JSON.parse(JSON.stringify(...))`) before passing to `AstrBotPluginView.apiPost`.
