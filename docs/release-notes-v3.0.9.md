# 文档工具（Doc Tool） v3.0.9

本版为 `v3.0.8` 的 CI 回归修复补丁版，修复主窗口会话持久化与主题切换在轻量工作区桩对象下的属性访问异常，并同步后台首轮基线与精简首页卡片相关回归测试断言，恢复全量发布流水线绿灯。

## 一、修复与变更

- **主窗口健壮性保护（`doc_tool/ui/main_window.py`）**：
  - `_persist_workspace_session()` 调用 `ws.is_index_ready()` 前增加 `hasattr` 防护，避免轻量工作区桩对象或未就绪对象在 `closeEvent` 阶段抛出 `AttributeError`；
  - `_on_theme_changed()` 调用 `set_dark()` 前增加 `hasattr` 防护，消除非完整工作区对象下的异常堆栈日志。
- **回归测试同步**：
  - `scripts/tests/test_content_operations.py`：`test_external_edit_surfaces_modified_after_rebuild` 显式等待后台索引线程完成首轮基线采集后再模拟外部改写，并在 `finally` 中安全关闭工作区；
  - `scripts/tests/test_gui_services.py`：同步精简首页空态文案（`RECENT_EMPTY_TEXT`）及最近项目卡片独立标签结构（移除已取消的「打开 →」冗余文字断言）。

## 二、验证说明

- `test_content_operations.py`（163 项）、`test_gui_services.py` 中 `HomeTaskPageTests` 与 `ContentOperationsStateTests` 全部通过；
- 完整功能说明请参见上一版 [docs/release-notes-v3.0.8.md](docs/release-notes-v3.0.8.md)。
