# 执行清单 · simplify-document-change-review

新会话从这里开始。先读 [提案](proposal.md) 和 [设计 D1–D5](design.md)，行为以本目录四份 `specs/*/spec.md` 为准。按 1 → 2 → 3 → 4 执行，可按组跨会话续做。每项完成实现及对应验证后才勾选。每组记录实际命令、用例数、失败或未运行项，未完成项保留空框。计划校验不代表功能通过。

范围为 `doc-tool` 的 `main` / `74d4dd2`，开始前复核当前分支、工作树和父仓规则。不要切换分支、接入另一个 Vue 工作台或清理已有 `frontend/`。示例仅供只读取样，禁止直接用会生成会话、基线和输出的工具打开原件做回归。测试在隔离临时项目中进行，仓内只新增合成的脱敏夹具。不自动安装、提交、推送、发版或归档。

## 1. 先让正文可信 · D4

- [x] 1.1 在 `scripts/tests/fixtures/preview_fidelity/` 补合成样本并接入既有渲染测试。先复现代理尾标成为一行、连续两表合并、行尾注释外露和表内换行失效。用围栏、行内、缩进、转义、未闭合作反例，核实原始文件字节不变。
- [x] 1.2 从 `preview.html` 与 `review_web.html` 提取同一份离线解析规则和正文 CSS。同步 LAN 固定资源、类型、资源诊断、清单与打包覆盖。两端真实 DOM 验证表数、单元格、源行号、换行、代码、图片、Mermaid 和无外网依赖，保留原有桥接与访问边界。
- [x] 1.3 对齐 `application/content/preview.py` 轻量分支的表格分隔、占位符和代码保护。模拟高保真不可用，验证仍可阅读、打开源码、保存，降级原因可见。运行回归 A。

## 2. 统一“改了什么” · D2、D3

- [x] 2.1 复用 `vcs_changes.py`、`snapshot.py` 和 `ui/content/workspace.py` 取得项目范围、可信旧文及当前缓冲。覆盖多项目同仓、暂存与未暂存抵消、新增、纯删除、改名、资源、无基线和失败，断言未知与确实无变化分开，其他项目不混入。
- [x] 2.2 在现有应用层按章节、块、表格行组织差异，复用 `changes.py` 与表格解析。用段末新增 `333`、数字替换、删除、整章新增、五列表改单格、重复标识、中文与 emoji 验证计数和定位。样式变化独立汇总，追踪 ID 或外部表关联变化不得静默消失。
- [x] 2.3 让桌面和 LAN 使用同一版本的只读结果，覆盖外部连续保存、焦点返回、切项目、旧结果晚到、未保存冲突。断言不会用旧结果覆盖当前内容，不重置比较基线。运行回归 B。

## 3. 打开直接核对 · D1、D3、D5

- [x] 3.1 精简 `empty_state.py` 和 `main_window.py`。空首页点最近项目在原窗口打开，已有项目点另一个最近项目保留新窗行为。测试重复打开、已有草稿、失效路径、导入和工具拖放，确认无重复空首页或误导入。
- [x] 3.2 收敛 `project_bar.py`、导航条、`editor_panel.py` 和会话恢复。验证左右两区、单行工具条、阅读时源码框及格式栏实际不占位。主动编辑、返回、旧标签、撤销栈、保存、检查和 Ctrl+E 仍可用。既有编辑布局测试应先明确进入编辑，保留原断言目的并补默认阅读断言。
- [x] 3.3 对接首处定位和跨章导航。验证打开后 0 次额外点击看到首处、1 次到下一处、短改动只标文字、长改动可展开、删除有位置、边界不循环。无变化恢复有效位置，用户已主动导航时异步结果不抢焦点。
- [x] 3.4 接通桌面原位留言与现有 `ReviewStore`、评审面板。验证表格行摘录干净、取消不生成占位、只读约束有效、失败保留输入，复制意见不自动外发。运行回归 C，检查 1280×720 与 1024×640、100% 与 150% 缩放下的实际可见区域。

## 4. 网页同样简单 · D2–D5

