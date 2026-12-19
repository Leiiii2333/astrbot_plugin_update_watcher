# FTC/FRC 规则更新与 RSS 推送（astrbot_plugin_update_watcher）

面向 AstrBot v4.30+ 的跨平台（Linux / Windows）更新推送插件。主功能是自动跟踪 **FTC Competition Manual** 与 **FRC Game Manual** 的版本变化，下载新版并与本地保存的上一版做条款级对比；只有存在可对比的规则差异时，才交给 AI 生成中文摘要并推送给手动选择的目标。RSS/Atom 与网页监控作为附属订阅功能保留。

## 规则版本更新（主功能）

### 设置开关

在 AstrBot 插件设置中独立开关：

- `ftc_rules_enabled`：启用 FTC Competition Manual（官方入口 `ftc-resources.firstinspires.org/ftc/game`，自动发现最新 PDF）。
- `frc_rules_enabled`：启用 FRC Game Manual（官方赛季材料页自动发现最新 PDF）。
- `summary_model_mode`：`auto`（默认）跟随当前对话 / AstrBot 核心默认模型；`fixed` 使用 `summary_provider_id`。
- `summary_provider_id`：固定模型或自动解析失败时的回退 Provider ID。

### 版本与对比行为

- 本地目录：`data/plugin_data/astrbot_plugin_update_watcher/rule_versions/<ftc_rules|frc_rules>/`，保存 `current`（当前版）与 `previous`（上一版）的原始文件、归一化文本与元数据；`diffs/` 保存结构化 JSON 与 Markdown 差异报告。
- **第一次启动**拉下 V3：完全静默，只保存本地基线，不发送任何消息、不生成对比通知。
- 下次更新为 V4：读取本地 V3，下载 V4 并对比；如果旧版文件缺失/无法对比，只静默更新基线，同样**不发送任何无对比消息**。
- V3→V4 有可对比差异且已手动选择推送目标：AI 生成中文摘要 → 推送规则更新通知；无文本差异时静默推进版本。
- 目标列表默认为空，插件不会自动订阅任何群/私聊，也不会自动发送；请在控制台「订阅管理」手动添加目标（类型选 `FTC 规则版本更新` / `FRC 规则版本更新`）。
- 投递失败/目标进熔断时保留 `pending` 新版本与旧 `current`，下一轮继续重试；所有目标投递成功后才切换 `current/previous`。
- 下载与解析使用官方页面自动发现的 PDF URL，带 SSRF 校验、响应大小上限（手册 12 MB）与超时；Gzip/Brotli 响应只解压一次。

### 差异方案

- 归一化：NFKC、去 `Version:` 头、页脚 `N of M`、目录点线行，合并 PDF 连字符断行与多余空白，避免版式/页码变化造成假差异。
- 条款级切分：按章节编号（如 `10.5`、`10.5.4`）与规则编号（如 `R101`、`G101`、`T201`）分组，对比后输出 `added / removed / modified` 逐条旧→新内容；无法识别条款时退化为段落级 diff。
- 参考近年 GM 的格式特征：FTC/FRC 手册首页都有 `Version: TUxx` 标识；PDF 含目录点线、页眉页脚、换行重排，Team Update 仅展示变更内容。diff 以正文条款为准，不把页面样式变化当规则变化。
- 差异报告同时落盘在 `rule_versions/<source>/diffs/<旧版本>_to_<新版本>.json/.md`，可在控制台点「最近差异」查看；LLM 只接收截断后的差异摘要，不灌整本手册。

### 模型选择

- `summary_model_mode=auto`：手动触发/工具/目标会话优先通过 AstrBot 核心解析该 UMO 当前使用的 chat provider（`context.get_current_chat_provider_id(umo)` → `get_using_provider_async(umo)`），后台轮询沿用它；失败回退 `summary_provider_id`。
- `fixed`：直接使用 `summary_provider_id`。
- AI 返回空或调用失败时记录 WARN，并使用本地确定性差异摘要继续投递，不丢通知。

