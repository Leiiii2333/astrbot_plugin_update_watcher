# FTC/FRC HTML 规则更新追踪与多源 RSS 推送 v3.0.0

Status: ready-for-agent

## Problem Statement

机器人队伍（社员与队员）希望及时掌握 FTC Competition Manual 与 FRC Game Manual 每一次 Team Update（TU）带来的规则变化，并理解规则从赛季初到现在是如何一步步演变的；同时，同一个群还希望稳定订阅官方论坛 RSS、开源项目发布与网页变更等在线服务，而不被无关条目或夜间消息刷屏。

现有 `astrbot_plugin_update_watcher` v2.0.0 存在以下痛点与缺口：

- FTC 与 FRC 规则主链路仍抓取大体积 PDF（实测 FTC 约 6.72 MB、FRC 约 5.06 MB），经 `pypdf` 抽取的文本混入页脚、目录点线与断行连字符，表格结构丢失，既不利于条款级对比，也不利于 AI 生成高质量中文摘要。
- FTC 官方已有直接公开的 HTML 版规则手册（实测约 1.27 MB，缩减约 81%）；FRC 在 Azure Blob 同样存在 HTML 版（实测约 1.21 MB），但未挂在官网材料页上，且其 `Last-Modified`（2026-04-22）比官方 PDF `TU22`（2026-05-07）旧了 15 天；同时两份 Word 导出的 HTML 均使用非 UTF-8 编码（FTC 为 `windows-1252`、FRC 为 `macintosh`）且正文丢失了页眉 `Version:` 横幅，直接按 UTF-8 解析会乱码且识别不到版本号。
- 历史版本只保留 `current` 与 `previous` 两版，群聊与控制台都无法浏览完整的 TU 演变时间线，也无法按规则编号（如 `G101`、`R101`）回溯历次修改；赛季中途首次接入插件时更无法一次性补齐往期全部 Team Update 的记录与分析；卡片缺少直达当期官方 Team Update PDF 的对照按钮，摘要格式也未针对普通社员和队员做影响分类与英文原文对照。
- 除 `rss` 与 `webpage` 外，缺少对 `github_releases` 与 `json_feed` 等常见在线服务的原生支持及快捷预设；订阅也缺少关键词白名单/黑名单、独立轮询间隔与免打扰时段暂存补发。
- 已淘汰的旧版 `ftc_gm` 路径仍残留代码与新建选项，增加维护负担与使用混淆。

## Solution

将 `astrbot_plugin_update_watcher` 升级为 **v3.0.0**，在不新增任何运行时或构建依赖的前提下：

1. 将规则抓取主链路切换为 **FTC 官方 HTML 优先、FRC HTML 探测并保留 PDF 自动回退**，按 `<meta charset>` 与 HTTP 响应头准确解码，用现有 `beautifulsoup4` 将 Word 导出 HTML 转为结构化 Markdown（保留 `#`–`####` 标题层级与 Markdown 表格，清理冗余样式与目录锚点），并从重定向 URL 文件名与官方索引页提取 `TUxx` 版本号与当期官方 Team Update PDF 直链。
2. 在版本元数据中记录 `source_format`（`html` / `pdf`），格式变化时一律静默重建基线，避免跨格式硬比产生假差异。
3. 长期保留所有历史版本的轻量 Markdown 文本与差异报告（完整原始文件仅留 `current` / `previous` 两份），提供 **TU 演变时间线**与**按规则编号回溯历史**，同时覆盖群内只读命令 `/watch_history`、精简 LLM 查询工具与控制台页面；并新增默认关闭、手动触发的**历史 TU 回溯选项**（控制台一键按钮 + 管理员命令 `/watch_backfill [ftc|frc] [--ai]`），在赛季中途接入时可一次性抓回往期全部 TU PDF 归档进时间线与规则索引（默认静默不刷群，AI 摘要按需或显式 `--ai` 批量生成）。
4. 升级飞书 Card 2.0 规则更新卡片为「队员友好摘要」：一句话重点 + 按影响分类（赛场 / 结构 / 裁判 / 赛事等）的中文要点（保留规则编号）+ 最多 3 条关键英文原文对照 + 双按钮（新版手册 HTML + 当期官方 Team Update PDF），并保持纯文本与确定性本地摘要回退。
5. 新增轻量原生 `github_releases` 与 `json_feed` 适配器及控制台快捷订阅预设（如 FTC 官方论坛 Discourse `latest.rss`），补齐每订阅关键词白名单/黑名单、独立轮询间隔与全局免打扰时段（静默期暂存、结束后 Digest 汇总补发，规则更新可配置是否跳过静默）。
6. 彻底移除旧版 `ftc_gm` 代码路径与 `extract_ftc_pdf_text` 专属逻辑，保留现有数据库文件不动（残留 `ftc_gm` 行仅在轮询时安全跳过并告警）。

