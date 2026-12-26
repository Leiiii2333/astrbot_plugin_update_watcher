# Live Feishu test group end-to-end check

This feature proves real Feishu Open Platform Card 2.0 rendering, command dispatch, and live upstream fetching against a real deployed AstrBot instance inside a dedicated non-production Feishu test group (`<test-group>`), closing the stand-in gap that local mock `lark_api` runs cannot verify.

## Sub-features

- `live-im-status` sends `/watch_status` in `<test-group>` and observes real bot reply with `v3.0.0`, `飞书 Card 2.0 可用`, and masked `oc_...` ID.
- `live-im-multi-probe` sends `/watch_probe` for real `rss`, `github_releases`, `json_feed`, and `webpage` targets and verifies live upstream reachability from the target host runtime.
- `live-im-sub-card-cycle` temporarily adds a non-rule subscription (e.g. `github_releases` or `rss`), runs `/watch_test <name>` to verify real Feishu Card 2.0 AI-summary rendering in chat, and deletes it via `/watch_del <name>`.
- `live-db-clean` confirms target `watcher.db` has zero leftover temporary test subscriptions after cleanup.

## How to get to it (user POV)

- Open a dedicated Feishu test group chat (never a production team group).
- Send slash commands directly as a group admin (`/watch_status`, `/watch_probe ...`, `/watch_add ...`, `/watch_test ...`, `/watch_del ...`) and inspect the bot's rendered messages and Card 2.0 interactive cards.

## Driving it with control_watcher.py

Preconditions:

- Target AstrBot host is running the deployed `astrbot_plugin_update_watcher` (`v3.0.0`) and a dedicated non-production Feishu test group window is open.
- Explicit user permission has been granted before sending any messages in the live Feishu group.
- Snapshot current target subscriptions read-only before starting (`SELECT id, source_type, name, enabled FROM subscriptions ORDER BY id;` against `<astrbot_data>/plugin_data/astrbot_plugin_update_watcher/watcher.db`).

- **Locate and capture the test group window.** Identify the dedicated test group window (or drive manually) and capture a before screenshot.
- **Probe live non-rule sources in chat.** Send read-only probes in `<test-group>`:
  - `/watch_probe rss https://ftc-community.firstinspires.org/latest.rss`
  - `/watch_probe FIRST-Tech-Challenge/FtcRobotController`
  - `/watch_probe json_feed https://www.jsonfeed.org/feed.json`
  - `/watch_probe webpage https://ftc-resources.firstinspires.org/ftc/game`
  Observe each `【只读探测 · <type>】` reply from the bot with HTTP 200.
- **Verify real Card 2.0 rendering for a non-rule subscription and clean up.** Send:
  - `/watch_add github_releases FIRST-Tech-Challenge/FtcRobotController 临时测试SDK`
  - `/watch_test 临时测试SDK` (confirm real Card 2.0 renders with `[测试推送]` header, `AI 摘要` tag, and `查看 Release` button)
  - `/watch_del 临时测试SDK` (confirm `已移除订阅` reply)
- **Capture visual proof and verify DB hygiene.** Save after-test screenshots into `.scratch/verify-evidence/<run_id>/`, then re-query `watcher.db` to confirm `临时测试SDK` is gone and existing subscriptions are unchanged.

## Gotchas

- Never run live IM tests in any production team group; verify the target chat is strictly your dedicated test group before sending input.
- If using desktop automation against the Feishu desktop client, respect emergency stop hotkeys immediately and never retry over user input.
- Always delete every temporary test subscription (`/watch_del`) even if an intermediate check fails, and verify the target DB afterwards.