- [x] 4.1 修正 `main_window.py` 发起和刷新网页评审的数据来源。用真实主窗口入口覆盖非首章修改、未保存内容、纯删除、重新刷新和检测失败。检查 `lan_server.py` 返回正文、版本、范围和计数一致，历史原文、已删内容及其他项目不进入响应。
- [x] 4.2 在 `review_web.html` 默认收起批注，直达首个可定位变化，接入同源上下一处、导航标记、仅改动筛选和删除摘要。实测桌面浏览器与 390px 窄屏，无需悬停即可留言，正文无整页横滚，刷新保留位置。
- [x] 4.3 输入时固定批注目标与版本，提交时校验一致性。覆盖输入后切章、快照刷新、同文重复、提交失败、离线 JSON 重复导入和后续复核。断言不会错绑、不会重复入库、不会自动批准。运行回归 D。
- [x] 4.4 在同一隔离项目完成一次端到端核验。外部改稿 → 桌面直接看到变化 → 网页核对并批注 → 桌面收到一条意见 → 再次改稿并刷新 → 人工复核 → 原有导出入口可用。核对源文件只含测试者主动修改，保留脱敏截图与结果。执行 OpenSpec 严格校验及受影响测试，记录任何环境缺口。

## 实施线索和验收样本

以下为规划时的源码核对，行号随版本变化，以符号为准。目标仓无 `.codegraph` 索引，使用限定目录检索。

| 现状 | 实施时优先检查 |
| --- | --- |
| 最近项目固定开新窗口，普通打开走当前窗口 | `ui/main_window.py` 的 `_on_open_recent` 与 `_open_project_path`。保留 `test_multi_window.py` 中已有项目打开另一项目的先例 |
| 阅读仅隐藏章内目录，切换预览又联动目录。旧会话也会重复应用视图 | `ui/content/editor_panel.py` 的 `set_view_mode`、`_toggle_preview` 及 `workspace.py` 的两条会话恢复路径。已有 `WorkspacePreview` 共享浏览器，无需逐章创建 |
| 网页可能把有变化显示成无变化 | `_start_lan_review_server` 引用了当前 `vcs_changes.py` 中不存在的 `list_working_tree_changes`，失败后置空。可复用 `changed_chapters()` 与 `ChangedChapter.path`，另处理本地基线和缓冲。仅向服务测试手工传 `changed_paths` 会漏测入口 |
| 刷新可能沿用旧改动集合，换章时批注可能串位 | `_refresh_lan_review_snapshot`、`LanReviewServer.refresh_snapshot`、`openComposer` 和 `submitComment`。当前输入目标只记行和摘录，提交时重新读取当前章节。避免直接使用带装饰的 `innerText` |
| 旧说明与代码不一致 | `editor_panel.py` 旧注释称 WebEngine 停用，当前 `PreviewAdapter` 默认优先高保真。`ide-dock-layout` 旧规格列出四区，`writing_layout.py` 已默认收起空闲任务和底部工具。沿用代码，不重复重建 |

只读样本位于父工作区 `hcp-docs/requirements/KF-2090-1-001 康尚健康云软件需求说明书/content/requirement/`。按真实目录发现文件，根下无 `_index.md`。代理实际是 `TABLE` 引用和 `TABLE_PROXY_BEGIN/END` 对，不能只匹配文档规范示意的单一 `TABLE_PROXY:id`。

- `3.5.1 呼吸睡眠报告.md` 第 143–164 行，代理表的可见范围应为 146–163。`3.7.31 软件激活管理.md` 第 8 行保留正文和锚点，隐藏尾部追踪注释。
- `12.1.1 数据聚合.md`、`12.1.2 数据归档OSS.md`、`12.1.3 数据回表重算.md` 中第二张表头分别在第 8、7、8 行。`1.1 目的.md` 的段末追加仅作合成示例，不能依赖真实工作树一直有此改动。
- 规划时用 Node 在内存抽取两页渲染函数，对 69 个 Markdown 文件进行对照。原有两端各输出 305 个转义注释、256 张表，27 个代理尾标进入单元格。网页还输出 200 个空段标记。临时解析规则得到 259 张表、350 个换行，259 个表头的原行匹配，27 个尾标退出表格。此为当时样本的对照数据，不是已交付实现或 GUI 测试结果。目录变化时按实际源文核对，禁止把总数写成产品常量。