## User Stories

1. As a 队员/社员, I want FTC 规则手册从官方 HTML 版（`cm-html`）抓取并转换为结构化 Markdown, so that 下载体积大幅缩小、表格与标题层级完整保留且 AI 摘要更准确。
2. As a 队员/社员, I want FTC HTML 手册按真实编码（如 `windows-1252`）解码, so that `®` 等符号和文本不会出现乱码。
3. As a 队员/社员, I want 插件从重定向后的 HTML 文件名和官方索引页提取 `TUxx` 版本号, so that 即使 Word 导出 HTML 丢失了页眉 `Version:` 横幅也能准确识别版本升级。
4. As a 机器人队长/维护者, I want FRC 规则手册优先探测同级 `HTML/<年份>GameManual.htm`, so that 当官方 HTML 保持同步时自动享受更轻量、更干净的 Markdown 对比体验。
5. As a 机器人队长/维护者, I want FRC 在 HTML 不存在、解析失败或 `Last-Modified` 早于官方 PDF 时自动回退到 PDF, so that 队伍不会漏掉最新发布的 FRC Team Update。
6. As a 机器人队长/维护者, I want FRC HTML 手册按 `<meta charset>`（如 `macintosh`）正确解码, so that 非 UTF-8 编码的官方 HTML 也能干净解析。
7. As a 机器人队长/维护者, I want 当新旧版本 `source_format` 不一致（例如旧 PDF 基线切到新 HTML 基线，或 FRC 在 HTML 与 PDF 间回退切换）时插件静默重建基线, so that 群里不会收到由格式变化造成的假规则差异刷屏。
8. As a 机器人队长/维护者, I want 第一次建立基线或旧版文件缺失无法对比时插件完全静默, so that 首次上线不会刷屏推送无关通知。
9. As a 机器人队长/维护者, I want 仅保留 `current` 与 `previous` 两份完整原始 HTML/PDF 文件, so that 长期运行在手机端也不会占满磁盘空间。
10. As a 社员/队员, I want 插件长期保留每个已抓取版本的轻量 Markdown 文本与全部结构化差异报告, so that 可以完整查阅整个赛季的 TU 演变历程。
11. As a 社员/队员, I want 在群内输入 `/watch_history ftc` 或 `/watch_history frc` 查看历次 TU 版本时间线与新增/修改/删除统计, so that 无需打开网页就能了解规则变化历程。
12. As a 社员/队员, I want 在群内输入 `/watch_history ftc G101`（或任意规则编号）查看该规则在各版 TU 中的改动记录, so that 比赛检录或讨论战术时能快速确认条款演变。
13. As a 社员/队员, I want 在群聊里直接用自然语言向机器人询问某条规则是否改过或某期 TU 改了什么, so that 机器人能通过精简历史查询工具从本地 diff 如实作答而不编造。
14. As a 赛季中途才接入插件的群管理员, I want 通过控制台「回溯往期 TU」按钮或管理员命令 `/watch_backfill [ftc|frc] [--ai]` 一次性拉取此前全部官方 Team Update PDF 并解析归档至时间线与规则检索索引（FTC 读索引页 `tu-00..tu-XX`；FRC 从最新编号倒推 `01..XX`，缺失单期时回退 `Combined` PDF 兜底）, so that 无需等到后续新 TU 才能回看整个赛季的规则演变。
15. As a 群管理员, I want 历史 TU 回溯默认只做本地归档与结构化解析（不向群聊推送刷屏、也不默认批量消耗 AI 摘要额度），仅在按期点击/查询分析或显式带 `--ai` 参数时才调用 AI 生成中文摘要并缓存, so that 补齐历史数据的同时完全可控 Token 与群聊体验。
16. As a 群管理员, I want 历史 TU 回溯支持幂等跳过已归档期次，并展示进度/成功/失败汇总（不覆盖实时 `current` / `previous` 手册基线）, so that 多次触发或中途网络失败后重试都不会污染主线版本状态或重复下载。
17. As a 社员/队员, I want 飞书规则更新卡片采用「一句话重点 + 按影响分类（赛场/结构/裁判/赛事等）的中文要点（保留规则编号）+ 最多 3 条关键英文原文对照」, so that 新老队员都能快速抓重点并核对原文措辞。
18. As a 社员/队员, I want 规则更新卡片和差异报告底部同时提供「新版手册原文」和「当期官方 Team Update PDF」两个链接按钮, so that 我能一键跳转到官方权威高亮文档交叉核对。
19. As a 群管理员, I want 当 LLM 摘要调用失败或返回空内容时记录 `WARN` 日志并回退到本地确定性分类差异摘要, so that 关键规则更新永远不会因 AI 异常而丢推。
20. As a 群管理员, I want 在非飞书平台或卡片发送失败时自动降级为纯文本推送, so that 不同通道都能稳定收到更新。
21. As a 群管理员, I want 当某次规则更新投递失败或目标进入熔断时保留 `pending` 新版本与旧 `current` 并于下一轮继续重试, so that 全部手动订阅的目标成功送达后才推进基线。
22. As a 群管理员, I want 插件支持原生 `github_releases` 订阅（优先公开 API + `If-None-Match` ETag，遇限流或失败可回退 `.atom` feed）, so that 无需新增依赖或额外 Token 也能跟踪 FTC/FRC 相关开源库和工具链发版。
23. As a 群管理员, I want 插件支持原生 `json_feed`（JSON Feed 1.0/1.1）订阅, so that 可以直接订阅采用 JSON Feed 格式的社区站点或自建服务。
24. As a 群管理员, I want 在控制台新增订阅时看到常用快捷预设（包括实测可用的 FTC 官方论坛 `https://ftc-community.firstinspires.org/latest.rss`、GitHub Releases 与 JSON Feed 示例）, so that 不必手敲 URL 和参数就能快速接入。
25. As a 群管理员, I want 为每条订阅配置可选的关键词白名单（包含任一才推）和黑名单（命中任一跳过）, so that 订阅论坛全站 RSS 时也能只把真正关心的规则、检录或工具更新推进群里。
26. As a 群管理员, I want 为每条订阅设置独立的轮询间隔（留空则继承全局 `poll_interval_minutes`）, so that 高频公告和低频发版可以各按合适节奏检查而不浪费请求。
27. As a 群管理员, I want 配置可选的全局免打扰时段（如夜间 `23:00`–`07:30`）, so that 普通订阅在静默期暂存并在结束后合并为 Digest 卡片统一补发，不打扰群成员休息。
28. As a 群管理员, I want 单独控制 FTC/FRC 规则更新是否跳过免打扰时段, so that 紧急规则变动可以选择立即推送或跟随静默策略。
29. As a 机器人维护者, I want 在控制台「规则更新」页签看到 FTC/FRC 的当前格式标签（`HTML` / `PDF`）、版本、官方 TU PDF 链接、完整 TU 时间线、按期按需触发 AI 分析及按规则编号搜索历次变更的交互, so that 可视化核对规则演变与抓取状态。
30. As a 机器人维护者, I want 在控制台「订阅管理」中创建/编辑/启停 `ftc_rules`、`frc_rules`、`rss`、`webpage`、`github_releases`、`json_feed` 并配置关键词过滤与独立轮询间隔，且不再出现新建 `ftc_gm` 选项, so that 管理界面与 v3.0.0 能力严格一致。
31. As a 机器人维护者, I want 插件彻底移除旧版 `ftc_gm` 代码路径与 `extract_ftc_pdf_text` 专属配置，同时在遇到 SQLite 中残留的历史 `ftc_gm` 行时不崩溃、不擅自删库，仅安全跳过并打印告警, so that 升级过程干净可控且不影响既有本地数据库。
32. As a 机器人维护者, I want 控制台前端产物继续保持离线预构建、零外部 CDN、手机端零 Node 且兼容 `toCloneable()` / `toRaw()`, so that 在无外网或受限环境下打开 Dashboard 仍完全可用。
33. As a 机器人维护者, I want 所有 HTTP 抓取（含规则 HTML 探测、PDF 回退、TU 发现与历史回溯、`github_releases`、`.atom` 回退、`json_feed`、RSS、网页与封面图）持续经过 SSRF 校验、逐跳重定向限制、流式体积上限与 gzip/brotli 单次解压修复, so that 安全与稳定性基线不退化。
34. As a 机器人维护者, I want 所有改动仅在 `astrbot_plugin_update_watcher` 本地新分支 `feat/html-rules-v3` 开发与提交，保持 `main`、手机现网、`metadata.yaml` 无 `repo:` 更新锁及 ACL 锁定的 `tmp*` 空目录不被改动, so that 本地实验与现网运行完全隔离。

