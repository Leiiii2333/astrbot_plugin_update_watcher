# Rule timeline, rule search, and TU backfill

Rule history features let members browse FTC/FRC Team Update timelines and search specific rule IDs (such as `R101` or `G101`) from IM or the Console, while admins can trigger idempotent historical TU PDF backfill and on-demand AI Chinese summaries.

## Sub-features

- `history-timeline` lists current baseline version/format, version diffs, and archived TUs via `/watch_history` and `GET rule_timeline`.
- `history-rule-search` searches both diffs and archived TU text for a rule ID (`R101`, `G101`).
- `tu-ai-analyze` generates and caches a Chinese summary for one archived TU entry on demand (`POST rule_analyze_tu`).
- `tu-backfill-idempotent` backfills past TU PDFs via `/watch_backfill` or `POST rule_backfill` without overwriting `current`/`previous` or pushing messages to chat.
- `diff-official-tu-fallback` returns `mode: "official_tu"` from `GET rule_diff` when a source joined mid-season and has archived TUs but no prior full-manual diff (e.g. seeded `frc_rules` `TU22`).
- `tu-no-change-detection` marks official placeholder updates (`General: N/A / Game Manual: N/A`, e.g. seeded `frc_rules` `TU21`) with `is_no_change: true`.
- `season-archive-browse-delete` lists archived past seasons (`seasons`), queries an archived season read-only (`GET rule_timeline?source_key=ftc_rules&season=INTO_THE_DEEP`), and deletes it cleanly via `POST rule_season_delete`.

## How to get to it (user POV)

- Send `/watch_history [ftc|frc] [rule_id|TUxx]` in any chat (all members).
- Send `/watch_backfill [ftc|frc|all] [--ai]` in chat (admin).
- Open the Console `规则更新与历程` tab and click `时间线与规则搜索`, `最近差异`, `回溯往期 TU`, or `AI 分析`.

## Driving it with control_watcher.py

Preconditions:

- Isolated instance launched with `--seed --background` and passing `doctor`.

- **Browse FTC timeline in IM.** Run `& $PY $CTL im --run-id $RUN --role member --channel feishu -- "/watch_history ftc"`. Reply shows `当前：TU15 (HTML)`, `TU14 → TU15`, and `TU14 [已归档]`.
- **Search rule ID `R101` in IM.** Run `& $PY $CTL im --run-id $RUN --role member --channel feishu -- "/watch_history ftc R101"`. Reply contains both the `TU15 [modified]` diff excerpt (`45 lbs`) and the archived `TU14` entry with its PDF link.
- **Query timeline API & trigger on-demand AI analysis.** Run `& $PY $CTL api --run-id $RUN GET rule_timeline --query "source_key=ftc_rules&query=R101"` and `& $PY $CTL api --run-id $RUN POST rule_analyze_tu --json '{"source_key":"ftc_rules","version":"TU14"}'`. Response returns `ok: true` with non-empty `ai_summary`; re-running `/watch_history ftc` now marks `TU14` as `[含 AI 摘要]`.
- **Verify FRC `official_tu` diff fallback & `N/A` no-change flag.** Run `& $PY $CTL api --run-id $RUN GET rule_diff --query "source_key=frc_rules"` and confirm `found: true`, `mode: "official_tu"`, `version: "TU22"`. Run `& $PY $CTL api --run-id $RUN GET rule_timeline --query "source_key=frc_rules"` and confirm `TU21` has `is_no_change: true` while `TU22` has `is_no_change: false`.
- **Browse and delete archived past season.** Run `& $PY $CTL api --run-id $RUN GET rule_timeline --query "source_key=ftc_rules&season=INTO_THE_DEEP"` and confirm `seasons` contains `INTO_THE_DEEP` and `timeline` lists archived `TU10`. Then run `& $PY $CTL api --run-id $RUN POST rule_season_delete --json '{"source_key":"ftc_rules","season":"INTO_THE_DEEP"}'` and confirm `ok: true` plus `db` shows `rule_versions.ftc_rules.seasons == []`.
- **Verify zero chat push & baseline intact.** Run `& $PY $CTL db --run-id $RUN`. `ftc_rules` current version remains `TU15 (html)` and `sub_delivered` count remains `0`.

## Gotchas

- `rule_backfill` requires real FIRST PDF downloads to fetch unarchived historical PDFs; run with `--live-fetch` when verifying full live backfill from `ftc-resources.firstinspires.org` / `firstfrc.blob.core.windows.net`.
- Calling `rule_backfill` twice on the same source must report `skipped` for already-archived TUs and never emit chat notifications.
