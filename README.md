# FTC/FRC 规则更新与多源 RSS 推送 (`astrbot_plugin_update_watcher`)

面向 **AstrBot v4.30+** 的跨平台规则演变追踪与多源自动推送插件。专为 FIRST Tech Challenge (FTC) / FIRST Robotics Competition (FRC) 机器人队伍打造，同时原生支持 RSS/Atom、GitHub Releases、JSON Feed 与自定义网页监控。

## 核心特性

### 1. FTC / FRC 官方规则自动对比与推送
- **FTC (`ftc_rules`)**：直抓官方 HTML 版 Competition Manual（`cm-html`），按 `<meta charset>` 准确解码并转为结构化 Markdown，保留章节标题与表格、清理 Word 冗余样式与页脚噪音。
- **FRC (`frc_rules`)**：优先探测同级官方 HTML 手册并对比 `Last-Modified`，缺失或滞后时自动回退官方 PDF。
- **跨格式静默建基线**：首次接入或跨格式切换自动静默建立基线，避免假差异刷屏。
- **队员友好推送**：
  - **飞书 (Lark)**：发送原生 Card JSON 2.0 卡片（复用现有 `im:message` 权限，无需额外 `cardkit:card:write`），含一句话重点、分类中文要点、关键英文对照及底部双按钮（新版手册 + 官方 Team Update PDF）。
  - **其他平台（QQ / Telegram / Discord / 微信等）**：自动降级为排版清晰的纯文本通知。
  - **官方 TU 优先 AI 摘要**：优先基于当期官方 Team Update 原文结合聚焦变更切片生成中文总结；AI 不可用时自动降级本地确定性摘要。

### 2. 长期演变时间线、往期 TU 一键回溯、跨赛季归档与 AI 工具
- 自动归档各版本 Markdown（`history/`）、结构化差异（`diffs/`）与官方 Team Update（`tu_archive/`）；支持自动检测新赛季切换并将旧赛季归档至 `seasons/<旧赛季>/`，旧赛季可随时在控制台只读查阅或清理。
- **赛季中途补齐**：管理员可执行 `/watch_backfill [ftc|frc|all] [--ai]` 或在控制台一键拉取本赛季全部往期官方 Team Update PDF（静默归档不刷群）；无两版全本对比时「最近差异」自动兜底展示最新已归档官方 TU，并对官方 `N/A` 空期自动灰牌标示。
- **AI 工具 `query_rule_history` & `query_feed_history`**：支持直接向机器人提问“TU7 和 TU10 的区别”“G101 怎么改的”或“最近几个 FTC SDK Release 改了什么”，跨期规则对比与非规则历史检索均只读复用本地归档与缓存摘要。

### 3. 多源 AI 推送、降噪与 4 标签页离线控制台
- **支持源类型**：`ftc_rules`、`frc_rules`、`rss`（RSS/Atom）、`github_releases`（API + ETag + `.atom` 回退 + 专用发版 AI 摘要）、`json_feed`（JSON Feed 1.0/1.1）、`webpage`（CSS 选择器）。
- **AI 摘要复用与降级**：多群订阅同一监控源自动复用 `seen_items` 已缓存 AI 摘要，不重复消耗 token；AI 不可用或超时时自动降级展示清洗原文摘录，卡片/文本清晰标示。
- **降噪与调度**：每条订阅支持关键词白名单 / 黑名单与独立轮询间隔（5–1440 分钟）；支持全局免打扰时段（东八区，静默期暂存、结束后 Digest 汇总补发）。
- **4 标签页离线 WebUI 控制台**（Vue 3 + Vuetify 3，零外部 CDN）：
  - **监控总览**：FTC/FRC 规则卡片 + GitHub Releases/RSS/JSON Feed/网页卡片，支持非规则源历史时间线检索、单条 AI 摘要与多选/区间演进对比；
  - **订阅管理**：一站新增（内置快捷预设）、启停、开关摘要、预览飞书卡片与立即检查；
  - **投递状态与历史**：熔断/退避监控复位与近期投递记录；
  - **本地存储**：SQLite 与 `rule_versions` 空间占用盘点，带二次确认的安全分级清理（清 AI 缓存、按天/按源裁剪、清孤儿源、静默重置单源基线、删旧赛季、SQLite `VACUUM`）。