### 推送内容

- 飞书：Card JSON 2.0（FTC 绿色 / FRC 橙色抬头、`旧 → 新` 副标题、新增/修改/删除计数标签、AI 中文摘要、新版规则原文按钮）。
- 非飞书或卡片发送失败：纯文本回退；沿用 Digest 卡片、投递熔断/退避、SQLite 去重与历史记录。

## 附属功能：RSS / Atom 与网页变更

- RSS/Atom（`source_type=rss`）：基于 `httpx` + `feedparser`，已实现追踪参数清洗（`utm_*`/`spm`/`fbclid` 等）、按发布时间倒序、UTC+8 格式化、链接去重、英文源「中文要点 + 关键条款对照」摘要模板。
- 网页变更（`source_type=webpage`）：BeautifulSoup + CSS 选择器（保存前校验）、ETag/Last-Modified 条件请求、内容哈希去重、流式 8 MB 上限。
- 旧版 `ftc_gm`（FTC 规则手册 + Team Updates 汇总）与网页监控作为兼容能力保留；新部署建议直接使用 `ftc_rules` / `frc_rules` + RSS。

## 常用命令（管理员）

- `/watch_add <ftc_rules|frc_rules|rss|webpage|ftc_gm> [url] [名称] [--selector=CSS]`（别名 `/sub_update`）
- `/watch_del <编号|名称|source_key>`（别名 `/unsub_update`）
- `/watch_list`：查看当前会话订阅、摘要开关与熔断状态。
- `/watch_check [source_key]`：立即检查/推送当前会话订阅（规则源会按源状态机处理）。
- `/watch_summary <on|off>`：开关当前会话普通订阅的 LLM 摘要（规则版本更新默认始终按 `enable_llm_summary` + 模型策略处理）。
- `/watch_reset [all]`：重置投递熔断/退避。
- LLM 工具 `check_update_feeds`：按需查询 FTC/Team Updates 或当前会话已订阅源。

## 可视化管理台（Vuetify 3 原生插件页面）

- `metadata.yaml` 的 `views` 挂载 `views/console/`，在 AstrBot Dashboard 插件入口打开「更新监控控制台」。
- **规则更新**页签：查看 FTC/FRC 当前版、上一版、待投递版本、上次检查/错误，以及最近一次差异报告（Markdown）。
- **订阅管理**：手动新增/编辑/删除 FTC/FRC 规则订阅、RSS、网页订阅；启停、摘要开关；预览卡片、立即检查、复位熔断。
- **投递状态与历史**：熔断/退避卡片、全部复位、最近 50 条投递历史。
- 控制台接口复用 Dashboard 登录鉴权，只返回脱敏 UMO；`web_src/` 使用 Vue 3 + Vuetify 3.7.11 + 本地 MDI 字体，已预构建至 `views/console/`（零 CDN、手机端零 Node）。重新构建：`cd web_src && pnpm install && pnpm build`。

## 依赖

```text
httpx>=0.27
aiosqlite>=0.20
feedparser>=6.0
beautifulsoup4>=4.12
pypdf>=4.0
```

## 测试

```powershell
python tests\test_update_watcher.py
```

覆盖：规则首次基线静默、无可对比版本静默、无目标静默、V3→V4 对比与 AI 当前模型/回退模型、投递失败保留旧基线并重试、空差异静默推进、FTC/FRC 开关、追踪参数/时区/选择器、流式响应与 gzip 回归等。

## 版本记录

- **v2.0.0**：FTC/FRC 规则版本更新与本地条款级对比；首次基线与无可对比版本静默；默认无推送目标；AI 跟随核心模型并可回退固定 provider；FTC/FRC 独立开关；修复流式响应重复解压；控制台新增规则状态/最近差异；RSS/网页保留为附属功能。
- **v1.1.0**：源状态机修复、快照/顺延、飞书 Card 2.0 / Digest、Vuetify 控制台、RSS 清洗与英文摘要模板等。
