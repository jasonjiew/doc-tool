# 文档工具（Doc Tool） v3.0.6

本版以「局域网在线网页评审 + 工作台交互瘦身 + 导入修改导出主流程提效」为主线，零新增第三方运行时依赖，全部能力离线/内网可用。

## 一、新增与增强

- **本地局域网临时网页评审**：
  - 基于 Python 标准库 `ThreadingHTTPServer` 实现临时只读快照服务（`lan_server.py`），支持一次性随机 Token 鉴权、路径穿越拦截、多网卡办公网段智能排序与切换、定时自动停服与关闭项目/退出自动清理；
  - 复用内置 `markdown-it v14.1.0` 与 `mermaid v11.16.1` 新增现代三栏评审页（`review_web.html`）：支持章节检索与「仅看改动章」过滤、Git 行级改动段落竖线标注、块级 `+ 批注`（基于 `token.map` 精确行号）、按评审人筛选、同步状态徽标、轻量代码语法染色、Mermaid 点击全屏缩放、5 秒批注与快照热刷新轮询及离线 `.json` 批注导出兜底；
  - 新增收件箱式幂等同步与基于 `content_hash` + 原文摘录 `quote` 的行号防漂移重定位（`comment_sync.py`），同步后可在底部评审面板双击跳行，保留一键导出正式横向 A4 评审纪要 DOCX 的合规归档能力。
- **工作台 UI 与交互瘦身**：
  - 底部工具箱由 8 Tab 收敛为 4 个常驻 Tab（`搜索与替换`、`问题与检查`、`图片`、`评审`），低频重构改为弹窗并保持既有跳转兼容；
  - 顶栏接入带动态绿色高亮的「网页评审」状态胶囊，修正 F5 漂移提示并移除面向用户的 `【开发诊断】` 内部标签；
  - 补齐 `styles.py` 浅色/深色主题下的分段胶囊与运行态高亮 QSS 规则；新增「标准写作 / 研发受控」工作台模式切换接口。
- **「导入 → 修改 → 导出」主流程提效**：
  - 新增模板样式指纹映射记忆（`style_mapping_memory.py`），同一模板 Word 再次导入可自动召回映射；
  - 新增 Excel/WPS 多列 TSV 剪贴板转对齐 Markdown 表格引擎（`tsv_to_markdown_table`）；
  - 新增导出辅助套件（`export_helpers.py`）：自动建议下一版本号与改动章节摘要并安全追加 `_revision_record.md`、目标 Word 被占用时自动生成防冲突副本路径、以及一键生成可复制的交付说明。

## 二、兼容性与升级说明

- 无破坏性变更：既有项目结构、旧版 `comments.json` 台账与 CLI 契约完全向后兼容；
- 新增自动化测试：`test_lan_review_server.py`、`test_review_comment_sync.py`、`test_v306_mainflow_enhancements.py`，均已注册至 `scripts/tests/run_tests.py`。