## 验证命令卡

从 `doc-tool` 根目录运行。A–D 使用现有测试文件名。将新增用例放入相应套件或将新套件显式加入命令及项目测试入口。若旧测试直接搜索单个 HTML 中的实现片段，改验共享模块和实际 DOM 行为，保留原语义保障。报告每套真实的运行数与跳过数，零用例不计通过。

```powershell
# A 正文与渲染
python -B scripts/tests/run_tests.py --junit analysis/review-render.xml test_markdown_fidelity_semantics.py test_preview_fidelity_adapter.py test_style_and_resource_boundaries.py test_official_mermaid_fidelity.py test_preview_diagnostic.py test_reading_continuity_and_sync.py test_v30_preview_instances.py test_packaging_and_delivery_fidelity.py
# B 比较范围与刷新
python -B scripts/tests/run_tests.py --junit analysis/review-changes.xml test_vcs_changes.py test_changes_refresh.py test_project_loading_vcs_stability.py test_markdown_structure.py test_core_export_snapshot.py
# C 窗口与编辑兼容
python -B scripts/tests/run_tests.py --junit analysis/review-desktop.xml test_home_experience_iteration.py test_multi_window.py test_ui2_reading_view.py test_ui2_navigation.py test_ui_polish_entry_drop.py test_ui_polish_geometry.py test_ui_polish_toolbar.py test_ui_polish_layout_session.py test_ui_polish_quick_export.py test_safety_recovery.py
# D 网页评审与意见回流
python -B scripts/tests/run_tests.py --junit analysis/review-lan.xml test_lan_review_server.py test_review_comment_sync.py test_versioned_review_v28.py test_review_docx.py test_review_package_v28.py
openspec.cmd validate simplify-document-change-review --type change --strict --no-interactive
```


## 验证记录 · 2026-12-28

在 main（74d4dd2）工作树执行。按上方命令卡运行 A–D，设置 `$env:PYTHONUTF8='1'` 和 `$env:QT_QPA_PLATFORM='offscreen'`。计数来自各测试文件的 unittest 输出，JUnit 的 tests 字段只统计文件。表中用例数按命令中的文件顺序排列。

| 组别 | 各文件执行数 | passed | failed | skipped |
| --- | --- | ---: | ---: | ---: |
| A 正文 | 9、7、4、6、10、5、5、4 | 50 | 0 | 0 |
| B 比较 | 88、11、17、39、24 | 179 | 0 | 0 |
| C 桌面 | 19、29、10、13、9、3、14、8、16、54 | 175 | 0 | 0 |
| D 网页 | 6、8、17、17、18 | 66 | 0 | 0 |

另运行 `python -B scripts/tests/run_tests.py --junit analysis/review-extra-checks.xml test_main_d_lint_scope.py test_validate_adaptation.py`，6 + 8 项通过，0 失败，0 跳过。上述合计 484 项，无未运行套件。离屏 Qt WebEngine 偶有 GPU 上下文警告，另用可见窗口与独立 Chrome 核对。初轮的旧布局、列表标签、SVN 环境假设和主窗口测试夹具已修正。阅读切章曾误关显式打开的标签，已限定为临时阅读标签；并行复测时多窗口套件曾超时，单独运行 29 项通过，最后整组 C 也通过。

