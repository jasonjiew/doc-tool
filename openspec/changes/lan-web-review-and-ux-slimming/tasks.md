# OpenSpec 分批任务清单：`lan-web-review-and-ux-slimming`（v3.0.6）

> 建议存放路径：`openspec/changes/lan-web-review-and-ux-slimming/tasks.md`
>
> 执行节奏：按 **Batch A → F** 顺序推进，纯服务先测、UI 接线次之、自动化回归与实机验收收口。

## 1. Batch A · 局域网评审后端与安全边界（纯服务，先测）

* \[ \] 1.1 扩展 `doc_tool/application/review/review_store.py`：`ReviewComment` 新增可选字段 `quote: str = ""`、`source: str = ""`、`session_id: str = ""`（确保既有 `comments.json` 缺省反序列化完全向后兼容），提供幂等批量合入接口

* \[ \] 1.2 新增 `doc_tool/application/review/comment_sync.py`：实现批注收件箱读写、基于 `content_hash` + `quote` 的行号模糊重定位（命中则更新 `line_no`，未命中则标记 `association_changed=True` 与 `stale_reason`），以及离线 `.json` 批注包导入校验

* \[ \] 1.3 新增 `doc_tool/application/review/lan_server.py`：基于标准库 `ThreadingHTTPServer` 实现临时评审服务，冻结当前项目章节快照与资源映射（复用 `readonly_html.py` 的章节发现与 `sha256` 指纹，可选附带 `vcs_changes` 改动章标记）

* \[ \] 1.4 实现安全与生命周期控制：随机 URL Token 鉴权（支持 Header/Query 校验）、严格只读路径白名单（防止 `..` 路径穿越）、仅开放 `GET /api/manifest`、`GET /api/chapter`、`GET /assets/*`、`GET /api/comments`、`POST /api/comments`、`POST /api/export-json`、定时自动停服与显式 `stop()` 清理

* \[ \] 1.5 实现本机可用局域网 IP 探测（优先非虚拟网卡内网 IPv4，无局域网时回退 `127.0.0.1` 并返回明确提示），处理端口随机分配与绑定失败错误语义

## 2. Batch B · 网页评审前端（复用内置离线资源）

* \[ \] 2.1 在 `doc_tool/resources/web_preview/` 新增 `review_web.html`：加载本地 `markdown-it.min.js` 与 `mermaid.min.js`，复用 `preview.html` 的深浅色主题、GFM 表格、任务列表与 `{width=300}` 图片尺寸解析

* \[ \] 2.2 编写 `markdown-it` 块级源码行号插件：读取 `token.map` 在标题、段落、列表、引用、表格、代码块容器上注入 `data-rel-path`、`data-line-start`、`data-line-end`，并在块左侧渲染悬浮 `+ 批注` 按钮

* \[ \] 2.3 实现三栏响应式评审界面：左侧章节树（支持「仅看改动章」过滤与红点标记）、中间高保真正文与 Mermaid 渲染区、右侧批注抽屉（展示当前章/全部批注、点击批注滚动高亮对应正文块）

* \[ \] 2.4 实现轻量评审人身份与提交体验：首次批注输入姓名/工号并持久化至浏览器 `localStorage`，提交时自动携带 `rel_path`、`line_no`、`quote`、`content_hash`；同页提供「导出离线批注 `.json`」按钮，支持断网或跨网段兜底回流

* \[ \] 2.5 更新 `doc_tool/resources/web_preview/OFFLINE_RESOURCE_MANIFEST.md` 与打包配置（确认 `review_web.html` 随 PyInstaller 正确打入安装版与便携包）

## 3. Batch C · 桌面端网页评审接线与收口

* \[ \] 3.1 新增 `doc_tool/ui/content/lan_review_dialog.py`：提供启动/停止局域网服务、一键复制带 Token 链接、选择自动停服时长（30 分钟 / 2 小时 / 手动）、查看本轮已收批注数与「立即同步至工作空间」操作，并附 Windows 防火墙/跨网段访问提示与一键导出离线兜底说明

* \[ \] 3.2 改造 `doc_tool/ui/project_bar.py`：在 `改动` 与 `成果` 之间新增「网页评审」状态胶囊；未开启时为普通入口，开启后展示绿色活跃状态与未同步批注角标（如 `● 评审中 (3)`），定时轮询或回调刷新收件箱计数

* \[ \] 3.3 改造 `doc_tool/ui/content/review_panel.py`：顶部新增「收到 N 条网页批注 → 一键同步」提醒条与「导入离线 `.json` 批注」入口；将原有“导出会议评审稿 DOCX / 导入 Word 评审单”折叠进「更多」菜单；保留「导出评审纪要 DOCX」归档主按钮

