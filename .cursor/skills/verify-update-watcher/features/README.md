# Update Watcher verification map

This directory is the maintained source for verifying the user-facing behavior of `astrbot_plugin_update_watcher` v3.0.0. Read this index before driving the plugin, then follow the matching feature recipe.

## Baseline preconditions

- Launch an isolated instance via `control_watcher.py launch --run-id <run_id> --seed --background`.
- Require `control_watcher.py doctor --run-id <run_id>` to exit `0` with `"ok": true`, `"version": "3.0.0"`, and `"data_dir"` inside `.scratch/.verify-runs/<run_id>`.
- Seed state (`--seed`) provides:
  - FTC HTML baseline `TU15` + diff `TU14 → TU15` (`R101`, `G101`, `R103`) + archived `TU14`
  - Subscription `#1`: `FTC 规则主群推送` (`ftc_rules`) on `lark:GroupMessage:oc_demo0001test99990000111122223333`
  - Quiet hours enabled (`23:00`–`07:30`, `quiet_hours_bypass_rules: true`)
- Never drive the real `astrbot-dev/app/data/plugin_data/astrbot_plugin_update_watcher/watcher.db` or live phone instance.

## Driving conventions

- Start every recipe from a healthy `doctor` check on your run's isolated instance.
- Treat every command and quoted label as literal.
- Drive IM commands through `control_watcher.py im` (never bypass AstrBot's `PermissionTypeFilter`).
- Drive Console UI through a browser against `url` using accessible labels/roles, or verify matching Web APIs via `control_watcher.py api`.
- Always verify persistence or read-only guarantees using a second view (`control_watcher.py db` or `GET state`).
- Tear down via `control_watcher.py cleanup --run-id <run_id>` after every run; never delete `.scratch/verify-evidence/<run_id>`.

## Proof and skip reporting

- Capture the action and resulting state, not only a final screenshot.
- IM proof includes the command, role, channel, replies, captured `sent_cards` / `sent_texts`, and `db` snapshot before/after.
- Console UI proof includes browser screenshots or ARIA snapshots showing the `v3.0.0` badge and verified dialog/table state plus zero JS console errors.
- Record feature ID and entry point in every proof file.
- Report any unreachable path (e.g., live Feishu Open Platform card rendering) with the unmet precondition; never claim a skipped path passed through another entry point.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph describing the user-visible behavior, followed by exactly four H2 sections in order:

1. `Sub-features` lists short IDs with one line per behavior.
2. `How to get to it (user POV)` lists every user entry point.
3. `Driving it with control_watcher.py` starts with `Preconditions:` and uses labeled bullets pairing each user action with an exact command and observable result.
4. `Gotchas` lists traps that can waste or invalidate a verification run.

## Features

- [IM status checks and test commands](./im-status-and-test.md) covers `/watch_status`, `/watch_test`, and `/watch_probe` across member/admin roles and Feishu/plain channels.
- [IM subscription lifecycle](./im-subscriptions.md) covers `/watch_add`, `/watch_list`, `/watch_check`, `/watch_summary`, `/watch_reset`, and `/watch_del` including keyword filters and custom intervals.
- [Rule timeline, rule search, and TU backfill](./rule-history-and-backfill.md) covers `/watch_history`, `/watch_backfill`, and Console timeline/rule-search/AI analysis flows.
- [Offline management console UI](./console-ui.md) covers the Vue/Vuetify console tabs, quick presets, subscription editor, Feishu Card 2.0 preview, diff viewer, and delivery history.
