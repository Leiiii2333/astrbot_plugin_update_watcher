# FTC/FRC 规则更新与多源 RSS 推送（astrbot_plugin_update_watcher v3.0.0）

面向 AstrBot v4.30+ 的跨平台（Linux / Windows）规则演变追踪与多源自动推送插件。

## 核心能力

### 1. FTC / FRC HTML 优先规则版本对比
- **FTC (`ftc_rules`)**：直接抓取官方 HTML 版手册（`ftc-resources.firstinspires.org/ftc/game/cm-html`），按 `<meta charset>`（实测 `windows-1252`）准确解码，零新增依赖用 `beautifulsoup4` 转为结构化 Markdown（保留 `#`–`####` 标题与 Markdown 表格，清理 Word 冗余样式与目录）。版本号按 `正文 Version: → 重定向文件名 TUxx → 索引页提示 → 哈希` 优先级提取。
- **FRC (`frc_rules`)**：优先探测同级 `HTML/<年份>GameManual.htm` 并对比 `Last-Modified`；若 HTML 不存在、解析异常或时间早于官方 PDF，自动回退 PDF（实测 HTML 为 `macintosh` 编码，同样按 `<meta charset>` 解码）。
- **跨格式静默基线**：元数据持久化 `source_format`（`html` / `pdf`）；首次建基线或格式切换（例如旧 PDF 基线切到 HTML，或 FRC 自动回退）一律静默重建，绝不跨格式硬比产生假差异。
- **队员友好飞书 Card 2.0**：输出「一句话重点 + 按影响分类（赛场/结构/裁判/赛事等）中文要点（保留规则编号）+ 最多 3 条关键英文原文对照」，底部双按钮直达「新版手册」与「当期官方 Team Update PDF」；非飞书或失败自动回退纯文本与本地确定性分类摘要。

### 2. TU 演变时间线、规则编号检索与往期 TU 回溯
- `current` / `previous` 仅保留最近 2 份完整原始文件省空间；长期保留所有版本的轻量 Markdown（`history/<version>.md`）、结构化差异报告（`diffs/`）与往期 TU 归档（`tu_archive/<TUxx>.json/.md`）。
- **往期 TU 一键回溯**：赛季中途接入时，管理员可通过控制台「回溯往期 TU」按钮或 `/watch_backfill [ftc|frc|all] [--ai]` 幂等抓回此前全部官方 Team Update PDF（FTC 读索引页 `tu-00..tu-XX`；FRC 按命名探测 `01..XX`，缺失时自动用 `Combined` PDF 切分兜底）。默认静默归档不刷群、不批量消耗 AI 额度，可在时间线单期点击「AI 分析」或显式加 `--ai` 缓存中文摘要。
- **群内与 AI 查询**：只读指令 `/watch_history [ftc|frc] [规则编号如 G101]` + 精简 LLM 工具 `query_rule_history` + 控制台时间线与规则搜索。

### 3. 多源订阅、降噪与调度控制
- 支持源类型：`ftc_rules`、`frc_rules`、`rss`（RSS/Atom）、`github_releases`（公开 API + `If-None-Match` ETag + `.atom` 自动回退）、`json_feed`（JSON Feed 1.0/1.1）、`webpage`（CSS 选择器）。（旧版 `ftc_gm` 代码路径已在 v3.0.0 移除；若数据库残留旧 `ftc_gm` 行将安全跳过并记录告警。）
- 控制台内置快捷预设（含实测可用的 FTC 官方论坛 `https://ftc-community.firstinspires.org/latest.rss`、FtcRobotController / WPILib GitHub Releases 等）。
- 支持每订阅**关键词白名单 / 黑名单**、**独立轮询间隔**（5–1440 分钟，留空继承全局）与可选**全局免打扰时段**（东八区，支持跨午夜，静默期暂存、结束后 Digest 汇总补发，FTC/FRC 规则更新可设是否跳过静默）。

## 常用命令

- `/watch_add <ftc_rules|frc_rules|rss|webpage|github_releases|json_feed> [url] [名称] [--selector=CSS] [--include=词1,词2] [--exclude=词3] [--interval=60]`（管理员）
- `/watch_del <编号|名称|source_key>`（管理员）
- `/watch_list`：查看当前会话订阅、过滤条件、独立间隔与熔断状态。
- `/watch_status [detail]`（别名 `/watch_doctor`）：所有群成员可查插件运行状态、规则引擎基线/归档计数、投递通道（飞书 Card 2.0 / 纯文本）、免打扰与熔断健康度；加 `detail` 附本会话最近投递与静默暂存。
- `/watch_test [ftc|frc|card|编号|名称]`（管理员，别名 `/watch_ping`）：向当前会话发送无副作用的 `[测试推送]` 卡片或文本，验证渲染与权限，不污染基线或投递记录。
- `/watch_probe <ftc|frc|编号|名称|URL|owner/repo>`（管理员）：纯只读探测官方规则源格式选择（HTML/PDF 回退）、订阅源关键词过滤命中率或任意新源连通性，不写数据库、不推群。
- `/watch_history [ftc|frc] [规则编号|TU期次]`：所有群成员可查规则演变时间线或某条规则历次变动。
- `/watch_backfill [ftc|frc|all] [--ai]`（管理员）：手动拉取并归档往期全部官方 Team Update PDF。
- `/watch_check [source_key]`（管理员）：立即强制检查当前会话订阅。
- `/watch_summary <on|off>`（管理员）：开关当前会话 LLM 中文摘要。
- `/watch_reset [all]`（管理员）：重置投递熔断/退避。
- LLM 工具：`check_update_feeds`、`query_rule_history`。

## 控制台与构建

- `web_src/`（Vue 3 + Vuetify 3.7.11 + 本地 MDI 字体）离线预构建至 `views/console/`（零外部 CDN、手机端零 Node）。
- 依赖零新增：`httpx>=0.27`、`aiosqlite>=0.20`、`feedparser>=6.0`、`beautifulsoup4>=4.12`、`pypdf>=4.0`（用于 FRC 回退与往期 TU PDF 回溯）。

## 测试

```powershell
python -m pytest -p no:cacheprovider --basetemp=%TEMP%\watcher_tmp tests\test_update_watcher.py
```