* \[ \] 3.4 在 `doc_tool/ui/main_window.py` 接入生命周期保护：切换项目、关闭项目或退出应用时自动停止运行中的局域网评审服务，若有未同步批注则提示确认同步后再关闭

## 4. Batch D · 工作台 UI 瘦身与文案纠偏

* \[ \] 4.1 底部工具箱 8 Tab → 4 Tab（`doc_tool/ui/content/workspace.py`）：

  * 将 `搜索` 与 `替换` 合并为「搜索与替换」单面板（保留 `Ctrl+F` / `Ctrl+H` 分别展开查找与替换行）；

  * 将 `格式检查` 与 `问题` 合并为「问题与检查」统一面板（顶部胶囊筛选格式/结构/构建来源）；

  * 将 `重命名/重编号` 移出常驻 Tab，改为独立对话框入口；

  * 将 `下一步` 收敛为状态栏轻量入口/浮层，不占底部常驻 Tab

* \[ \] 4.2 顶栏与状态文案清理（`doc_tool/ui/project_bar.py`、导出/结果视图）：

  * 修正 F5 Tooltip 漂移文案，与“检查当前工作台正文”契约保持一致；

  * 移除面向普通用户的 `【开发诊断】`、`文档部件 → 域 → 文档属性` 等内部/底层术语；

  * 将检查与成果顶部摘要收敛为 3 档直观状态（可直接交付 / 可读待刷新 / 有阻塞项），技术细节收进可展开详情区

* \[ \] 4.3 菜单栏精简与模式分级（`doc_tool/ui/main_window.py`、`settings.py`）：

  * 移除与 `Ctrl+K` 重复的 `命令` 顶级菜单，将 `操作` 与 `内容` 重整为清晰的日常菜单结构（总顶级菜单 ≤ 5 个）；

  * 新增用户级偏好「工作台模式：标准写作（默认）/ 研发受控」，标准模式下收纳 RD 研发工作区、规范包制作等高级入口，切换即时生效

* \[ \] 4.4 首页减负与专注写作（`doc_tool/ui/empty_state.py`、`writing_layout.py`）：

  * 存在最近项目时默认折叠首页顶部 4 步教学横幅（提供“展开使用指引”轻链）；

  * 无最近项目时突出显示「打开 3 分钟体验示例」按钮（加载内置示例项目，可立即体验编辑、网页评审与出稿）；

  * 新增 `F11` 专注写作模式：一键隐藏章节树、预览栏与底部面板，保存当前布局快照并在再次按 `F11` 时无损恢复

## 5. Batch E · 自动化测试与发布门禁

* \[ \] 5.1 新增 `scripts/tests/test_lan_review_server.py`：覆盖 Token 鉴权（缺 Token/错 Token 返回 401/403）、路径穿越拦截、快照只读隔离、批注提交与收件箱持久化、定时/显式停服、并发提交线程安全

* \[ \] 5.2 新增 `scripts/tests/test_review_comment_sync.py`：覆盖幂等同步去重、同 hash 精准落行、内容微调后按 `quote` 重定位、原文删除后标记 `association_changed`、离线 `.json` 批注包导入及畸形 JSON 容错

* \[ \] 5.3 新增/更新 UI 离屏测试：验证底部 4 Tab 结构、`Ctrl+F`/`Ctrl+H` 切换、顶级菜单数量、顶栏文案不含 `【开发诊断】`、首页有/无最近项目横幅折叠行为、`F11` 专注写作布局往返恢复、模式切换显隐

* \[ \] 5.4 运行全量离线回归 `python -B scripts/tests/run_tests.py` 与打包/安全检查脚本（`packaging/audit_dependencies.py`、`packaging/scan_leaks.py`），确保零新增依赖警告与零回归

## 6. Batch F · 实机验收与发布收尾

* \[ \] 6.1 局域网双机实机验收：A 机启动 DocTool 开启网页评审 → B 机浏览器打开链接浏览 Markdown 与 Mermaid 图 → 按改动章筛选并提交多条批注 → A 机收到角标并一键同步 → 双击跳行定位 → 导出评审纪要 DOCX 归档

* \[ \] 6.2 异常与兜底实机验收：模拟防火墙阻断时在网页端导出 `.json` 并拖回桌面端导入；模拟评审期间作者修改章节正文验证行号重定位与失效提醒；验证关闭项目自动停服不留僵尸端口

* \[ \] 6.3 14 寸笔记本（1920×1080、125%/150% DPI）UI 实机走查：验证首页首屏、4 Tab 底部栏、单行顶栏（含网页评审胶囊）与 `F11` 专注模式无裁切、无重叠

* \[ \] 6.4 更新版本号至 `3.0.6`，编写 `docs/release-notes-v3.0.6.md`，同步更新 `README.md` 与 `docs/product-function-catalog.md`