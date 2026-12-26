# astrbot_plugin_update_watcher Agent Notes

Scope: only `astrbot_plugin_update_watcher` (`astrbot-dev/app/data/plugins/astrbot_plugin_update_watcher/`). Do not alter other plugins, core files, or the live phone instance from this repo alone.

## Pre-flight check gate

Run `scripts/check.ps1` (runs `ruff`, `basedpyright`, `scripts/lint_guardrails.py`, and `pytest`; `-SkipTests` runs static gates only). `.git/hooks/pre-commit` enforces the static gates on every commit.

## Enforcement rule table

| Rule | Enforced by |
|---|---|
| No guessed attributes, missing dataclass fields, wrong imports, or async/sync mismatches | `basedpyright` (`pyproject.toml`, `typeCheckingMode = "standard"`) + `.git/hooks/pre-commit` |
| No untyped store row keys (e.g. `qrow["item"]` vs `"payload"`) or duplicated SQLite table/meta filenames | `QuietQueueRow` / `DeliveryStateRow` / `DeliveryHistoryRow` (`TypedDict`) & `TABLE_*` / `CURRENT_META_FILENAME` constants + `basedpyright` |
| Single rule-discovery owner (`await self._discover_rule_manual(spec)`) | `scripts/lint_guardrails.py` AST check on `main.py` |
| No `cardkit.v1.card` (use `im.v1.message.acreate(msg_type="interactive")`) | `scripts/lint_guardrails.py` |
| No `subprocess.DETACHED_PROCESS` on Windows (use `CREATE_NEW_PROCESS_GROUP \| CREATE_NO_WINDOW`) | `scripts/lint_guardrails.py` |
| No `> $null` redirection in `.ps1` (use `\| Out-Null`) | `scripts/lint_guardrails.py` |
| Keep `metadata.yaml` free of `repo:` while under local update lock | `scripts/lint_guardrails.py` + `astrbot-ops/scripts/check_ops_hygiene.py` |
| Keep pytest temp dirs out of repo root (avoid ACL-locked `tmp*`) | `pyproject.toml` (`--basetemp=.scratch/pytest-tmp`) |
| Cover real PDF footer noise, `304` `update_current_meta`, real `/watch_probe`, and Feishu 3-tag header limit | `tests/test_update_watcher.py` (`scripts/check.ps1`) |
| Judgment calls before phone deploy: verify external scopes/URLs live instead of assuming, and inspect diff for untested branches | Human / diff-review pass (see `astrbot-ops/docs/phone-gotchas.md`) |

## Agent skills

- **Issue tracker**: `.scratch/<feature-slug>/`. See [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md).
- **Domain docs**: `GLOSSARY.md` + `docs/adr/`. See [docs/agents/domain.md](docs/agents/domain.md).
- **Verification skill**: isolated IM + Console harness at [.cursor/skills/verify-update-watcher/SKILL.md](.cursor/skills/verify-update-watcher/SKILL.md) and feature map [.cursor/skills/verify-update-watcher/features/README.md](.cursor/skills/verify-update-watcher/features/README.md).