## Implementation Decisions

- **模块与职责划分（全部限定在 `astrbot_plugin_update_watcher` 内）**：
  - `rule_updates`：负责 FTC/FRC 官方入口解析、HTML/PDF 双通道发现、当期与往期 Team Update PDF 列表发现及 `Combined` PDF 兜底、字符集探测解码、Word HTML→结构化 Markdown 转换（基于现有 `beautifulsoup4`，零新增依赖）、版本提取、Markdown 兼容的条款级切块与 diff、`source_format` 一致性判定、`history/<version>.md` 与 `tu_archive/<TUxx>.json/.md` 长期归档、时间线/规则编号检索、以及队员友好分类摘要 prompt 与确定性回退。
  - `fetchers`：移除 `ftc_gm` 抓取、`parse_ftc_game_html` 与 `extract_pdf_excerpt`；新增 `github_releases`（公开 API + `If-None-Match` ETag + `.atom` 回退）与 `json_feed` 适配器；对外提供统一的抓取元信息（含 `final_url`、`content_type`、`last_modified`、`etag`、`status_code`）与规则 HTML/PDF 探测能力；保留 SSRF、逐跳重定向（最多 5 跳）、流式体积上限、代理继承与单次解压修复。
  - `store`：移除 `ftc_gm` 归一化特例，识别 `ftc_rules` / `frc_rules` / `rss` / `webpage` / `github_releases` / `json_feed`；以向后兼容方式迁移现有 SQLite 表，为 `subscriptions` 增加 `include_keywords`、`exclude_keywords`、`poll_interval_minutes` 可空列，并新增免打扰待补发队列表；保留 `source_snapshots`、`seen_items`、`sub_delivered` 与投递熔断/退避。
  - `cards` / `summarizer`：规则更新 Card 2.0 升级为队员友好模板并支持双按钮（新版手册 HTML + 当期官方 Team Update PDF）；适配 `github_releases` 与 `json_feed` 的色标、徽章、卡片预览与纯文本回退。
  - `main`：移除 `ftc_gm` 全部分支，轮询时对 SQLite 残留 `ftc_gm` 行记录 `WARN` 并跳过；接入新规则抓取与 `source_format` 静默切基线逻辑、每订阅关键词过滤与独立轮询间隔判定、免打扰时段暂存与结束后 Digest 补发逻辑；新增只读斜杠命令 `/watch_history`、管理员回溯命令 `/watch_backfill [ftc|frc] [--ai]`（受 `PermissionType.ADMIN` 保护）与精简 LLM 查询工具（控制工具描述长度，避免日常对话 Token 膨胀）；扩展控制台 API（快捷预设、TU 时间线、规则编号搜索、触发历史 TU 回溯与单期按需 AI 分析、订阅过滤与间隔字段、格式标签与 TU PDF 链接）。
  - `_conf_schema` / `metadata` / `README`：移除 `extract_ftc_pdf_text`，新增 `quiet_hours_enabled`、`quiet_hours_start`、`quiet_hours_end`、`quiet_hours_bypass_rules`；更新 `preconfigured_subscriptions` 支持的类型说明；`metadata` 版本升为 `3.0.0` 并保持不含 `repo:`。
  - `web_src` → `views/console`：基于现有 Vue 3 + Vuetify 3.7.11 离线构建（零新增依赖、零 CDN），「规则更新」页签增加 `HTML`/`PDF` 格式标记、官方 TU PDF 按钮、「回溯往期 TU」一键按钮、单期按需 AI 分析入口、TU 时间线与规则编号搜索；「订阅管理」增加 `github_releases`/`json_feed`、快捷预设、关键词白名单/黑名单、独立轮询间隔，移除新建 `ftc_gm` 选项。

