# Multi-source subscriptions and quiet-hours digest

Beyond FTC/FRC official rules, `astrbot_plugin_update_watcher` monitors four general subscription types — `rss`, `github_releases`, `json_feed`, and `webpage` (with CSS selector & content-hash deduplication) — supports keyword filtering (`--include` / `--exclude`), renders Feishu Card 2.0 or plain-text bundles, and defers non-rule updates during quiet hours into a consolidated Digest card when quiet hours end or an admin forces `/watch_check`.

## Sub-features

- `multi-add-all-four` registers `rss`, `github_releases`, `json_feed`, and `webpage --selector=...` subscriptions via `/watch_add`.
- `multi-probe-live` probes real external `rss`, `github_releases`, `json_feed`, and `webpage` targets with `--live-fetch` and zero DB/file side effects.
- `multi-deliver-and-filter` delivers matching items as Feishu Card 2.0 (or plain text), filters out `--exclude` items (`filtered_items > 0`), and deduplicates unchanged `webpage` snapshots via content hash.
- `quiet-queue-and-digest` queues non-rule items into `quiet_queue` during a scheduled poll inside quiet hours (`sent_cards == []`, `quiet_queued > 0`), then flushes them as a Digest Card 2.0 on `/watch_check` (`quiet_flushed > 0`, `quiet_queue == 0`).

## How to get to it (user POV)

- Add any source in IM via `/watch_add <rss|github_releases|json_feed|webpage> <url|owner/repo> [name] [--selector=CSS] [--include=...] [--exclude=...] [--interval=N]` or via Console `新增订阅`.
- Dry-run connectivity and filters via `/watch_probe <rss|json_feed|github_releases|webpage> <url>` or `/watch_probe <sub_id|name>`.
- Force immediate check / digest flush via `/watch_check [source_key]` or Console `立即检查并推送`.

## Driving it with control_watcher.py

Preconditions:

- For deterministic delivery + quiet-hours digest testing, launch an isolated instance with quiet hours active and immediate delivery enabled:
  `& $PY $CTL launch --run-id $RUN --seed --quiet-all-day --no-seed-first --background`
  and verify `doctor` exits `0`.
- `$UMO = "lark:GroupMessage:oc_demo0001test99990000111122223333"`.

- **Register all 4 non-rule source types.** Run:
  - `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO -- "/watch_add rss https://ftc-community.firstinspires.org/latest.rss FTC论坛 --include=G101 --exclude=spam"`
  - `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO -- "/watch_add github_releases FIRST-Tech-Challenge/FtcRobotController FTC_SDK"`
  - `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO -- "/watch_add json_feed https://www.jsonfeed.org/feed.json JSONFeed示例 --include=G101 --exclude=spam"`
  - `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO -- "/watch_add webpage https://ftc-resources.firstinspires.org/ftc/game FTC官网页面 --selector=main"`
  Each reply confirms `已添加订阅 #N` with the expected `source_type`.
- **Verify quiet-hours queueing on scheduled poll.** Run `& $PY $CTL poll --run-id $RUN --umo $UMO --channel feishu --save-evidence 10-quiet-poll.json` (without `--force`). Output shows `stats.quiet_queued >= 4`, `stats.filtered_items >= 2` (spam items dropped), `stats.sent_items == 0`, and `sent_cards == []`. Run `& $PY $CTL db --run-id $RUN --save-evidence 11-db-quiet.json` and confirm `counts.quiet_queue >= 4`.
- **Flush quiet queue into Digest Card 2.0 via `/watch_check`.** Run `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO --save-evidence 12-digest-flush.json -- "/watch_check"`. `sent_cards` contains a Feishu Card 2.0 Digest summarizing the queued `rss`, `github_releases`, `json_feed`, and `webpage` items. Run `& $PY $CTL db --run-id $RUN --save-evidence 13-db-flushed.json` and confirm `counts.quiet_queue == 0` and `counts.sub_delivered >= 4`.
- **Confirm webpage content-hash dedup on second check.** Re-run `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO --save-evidence 14-dedup-recheck.json -- "/watch_check"`. Reply reports `新推送 0 条` and `sent_cards == []` because all 4 sources are already delivered / `not_modified`.
- **Live upstream multi-source probe (`--live-fetch`).** Launch a separate run `& $PY $CTL launch --run-id "$RUN-live" --live-fetch --background`, confirm `doctor` passes, then run read-only `/watch_probe` against real public URLs:
  - `/watch_probe rss https://ftc-community.firstinspires.org/latest.rss`
  - `/watch_probe FIRST-Tech-Challenge/FtcRobotController`
  - `/watch_probe json_feed https://www.jsonfeed.org/feed.json`
  - `/watch_probe webpage https://ftc-resources.firstinspires.org/ftc/game`
  Each reply returns `【只读探测 · <type>】` with live fetched item titles/hashes, `sent_cards == []`, and `db` before/after confirms zero mutations. Clean up `"$RUN-live"`.

## Gotchas

- `seed_on_first_run` defaults to `true`, which intentionally marks the first poll's items as baseline without pushing them; pass `--no-seed-first` when you want the very first poll to deliver or enqueue items, or test baseline seeding explicitly in default mode.
- `/watch_probe <url>` auto-detects `json_feed` for `.json` URLs and `github_releases` for `owner/repo` or `github.com/.../releases`, and defaults generic URLs to `rss`; pass an explicit prefix (`webpage https://...` or `json_feed https://...`) when the URL extension is ambiguous.
- SSRF protection blocks `localhost`, `127.0.0.1`, private RFC1918 IPs, and non-HTTP(S) schemes in `--live-fetch` mode; always use real public URLs when running `--live-fetch`.