- 1.1–1.3　合成样本先复现后验证。示例只读复制 69 份，两端 DOM 均为 259 张表、350 个换行、259 个表头原行匹配、0 个外露标记。第 146–163 行代理表的重复标识触发表级提示。69 份取样与原文件 SHA-256 逐一匹配。模拟降级后可阅读、进入源码和保存。
- 2.1–2.3　Git 隔离仓、本地副本、版本失败、焦点返回、切换项目和过时计算均有覆盖。连续两次外部保存后仅显示最后版本。拒绝覆盖后，编辑缓冲和磁盘版本均保留。
- 3.1–3.4　真实 Qt 窗口点击首页最近项目，在原窗进入首处（额外点击 0 次），下一处 1 次。检查 1280×720、1024×640 各 100% 与 150%。段末仅标 333，五列表仅标 30 → 60，长改写可展开，删除章节只读。核对取消、只读、写入失败保留输入、复制与导出快捷键。无变化时恢复两个旧标签和 550px 阅读位置，手动滚至 980px 后进入对照再返回，保存位置仍为 980px。
- 4.1–4.3　使用本机回环 HTTP 服务。Chrome 1280×720 与 390×844 截图检查，390px 的正文、表格、批注页均实测页面宽度 390px。WebEngine 验证切章、刷新期间保留输入，过期版本返回 409。仅未保存修改、纯删除、检测失败、刷新失败保留旧快照均通过主窗口入口验证。
- 4.4　同一合成项目外部改稿、桌面核对、网页留言、自动入库 1 条、离线 JSON 重复导入 2 次仍为 1 条、再次改稿、作者刷新、待复核、手动确认、检查导出入口。核对源文件只有测试主动改动。截图与日志仅保存在本机忽略目录 `analysis/review-shots/`、`analysis/run-*.txt`，不含真实样本文字截图。未对外开放服务或发布。

`openspec.cmd validate simplify-document-change-review --type change --strict --no-interactive`、`git diff --check`、变更 Python 文件编译、`node --check doc_tool/resources/web_preview/reading.js` 及两页内联脚本语法检查均通过。

## 追加验证 · 首页、窄屏表格与 Word 导出域 · 2026-12-28

本轮在同一 main 工作树复测 188 项，最终均通过。与上轮套件存在重叠，计数不累加。以下为本轮实际执行的命令，Python 使用 UTF-8，界面回归使用 Qt offscreen，截图脚本使用实际窗口和独立 Chrome。

```powershell
python -B -m pytest -q -p no:cacheprovider scripts/tests/test_export_document_fields.py scripts/tests/test_document_properties_sync.py scripts/tests/test_patrol_5_3_edge.py scripts/tests/test_mainflow_decompose_edit_restore_e2e.py scripts/tests/test_docx_common.py
python -u -m unittest -v scripts.tests.test_mainflow_decompose_edit_restore_e2e.MainflowDecomposeEditRestoreE2ETest.test_e2e_3_post_refresh_validation_soft_warning_preserves_docx
python -B -u -m unittest -v scripts.tests.test_export_document_fields.ExportDocumentFieldsTests.test_cover_page_count_accepts_only_total_page_fields scripts.tests.test_validate_adaptation scripts.tests.test_main_d_lint_scope scripts.tests.test_project_build
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
python -B -u -m pytest -v -p no:cacheprovider scripts/tests/test_home_experience_iteration.py scripts/tests/test_ui2_home_continue.py scripts/tests/test_markdown_fidelity_semantics.py scripts/tests/test_changes_refresh.py scripts/tests/test_ui2_reading_view.py scripts/tests/test_lan_review_server.py
```

- 导出组初跑 86 通过、1 失败。后校验保留待刷新稿用例在 Word COM 预检超时，未进入断言目标阶段。单独复测时首次探测超时，管线自动重试成功，原用例通过。补充页数域校验与构建组 36 通过，界面组 65 通过。两条新增的丢域和误改缓存用例在修复前均已复现失败。
- 仅将示例模板副本放入合成项目。用 `python -B analysis/check_sample_fields.py` 比较域，修复前封面编号、版本、页数共 3 个原始域消失，修复后 0 个。用 `python -B -u analysis/word_check.py` 调用本机 Word 刷新、保存和只读重开，8 个文档属性域、目录、页码和总页数共 11 个目标域仍在，编号、版本、名称和总页数值核对通过。原稿、模板、既有输出三份只读取样的 SHA-256 逐份与副本一致。
- `python -B -u analysis/verify_polish.py` 与 `python -B -u analysis/mobile_chrome.py` 检查 1280×720 首页及正文、1024×640 表格、Chrome 1280×720 和 390×844。仅一种类型时隐藏筛选，桌面保留改写前后数字，窄屏五列样本无横向裁切，批注摘录不含改动标签。脚本、截图、日志位于本机忽略目录。
- 上轮隔离副本执行 `python -B -m PyInstaller packaging/doc_tool.spec --noconfirm` 成功，桌面与 CLI 文件及共享阅读资源齐全。该构建早于追加优化与域修复，本轮验证对象为当前源码，未发布。
