# OpenSpec 变更提案：`lan-web-review-and-ux-slimming`（v3.0.6）

> 建议存放路径：`openspec/changes/lan-web-review-and-ux-slimming/proposal.md`

## Why

当前 `doc-tool`（v3.0.5）已完成单行紧凑顶栏、同窗热切换、Git 工作树保护与两档渐进式导出确认，但在企业团队日常推广与会议评审中仍存在两类高频摩擦：

1. **评审闭环对非工具用户不友好**：现有评审流程依赖“导出修改前后对照 DOCX → 评审人填标准 Word 评审单 → 导入回流”。实际场景中，产品、测试、架构师或业务评审人大多未安装 `doc-tool`，在两份 Word 间对照填表门槛过高，导致大量评审意见仍停留在聊天软件中，无法自动回流到章节与行号。
2. **工作台入口冗余、心智偏重**：
   - 底部工具箱平铺 8 个 Tab（`搜索`、`替换`、`重命名/重编号`、`格式检查`、`问题`、`图片`、`评审`、`下一步`），功能重叠且占用垂直空间；
   - 顶部菜单栏存在 7 个顶级菜单（`操作`、`命令`、`内容` 边界模糊）；
   - `project_bar.py` 存在文案漂移（如 F5 提示仍称“若已生成 Word 则一并校验一致性”，快速构建/正式出稿仍带有 `【开发诊断】` 内部标签）；
   - 老用户打开首页时顶部 4 步教学横幅仍占据大量首屏高度，而新用户缺少内置 3 分钟体验示例；13/14 寸笔记本下缺少一键专注写作模式。

与此同时，仓库 `doc_tool/resources/web_preview/` 已固化通过 MIT 许可与 SHA-256 校验的 `markdown-it v14.1.0` 和 `mermaid v11.16.1`，`doc_tool/application/review/review_store.py` 也已具备完整的 `ReviewComment`（含 `rel_path`、`line_no`、`content_hash`、`package_id`、`lifecycle_status`、`stale_reason`），具备零新增第三方依赖落地「本地局域网网页评审」的成熟条件。

## What Changes

### 1. 本地局域网在线网页评审（核心新增）
- **轻量本地临时 HTTP 服务**：基于 Python 标准库 `http.server.ThreadingHTTPServer` 新增 `doc_tool/application/review/lan_server.py`（零新增运行时依赖）。
  - 默认冻结当前项目快照供只读浏览，生成带一次性随机 Token 的局域网链接（`http://<LAN_IP>:<port>/?token=<token>`）；
  - 支持定时自动停服（默认 2 小时可调）与关闭项目/退出应用时自动停服；
  - 严格读写隔离：Web 端仅开放快照读取、图片资产读取与批注提交接口，禁止任何源文件写操作。
- **复用内置前端的网页批注界面**：在 `doc_tool/resources/web_preview/` 新增 `review_web.html`，复用内置 `markdown-it.min.js` 与 `mermaid.min.js` 及既有项目语法扩展（`{width=300}`、GFM 表格、深浅色主题）。
  - 利用 `markdown-it` 块级 `token.map` 注入精确的 `data-rel-path`、`data-line-start`、`data-line-end`，提供块级悬浮 `+ 批注` 入口；
  - 左侧章节树支持按 `vcs_changes` 高亮当前改动章节，方便评审人聚焦审阅；
  - 右侧批注抽屉展示本轮批注与评审人称呼（存 `localStorage`，零账号体系）；
  - 同页提供「导出离线批注 `.json`」按钮，作为跨网段或防火墙拦截时的兜底回流路径。
- **收件箱式同步与行号防漂移**：
  - 网页提交的批注先写入会话暂存收件箱，桌面端顶栏「网页评审」胶囊实时显示未同步条数角标（如 `● 评审中 (3)`）；
  - 作者一键同步至 `ReviewStore`（幂等合并、保留 `content_hash` 与原文摘录 `quote`）；若作者在评审期间修改了对应章节，按 `quote` 自动重定位行号，无法定位时标记 `association_changed=True` 与 `stale_reason`；
  - 同步后直接在底部「评审」面板中双击跳转对应章节行，并保留一键导出正式**横向 A4 评审纪要 DOCX** 的合规归档能力。

