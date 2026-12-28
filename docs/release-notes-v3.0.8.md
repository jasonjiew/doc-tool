# 文档工具（Doc Tool） v3.0.8

本版聚焦「文档改动直接审查 + 桌面与局域网网页同源离线渲染 + Word 文档域保真与稳定性加固」，针对外部改稿核对效率、Markdown 注释/表格边界解析、批注防错绑与多窗口并发写入安全进行了系统性升级与审查修复。

## 一、新增与增强

- **打开文档即刻审查改动（桌面与网页同源快照）**：
  - 新增统一只读审查快照服务（`doc_tool/application/content/document_review.py`）与阅读导航控制器（`doc_tool/ui/content/change_reader.py`）：固定 Git `HEAD` 或可核验本地基线，按章节、块与表格行组织改动（段尾追加仅高亮新增字符，数字/单元格改写原位对照，纯样式变化单独汇总，追踪 ID 与表格关联变化单列提醒）；
  - 首页精简并突出「最近项目」与「打开项目」，空窗口点击最近项目直接原地复用；进入项目默认以目录 + 单栏阅读呈现，有改动自动直达首处，支持「上一处 / 下一处」跨章核对与原位批注，保留主动编辑、只读源码视图、撤销栈及检查/导出入口；
  - `git_review_texts` 按对象 ID 批读本项目历史章节，避免逐章启动 Git；后台文件监听与异步比较绑定版本号，丢弃过时结果。
- **桌面与网页共用离线渲染规则与样式**：
  - 从 `preview.html` 与 `review_web.html` 抽离共享 `reading.js` 与 `reading.css`（同步离线资源清单、静态资源白名单 MIME、诊断检查与打包覆盖），统一独立注释/空段分隔、代理表边界、`<br>` 换行及代码块/转义/未闭合内容保护，保持完全离线且 `html: false`；
  - 轻量预览分支（`preview.py`）同步对齐表格分隔符、转义竖线、代码跨度保护、代理尾标与外部表占位提示，并排除缩进有序列表项误判为代码块；
  - 同步全新 Merge 应用图标（`app.svg` / `app.ico`）。
- **局域网网页评审与批注防漂移闭环**：
  - 主窗口发起与刷新网页评审改用统一 `freeze_review()` 快照（仅下发当前快照与可定位位置，历史原文、已删除内容与其他项目不进入响应）；
  - `review_web.html` 默认收起批注栏、直达首个可定位改动、支持窄屏自适应与只读源码切换，输入时固定目标与快照版本，服务端校验 `snapshot_version` 与 `content_hash`（冲突返回 HTTP 409），重定位遇到同文多处匹配时转交人工复核；
  - 评论同步与版本化复核在内容变化后自动标记「待复核」，保留旧锚点供作者核对，绝不自动批准。
- **Word 文档域保真与启动体验优化**：
  - 抽离 `doc_tool/kernel_shared/document_fields.py` 统一封面、页眉页脚与校验的域解析和缓存同步：保留模板既有域边界、前后缀与格式，避免整格替换误删封面域，且不误改无关引用/自定义数值域；总页数域同时识别 `NUMPAGES` 与 `DOCPROPERTY Pages`；
  - 应用启动延后耗时环境快照采集，源码启动器通过退出码 `78` 区分缺包与运行错误，避免重复探测 Qt。

## 二、代码审查与可靠性修复

- **发布门禁修复**：修正 `scripts/tests/test_review_comment_sync.py` 中 URL 拼接触发 `scan_leaks.py` 凭据启发式误报的问题，恢复净化公开源码导出扫描（`export_public_source.py --scan`）通过；
- **渲染与比较边界**：修复 `reading.js` 多段提示块跨 `</p><p>` 误合并、`markRange` 空父元素保护与可选 `spans` 兜底及 `.reading-insert` 解包后节点归一化；修复 `document_review.py` 行内代码与缩进代码块中的注释误剥离，以及 Windows 路径 `.resolve()` 比较一致性；
- **网页评审与批注一致性**：修复 `review_web.html` 中已解决批注标签未定义 CSS 变量 `--ok`（改为 `--success`）、跨快照轮询先改评论再拉 manifest 的状态错位、空 `comment_id` 误去重与初始折叠状态；修复 `comment_sync.py` 读取磁盘文件未剥离 UTF-8 BOM 导致哈希误报变更；加固 `lan_server.py` 拒绝布尔 `true` 绕过 `snapshot_version` 校验；
- **桌面窗口与多窗口并发**：修复 `change_reader.py` 多章删除时恢复当前查看章节仍停留删除提示视图及 `jump` 状态残留；修复 `main_window.py` `changeEvent` 访问未初始化 `_project_summary` 及 `_persist_workspace_session()` / `_on_theme_changed()` 轻量工作区桩对象属性访问异常；修复 `project_service.py` `_save_recent_projects` 固定临时文件名导致多窗口/并发写入竞态（改为 PID + UUID 独立临时文件）。

## 三、测试与工程验证

- 在 `test_vcs_changes.py`、`test_review_comment_sync.py`、`test_markdown_fidelity_semantics.py`、`test_lan_review_server.py` 补充针对性回归用例；
- 同步 `test_content_operations.py`（等待后台首轮基线完成）与 `test_gui_services.py`（精简首页文案与卡片标签断言），完成全部受影响及关联测试套件回归通过（覆盖渲染保真、改动比较、桌面阅读与编辑、多窗口隔离、局域网网页评审、批注同步、Word 文档域与品牌/打包一致性），`release_gate.py --public`、`export_public_source.py --scan`、`scan_leaks.py --strict`、`openspec validate --strict` 与 `git diff --check` 均通过。
