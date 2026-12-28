# -*- coding: utf-8 -*-
"""生成可审计的公共 Release 说明。

任务 9.5：包含版本、提交、校验和、SBOM、已知限制和升级说明的可审计发布说明。

用法：
    python packaging/generate_release_notes.py --output packaging/Output/release-notes.md
    [--setup-exe packaging/Output/DocTool-Setup-X.Y.Z.exe]
    [--sbom packaging/Output/DocTool-X.Y.Z-sbom.txt]
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
# 脚本可独立运行（任意 cwd）：把仓库根加入 sys.path，供品牌/版本元数据导入。
sys.path.insert(0, str(REPO_ROOT))


def _checksum(path: Path) -> str:
    """返回文件 SHA-256（小写十六进制）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _commit_id() -> str:
    """返回当前短提交标识；无法确定时返回 dev。"""
    import subprocess

    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "dev"


def generate_release_notes(
    output: Path,
    setup_exe: Path | None = None,
    sbom: Path | None = None,
) -> str:
    """生成并写出发布说明，返回内容。"""
    from doc_tool.domain.branding import APP_DISPLAY_NAME
    from doc_tool.domain.version import APP_VERSION, get_build_info

    build = get_build_info()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    lines = [
        "# {0} v{1}".format(APP_DISPLAY_NAME, APP_VERSION),
        "",
        "## 构建来源",
        "- 版本: {0}".format(APP_VERSION),
        "- 提交: {0}".format(build["commit"] or _commit_id()),
        "- 生成时间: {0}".format(now),
        "- 平台: {0} ({1})".format(build["platform"], build["machine"]),
        "",
        "## 安装",
        "- 下载安装包（见 Release 资产），双击运行，按提示安装。",
        "- 默认安装到 %LOCALAPPDATA%\\DocTool（无需管理员权限）。",
        "- 与内部旧版本可并存安装，首次启动会自动迁移窗口/最近项目等偏好。",
        "",
    ]

    if setup_exe is not None and setup_exe.is_file():
        lines.extend([
            "## 校验和",
            "- 安装包 SHA-256: {0}".format(_checksum(setup_exe)),
            "",
        ])

    if sbom is not None and sbom.is_file():
        lines.extend([
            "## 依赖清单（SBOM）",
            "- 见 Release 资产中的 CycloneDX（.cdx.json）与 SPDX（.spdx.json）文件。",
            "- 摘要文本: {0}".format(sbom.name),
            "",
        ])

    lines.extend([
        "## 本版变更",
        "- 稳定性与发布流水线修复（v3.0.9）：加固主窗口 `_persist_workspace_session()` 与 `_on_theme_changed()` 工作区属性防护，同步后台首轮基线与精简首页卡片回归断言，确保双端 CI 发布全绿。",
        "- 文档改动直接审查与阅读简化：新增桌面与局域网网页同源只读快照（固定 HEAD/可信基线、按章/块/表行精准定位与纯样式分离），首页原地打开最近项目并默认单栏阅读，支持跨章「上一处/下一处」核对与原位批注。",
        "- 桌面与网页共享离线渲染规则：抽离 `reading.js` / `reading.css` 统一注释与空段分隔、代理表边界、`<br>` 换行及代码保护，同步轻量预览边界与 Merge 应用图标。",
        "- 局域网网页评审与批注防漂移：发起/刷新统一走 `freeze_review()` 且不泄露历史原文，服务端校验 `snapshot_version` 与 `content_hash`（409 冲突保护），同文重复摘录转人工复核。",
        "- Word 文档域保真与审查修复：统一 `document_fields.py` 保留封面/页眉页脚既有域并兼容 `DOCPROPERTY Pages`；修复公开发布凭据扫描误报、多段提示块嵌套、BOM 哈希错配、多章删除恢复、未初始化 `changeEvent` 及多窗口 `recent.json` 写入竞态。",
        "- 沿用跨模板导出样式与源列表编号保真、独立 `_index.md` 阅读顺序、Word COM 探测韧性与退出防护、模板样式映射记忆及后台异步自升级。",
        "- 沿用单行紧凑顶栏、跨目录文档选择器与同窗热切换、Git 工作树保护与两档渐进式导出确认。",
        "- 大型 Word 文档 → Markdown 章节项目，可编辑、校验并可靠重建为 Word。",
        "- 自包含桌面应用与事务化项目导入；受保护的校验、Word 刷新与原子发布管线。",
        "- 按用户安装、升级与非破坏性卸载。",
        "",
        "## 已知限制",
        "- 正式合并需要交互式 Windows 会话与 Microsoft Word（诊断构建无需 Word）。",
        "- 旧版专用（需求/详细设计）项目可读取与构建，并提供迁移为通用项目的能力。",
        "",
        "## 升级与回滚",
        "- 升级使用相同 AppId 与安装目录，自动关闭旧进程后覆盖。",
        "- 公共版与内部旧版使用不同 AppId/目录，可并存、独立卸载。",
        "- 旧设置（窗口几何、最近项目）在首次启动时只读迁移，旧值保留便于回滚。",
        "",
    ])

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines), encoding="utf-8")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="生成可审计发布说明")
    parser.add_argument("--output", required=True)
    parser.add_argument("--setup-exe", default=None)
    parser.add_argument("--sbom", default=None)
    args = parser.parse_args()
    generate_release_notes(
        Path(args.output),
        Path(args.setup_exe) if args.setup_exe else None,
        Path(args.sbom) if args.sbom else None,
    )
    print("发布说明已生成: {0}".format(args.output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