- **规则抓取与回退状态机**：
  - FTC：访问官方索引页提取 `cm-html` 链接、索引页版本提示与当期 `tu-XX` PDF 直链 → 抓取 HTML（跟随重定向，保留最终 URL 用于解析 `TUxx` 版本号）。
  - FRC：访问官方赛季材料页提取最新 PDF 链接、版本提示与当期 `TeamUpdateXX.pdf` 直链 → 由 PDF URL 推导同级 `HTML/<年份>GameManual.htm` → 先 `HEAD`/探测对比 `Last-Modified`（若 HTML 不存在、状态非 200、解析异常，或 HTML `Last-Modified` 早于 PDF `Last-Modified`）则自动回退抓 PDF；否则抓 HTML。
  - 编码优先级：HTTP `Content-Type` 中的 `charset` → HTML 头部 `<meta charset>` / `http-equiv=Content-Type` → `utf-8`（错误替换）。
  - 版本识别优先级：HTML 正文 `Version:` 横幅 → 重定向最终 URL 文件名中的 `TU\d+` → 官方索引页版本提示 → 内容哈希短指纹 `H-<8位>`。
  - 基线切换：元数据持久化 `source_format`（`html` / `pdf`）与 `tu_pdf_url`；若旧基线 `source_format` 与本次抓取格式不同（含旧 v2.0.0 缺少 `source_format` 视为 `pdf`），仅静默写入新基线与对应 `history/<version>.md`，不产生 diff、不调 AI、不发送通知。

