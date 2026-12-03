# -*- coding: utf-8 -*-
"""内核适配器：将项目上下文桥接到现有 ``scripts/`` 内核。

任务 2.1-2.4 的适配层。现有构建/校验/刷新内核位于 ``scripts/`` 目录，通过
``docx_common.load_config`` 加载仓库内 ``config/<doc>.yml``。本适配器提供：

1. ``config_from_project``：从 ``ProjectManifest`` + ``ProjectPaths`` 构造与
   ``load_config`` 相同结构的配置字典，让内核函数无需修改即可由项目上下文驱动。
2. ``ensure_kernel_importable``：将 ``scripts/`` 加入 ``sys.path``，使应用层
   可直接导入 ``build_docx``/``validate_docx``/``refresh_fields``。
3. ``build_with_project``/``validate_with_project``/``refresh_with_project``：
   以项目上下文调用内核函数的便捷封装。

旧入口（``scripts/build_docx.py requirement`` 等）继续可用；新入口通过本适配器
调用同一内核，确保事件流、模板语义和最终正文一致。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple, Union, Sequence

from doc_tool.domain.manifest import ProjectManifest
from doc_tool.domain.paths import (
    ProjectPaths,
    build_output_filename,
    normalize_document_version,
)


# doc_tool/adapters/kernel.py -> doc_tool/adapters/ -> doc_tool/ -> doc-automation/
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"


def ensure_kernel_importable() -> None:
    """将 ``scripts/`` 加入 ``sys.path``，使内核模块可被导入（幂等）。"""
    # 冻结环境下内核脚本已打包进 PYZ，直接由 FrozenImporter 加载，
    # 避免在透明加密环境（如 EsafeNet DocGuard）下优先加载磁盘加密 pyc 导致魔数错误。
    if getattr(sys, "frozen", False):
        return
    scripts = str(_SCRIPTS_DIR)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)


def _effective_heading_styles(
    manifest: ProjectManifest,
    template_path: Path,
    usage: Optional[Dict[str, int]] = None,
) -> Dict[int, str]:
    """返回可用于段落 ``pStyle`` 的 Heading 样式。

    早期导入器会把“标题 1 Char”等字符样式误写进清单。这类
    styleId 在构建后可暂时存在，但 Word 保存时会删除无效的段落样式
    引用，导致标题和 TOC 全部丢失。构建时从项目模板发现真正的
    paragraph Heading 样式，仅对明确非段落/缺失的旧值自动修复。

    用户/清单显式配置且模板中存在对应段落样式的 styleId 一律保留
    （即使其名字不匹配 ``Heading N`` 命名）——样式映射导入依赖该映射
    驱动往返门禁比对，擅自替换会让试构建用别的 styleId、而门禁仍按
    原映射识别，误报关键差异并阻断导入。

    唯一的例外是「同名派生样式顶掉内置 Heading」：Word 里基于内置
    ``heading 1`` 派生的自定义样式（如 ``标题1``）名字同样命中级别 1，
    早期导入器按 styles.xml 出现顺序反查时会让它胜出并写进清单。此时
    章节标题会被写成自定义样式，丢掉内置 Heading 的大纲级别、编号
    （``numId``）关联与 TOC 归属。这类值必须纠正为内置 Heading，否则
    已存在的项目会一直带着错误映射构建。

    ``usage`` 为源文档的 ``pStyle`` 使用计数：只有真正在用的样式才是
    「文档本来就是这个样子」。源文档确实大量使用某个派生样式时，它会被
    选为胜者，配置值原样保留——修复不得改写既有文档的语义。
    """
    from doc_tool.domain.ooxml import (
        OOXMLSecurityError,
        heading_style_candidates,
        parse_heading_styles,
        parse_xml_safe,
        read_docx_package,
        resolve_heading_styles,
        infer_heading_level_from_style_id,
    )

    try:
        with read_docx_package(template_path) as package:
            styles_xml = package.read("word/styles.xml")
    except (OSError, KeyError, OOXMLSecurityError):
        return dict(manifest.headingStyles)

    style_to_level = parse_heading_styles(styles_xml)
    paragraph_ids = _paragraph_style_ids(styles_xml)

    # 同一级别存在多个候选时，判定配置值是否属于「派生样式顶掉内置 Heading」。
    try:
        styles_root = parse_xml_safe(styles_xml, "word/styles.xml")
    except OOXMLSecurityError:
        styles_root = None
    derived_winners: Dict[str, str] = {}
    winners: Dict[int, str] = {}
    if styles_root is not None:
        candidates = heading_style_candidates(styles_root)
        heading_ids = {candidate.style_id for candidate in candidates}
        winners = resolve_heading_styles(styles_root, usage=usage)
        for candidate in candidates:
            winner = winners.get(candidate.level)
            # 仅纠正「自定义 + 基于其他 Heading 派生」的重复样式；用户手工
            # 映射的独立自定义样式（不基于 Heading）不在此列，保持原样。
            if (
                winner
                and winner != candidate.style_id
                and candidate.custom
                and candidate.based_on in heading_ids
            ):
                derived_winners[candidate.style_id] = winner

    # 兜底替换必须同样消解冲突：直接反查识别映射会让靠后的派生样式
    # （如「标题1」）顶掉内置 Heading，修复就只在部分路径生效了。
    if winners:
        discovered = dict(winners)
    else:
        discovered = {level: style_id for style_id, level in style_to_level.items()}

    effective: Dict[int, str] = {}
    changed = False
    for level, configured_style in manifest.headingStyles.items():
        level = int(level)
        configured_style = str(configured_style)
        replacement = derived_winners.get(configured_style)
        if replacement:
            effective[level] = replacement
            changed = True
            continue
        if style_to_level.get(configured_style) == level:
            effective[level] = configured_style
            continue
        if configured_style in paragraph_ids or infer_heading_level_from_style_id(configured_style) is not None:
            # 声明的 styleId 在模板中存在或为有效标题样式，保留
            effective[level] = configured_style
            continue
        replacement = discovered.get(level)
        if replacement:
            effective[level] = replacement
            changed = True
        else:
            effective[level] = configured_style

    # 旧清单可能缺少模板中已定义的层级，一并补全。
    for level, style_id in discovered.items():
        if level not in effective:
            effective[level] = style_id
            changed = True

    if changed:
        # 同一 Pipeline 成功发布后会保存 manifest，从而完成旧项目
        # 的无损自修复；发布失败时不会写回 project.yml。
        manifest.headingStyles = dict(sorted(effective.items()))
    return dict(sorted(effective.items()))


def _paragraph_style_ids(styles_xml: bytes) -> set:
    """返回模板 styles.xml 中全部段落样式的 styleId 集合。"""
    from doc_tool.domain.ooxml import OOXMLSecurityError, parse_xml_safe

    try:
        sroot = parse_xml_safe(styles_xml, "word/styles.xml")
    except OOXMLSecurityError:
        return set()
    from lxml import etree

    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    return {
        style.get(w + "styleId")
        for style in sroot.iter(w + "style")
        if style.get(w + "type") == "paragraph" and style.get(w + "styleId")
    }


def _has_custom_export_template(paths: ProjectPaths) -> bool:
    return (paths.root / ".export-template-selection.json").is_file()


def _source_style_usage(
    paths: ProjectPaths, manifest: ProjectManifest
) -> Optional[Dict[str, int]]:
    """源 DOCX 的 ``pStyle`` 使用计数；不可读或使用非项目默认模板时返回 ``None``。"""
    if _has_custom_export_template(paths):
        return None
    from doc_tool.domain.ooxml import (
        OOXMLSecurityError,
        heading_style_usage,
        parse_xml_safe,
        read_docx_package,
    )

    try:
        source = paths.resolve(manifest.relative_source_docx())
        if not source.is_file():
            return None
        with read_docx_package(source) as package:
            document_xml = package.read("word/document.xml")
    except (OSError, KeyError, OOXMLSecurityError):
        return None
    try:
        return heading_style_usage(parse_xml_safe(document_xml, "word/document.xml"))
    except OOXMLSecurityError:
        return None


def config_from_project(
    manifest: ProjectManifest,
    paths: ProjectPaths,
    output_override: Optional[Union[str, Path]] = None,
    *,
    merge_policy=None,
    chapter_scope: Optional[Sequence[str]] = None,
    chapter_order: Optional[Sequence[str]] = None,
) -> Dict:
    """从项目清单和路径构造内核期望的配置字典。

    返回的字典结构与 ``docx_common.load_config`` 一致，可直接传给
    ``build_docx.build(config=...)`` 和 ``validate_docx.validate(config=...)``。
    """
    doc_type = manifest.documentType
    template_path = paths.resolve(manifest.relative_template_docx())
    heading_styles = _effective_heading_styles(
        manifest, template_path, usage=_source_style_usage(paths, manifest)
    )
    # 版本号在这里再规范一次：管线同步修订记录版本号时是直接赋值给 dataclass
    # 字段的（绕过 ``__post_init__``），内核拿到的值必须已无 V 前缀，否则封面
    # 「版本号」和页眉「版次」会被写成 V3.8，与模板/历史产物写法不一致。
    document_version = normalize_document_version(manifest.documentVersion)
    output_name = build_output_filename(
        manifest.documentNo,
        manifest.documentName,
        document_version,
        manifest.documentType,
    )
    output_path = (
        Path(output_override) if output_override else paths.output_dir / output_name
    )
    if not paths.is_inside(output_path):
        from doc_tool.domain.errors import PathEscapeError

        raise PathEscapeError(
            "构建输出路径越出项目根目录。",
            details={"output": output_path.name},
        )
    config: Dict = {
        "documentType": doc_type,
        "documentNo": manifest.documentNo,
        "documentName": manifest.documentName,
        "documentVersion": document_version,
        "paths": {
            "template": str(template_path),
            "content_root": str(paths.resolve(manifest.relative_content_root())),
            "asset_root": str(paths.resolve(manifest.relative_asset_root())),
            "table_root": str(paths.resolve(manifest.relative_table_root())),
            "revision_record": str(paths.resolve(manifest.relative_content_root()) / "_revision_record.md"),
            "output": str(output_path),
        },
        "headingStyles": heading_styles,
        "is_headless": getattr(manifest, "is_headless", False),
        "allow_missing_headings": getattr(manifest, "allow_missing_headings", False) or getattr(manifest, "is_headless", False),
        "bodyStyle": manifest.bodyStyle,
        "_base": str(paths.root),
        "_config_path": str(paths.manifest_file),
        "refresh": {"timeoutSeconds": manifest.refreshTimeoutSeconds},
    }
    from doc_tool.domain.merge_policy import DEFAULT_MERGE_POLICY, resolve_merge_policy

    raw_policy = merge_policy if merge_policy is not None else getattr(manifest, "mergePolicy", None)
    if raw_policy is None:
        raw_policy = DEFAULT_MERGE_POLICY
    effective_policy = resolve_merge_policy(
        {"mergePolicy": raw_policy, "chapterScope": chapter_scope}
    )
    config["mergePolicy"] = effective_policy
    effective_order = (
        list(chapter_order)
        if chapter_order is not None
        else list(getattr(manifest, "chapters", None) or [])
    )
    if effective_order:
        config["chapterOrder"] = effective_order
    if effective_policy.chapter_scope:
        config["chapterScope"] = list(effective_policy.chapter_scope)
    custom_template = _has_custom_export_template(paths)
    if custom_template:
        config["customTemplate"] = True
    source_numbering = paths.root / ".source-numbering.xml"
    if source_numbering.is_file():
        config["paths"]["source_numbering"] = str(source_numbering)
    # 源 DOCX 存在且未切换外部/生成模板时作为基线，供 validate --baseline 使用。
    source_docx = paths.resolve(manifest.relative_source_docx())
    if not custom_template and source_docx.exists():
        config["paths"]["baseline"] = str(source_docx)
    return config


def build_with_project(
    manifest: ProjectManifest,
    paths: ProjectPaths,
    output_override: Optional[Union[str, Path]] = None,
    on_warning: Optional[Callable[[str], None]] = None,
    prepared=None,
    *,
    merge_policy=None,
    chapter_scope: Optional[Sequence[str]] = None,
    chapter_order: Optional[Sequence[str]] = None,
    fixed_document_version: bool = False,
    export_properties: Optional[Dict[str, str]] = None,
) -> str:
    """以项目上下文调用 ``build_docx.build``，返回输出 DOCX 路径。

    ``on_warning`` 可选：构建不阻断的表达式警告（缺失链接目标、未定义脚注等，
    形如 ``源文件:行号 描述``）逐条回调，供上层透出（CLI stderr / 管线日志）。

    ``prepared`` 可选：V2.7 内容预处理（``PreparedSource``）的结果列表，
    提供预处理后的临时 Markdown 与生成图资源目录。
    """
    ensure_kernel_importable()
    from build_docx import build  # noqa: E402

    config = config_from_project(
        manifest,
        paths,
        output_override,
        merge_policy=merge_policy,
        chapter_scope=chapter_scope,
        chapter_order=chapter_order,
    )
    if fixed_document_version:
        config["fixedDocumentVersion"] = True
    output = build(config=config, prepared=prepared)
    if export_properties:
        from doc_tool.application.export.document_properties import apply_document_properties

        apply_document_properties(output, export_properties)
    if on_warning is not None:
        for warning in config.get("_expressionWarnings", []):
            on_warning(warning)
    return output


def infer_require_refreshed(output_path: Union[str, Path]) -> bool:
    """根据产物状态元数据或 DOCX 部件特征推断是否已由 Word 刷新。

    1. 若存在同名 ``.state.json``：
       - ``formal=True`` 且 ``diagnostic=False``：正式产物（已由 Word 刷新）-> True
       - ``diagnostic=True``：诊断构建草稿（未刷新）-> False
    2. 若状态文件不存在，探测 DOCX 内 ``word/settings.xml``：
       - 若不含 ``updateFields``：表示已被 Word 消费并保存，属于刷新后正式态 -> True
       - 若包含 ``updateFields``：表示待 Word 刷新，属于草稿态 -> False
    3. 文件不存在或探测异常时退回 False。
    """
    path = Path(output_path)
    if not path.is_file():
        return False
    try:
        from doc_tool.domain.output_state import read_state

        state = read_state(path)
        if state is not None:
            if state.formal and not state.diagnostic:
                return True
            if state.diagnostic:
                return False
    except Exception:
        pass

    try:
        from doc_tool.domain.ooxml import read_docx_package

        with read_docx_package(path) as pkg:
            try:
                settings_xml = pkg.read("word/settings.xml")
                return b"updateFields" not in settings_xml
            except Exception:
                pass
    except Exception:
        pass

    return False


def validate_with_project(
    manifest: ProjectManifest,
    paths: ProjectPaths,
    output_override: Optional[Union[str, Path]] = None,
    baseline: bool = False,
    require_refreshed: Optional[bool] = None,
    report_override: Optional[Union[str, Path]] = None,
    asset_overrides: Optional[Dict[str, str]] = None,
    prepared_texts: Optional[Dict[str, str]] = None,
    *,
    merge_policy=None,
    chapter_scope: Optional[Sequence[str]] = None,
    chapter_order: Optional[Sequence[str]] = None,
) -> bool:
    """以项目上下文调用 ``validate_docx.validate``，返回是否通过。

    ``require_refreshed`` 为 None 时，自动根据产物状态（``.state.json`` 或 DOCX
    内 updateFields 状态）自适应推断：正式产物走语义门禁，草稿产物走前置严格门禁。
    """
    ensure_kernel_importable()
    from validate_docx import validate  # noqa: E402

    config = config_from_project(
        manifest,
        paths,
        output_override,
        merge_policy=merge_policy,
        chapter_scope=chapter_scope,
        chapter_order=chapter_order,
    )
    if asset_overrides:
        # 预处理生成图所在的临时资源目录（按源 Markdown 绝对路径）。
        config["assetRootOverrides"] = dict(asset_overrides)
    if prepared_texts:
        # 预处理后的内容用于推导预期事件（与实际装配一致）。
        config["preparedTexts"] = dict(prepared_texts)
    output_path = config["paths"]["output"]
    if require_refreshed is None:
        require_refreshed = infer_require_refreshed(output_path)

    if report_override is None:
        paths.logs_dir.mkdir(parents=True, exist_ok=True)
        report_override = paths.logs_dir / (
            manifest.documentType + "-validation.md"
        )
    return validate(
        config=config,
        baseline=baseline,
        require_refreshed=require_refreshed,
        report_override=report_override,
    )


def refresh_with_project(
    manifest: ProjectManifest,
    paths: ProjectPaths,
    output_override: Optional[Union[str, Path]] = None,
    report: Optional[dict] = None,
    cancel_token=None,
) -> Tuple[bool, str]:
    """以项目上下文调用 ``refresh_fields.supervise``。

    返回 ``(是否成功, 原因键)``（``ok/timeout/word_unavailable/save_failed/
    refresh_failed``），由管线按原因映射稳定错误码——旧实现只返回 bool，
    超时/保存失败被上层一律当作「Word 不可用」（E3001）误报。

    任务 7.2：刷新由专用 ``DispatchEx("Word.Application")`` 进程完成，
    不复用、不关闭、不终止用户已打开的 Word。超时只 kill 本次专用进程树。

    V4.0 40-B：传入 ``report`` 时写入本轮真实阶段/预算/归属/清理事实
    （``refresh_fields.LAST_REPORT`` 的同源内容），供结果页说明“卡在哪一步”。
    """
    try:
        from doc_tool.application.word_check import is_wps_replacing_word

        if is_wps_replacing_word():
            # 防御：任何入口（GUI/CLI/按包正式化）都不要把 WPS 当 Word 用。
            return False, "word_unavailable"
    except Exception:  # noqa: BLE001 - 探测失败保持原有流程
        pass

    ensure_kernel_importable()
    import refresh_fields  # noqa: E402
    from refresh_fields import supervise  # noqa: E402

    config = config_from_project(manifest, paths, output_override)
    output_path = config["paths"]["output"]
    outcome = supervise(
        output_path=output_path,
        timeout=manifest.refreshTimeoutSeconds,
        cancel_token=cancel_token,
    )
    if report is not None:
        fresh = getattr(refresh_fields, "LAST_REPORT", {}) or {}
        report.clear()
        report.update(fresh)
    return outcome