## 安装方式

1. 在 AstrBot WebUI **插件市场** 中搜索 `astrbot_plugin_update_watcher`（或通过仓库链接 `https://github.com/Leiiii2333/astrbot_plugin_update_watcher` 安装）。
2. AstrBot 会自动安装 `requirements.txt` 中的依赖（`httpx`、`aiosqlite`、`feedparser`、`beautifulsoup4`、`pypdf`）。
3. 重启或重载插件后，在 WebUI 插件配置页按需调整参数，或在侧边栏打开 **更新监控控制台**。

## 常用指令

| 指令 | 权限 | 说明 |
|---|---|---|
| `/watch_add <类型> [url] [名称] [--selector=CSS] [--include=词1,词2] [--exclude=词3] [--interval=60]` | 管理员 | 添加订阅（类型：`ftc_rules` / `frc_rules` / `rss` / `github_releases` / `json_feed` / `webpage`） |
| `/watch_del <编号\|名称\|source_key>` | 管理员 | 删除当前会话订阅 |
| `/watch_list` | 所有成员 | 查看当前会话订阅、过滤条件与熔断状态 |
| `/watch_status [detail]`（别名 `/watch_doctor`） | 所有成员 | 查看插件健康度、规则基线/归档计数、投递通道与免打扰状态 |
| `/watch_test [ftc\|frc\|card\|编号\|名称] [--no-ai]`（别名 `/watch_ping`） | 管理员 | 无副作用测试推送，验证渲染、AI 摘要与权限，不污染基线 |
| `/watch_probe <ftc\|frc\|编号\|名称\|URL\|owner/repo>` | 管理员 | 只读探测官方规则源格式选择、关键词命中率或任意新源连通性 |
| `/watch_history [ftc\|frc] [规则编号\|TU期次]` | 所有成员 | 查询规则演变时间线、某条规则历次变动或单期 TU |
| `/watch_backfill [ftc\|frc\|all] [--ai]` | 管理员 | 幂等回溯并归档往期全部官方 Team Update PDF |
| `/watch_check [source_key]` | 管理员 | 立即强制检查当前会话订阅 |
| `/watch_summary <on\|off>` | 管理员 | 开关当前会话的 LLM 中文摘要 |
| `/watch_reset [all]` | 管理员 | 重置投递熔断与退避状态 |

- **内置 LLM 工具**：`check_update_feeds`（主动触发检查）、`query_rule_history`（单期/跨期/旧赛季规则演变查询）、`query_feed_history`（非规则源历史与缓存 AI 摘要检索）。

## 主要配置项

| 配置键 | 默认值 | 说明 |
|---|---|---|
| `ftc_rules_enabled` / `frc_rules_enabled` | `true` | 是否启用 FTC / FRC 官方规则追踪 |
| `enabled` | `true` | 是否启用后台自动轮询 |
| `poll_interval_minutes` | `30` | 全局默认轮询间隔（分钟，5–1440） |
| `seed_on_first_run` | `true` | 首次抓取静默建基线，避免历史旧条目刷屏 |
| `enable_llm_summary` | `true` | 全局启用 LLM 中文摘要 |
| `summary_model_mode` | `auto` | `auto` 优先跟随当前会话/核心默认模型；`fixed` 使用固定 `summary_provider_id` |
| `summary_provider_id` | `""` | 可选的固定/回退 Chat Provider ID，留空则跟随核心默认模型 |
| `quiet_hours_enabled` | `false` | 是否启用东八区免打扰时段与 Digest 补发 |
| `proxy` | `""` | 可选专用 HTTP 代理，留空自动继承 AstrBot 全局 `http_proxy` |

## 本地开发与验证

```powershell
# 运行完整静态门禁（ruff + basedpyright + lint_guardrails）与离线单元测试
.\scripts\check.ps1
```

前端源码位于 `web_src/`（Vue 3 + Vuetify 3），构建产物预置在 `views/console/`，运行时无需 Node.js。

## License

[CC BY-NC 4.0](LICENSE)（Creative Commons Attribution-NonCommercial 4.0 International）