- **目录结构与历史 TU 回溯契约**：
  - 在 `rule_versions/<source_key>/` 下保留 `current`/`previous`/`pending`（仅最近版本完整原始文件与元数据）与 `diffs/`，新增长期保留的 `history/<version>.md`（主线手册轻量 Markdown）及 `tu_archive/<TUxx>.json/.md`（往期 TU PDF 归档、提取的规则编号列表、原文 PDF URL 及可选缓存的 AI 中文摘要）。
  - 往期 TU 发现：FTC 从索引页提取全部 `/tu-\d+` 与 `/tu-combined`；FRC 从赛季材料页提取最新 `TeamUpdateXX.pdf` 与 `Combined` PDF，并按同一命名模板探测 `01..XX` 单期 PDF（单期缺失或 404 时用 `Combined` PDF 按期号段落切分兜底）。
  - 回溯行为：仅由控制台按钮或管理员 `/watch_backfill` 手动触发（幂等跳过已存在期次、默认不发群消息、不覆盖 `current`/`previous` 主线基线、默认不批量调用 AI；显式带 `--ai` 或在时间线中单期点击「AI 分析」时才生成并缓存中文摘要）。`tu_archive` 记录与 `diffs/` 共同并入 `/watch_history`、LLM 工具与控制台时间线/规则编号搜索。

- **存储 Schema 增量（兼容旧库自动 `ALTER TABLE`）**：
  - `subscriptions` 新增：`include_keywords`（TEXT，JSON 数组或换行/逗号归一）、`exclude_keywords`（TEXT）、`poll_interval_minutes`（INTEGER NULL，空表示继承全局）。
  - 新增 `quiet_queue` 表：`id`、`sub_id`（外键 `ON DELETE CASCADE`）、`source_key`、`item_id`、`payload_json`、`queued_at`，并建 `(sub_id, item_id)` 唯一约束防重复入队；静默期结束后的首次轮询按订阅聚合为 Digest 卡片发出，全部成功投递后再删除队列项。

- **HTML → Markdown 转换细节**：
  - 移除 `script`、`style`、`noscript` 与 Word 冗余注释/样式/空锚点；将 `h1`–`h4` 转为 `#`–`####` 标题；将 `table` 转为简洁 Markdown 表格（对齐列数、合并单元格内换行）；保留规则编号段落边界。

