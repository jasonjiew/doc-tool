# 从 Word 生成模板并按章节导出

## Why

用户希望直接利用一份现成 Word 的格式出稿。当前项目导出、Word 模板提取和独立模板填充分别已有实现，需要在导出设置中串联选择文件、清除旧正文、选择模板和勾选项目章节，使生成结果采用所选模板并包含明确选择的内容。

## What Changes

- 在现有“导出 Word…”设置中增加导出模板选择，提供项目模板、已有模板和“从 Word 生成模板…”入口。
- 选择现成 Word 后识别正文起点，展示保留区和清除区摘要，在文件副本中清除旧正文，生成可用的 DOCX 模板。
- 复用封面、目录域、页眉页脚、样式、编号及必要节属性，将生成模板回填为本轮已选模板。正文边界识别不明确时支持在预览中指定起点。
- 生成模板可另存为独立 DOCX，后续通过模板选择入口继续使用。
- 复用当前项目章节范围和内容快照，提供章节搜索、勾选及已选数量，按项目顺序输出所选章节。
- 本轮冻结模板文件、实际样式映射和章节快照，结果记录真实模板来源，失败重试复用原轮输入。

## Capabilities

### New Capabilities

- `word-derived-export-template` — 从现成 Word 提取可复用模板，并在当前项目的章节导出中选择、冻结和应用该模板。

### Modified Capabilities

本次增量集中在新增能力。现有章节范围、当前编辑内容、字段刷新及成果状态契约作为依赖引用。

## Impact

- 模板提取复用 `doc_tool/adapters/importer.py` 的 `generate_template`，样式解析复用 `application/template_fill.py` 的 `parse_template_styles`。补齐正文边界预览、明确起点及生成结果检查。
- 导出设置涉及 `ui/export_settings_dialog.py`、`ui/controllers/export_orchestrator.py` 和 `ui/main_window.py`。已有模板条目与文件选择继续复用现有模板能力。
- 本轮模板选择通过可选契约接入 `application/intake_contract.py`、`application/effective_snapshot.py` 和 `application/project_export.py`，在快照副本中应用真实模板及样式映射。
- 模板保留与字段处理沿用 `application/export/document_properties.py`、现有安全 OOXML 读写、构建管线和 Word 刷新后端。
- 使用当前 Python / PySide6 / lxml 依赖。验证覆盖模板正文清除、项目选章、当前缓冲、原轮重试、旧请求兼容和真实 Word 版式。

## 需求依据与设计边界

- 已确认的用户要求包括导出时选择 Word、按章节筛选勾选、保留模板选择，以及“以这份文件去生成模版，去除这份文件正文内容”。
- 设计采用当前项目提供待导出章节，所选 Word 提供模板。模板生成采用副本处理，首次范围为 `.docx`。
- 封面、修订记录、目录域及页眉页脚默认作为模板固定区保留。首次识别以正文标题起点为建议，用户可以调整边界。这些默认处理属于本提案的设计决定。
- `.doc` 转换、批量制作模板、任意占位符绑定及逐字清理列为后续范围。导出使用已有受支持模板字段。

## 现状与依赖

- `generate_template` 已能复制源 DOCX，并清除首个一级标题起的正文。`fill_markdown_with_template` 已有 `clean_body_from_first_heading` 开关，但位于独立模板填充流程。
- `ExportSettingsDialog` 已有整份、当前章和所选章节，当前 `ExportRequest` 的模板来自项目。本次补齐本轮独立模板选择与应用。
- 复用 [统一出稿](../product-core-import-export/specs/unified-project-export/spec.md)、[有效内容快照](../product-core-import-export/specs/effective-content-snapshot/spec.md) 和 [企业模板目录](../product-v41-enterprise-template-workflows/specs/enterprise-template-library/spec.md) 的现有约定。
- 核对基准为 `main` / `bc5b8abd51e1bb9f21a3f1189e226a33bab76e19` 的当前工作树。相关的 `adapters/importer.py` 已有本地修改，后续实施需基于其实际内容复核。
- Codegraph 本轮未使用，项目根目录缺少 `.codegraph` 索引。依据项目文档、限定目录源码和 OpenSpec CLI 核对，业务运行与 Word 版式尚待实施后验证。

行为验收以 [增量规格](specs/word-derived-export-template/spec.md) 为准，技术决定和实施清单分别见 [设计](design.md) 与 [任务](tasks.md)。
