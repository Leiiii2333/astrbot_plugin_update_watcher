# Live Feishu test group end-to-end check

This feature proves real Feishu Open Platform Card 2.0 rendering, command dispatch, and live upstream fetching against the deployed AstrBot instance inside the dedicated standalone Feishu test group window (`机器人测试群`), closing the stand-in gap that local mock `lark_api` runs cannot verify.

## Sub-features

- `live-im-status` sends `/watch_status` in `机器人测试群` and observes real bot reply with `v3.0.0`, `飞书 Card 2.0 可用`, and masked `oc_...` ID.
- `live-im-multi-probe` sends `/watch_probe` for real `rss`, `github_releases`, `json_feed`, and `webpage` targets and verifies live upstream reachability from the phone runtime.
- `live-im-sub-card-cycle` temporarily adds a non-rule subscription (e.g. `rss` or `github_releases`), runs `/watch_test <name>` to verify real Feishu Card 2.0 rendering in chat, and deletes it via `/watch_del <name>`.
- `live-db-clean` confirms phone `watcher.db` has zero leftover temporary test subscriptions after cleanup.

## How to get to it (user POV)

- Open the dedicated Feishu chat window `机器人测试群` (standalone window titled `机器人测试群`, never a production team group).
- Send slash commands directly as a group admin (`/watch_status`, `/watch_probe ...`, `/watch_add ...`, `/watch_test ...`, `/watch_del ...`) and inspect the bot's rendered messages and Card 2.0 interactive cards.

## Driving it with control_watcher.py

Preconditions:

- Live phone AstrBot (`QV720D4U54`) is running with the latest deployed `astrbot_plugin_update_watcher` (`v3.0.0`) and `机器人测试群` standalone Feishu window is open on the desktop.
- Explicit user permission has been granted before sending any messages in the live Feishu window.
- Snapshot current phone subscriptions before starting (read-only): `astrbot-ops/scripts/phone_exec.ps1 -Ubuntu` querying `SELECT id, source_type, name, enabled FROM subscriptions ORDER BY id;`.

- **Locate and capture the standalone test group window.** Use `azure-wand` (`windows_computer_use_list_windows` / `independent_input(action="windows")`) to get the exact `hwnd` of `机器人测试群` and capture a before screenshot (`windows_computer_use_screenshot` with `nativeWindowHandle: <hwnd>, activate: false`).
- **Probe live non-rule sources in chat.** Focus/type into the `机器人测试群` input box (prefer low-disturbance `independent_input` targeting `<hwnd>`, falling back to `windows_computer_use_*` if Electron ignores background input) and send:
  - `/watch_probe rss https://ftc-community.firstinspires.org/latest.rss`
  - `/watch_probe FIRST-Tech-Challenge/FtcRobotController`
  - `/watch_probe json_feed https://www.jsonfeed.org/feed.json`
  - `/watch_probe webpage https://ftc-resources.firstinspires.org/ftc/game`
  Observe each `【只读探测 · <type>】` reply from the bot.
- **Verify real Card 2.0 rendering for a non-rule subscription and clean up.** Send:
  - `/watch_add github_releases FIRST-Tech-Challenge/FtcRobotController 临时测试SDK`
  - `/watch_test 临时测试SDK` (confirm real Card 2.0 renders in `机器人测试群` with `[测试推送]` header and release button)
  - `/watch_del 临时测试SDK` (confirm `已删除订阅` reply)
- **Capture visual proof and verify phone DB hygiene.** Save after-test screenshots into `.scratch/verify-evidence/<run_id>/`, then re-query phone `watcher.db` to confirm `临时测试SDK` is gone and existing subscriptions are unchanged.

## Gotchas

- Never run live IM tests in any production team group; verify window title is strictly `机器人测试群` (`oc_695...0d1f`) before sending input.
- Electron/Feishu windows sometimes require `activate: true` before keyboard input registers; always respect `Esc` / `Ctrl+Alt+Q` emergency stop immediately if triggered.
- Always delete every temporary test subscription (`/watch_del`) even if an intermediate check fails, and verify the phone DB afterwards.
