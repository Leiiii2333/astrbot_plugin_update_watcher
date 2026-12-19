# astrbot_plugin_update_watcher

面向 AstrBot v4.30+ 的跨平台（Linux / Windows）异步更新监控与摘要插件。

## 功能特性

- **FTC 官方规则手册预设 (`ftc_gm`)**：实时解析 `https://ftc-resources.firstinspires.org/ftc/game` 的 `Competition Manual` 与 `Team Updates`（含版本号、修订日期与直链）。发现**新** Team Update 时可按需提取 PDF 正文（<= 2 MB，最多 4 页）交由 LLM 总结真实规则改动。
- **通用 RSS / Atom (`rss`)**：基于 `httpx` + `feedparser`，支持 RSS 2.0 与 Atom 1.0。
- **通用网页变更监控 (`webpage`)**：基于 `httpx` + `BeautifulSoup`，支持可选 CSS 选择器、`ETag` / `Last-Modified` 条件请求及内容哈希去重。
- **首次运行不刷屏 (`seed_on_first_run`)**：新订阅第一次抓取时静默记录历史基线（如 TU00–TU14），仅在后续产生新条目时推送。
- **SQLite 持久化与熔断保护 (`watcher.db`)**：
  - 按 `(source_key, item_id)` 去重并按 `seen_retention_days`（默认 90 天）自动清理；
  - 按 `(sub_id, item_id)` 记录投递进度，多群订阅同一源不会互相吞掉更新；
  - 单目标连续投递失败指数退避（5m → 10m → … 上限 6h），达到 5 次自动熔断并向管理员发送一次告警。
- **LLM 中文摘要与降级**：调用 `context.llm_generate(chat_provider_id=...)` 输出 3–5 条中文核心变动要点 + 原文链接；关闭或调用失败时自动降级为标题 + 版本/日期 + 链接。
- **代理继承**：优先使用插件配置 `proxy`，留空时自动回退到 AstrBot `cmd_config.json` 的 `http_proxy`。

## 群内指令

- `/watch_add <ftc_gm|rss|webpage> [url] [名称] [--selector=CSS]`（别名 `/sub_update`）：为当前会话添加订阅。
- `/watch_del <编号|名称|source_key>`（别名 `/unsub_update`）：删除当前会话的订阅。
- `/watch_list`：查看当前会话的订阅列表、摘要开关与熔断状态。
- `/watch_check [source_key]`：立即检查当前会话的订阅更新（首次添加未建基线时也会提示最新条目而不刷屏）。
- `/watch_summary <on|off>`：开关当前会话的 LLM 中文摘要。
- `/watch_reset [all]`（管理员）：重置当前会话或全部目标的投递熔断与退避状态。

## LLM 工具

- `check_update_feeds`：支持对话中按需查询 FTC 规则手册或当前会话已订阅源的最新条目。

## 数据目录

`data/plugin_data/astrbot_plugin_update_watcher/watcher.db`

## 依赖

```
httpx>=0.27
aiosqlite>=0.20
feedparser>=6.0
beautifulsoup4>=4.12
pypdf>=4.0
```
