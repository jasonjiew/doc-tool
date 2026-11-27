# Work Detail Pane Delta

## MODIFIED Requirements

### Requirement: Terminal result card offers follow-up actions

任务运行与终态 SHALL 在右侧面板的同一渐进式视图内非模态呈现，按「轮次与总览 → 逐格式文件行 → 可折叠进度与诊断详情 → 底部次级动作」排布。格式行 SHALL 按格式标识原位增量更新，禁止每次事件销毁重建全部行控件。导出成果按格式显示真实文件状态、路径与该格式的直接操作，整张面板至多一个填充强调的主动作（Word 可用时落在 Word 行「打开 Word」，不再于底部重复设置第二个「打开 Word」主按钮；无可用产物且有可信源码位置时落在故障区「定位问题」）。历史与终态的文件存在性检查 MUST 在后台异步执行，不得在渲染主线程同步阻塞 IO。错误码、技术路径和日志 SHALL 放入可展开诊断，显示与复制均使用实际轮次的记录。

#### Scenario: Formal merge succeeds

- **WHEN** 正式合并完成并发布有效 DOCX
- **THEN** 结果在原位展示成功摘要、实际输出路径与 Word 行唯一的「打开 Word」主按钮，并提供打开目录、校验报告入口，编辑可继续且无底部重复主按钮

#### Scenario: Validation succeeds without document

- **WHEN** 独立校验成功但未生成新 DOCX
- **THEN** 结果显示校验摘要与报告入口，产物操作按实际可用文件决定

#### Scenario: Failure with technical details

- **WHEN** 后台任务以已知错误码失败
- **THEN** 结果自动呈现首因和可核实的唯一主动作，展开诊断可见错误码、实际阶段、脱敏异常及本次日志位置

#### Scenario: Result path unavailable

- **WHEN** 记录中的文件已被移动或删除（包括位于网盘或受管加密目录）
- **THEN** 切换或渲染轮次不阻塞界面，后台核验完成后原位标明该文件不可用，并保留可打开的仍存在目录、诊断或按当前内容重新导出入口

#### Scenario: Word and HTML ready but PDF failed

- **WHEN** 同一轮已有 Word 或 HTML，PDF 待转换或失败
- **THEN** Word 行「打开 Word」作为唯一主动作保持可用，PDF 行同行显示原因和轻量「补 PDF」，整轮标明部分可用

#### Scenario: Failure before Word refresh

- **WHEN** 导出在资源准备、构建或校验阶段失败
- **THEN** 结果显示实际失败阶段与原因，有可核实的章节位置时将「定位问题」作为唯一主动作从该处返回正文

#### Scenario: Readable document pending refresh

- **WHEN** 可读 Word 已生成且目录或页码尚待更新
- **THEN** Word 行显示待刷新并开放「打开 Word」稳定文件，支持更新时同行提供轻量「更新目录」，正式状态依据实际校验和登记

### Requirement: Results persist and belong to current project

成果 SHALL 归属应用级发起文档上下文与导出轮次。当前文档默认展示最新一轮，可从历史查看有限的多轮记录，包含时间、来源分支、文档版本、范围、模板摘要及实际输出目录。浏览章节及关闭面板 SHALL 保留本项目的记录，同窗切换文档或切换窗口时 MUST 只呈现目标项目的成果和动作。

#### Scenario: Result persists across browsing

- **WHEN** 任务完成后用户继续浏览章节
- **THEN** 结果保留在右侧面板或可从顶栏「成果」立即找回

#### Scenario: Project switched after result

- **WHEN** 用户同窗切到另一文档或切至另一窗口，原文档的导出随后结束
- **THEN** 当前视图只显示当前文档所属记录，原轮成果仍归发起文档并在切回后立即可见

#### Scenario: Close results and reopen application

- **WHEN** 用户分别向默认和自选目录导出，随后退出并重开该项目
- **THEN** 可按时间在历史找回仍有记录的轮次，各轮展示自己的实际目录、文件和模板摘要

#### Scenario: Old result lacks diagnostics

- **WHEN** 只能读取旧版最近一轮索引，或某条历史缺少新字段、诊断或原快照
- **THEN** 界面展示可核实的文件及已有状态，缺失信息标为未知，恢复动作按实际可用材料显示

#### Scenario: Close results while export is running

- **WHEN** 用户收起成果面板并继续编辑
- **THEN** 任务继续原位更新原轮记录，进行中与完成状态可从顶栏「成果」找回，编辑焦点留在原处

## ADDED Requirements

### Requirement: 导出进行中开放已经稳定的文件

成果面板在导出进行中 SHALL 于同一渐进视图内展示当前阶段、各格式实时状态和适用的取消入口。一个格式达到可安全打开状态时 SHALL 立即原位开放对应文件操作，不得因其他格式仍在运行而隐藏或销毁重建已就绪行。取消后 MUST 保留已确认可用的成果，并明确其余格式状态。

#### Scenario: Word 可读而 PDF 仍在转换

- **WHEN** 本轮 Word 已发布到可安全打开的位置，PDF 正在转换
- **THEN** Word 行立即原位开放「打开 Word」主动作且不引发滚动跳顶，PDF 行单独显示转换中，用户可继续编辑或切换文档

#### Scenario: 用户在部分格式可用时取消

- **WHEN** 用户取消导出且本轮已有可用 Word
- **THEN** 可用文件行与「打开 Word」保持可用，未完成格式原位标为取消或尚待处理，成果页明确本轮已取消

### Requirement: 按原轮补出与按当前内容重新导出

补 PDF 或更新目录 MUST 使用用户选中轮次可核实的原内容、模板和实际路径。重新导出 SHALL 预填可恢复选项并明确采用当前内容，经确认后建立新一轮。每项恢复操作执行前 MUST 再次核对文档与结果身份。

#### Scenario: 内容修改后补出旧轮 PDF

- **WHEN** 用户改了原文档或切换了分支，再对历史轮次点击「补 PDF」
- **THEN** 已生成 Word 保持可用，PDF 使用该轮原输入，展示的结果仍属于同一轮

#### Scenario: 原轮材料不足或选中轮次变化

- **WHEN** 原快照、原 Word 或所需模板失效，或者操作所属项目或轮次已变化
- **THEN** 系统说明哪项输入不足或提示重新选择，适用时提供按当前内容重新导出的预填确认

#### Scenario: 从历史记录重新导出

- **WHEN** 用户从旧轮选择「重新导出」并确认
- **THEN** 新轮使用明确的当前内容和有效范围，旧轮继续出现在历史，文件名冲突按安全命名处理
