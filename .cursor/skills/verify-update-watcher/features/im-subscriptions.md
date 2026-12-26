# IM subscription lifecycle

IM subscription commands let admins add, inspect, force-check, toggle LLM summaries on, reset circuit breakers for, and remove rule or feed subscriptions directly from chat, including keyword filters and per-subscription polling intervals.

## Sub-features

- `sub-add-rss` adds an RSS subscription with `--include`, `--exclude`, and `--interval` flags.
- `sub-add-github` normalizes `owner/repo` shorthand into a `github_releases` subscription.
- `sub-add-json-feed` adds a `json_feed` subscription with keyword filters.
- `sub-add-webpage` adds a `webpage` subscription with `--selector=<CSS>` validation.
- `sub-reject-legacy` rejects removed `ftc_gm` source type with usage guidance.
- `sub-list` displays enabled/disabled state, summary toggle, baseline status, filters, and breaker state.
- `sub-check-and-summary` forces a poll via `/watch_check` and toggles LLM summaries via `/watch_summary off|on`.
- `sub-del` deletes a subscription by numeric ID, name, or `source_key`.

## How to get to it (user POV)

- Run `/watch_add <type> [url] [name] [--include=...] [--exclude=...] [--interval=N]` (admin).
- Run `/watch_list` (any member).
- Run `/watch_check [source_key]` (admin), `/watch_summary <on|off>` (admin), `/watch_reset [all]` (admin), and `/watch_del <id|name|source_key>` (admin).

## Driving it with control_watcher.py

Preconditions:

- Isolated instance is healthy (`doctor` exits `0`) with `$UMO = "lark:GroupMessage:oc_demo0001test99990000111122223333"`.

- **Add filtered RSS subscription.** Run `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO -- "/watch_add rss https://ftc-community.firstinspires.org/latest.rss FTC论坛 --include=G101,rules --exclude=spam --interval=45"`. Reply confirms `已添加订阅 #2：FTC论坛`.
- **Add GitHub Releases shorthand.** Run `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO -- "/watch_add github_releases FIRST-Tech-Challenge/FtcRobotController FTC_SDK"`. Reply confirms normalized URL `https://github.com/FIRST-Tech-Challenge/FtcRobotController/releases`.
- **Add JSON Feed and Webpage (CSS selector).** Run `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO -- "/watch_add json_feed https://www.jsonfeed.org/feed.json JSONFeed示例 --include=G101"` and `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO -- "/watch_add webpage https://ftc-resources.firstinspires.org/ftc/game FTC官网 --selector=main"`. Replies confirm `类型：json_feed` and `类型：webpage`.
- **Reject legacy `ftc_gm`.** Run `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO -- "/watch_add ftc_gm"`. Reply shows `用法：` and does not insert any row.
- **Verify via `/watch_list` and `db`.** Run `& $PY $CTL im --run-id $RUN --role member --channel feishu --umo $UMO -- "/watch_list"` and `& $PY $CTL db --run-id $RUN`. Both list the new subscriptions with `白名单:G101,rules`, `黑名单:spam`, and `间隔 45m`.
- **Toggle summary and delete.** Run `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO -- "/watch_summary off"` then `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO -- "/watch_del FTC论坛"`. Second `/watch_list` shows `FTC论坛` removed and remaining subs with `摘要：关`.

## Gotchas

- First `/watch_check` on a brand-new subscription seeds the baseline silently when `seed_on_first_run` is enabled (`基线写入` > 0, `新推送 0`).
- `--interval` must be between `5` and `1440` minutes; out-of-range values are rejected before DB insertion.