- **过滤、间隔与免打扰交互**：
  - 独立轮询间隔：对每个订阅比较 `now - last_checked_at` 与 `sub.poll_interval_minutes`（为空则用全局间隔）；手动 `/watch_check` 与控制台触发忽略间隔限制。
  - 关键词过滤：针对新条目（`title` + `excerpt` + `version`，大小写不敏感子串匹配）判定；命中白名单（若非空）且未命中黑名单才进入投递/入队；被过滤条目正常标记已见，避免每轮重复计算。
  - 免打扰时段：支持跨午夜窗口（如 `23:00`–`07:30`，按东八区 `UTC+8` 判断）。规则更新受 `quiet_hours_bypass_rules` 控制（默认开启跳过静默或按设置开关）；普通订阅在静默期内写入 `quiet_queue` 并推进源状态，不立即发消息；窗口结束后按订阅合并补发。

- **`github_releases` 与 `json_feed` 适配器契约**：
  - `github_releases`：接受 `https://github.com/<owner>/<repo>`、`.../releases` 或 `owner/repo` 简写，标准化为仓库键；默认请求 `https://api.github.com/repos/<owner>/<repo>/releases?per_page=10` 并携带 `If-None-Match`；遇 `403`/`429`/网络错误或非 JSON 响应时自动回退抓取 `https://github.com/<owner>/<repo>/releases.atom` 并复用 RSS/Atom 解析器。
  - `json_feed`：解析 JSON Feed 1.0/1.1（`items[]` 的 `id`、`url`/`external_url`、`title`、`content_text`/`content_html`/`summary`、`date_published`/`date_modified`、`image`/`banner_image`），同样执行追踪参数清洗、UTC+8 时间格式化、倒序排列与去重。

- **成员友好规则摘要契约**：
  - LLM 系统提示要求输出三段结构：`一句话重点`、`分类变更要点`（按赛场/结构/裁判/赛事等分组，保留规则编号）、`关键英文原文对照`（最多 3 条 `英文原文短句 → 中文释义`）。
  - 确定性回退摘要按相同逻辑归类展示计数与前若干条变更，并附 `TU PDF` 与新版手册链接。

## Testing Decisions

- **什么算好测试**：只验证对外可见行为与契约（返回状态、落盘基线/历史/diff、发送给 `Context` 的卡片结构与纯文本、API JSON 响应、告警日志），不断言内部私有辅助实现细节。
- **主接缝（最高层）**：沿用现有 `tests/test_update_watcher.py` 模式，以 stub `astrbot` + 伪造 `Context` + 注入 `httpx.MockTransport` 的 `UpdateFetcher` + 临时目录与临时 SQLite DB 驱动 `UpdateWatcherPlugin` 的对外入口（`poll_once`、`/watch_*` 命令含 `/watch_history`、LLM 工具、控制台 `api_*`）：
  - FTC HTML 抓取（`windows-1252`、重定向 URL 版本提取、TU PDF 双按钮链接）与基线静默；
  - FRC HTML 探测、新鲜度对比与 404/解析异常/旧 `Last-Modified` 自动回退 PDF（含 `macintosh` 编码）；
  - `source_format` 变化（含旧 v2.0.0 PDF 基线 → HTML）静默重建基线且零假 diff；
  - `history/*.md` 长期保留（超过 2 个版本仍可查）、`/watch_history` 时间线与按规则编号查询、LLM 工具查询；
  - 历史 TU 回溯（`/watch_backfill` 幂等、默认不刷群、默认不调 AI、`--ai` 与单期分析缓存、FTC 多期链接与 FRC `01..XX` 探测 + `Combined` PDF 兜底、不覆盖 `current`/`previous` 主线基线、`ADMIN` 门禁）；
  - 队员友好摘要与双按钮 Card 2.0 结构、LLM 空/异常 `WARN` 回退确定性摘要、非飞书纯文本回退、失败保留 `pending` 重试；
  - `github_releases`（API 200 / ETag 304 / 403 回退 `.atom`）与 `json_feed`（解析/清洗/UTC+8/去重）；
  - 每订阅关键词白名单/黑名单、独立轮询间隔、跨午夜免打扰暂存与 Digest 补发、`quiet_hours_bypass_rules`；
  - `ftc_gm` 移除后新建被拒、SQLite 残留 `ftc_gm` 行被安全跳过并记录告警而不崩。
