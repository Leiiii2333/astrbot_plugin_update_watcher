# astrbot_plugin_update_watcher

面向 AstrBot v4.30+ 的跨平台（Linux / Windows）异步更新监控与摘要插件。

## 功能特性

- **FTC 官方规则手册预设 (`ftc_gm`)**：实时解析 `https://ftc-resources.firstinspires.org/ftc/game` 的 `Competition Manual` 与 `Team Updates`（含版本号、修订日期与直链）。发现**新** Team Update 时可按需提取 PDF 正文（<= 8 MB，最多 10 页，兼容 `application/octet-stream` 并按 `%PDF-` 魔数校验）交由 LLM 总结真实规则改动。
- **通用 RSS / Atom (`rss`)**：基于 `httpx` + `feedparser`，支持 RSS 2.0 与 Atom 1.0；自动清洗 URL 追踪参数（utm/spm/fbclid 等）、按发布时间倒序、格式化为东八区时间，重复链接去重；英文源使用「中文要点 + 关键条款对照」摘要模板。
- **通用网页变更监控 (`webpage`)**：基于 `httpx` + `BeautifulSoup`，支持可选 CSS 选择器（保存前校验）、`ETag` / `Last-Modified` 条件请求及内容哈希去重；HTML/RSS 响应流式读取并限制 8 MB。
- **首次运行不刷屏 (`seed_on_first_run`)**：新订阅第一次抓取时静默记录历史基线（如 TU00–TU14），仅在后续产生新条目时推送。
- **SQLite 持久化与熔断保护 (`watcher.db`)**：
  - 按 `(source_key, item_id)` 去重并按 `seen_retention_days`（默认 90 天）自动清理；
  - 按 `(sub_id, item_id)` 记录投递进度，多群订阅同一源不会互相吞掉更新；
  - 单目标连续投递失败指数退避（5m → 10m → … 上限 6h），达到 5 次自动熔断并向管理员发送一次告警。
- **飞书 Card 2.0 推送**：色标抬头、FTC `TU NN` 徽章、Markdown 摘要（中文要点/关键条款对照）、原文按钮与可选封面图（自动从 RSS 媒体/摘要 `<img>` 提取并上传）；非飞书会话或卡片发送失败时回退为清晰的纯文本。
- **Digest 聚合与顺延**：单次同一订阅多条更新合并为一张 Digest 卡（每条带原文按钮），超出 `max_items_per_poll_per_sub` 的条目不标记已送达，明示「另有 N 条」并在下一轮继续推送，不静默丢弃。
- **不误吞更新的源状态机**：抓取函数保持纯读（不改 ETag/Last-Modified/content hash）；`poll_once` 只在基线/投递全部成功后推进源状态；即使源返回 304 或内容哈希未变，也通过持久化快照继续投递未送达条目，并在无快照时强制全量补抓。LLM 的 `check_update_feeds` 不再影响后台轮询基线。
- **LLM 中文摘要与降级**：调用 `context.llm_generate(chat_provider_id=...)` 输出 3–5 条中文核心变动要点 + 原文链接；英文源输出「中文要点 + 关键条款对照」；关闭、返回空或调用失败时记录 WARN 并降级为标题 + 版本/日期 + 链接。阻塞解析（feedparser/BeautifulSoup/pypdf）全部移入 `asyncio.to_thread`。
- **代理继承**：优先使用插件配置 `proxy`，留空时自动回退到 AstrBot `cmd_config.json` 的 `http_proxy`。

## 群内指令

- `/watch_add <ftc_gm|rss|webpage> [url] [名称] [--selector=CSS]`（别名 `/sub_update`）：为当前会话添加订阅。
- `/watch_del <编号|名称|source_key>`（管理员，别名 `/unsub_update`）：删除当前会话的订阅。
- `/watch_list`：查看当前会话的订阅列表、摘要开关与熔断状态。
- `/watch_check [source_key]`（管理员）：立即检查当前会话的订阅更新（首次添加未建基线时也会提示最新条目而不刷屏）。
- `/watch_summary <on|off>`（管理员）：开关当前会话的 LLM 中文摘要。
- `/watch_reset [all]`（管理员）：重置当前会话或全部目标的投递熔断与退避状态。

## LLM 工具

- `check_update_feeds`：支持对话中按需查询 FTC 规则手册或当前会话已订阅源的最新条目。

## 数据目录

`data/plugin_data/astrbot_plugin_update_watcher/watcher.db`

## 可视化管理台（Vuetify 3 原生插件页面）

`metadata.yaml` 的 `views` 声明挂载 `views/console/`，在 AstrBot Dashboard 插件入口打开「更新监控控制台」。

- **订阅管理**：可视化新增/编辑/删除 RSS、网页与 FTC 订阅，启停与控制 LLM 摘要；新订阅需填写目标 UMO（如 `aiocqhttp:GroupMessage:123456`），列表只展示脱敏 UMO。
- **卡片预览与手动触发**：对任一订阅一键抓取最新条目的纯文本/卡片预览（不写源状态、不发送），也可立即触发一次检查/推送。
- **投递状态与历史**：查看各目标连续失败/退避/熔断状态，一键复位单个或全部熔断，浏览最近 50 条投递记录。
- **离线构建**：`web_src/` 使用 Vue 3 + Vuetify 3.7.11 + `@mdi/font` 本地字体，产物已预构建至 `views/console/`，手机端零 Node、零 CDN。重新构建：`cd web_src && pnpm install && pnpm build`。
- **权限与隐私**：控制台接口经 AstrBot Dashboard 登录鉴权；只返回脱敏 UMO，不返回任何凭据。

## 依赖

```
httpx>=0.27
aiosqlite>=0.20
feedparser>=6.0
beautifulsoup4>=4.12
pypdf>=4.0
```

## 变更摘要（v1.1.0）
- P0：修复源状态提前推进导致永久漏推/304 卡死；`check_update_feeds` 纯读；管理员权限补齐（`watch_del`/`watch_check`/`watch_summary`）；`css_selector` 校验；摘要/PDF 失败 WARN 日志；FTC PDF 8 MB/10 页 + octet-stream + `%PDF-` 魔数；解析移入线程与 8 MB 流式响应上限；`self.config` 保留 AstrBotConfig 引用以支持热重载。
- P1：飞书 Card 2.0 单条/Digest 卡片（色标、TU 徽章、要点摘要、原文按钮、封面图）、溢出顺延不丢弃、RSS 追踪参数清洗/东八区排序/去重/英文模板、Vuetify 3 Dashboard 控制台（订阅管理、预览、手动触发、历史、熔断复位）。
