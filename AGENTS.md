# astrbot_plugin_update_watcher Agent Notes

Scope: only `astrbot_plugin_update_watcher` (`astrbot-dev/app/data/plugins/astrbot_plugin_update_watcher/`). Do not alter other plugins, core files, or the live phone instance from this repo alone.

## Agent skills

### Issue tracker

Local markdown files under `.scratch/<feature-slug>/`. See [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md).

### Domain docs

Single-context (`GLOSSARY.md` + `docs/adr/` at the repo root). See [docs/agents/domain.md](docs/agents/domain.md).

### Verification skill

End-to-end isolated verification harness covering IM commands and the offline Web Console: [.cursor/skills/verify-update-watcher/SKILL.md](.cursor/skills/verify-update-watcher/SKILL.md) and its feature map [.cursor/skills/verify-update-watcher/features/README.md](.cursor/skills/verify-update-watcher/features/README.md).