### 2. 工作台 UI 与交互瘦身
- **评审入口收口**：顶栏 `改动` 与 `成果` 之间新增「网页评审」胶囊作为日常评审主入口；原有“导出会议评审稿 / 导入 Word 评审单”折叠至评审面板「更多」菜单，保留“导出评审纪要 DOCX”归档入口。
- **底部工具箱 8 Tab → 4 Tab**：合并 `搜索` + `替换` 为「搜索与替换」；合并 `格式检查` + `问题` 为「问题与检查」（顶部胶囊筛选来源）；将低频 `重命名/重编号` 移出常驻 Tab 改为对话框入口；`下一步` 收敛为轻量状态栏/浮层提示。
- **菜单栏 7 → 5 与模式分级**：移除与 `Ctrl+K` 重复的 `命令` 顶级菜单，合并 `操作` 与 `内容` 重叠项；新增「标准写作模式（默认）/ 研发受控模式」切换，默认隐藏低频 RD 追溯与规范包制作入口。
- **顶栏文案纠偏与状态收敛**：修正 `project_bar.py` 中 F5 漂移提示，移除面向用户的 `【开发诊断】` 与 Word 底层域术语；成果与检查状态对外收敛为 3 档直观结论（可直接交付 / 可读待刷新 / 有阻塞项），详情收进抽屉。
- **首页减负与专注写作**：`empty_state.py` 在存在最近项目时默认折叠顶部 4 步教学横幅，无最近项目时提供「打开 3 分钟体验示例」入口；新增 `F11` 专注写作模式，一键收起/无损恢复侧栏与底部面板。

### Non-Goals（本轮明确不做）
- 不引入常驻后台服务、账号登录体系、跨公网穿透或第三方 Web 框架/Node 构建链；
- 不实现网页端自由划词富文本批注（统一采用稳定的块级行号批注）；
- 不修改 `scripts/build_docx.py` 底层 DOCX 构建语义与既有项目 schema 版本；
- **无破坏性变更**，旧项目、既有 `ReviewStore` 台账与 CLI 契约保持完全向后兼容。

## Capabilities

### New Capabilities
- `lan-web-review`: 本地局域网临时网页评审——基于内置 `markdown-it`/`mermaid` 与 Python 标准库 HTTP 服务，提供带随机 Token 与自动停服的只读文档浏览、改动章高亮、块级行号批注、收件箱式同步与离线 `.json` 兜底回流。
- `workbench-ux-slimming`: 工作台交互瘦身与模式分级——底部 4 Tab 整合、菜单栏去重、标准写作/研发受控模式切换、首页新老用户自适应布局、`F11` 专注写作模式与 3 档直观状态呈现。

### Modified Capabilities
- `review-panel-and-store`: 扩展 `ReviewComment` 可选字段（`quote`、`source`、`session_id`，旧台账缺省兼容），新增外部批注收件箱同步与行号重定位逻辑，日常入口切换为网页评审主流程。

## Impact

- **代码（新增）**：
  - `doc_tool/application/review/lan_server.py`（临时 HTTP 服务、Token 鉴权、自动停服、快照路由与批注收件箱 API）
  - `doc_tool/application/review/comment_sync.py`（批注幂等合并、`quote` + `content_hash` 行号重定位与离线 `.json` 导入）
  - `doc_tool/resources/web_preview/review_web.html`（复刻内置 `markdown-it`/`mermaid` 的网页评审前端）
  - `doc_tool/ui/content/lan_review_dialog.py`（共享控制浮层：局域网链接/二维码或复制、过期时间、在线状态、同步收件箱、停服）
- **代码（修改）**：
  - `doc_tool/application/review/review_store.py`（向后兼容新增可选字段与批量幂等合入接口）
  - `doc_tool/ui/project_bar.py`（新增「网页评审」状态胶囊、清理 `【开发诊断】` 与 F5 漂移文案）
  - `doc_tool/ui/content/workspace.py`（底部 8 Tab 整合为 4 Tab、专注写作模式布局保存与恢复）
  - `doc_tool/ui/main_window.py`（菜单栏 7 → 5、标准/受控模式切换、`F11` 快捷键、关闭项目自动停服钩子）
  - `doc_tool/ui/empty_state.py`（老用户折叠教学横幅、新用户内置 3 分钟体验示例入口）
  - `doc_tool/ui/content/review_panel.py`（接入收件箱同步横幅，将旧 Word 评审单收进「更多」，保留评审纪要 DOCX 导出）
- **打包与安全**：零新增 Python/Node 第三方依赖；更新 `doc_tool/resources/web_preview/OFFLINE_RESOURCE_MANIFEST.md` 记录 `review_web.html`；`packaging/doc_tool.spec` 确认打包新增前端静态文件。
- **测试**：新增 `lan_server` / `comment_sync` 纯服务单测（含安全鉴权、路径穿越防护、行号漂移重定位）、UI 离屏测试（Tab 合并、菜单精简、专注模式、顶栏文案断言），并全量回归 `scripts/tests/run_tests.py`。
