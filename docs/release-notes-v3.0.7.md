# 文档工具（Doc Tool） v3.0.7

本版聚焦「跨模板导出保真增强 + 章节与属性同步一致性 + Word COM 探测韧性」，针对自定义模板出稿、独立 `_index.md` 章节排序、BOM 编码兼容及受管环境 Word 启动刷新进行了系统性加固。

## 一、新增与增强

- **跨模板导出样式与源编号保真**：
  - 新增模板缺失深层标题样式自动补齐与多级小数编号升级能力（`ensure_heading_styles_xml` / `ensure_template_heading_styles`），覆盖导出快照装配、Word 提取派生模板及模板填充（`template-fill`）场景；
  - 跨模板导出自动保留并清洗源模板或源 DOCX 的 `word/numbering.xml`（`.source-numbering.xml`），同时预留复杂表格等既有 `numId`，避免新旧列表定义撞号或丢失多级编号；
  - 当 `headingStyles` 多个深层级别共享浅层样式 ID 时，静态目录生成（`synthesize_static_toc_cache`）与校验语义解析（`effective_heading_level`）统一按浅层优先对齐，消除误报；
  - 无元数据普通表格默认补齐 `Table Grid` 网格边框样式，支持单元格内 Markdown 与交叉引用预期对齐。
- **章节发现、阅读顺序与文档属性同步**：
  - 统一 `discover_scope_chapters` 与独立 `_index.md` 发现规则，修复独立 `_index.md` 与含子节章节混排时整份导出顺序错位及离线只读 HTML 阅读顺序不一致的问题；
  - 导出设置对话框切换自定义模板或重新扫描底模时，自动同步底模保留字段（文档编号、名称、版本）与自定义文档属性，并保护已手动编辑字段不被覆盖；CLI `project-export` 同步支持 `--template` 属性扫描与 `app:` 属性前缀；
  - Markdown 全链路读取（区块解析、预处理、校验与表达式提取）统一兼容 UTF-8 BOM（`utf-8-sig` + `\ufeff` 剥离）。
- **Word COM 探测韧性与刷新退出防护**：
  - 新增注册表 `Word.Application` CLSID 与 `WINWORD.EXE` 路径核验（`is_ms_word_registered`）：本机已明确注册 Microsoft Word 时跳过双启空探针，由 `refresh_fields` 统一拉起；探测超时预算提升至 60 秒（首轮上限 45 秒后重试），子进程异常退出自动回退线程探针；
  - 区分探测超时、文档恢复阻塞与缺失安装等失败诊断文案，超时后仅清理本次探测新增的孤儿后台进程，绝不误杀用户可见 Word 窗口；
  - `refresh_fields.py` 退出 Word 前标记 `word.NormalTemplate.Saved = True`，避免 `Normal.dotm` 弹窗阻塞自动化退出。

## 二、测试与工程验证

- 新增自动化回归测试 `test_word_probe_resilience.py`（12 项用例），覆盖注册表核验、探测超时清理、线程回退及 60 秒预算分配；
- 扩展 `test_core_export_snapshot.py`、`test_document_properties_sync.py`、`test_export_document_fields.py`、`test_formal_export_style_mapping.py`、`test_bookmark_and_numid_cleanup.py`、`test_readonly_html.py`、`test_word_compatibility_audit.py`，并将 `test_document_properties_sync.py` 与 `test_word_probe_resilience.py` 接入 `scripts/tests/run_tests.py`；
- 移除 `test_formal_export_style_mapping.py` 中对已清理旧脚本 `run_pipeline` 的失效测试引用。
