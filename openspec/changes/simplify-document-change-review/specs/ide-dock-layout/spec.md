## MODIFIED Requirements

### Requirement: Main content area renders an IDE dock layout
桌面应用 SHALL 复用现有 Dock 宿主，普通项目打开后默认仅展开左侧章节目录和中间单栏正文。任务、工具、改动清单和批注按需出现。各 Dock 保留折叠、拖动和恢复能力。正常审查留在项目窗口内。

#### Scenario: Open a project
- **WHEN** 正常打开项目且没有运行任务、待处理草稿或主动固定的面板
- **THEN** 首屏可读排版正文，不展示源码、空结果、底部工具、章内第二目录或批注侧栏，不要求先选择模式

#### Scenario: Narrow window
- **WHEN** 桌面可用空间缩小至 1024×640 或更窄
- **THEN** 次动作进入更多，必要时目录可唤出，正文和改动导航不被遮挡、截断或挤成窄列，宽表只在表内滚动

#### Scenario: Restore an old session
- **WHEN** 恢复持有旧写作或对照偏好、标签、光标、草稿或单独 Dock 偏好的会话
- **THEN** 常规审查无需切换布局，编辑现场仍可恢复，保留用户明确固定的面板与原有草稿确认，打开项目不覆盖旧布局记录

### Requirement: Chapter tree lives in a left dock
章节树 SHALL 位于左侧，选择文件时同步定位中央阅读内容。展开、折叠、刷新、复制相对路径和原有编辑入口保留，写操作只在允许写入时提供。

#### Scenario: Chapter tree navigation
- **WHEN** 单击不同章节或使用跨章改动导航
- **THEN** 同步目录选中、当前标题与阅读内容，显示用户可读标题，导航不为每一章堆叠可见编辑标签

#### Scenario: Readonly project
- **WHEN** 以只读方式打开项目
- **THEN** 阅读、搜索、核对差异和检查仍可使用，原本受限的源文和意见写操作保持受限

### Requirement: Center area hosts multi-tab editor with preview
中心区 SHALL 默认只显示阅读正文。用户选择「编辑源文」时使用原有多标签编辑器，保留纯文本编辑、按需侧边预览、备份、回滚、外部编辑与现有快捷键。阅读、跳转和返回 SHALL 不触发保存或修改撤销栈。

#### Scenario: Open two chapters
- **WHEN** 用户先后主动编辑两章，再返回阅读
- **THEN** 可切换两个编辑标签，保留各自未保存内容、光标与位置，阅读时只显示当前章排版正文

#### Scenario: Save writes back
- **WHEN** 用户主动保存可写章节
- **THEN** 沿用 ContentWriter 备份和原子写入，按原流程刷新索引、正文和改动，失败保留编辑内容并提示

#### Scenario: External change detected
- **WHEN** AI 在外部改写文件后窗口重新获得焦点
- **THEN** 干净章节刷新并尽量保持位置，脏缓冲冲突走原保护流程，不静默覆盖任意一份内容