- **辅助纯函数接缝**：仅补测主接缝不便穷举的边界用例（`rule_updates` 字符集探测与 Word HTML 表格→Markdown、`fetchers` URL 追踪参数清洗/SSRF/逐跳重定向/流式体积上限/gzip 单次解压）。
- **本地实盘与浏览器走查（非单测）**：
  - 在临时目录实抓真实官方源干跑：FTC `cm-html`（`TU15.htm`）、FRC `2026GameManual.htm` vs PDF `TU22` 探测回退、`https://ftc-community.firstinspires.org/latest.rss`；
  - 基于真实 `TU15.htm` 构造微改版 HTML fixture（修改条款与表格行）完整演练 `diff → 分类摘要（mock/确定性）→ 飞书 Card 2.0 JSON + 双按钮`；
  - 离线重建 `views/console/`（检查零外部 CDN 与语法），并在隔离 IM、使用隔离 DB 副本的本地 AstrBot WebUI 中用浏览器走查规则更新页（格式标签、时间线、规则搜索、差异弹窗）、订阅 CRUD、快捷预设、过滤/间隔表单、卡片预览与熔断复位。
- **既有测试风格参考**：与现有 `tests/test_update_watcher.py` 保持一致（`unittest` + `asyncio`，零真实网络与零真实 LLM，临时目录严格隔离在 `%TEMP%` 或 `tests/_runtime_tmp_*` 并自清理）。

## Out of Scope

- 不修改或部署手机现网（`QV720D4U54`），不覆盖手机 `watcher.db`，不执行 `git push` 或合并 `main`。
- 不修改工作区现有本地 `astrbot-dev/app/data/plugin_data/astrbot_plugin_update_watcher/watcher.db` 中的 2 条历史 `ftc_gm` 记录。
- 日常增量轮询仍以 HTML 手册对比为主，不自动抓取独立 Team Update PDF 正文与 HTML diff 交叉合并（仅附带其官方直链；往期 TU PDF 仅在管理员显式触发回溯时按需拉取归档）。
- 不接入需要登录态的 `game-qa.firstinspires.org`（尤其 Entra OAuth 拦截的 FRC Q&A）、不新增 B站/YouTube/RSSHub 专属协议适配器或 JS 渲染网页兜底（`web_browser`）。
- 不在 `requirements.txt` 或 `web_src/package.json` 中新增任何第三方依赖包；不向 `metadata.yaml` 恢复 `repo:` 字段。
- 不触碰插件根目录历史遗留的 ACL 锁定空 `tmp*` 目录，不使用 `git add .`。
- 不调用真实飞书群发送消息，也不在本地验证中调用付费真实 LLM（仅 mock 与确定性回退）。

## Further Notes

- 分支与版本：基于 `main`（`2104d94`）切出本地新分支 `feat/html-rules-v3`，版本升为 `3.0.0`；先前 `/setup-matt-pocock-skills` 写入的 `AGENTS.md` 与 `docs/agents/*.md` 可一并纳入该分支管理。
- 实测基线备忘（2026-12-25）：
  - FTC 官方 HTML：`https://ftc-resources.firstinspires.org/ftc/game/cm-html` → `BIOBUZZ%20Competition%20Manual%20-%20TU15.htm`（`windows-1252`，1.27 MB，45 表格，`h1=16 / h2=70 / h3=76`）。
  - FRC 官方 HTML：`https://firstfrc.blob.core.windows.net/frc2026/Manual/HTML/2026GameManual.htm`（`macintosh`，1.21 MB，34 表格，`Last-Modified: 2026-04-22`，较 PDF `TU22` 旧 15 天）。
  - 实测往期 TU PDF 归档（2026-12-25）：FTC 索引页直接列出 `tu-00`–`tu-15` 共 16 期与 `tu-combined`（`1.44 MB`，单期如 `tu-01` 约 `321 KB`）；FRC 材料页列出最新 `Team Update 22` 与 `Combined`（`1.44 MB`），按命名规律探测 `REBUILT_TeamUpdate01/02/21/22.pdf` 均返回 `200`（单期约 `94–193 KB`）。
  - 实测可用官方 RSS：`https://ftc-community.firstinspires.org/latest.rss`（`200`，`application/rss+xml`）。
  - 官方旧博客与旧 Q&A `/rss` 均实测 `404`，不纳入预设。
- 构建注意：重新构建 `views/console/` 时若沙箱内 Vite 启动 esbuild 遇 `spawn EPERM`，可沿用现有方式以 `@vue/compiler-sfc` + 本地 `esbuild` 打包至 `views/console/`，构建后保持 `web_src/node_modules` 整洁不入库。
