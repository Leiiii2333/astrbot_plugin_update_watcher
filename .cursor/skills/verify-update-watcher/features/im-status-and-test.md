# IM status checks and test commands

IM status checks and test commands let group members inspect plugin health, rule baselines, and delivery readiness with `/watch_status`, while admins can send side-effect-free test cards via `/watch_test` and dry-run source connectivity or keyword filters via `/watch_probe`.

## Sub-features

- `status-member` shows plugin version, scheduler, quiet hours, masked chat ID, delivery channel, breaker state, and FTC/FRC rule baseline counts.
- `status-detail` appends recent delivery history and quiet-queue items for the current chat when `detail` is passed.
- `test-admin-gate` rejects non-admin members attempting `/watch_test` or `/watch_probe`.
- `test-feishu-card` sends a `[测试推送]` Feishu Card 2.0 with dual buttons (manual + TU PDF) without writing `seen_items`, `sub_delivered`, or `rule_versions/`.
- `test-plain-fallback` delivers the plain-text `[测试推送]` fallback on non-Feishu channels.
- `probe-readonly` probes a rule source, existing subscription (reporting keyword pass/drop counts), or ad-hoc URL / GitHub `owner/repo` with zero DB or file mutations.

## How to get to it (user POV)

- Send `/watch_status` or `/watch_status detail` (or alias `/watch_doctor`) in any group or DM.
- As an admin, send `/watch_test [ftc|frc|card|订阅编号|名称]` (or alias `/watch_ping`) in a group or DM.
- As an admin, send `/watch_probe <ftc|frc|订阅编号|名称|URL|owner/repo>` in a group or DM.

## Driving it with control_watcher.py

Preconditions:

- An isolated instance is launched with `--seed --background` and passes `control_watcher.py doctor --run-id $RUN`.
- `$UMO = "lark:GroupMessage:oc_demo0001test99990000111122223333"`.

- **Capture baseline DB snapshot.** Run `& $PY $CTL db --run-id $RUN --save-evidence 01-db-before.json`. Output shows `subscriptions` count `1`, `sub_delivered` count `0`, and `seen_items` count `0`.
- **Member status check (`detail`).** Run `& $PY $CTL im --run-id $RUN --role member --channel feishu --umo $UMO --save-evidence 02-status-detail.json -- "/watch_status detail"`. Reply contains `v3.0.0`, `飞书 Card 2.0 可用`, `TU15 (HTML)`, `TU归档 1 / 差异 1`, masked ID `oc_dem...3333`, and never contains the raw `oc_demo0001test99990000111122223333` string.
- **Verify admin gate for member.** Run `& $PY $CTL im --run-id $RUN --role member --channel feishu --umo $UMO --save-evidence 03-member-blocked.json -- "/watch_test ftc"`. Output has `"allowed": false` and `"sent_cards": []`.
- **Admin Feishu Card 2.0 test push.** Run `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO --save-evidence 04-test-feishu.json -- "/watch_test ftc"`. Reply confirms `通道：飞书 Card 2.0` and `未写入基线`; `sent_cards` has `1` Card 2.0 object whose title contains `[测试推送] FTC Competition Manual`, tag list contains `HTML`, and button URLs include both the HTML manual and `tu-15`.
- **Admin plain-text fallback test push.** Run `& $PY $CTL im --run-id $RUN --role admin --channel plain --umo "aiocqhttp:GroupMessage:100" --save-evidence 05-test-plain.json -- "/watch_test frc"`. Reply confirms `通道：纯文本`; `sent_texts` has `1` message containing `[测试推送] FRC Game Manual`.
- **Admin read-only ad-hoc GitHub probe.** Run `& $PY $CTL im --run-id $RUN --role admin --channel feishu --umo $UMO --save-evidence 06-probe-github.json -- "/watch_probe FIRST-Tech-Challenge/FtcRobotController"`. Reply contains `【只读探测 · github_releases】` and latest release title, with `sent_cards: []` and `sent_texts: []`.
- **Confirm zero side effects.** Run `& $PY $CTL db --run-id $RUN --save-evidence 07-db-after.json`. Compare `01-db-before.json` and `07-db-after.json`: `subscriptions`, `seen_items`, `sub_delivered`, `delivery_state`, and `rule_versions` are identical.

## Gotchas

- Raw `oc_<32 hex>` IDs must never appear in replies or committed logs; always verify masking in `02-status-detail.json`.
- `/watch_test` with an empty argument defaults to `ftc_rules`; pass `frc` or a subscription ID/name to test other sources.
- In default stub mode (`--live-fetch` omitted), `/watch_probe ftc` or `/watch_probe <url>` exercises the stub fetcher; launch with `--live-fetch` when proving live upstream FIRST/GitHub HTTP reachability.
