# Changelog

All notable changes to `astrbot_plugin_update_watcher` are documented in this file.

## [3.0.2] - 2026-12-27

### Changed
- Switched open-source license from CC BY-NC 4.0 to **GNU Affero General Public License v3.0 (GNU AGPL-3.0)** for full software/network copyleft compatibility with AstrBot.
- Unified plugin version reporting in `main.py` (`PLUGIN_VERSION`) to read directly from `metadata.yaml` as the single source of truth, backed by a deterministic guardrail in `scripts/lint_guardrails.py`.

### Added
- GitHub Actions CI workflow (`.github/workflows/ci.yml`) running `ruff`, `scripts/lint_guardrails.py`, and `pytest` on every push and pull request.
- `.gitattributes` to enforce consistent LF line endings across Linux/proot deployments.
- Offline regression unit tests covering SQLite `VACUUM` & storage cleanup, low-resolution cover/avatar rejection (including GitHub Atom `media:thumbnail`), cross-chat admin `/watch_test` & `/watch_probe` fallback, non-rule AI push/fallback cards, and `query_feed_history`.

## [3.0.1] - 2026-12-26

### Fixed
- **Prevent blurry stretched avatar/badge covers in Feishu Card 2.0**:
  - Skipped `media:thumbnail` author avatars during GitHub Releases `releases.atom` fallback and filtered common avatar/badge/icon URLs (`avatars.githubusercontent.com`, `gravatar.com`, `shields.io`, `.svg`/`.ico`).
  - Added pure-stdlib raster dimension probing (`probe_image_dimensions` for PNG/JPEG/GIF/WebP) and enforced a minimum `320×120` cover resolution before uploading to Feishu.

### Improved
- **Cross-chat admin testing fallback**: `/watch_test` and `/watch_probe` now search the current chat first and fall back across all subscriptions when invoked by an admin, while still delivering test cards strictly to the current chat.

## [3.0.0] - 2026-12-26

### Added
- **FTC/FRC HTML-first rule tracking & multi-season archiving**: automatic HTML manual extraction (`cm-html` / FRC HTML with freshness-verified PDF fallback), Team Update (TU) timeline & backfill, cross-version diff/AI query (`query_rule_history`), and automatic old-season archival with read-only browsing and cleanup.
- **Multi-source feed monitoring & AI analysis**: `rss`, `github_releases` (REST API + ETag + `.atom` fallback), `json_feed`, and `webpage` monitoring with per-subscription keyword include/exclude filters, custom poll intervals, quiet-hours digest queueing, GitHub Release structured AI summaries, persistent `seen_items` AI summary cache, multi-item trend comparison, and read-only `query_feed_history` LLM tool.
- **Offline 4-tab Web Console (`views/console/`)**: `监控总览`, `订阅管理`, `投递状态与历史`, and `本地存储` (DB inventory, tiered safe cleanup, and SQLite `VACUUM`), with zero external CDN or runtime Node.js dependencies.
- **Feishu Card JSON 2.0 & IM diagnostics**: direct `im/v1/messages` delivery (no extra `cardkit:card:write` scope required), dual-button rule cards with change-count stats, and `/watch_status`, `/watch_test`, `/watch_probe` admin commands.
