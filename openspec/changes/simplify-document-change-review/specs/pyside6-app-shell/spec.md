## MODIFIED Requirements

### Requirement: Main window shell exposes menu, project bar and status bar
主窗口 SHALL 保留菜单、单行项目条和状态栏。阅读时项目条显示文档名、按需出现的改动导航、批注、网页评审、导出 Word 与更多。类型、版本、分支、成果、检查、正式出稿与诊断构建可通过文档信息、原菜单或溢出菜单到达。命令 SHALL 与已有快捷键共用处理和可用性判定。

#### Scenario: Writable project opened
- **WHEN** 可写项目打开并完成索引
- **THEN** 正文上方没有常驻模式选择、格式栏、引擎切换、字号按钮组或第二条路径工具栏，状态栏可见实际比较来源

#### Scenario: Word unavailable
- **WHEN** 本机缺少 Word
- **THEN** 阅读、审查和现有可用导出入口仍可访问，需要 Word 的操作说明限制，诊断构建仍可发现

#### Scenario: Invoke from project bar
- **WHEN** 从项目条、菜单或 Ctrl+E 导出 Word，或用 F5 检查
- **THEN** 沿用原有参数、未保存保护、确认和错误处理，一次操作只派发一次，查看改动不会启动检查或导出

### Requirement: Main content switches among explicit view states
主内容区 SHALL 保留无项目、空闲、运行、结果四态，继续以可独立测试的状态逻辑驱动。空闲时优先阅读，历史成果按需访问。

#### Scenario: Start without a project
- **WHEN** 无项目启动
- **THEN** 首屏提供最近项目、打开项目及次级新建或导入操作，不展示教学流程和大型工具卡，导入与互转拖放仍有各自清晰的目标

#### Scenario: Open a recent project from home
- **WHEN** 在空首页单击一个有效的最近项目
- **THEN** 在当前窗口直接打开，已有同项目窗口时激活它，不再创建重复可写窗口

#### Scenario: Open another project with work in progress
- **WHEN** 已有项目时从最近列表打开另一项目，或明确要求在新窗口打开
- **THEN** 保留原有新窗口行为、同项目去重、未保存保护和任务隔离，原项目内容不丢失

#### Scenario: Task starts from any entry
- **WHEN** 从项目条、菜单或快捷键启动原有后台任务
- **THEN** 运行状态可见，右侧步骤、日志及允许的取消操作可用，保留原有关闭保护

#### Scenario: Task reaches terminal state
- **WHEN** 任务成功、失败、取消或超时
- **THEN** 保留终态和后续操作，关闭结果或重新打开项目后历史结果可找回，空闲时不因存在历史结果而自动占满正文区
