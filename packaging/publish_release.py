"""GitLab Release 手动发布与资产同步脚本。

项目规范（docs/release/06-gitlab-release-specification.md）：
内网 GitLab (http://192.168.0.242:8899/aigc/dr-management/ai-application/doc-tool) 的正式 Release 统一通过本脚本
手动执行上传与发布，无需依赖或等待 GitLab CI 流水线。

使用方式：
    python packaging/publish_release.py                # 上传本地已打包资产并发布 Release
    python packaging/publish_release.py --from-github  # 从 GitHub Release 同步资产后发布到 GitLab
    python packaging/publish_release.py --release-only # 仅创建/更新 Release 说明文档（无需二进制资产）
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _force_utf8_stdio() -> None:
    """在非 UTF-8 控制台下强制使用 UTF-8 输出，避免打印中文时触发 UnicodeEncodeError。"""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_force_utf8_stdio()

# 内网 GitLab 地址与项目信息一律由环境变量注入，避免把内部主机名/项目 id 固化进源码。
GITLAB_BASE = os.getenv("GITLAB_BASE", "http://192.168.0.242:8899").rstrip("/")
PROJECT_PATH = os.getenv("GITLAB_PROJECT_PATH", "aigc/dr-management/ai-application/doc-tool")
PROJECT_ID_RAW = os.getenv("GITLAB_PROJECT_ID", "119")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from doc_tool.domain.branding import PUBLIC_URL
from doc_tool.domain.version import APP_VERSION
VERSION = APP_VERSION
TAG_NAME = "v" + VERSION
PACKAGE_NAME = "DocTool"


def get_gitlab_base() -> str:
    """返回 GitLab 基础 URL；未配置时给出明确报错。"""
    base = os.getenv("GITLAB_BASE", GITLAB_BASE).rstrip("/")
    if not base:
        raise RuntimeError("请设置 GITLAB_BASE 环境变量（GitLab 实例地址，如 http://gitlab.example.internal:8899）")
    return base


def get_project_id() -> int:
    """返回 GitLab 项目 id；未配置时给出明确报错。"""
    raw = os.getenv("GITLAB_PROJECT_ID", PROJECT_ID_RAW).strip()
    if not raw:
        raise RuntimeError("请设置 GITLAB_PROJECT_ID 环境变量（GitLab 项目 id）")
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(f"GITLAB_PROJECT_ID 环境变量值无效（必须为整数）：{raw}")


def get_project_path() -> str:
    """返回 GitLab 项目路径；未配置时给出明确报错。"""
    path = os.getenv("GITLAB_PROJECT_PATH", PROJECT_PATH).strip("/")
    if not path:
        raise RuntimeError("请设置 GITLAB_PROJECT_PATH 环境变量（GitLab 项目路径，如 aigc/dr-management/ai-application/doc-tool）")
    return path


PROJECT_ID = int(PROJECT_ID_RAW) if PROJECT_ID_RAW.strip().isdigit() else 0


def github_release_api_url(version: str) -> str:
    """由 branding.PUBLIC_URL 推导 GitHub Release API 地址，仓库地址只保留一处真源。"""
    repo_path = urllib.parse.urlsplit(PUBLIC_URL).path.strip("/")
    owner, _, repo = repo_path.partition("/")
    repo = repo[:-4] if repo.endswith(".git") else repo
    if not owner or not repo or "/" in repo:
        raise RuntimeError(f"无法从 PUBLIC_URL 解析 GitHub 仓库：{PUBLIC_URL}")
    return f"https://api.github.com/repos/{owner}/{repo}/releases/tags/v{version}"


def get_token() -> str:
    token = os.getenv("GITLAB_TOKEN")
    if not token:
        for arg in sys.argv[1:]:
            if not arg.startswith("-"):
                token = arg
                break
    if not token:
        token_file = Path(__file__).resolve().parent.parent / ".gitlab_token"
        if token_file.exists():
            token = token_file.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError("请设置 GITLAB_TOKEN 环境变量，或在根目录创建 .gitlab_token，或通过命令行参数传入 Token")
    return token


def ensure_release_assets(out_dir: str, version: str) -> list[str]:
    """若本地缺少发布资产或指定了 --from-github，则自动从 GitHub Release 下载同步。

    返回同步后仍缺失的必需资产文件名；调用方据此决定是否中止发布。
    """
    required = [
        f"DocTool-Setup-{version}.exe",
        f"DocTool-Setup-{version}.exe.sha256",
        f"DocTool-{version}-portable.zip",
        f"DocTool-{version}-portable.zip.sha256",
        f"DocTool-{version}-sbom.txt",
        f"DocTool-{version}.cdx.json",
        f"DocTool-{version}.spdx.json",
        "latest.json",
    ]

    def _missing() -> list[str]:
        return [f for f in required if not os.path.exists(os.path.join(out_dir, f))]

    missing = _missing()
    sync_requested = "--from-github" in sys.argv or "--sync" in sys.argv
    if not missing and not sync_requested:
        return []

    print(f"正在从 GitHub Release v{version} 同步发布资产...", flush=True)
    api_url = github_release_api_url(version)
    try:
        req = urllib.request.Request(api_url, headers={"User-Agent": "doc-tool-sync"})
        rel_data = json.loads(urllib.request.urlopen(req).read())
        for asset in rel_data.get("assets", []):
            name = asset["name"]
            url = asset["browser_download_url"]
            dest = os.path.join(out_dir, name)
            if os.path.exists(dest) and os.path.getsize(dest) == asset["size"] and not sync_requested:
                continue
            print(f"  下载 {name} ({asset['size'] / (1024*1024):.1f} MB)...", flush=True)
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "doc-tool-sync"})) as resp, open(dest, "wb") as f:
                while chunk := resp.read(1024 * 1024):
                    f.write(chunk)
        notes_dest = os.path.join(out_dir, "release-notes.md")
        if rel_data.get("body"):
            with open(notes_dest, "w", encoding="utf-8") as f:
                f.write(rel_data["body"])
        print("GitHub Release 资产同步完成。", flush=True)
    except Exception as e:
        print(f"从 GitHub 同步资产提示（若本地已有产物将直接使用）: {e}", flush=True)
    return _missing()


def calc_sha256(filepath: str) -> str:
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest().upper()


def upload_file(token: str, filename: str, filepath: str) -> None:
    base = get_gitlab_base()
    project_id = get_project_id()
    url = f"{base}/api/v4/projects/{project_id}/packages/generic/{PACKAGE_NAME}/{VERSION}/{filename}"
    size_mb = os.path.getsize(filepath) / (1024 * 1024)
    print(f"正在上传 {filename} ({size_mb:.1f} MB)...", flush=True)

    with open(filepath, "rb") as f:
        data = f.read()

    req = urllib.request.Request(
        url,
        data=data,
        headers={"PRIVATE-TOKEN": token},
        method="PUT",
    )
    with urllib.request.urlopen(req) as resp:
        if resp.status not in (200, 201):
            raise RuntimeError(f"上传失败: {resp.status} {resp.read()}")
    print(f"  上传完成: {filename}")


def get_package_files(token: str) -> list[dict]:
    base = get_gitlab_base()
    project_id = get_project_id()
    # 1. 获取 package_id
    url = f"{base}/api/v4/projects/{project_id}/packages?package_name={PACKAGE_NAME}"
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})
    with urllib.request.urlopen(req) as resp:
        pkgs = json.loads(resp.read())

    pkg_id = None
    for p in pkgs:
        if p.get("name") == PACKAGE_NAME and p.get("version") == VERSION:
            pkg_id = p["id"]
            break

    if pkg_id is None:
        raise RuntimeError(f"未找到 Package {PACKAGE_NAME} {VERSION}")

    # 2. 获取 package_files
    url = f"{base}/api/v4/projects/{project_id}/packages/{pkg_id}/package_files"
    req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())



def sync_release_links(token: str, base: str, project_id: str, tag_name: str, links: list[dict]) -> None:
    """确保 Release 的资产链接在 GitLab Release Assets 中正确挂载。"""
    existing_url = f"{base}/api/v4/projects/{project_id}/releases/{tag_name}/assets/links"
    req = urllib.request.Request(existing_url, headers={"PRIVATE-TOKEN": token})
    try:
        with urllib.request.urlopen(req) as resp:
            existing_links = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"获取已存在 Release links 失败: {e}", flush=True)
        existing_links = []

    existing_by_url = {item["url"]: item for item in existing_links}
    existing_by_name = {item["name"]: item for item in existing_links}

    for link in links:
        url = link["url"]
        name = link["name"]
        link_type = link.get("link_type", "package")

        if item := existing_by_name.get(name):
            if item["url"] == url:
                print(f"  Release 资产已就绪: {name}", flush=True)
                continue
            del_url = f"{existing_url}/{item['id']}"
            del_req = urllib.request.Request(del_url, headers={"PRIVATE-TOKEN": token}, method="DELETE")
            try:
                urllib.request.urlopen(del_req)
            except Exception:
                pass
        elif item := existing_by_url.get(url):
            del_url = f"{existing_url}/{item['id']}"
            del_req = urllib.request.Request(del_url, headers={"PRIVATE-TOKEN": token}, method="DELETE")
            try:
                urllib.request.urlopen(del_req)
            except Exception:
                pass

        post_payload = {
            "name": name,
            "url": url,
            "link_type": link_type,
        }
        post_req = urllib.request.Request(
            existing_url,
            data=json.dumps(post_payload).encode("utf-8"),
            headers={"PRIVATE-TOKEN": token, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(post_req) as resp:
                created = json.loads(resp.read().decode("utf-8"))
                print(f"  已成功挂载 Release 资产: {name} (id={created.get('id')})", flush=True)
        except Exception as e:
            print(f"  挂载 Release 资产失败 {name}: {e}", flush=True)

def create_or_update_release(token: str, description: str, links: list[dict]) -> dict:
    base = get_gitlab_base()
    project_id = get_project_id()
    url = f"{base}/api/v4/projects/{project_id}/releases"
    payload = {
        "name": TAG_NAME,
        "tag_name": TAG_NAME,
        "description": description,
        "assets": {"links": links},
    }
    data = json.dumps(payload).encode("utf-8")

    # 检查是否已存在
    check_url = f"{base}/api/v4/projects/{project_id}/releases/{TAG_NAME}"
    try:
        req = urllib.request.Request(check_url, headers={"PRIVATE-TOKEN": token})
        with urllib.request.urlopen(req) as resp:
            exists = resp.status == 200
    except urllib.error.HTTPError as e:
        exists = e.code != 404

    if exists:
        print(f"Release {TAG_NAME} 已存在，正在更新...", flush=True)
        # 更新 release
        put_payload = {"name": TAG_NAME, "description": description}
        req = urllib.request.Request(
            check_url,
            data=json.dumps(put_payload).encode("utf-8"),
            headers={"PRIVATE-TOKEN": token, "Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(req) as resp:
            rel = json.loads(resp.read().decode("utf-8"))
    else:
        print(f"正在创建 Release {TAG_NAME}...", flush=True)
        req = urllib.request.Request(
            url,
            data=data,
            headers={"PRIVATE-TOKEN": token, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            rel = json.loads(resp.read().decode("utf-8"))

    if links:
        print("正在同步挂载 Release 资产下载链接...", flush=True)
        sync_release_links(token, base, project_id, TAG_NAME, links)

    return rel


def main():
    _force_utf8_stdio()
    token = get_token()
    base = get_gitlab_base()
    project_id = get_project_id()
    project_path = get_project_path()
    global GITLAB_BASE, PROJECT_ID, PROJECT_PATH
    GITLAB_BASE = base
    PROJECT_ID = project_id
    PROJECT_PATH = project_path
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from doc_tool.domain.version import get_commit_id
    commit_sha = get_commit_id()[:7]
    out_dir = os.path.join(repo_root, "packaging", "Output")
    release_only = "--release-only" in sys.argv
    missing_assets = ensure_release_assets(out_dir, VERSION)
    if missing_assets and not release_only:
        print("缺少必需的发布资产，拒绝创建空版本 Release：", flush=True)
        for name in missing_assets:
            print(f"  - {name}", flush=True)
        print("请先完成打包，或加 --release-only 仅更新发布说明后重试。", flush=True)
        raise SystemExit(1)

    files_to_upload = [
        (f"DocTool-Setup-{VERSION}.exe", os.path.join(out_dir, f"DocTool-Setup-{VERSION}.exe")),
        (f"DocTool-Setup-{VERSION}.exe.sha256", os.path.join(out_dir, f"DocTool-Setup-{VERSION}.exe.sha256")),
        (f"DocTool-{VERSION}-portable.zip", os.path.join(out_dir, f"DocTool-{VERSION}-portable.zip")),
        (f"DocTool-{VERSION}-portable.zip.sha256", os.path.join(out_dir, f"DocTool-{VERSION}-portable.zip.sha256")),
        (f"DocTool-{VERSION}-sbom.txt", os.path.join(out_dir, f"DocTool-{VERSION}-sbom.txt")),
        (f"DocTool-{VERSION}.cdx.json", os.path.join(out_dir, f"DocTool-{VERSION}.cdx.json")),
        (f"DocTool-{VERSION}.spdx.json", os.path.join(out_dir, f"DocTool-{VERSION}.spdx.json")),
        ("latest.json", os.path.join(out_dir, "latest.json")),
    ]

    signing_dir = os.environ.get("CODE_SIGNING_DIR") or os.path.expanduser("~/.doctool/signing")
    cer_path = os.path.join(signing_dir, "codesign.cer")
    if os.path.exists(cer_path):
        files_to_upload.append(("codesign.cer", cer_path))

    existing_files = [item for item in files_to_upload if os.path.exists(item[1])]
    latest_path = os.path.join(out_dir, "latest.json")
    if not release_only and os.path.exists(latest_path):
        try:
            with open(latest_path, "r", encoding="utf-8") as handle:
                latest_data = json.load(handle)
        except (OSError, ValueError) as exc:
            raise SystemExit(f"latest.json 无法解析，拒绝发布：{exc}")
        latest_version = str(latest_data.get("version") or "")
        if latest_version != VERSION:
            raise SystemExit(
                f"latest.json 记录的版本为 {latest_version or '（空）'}，与本次发布版本 {VERSION} 不一致；"
                "请先执行 python packaging/generate_latest_json.py --output packaging/Output/latest.json 重新生成。"
            )
    links = []

    if not release_only and existing_files:
        for name, path in existing_files:
            upload_file(token, name, path)
        try:
            package_files = get_package_files(token)
            name_to_file = {f["file_name"]: f for f in package_files}
            exe_file = name_to_file.get(f"DocTool-Setup-{VERSION}.exe")
            zip_file = name_to_file.get(f"DocTool-{VERSION}-portable.zip")
            exe_mb = f"{exe_file['size'] / (1024 * 1024):.1f}" if exe_file else "45.7"
            zip_mb = f"{zip_file['size'] / (1024 * 1024):.1f}" if zip_file else "73.0"

            link_specs = [
                (f"DocTool-Setup-{VERSION}.exe", f"DocTool-Setup-{VERSION}.exe（Windows 安装包，{exe_mb} MB）", "package"),
                (f"DocTool-Setup-{VERSION}.exe.sha256", "安装包 SHA-256 校验和", "other"),
                (f"DocTool-{VERSION}-portable.zip", f"DocTool-{VERSION}-portable.zip（免安装便携版，{zip_mb} MB）", "package"),
                (f"DocTool-{VERSION}-portable.zip.sha256", "便携版 SHA-256 校验和", "other"),
                (f"DocTool-{VERSION}-sbom.txt", "依赖物料清单 SBOM", "other"),
                (f"DocTool-{VERSION}.cdx.json", "CycloneDX SBOM (JSON)", "other"),
                (f"DocTool-{VERSION}.spdx.json", "SPDX SBOM (JSON)", "other"),
                ("latest.json", "latest.json（客户端更新元数据）", "other"),
                ("codesign.cer", "codesign.cer（公司证书公钥）", "other"),
            ]
            for item in link_specs:
                filename = item[0]
                display_name = item[1]
                link_type = item[2] if len(item) > 2 else "other"
                if pkg_file := name_to_file.get(filename):
                    url = f"{base}/{project_path}/-/package_files/{pkg_file['id']}/download"
                    links.append({
                        "name": display_name,
                        "url": url,
                        "direct_asset_url": url,
                        "link_type": link_type,
                        "filename": filename,
                        "size": pkg_file.get("size", 0),
                    })
        except Exception as exc:
            print(f"获取 Package 资产链接提示: {exc}")
    else:
        print("提示: 当前为 Release 说明发布模式或本地暂无产物，跳过资产包上传。")
    if not links:
        try:
            package_files = get_package_files(token)
            name_to_file = {f["file_name"]: f for f in package_files}
            exe_file = name_to_file.get(f"DocTool-Setup-{VERSION}.exe")
            zip_file = name_to_file.get(f"DocTool-{VERSION}-portable.zip")
            exe_mb = f"{exe_file['size'] / (1024 * 1024):.1f}" if exe_file else "45.7"
            zip_mb = f"{zip_file['size'] / (1024 * 1024):.1f}" if zip_file else "73.0"
            link_specs = [
                (f"DocTool-Setup-{VERSION}.exe", f"DocTool-Setup-{VERSION}.exe（Windows 安装包，{exe_mb} MB）", "package"),
                (f"DocTool-Setup-{VERSION}.exe.sha256", "安装包 SHA-256 校验和", "other"),
                (f"DocTool-{VERSION}-portable.zip", f"DocTool-{VERSION}-portable.zip（免安装便携版，{zip_mb} MB）", "package"),
                (f"DocTool-{VERSION}-portable.zip.sha256", "便携版 SHA-256 校验和", "other"),
                (f"DocTool-{VERSION}-sbom.txt", "依赖物料清单 SBOM", "other"),
                (f"DocTool-{VERSION}.cdx.json", "CycloneDX SBOM (JSON)", "other"),
                (f"DocTool-{VERSION}.spdx.json", "SPDX SBOM (JSON)", "other"),
                ("latest.json", "latest.json（客户端更新元数据）", "other"),
                ("codesign.cer", "codesign.cer（公司证书公钥）", "other"),
            ]
            for item in link_specs:
                filename = item[0]
                display_name = item[1]
                link_type = item[2] if len(item) > 2 else "other"
                if pkg_file := name_to_file.get(filename):
                    url = f"{base}/{project_path}/-/package_files/{pkg_file['id']}/download"
                    links.append({
                        "name": display_name,
                        "url": url,
                        "direct_asset_url": url,
                        "link_type": link_type,
                        "filename": filename,
                        "size": pkg_file.get("size", 0),
                    })
        except Exception as exc:
            print(f"回填 Package 资产链接提示: {exc}", flush=True)


    setup_file = os.path.join(out_dir, f"DocTool-Setup-{VERSION}.exe")
    setup_sha = calc_sha256(setup_file) if os.path.exists(setup_file) else "待构建生成"
    portable_file = os.path.join(out_dir, f"DocTool-{VERSION}-portable.zip")
    portable_sha = calc_sha256(portable_file) if os.path.exists(portable_file) else "待构建生成"

    notes_path = os.path.join(out_dir, "release-notes.md")
    if os.path.exists(notes_path) and os.path.getsize(notes_path) > 50:
        with open(notes_path, "r", encoding="utf-8") as f:
            description = f.read().strip()
    else:
        description = f"""# Doc Tool v{VERSION}

公司内部文档维护工具：把大型 Word 文档转成可维护、可审查、可可靠重建的 Markdown 项目，编辑完成后一键重建正式 DOCX 交付物。

## 亮点更新（{VERSION}）

- 多版本本地历史与独立回收记录、只读交付历史浏览与章节比较。
- 模板填充命名预设/最近任务、共享预检与默认兜底、显式严格检查。
- 当前缓冲大纲统计、研发片段库、图片引用批量修复与离线只读 HTML 包。

- **代码全量审计与缺陷修复**：
  - 修复 `roundtrip` 错误分类及手动前缀过滤逻辑；
  - 规范化 `open_project` 路径检查与 `add_recent_project` 跨平台路径大小写去重；
  - 修复 `WindowRegistry` 空路径匹配漏洞；
  - 完善 `ProjectManifest` 模式验证与兼容性边界处理。
- **Word 与修订记录兼容性增强**：
  - 增强修订表识别打分算法（`score_revision_header_row`），精准识别各类复杂 Word 修订历史表格；
  - 提升 `extract_revision_record` 对换行、合并单元格与尾部空行的解析鲁棒性；
  - 补充 `scripts/tests/test_audit_fixes.py` 与 `test_revision_compatibility.py` 全量回归测试。

## 历史更新（2.5.1）

- **格式检查规则分类检索与批量一键修复**：
  - 问题检查面板（LintPanel）新增规则大类分类下拉框，带当前规则数量动态统计；
  - 增强严重度多维级联筛选与多词空格分词求交，支持同时按大类、中文规则名与描述即时模糊检索；
  - 底部操作栏新增「⚡ 修复当前筛选」与右键批量修复当前筛选条目，大幅提升大规模文档质检效率；
  - 校验报告默认唤起内置交互式报告查看器（ValidationReportViewer），支持段落收敛与定位。
- **项目加载非阻塞优化与平滑交互体验**：
  - 项目加载遮罩（ProjectLoadingOverlay）淡出动画顺畅不卡死，淡出瞬间激活鼠标穿透，彻底杜绝点击假死；
  - 后台任务并发预热 Git/SVN 版本控制与分支检测信息，消除打开项目时主线程同步执行 Git 命令造成的界面冻结；
  - 本地快照新增 `has_baseline` 状态精准区分，彻底修复新建项目首个文件被误吞为基线的问题；
  - 未保存草稿恢复弹窗改为异步延迟调度，避免与加载遮罩冲突定格。
- **全仓代码审查与发布稳定性加固**：
  - 修复 Mermaid 复杂语法校验分支的闭合误报断点；
  - 强化 GitLab 发布脚本门禁与异常处理，保障自动化发布稳定可靠；
  - 新增超链接自愈工具脚本（`scripts/autolink_revision_record.py`）与完备测试套件。

## 历史更新（2.5.0）

- **Word 导入向导大纲树实时预览与格式安全拦截**：
  - 样式映射步骤引入实时大纲树预览（`generate_preview_heading_tree` / `HeadingPreviewWidget`），支持各级标题层级即时诊断、空标题与跳级拦截；
  - 样式普查展示正文样例文本（`sample_text`），直观区分标题与正文样式；
  - 严密拦截伪装成 `.docx` 的旧版 Word 97-2003 二进制 `.doc` 文件（前8字节魔数精准识别），提供友好修复引导；
  - 首次导入支持阶段事件（`ImportStageEvent`）回调，向导平滑呈现解包、解析、清洗、骨架生成实时进度。
- **离线 PDF 工具箱新增页面重排与高级参数配置**：
  - 扩展至 15 项常用离线 PDF 工具，新增「页面重排（reorder）」工具：支持倒序反转（`reverse`）、奇偶分组（`odd-even` / `even-odd`）、自定义序列与连续范围；
  - 深度补齐高级配置：图片转 PDF 页面尺寸/边距/方向、压缩级别与图像重采样质量、水印旋转/透明度/精确坐标定位等；
  - CLI 命令行同步支持页面重排与高级参数。
- **文档互转界面交互升级与文件签名安全防呆**：
  - 互转对话框重构为交互式表格清单，支持多文件拖放与列表管理、每项独立选择目标格式与全局批量覆盖；
  - 文件签名防呆拦截：基于文件头特征严格拦截伪装成文档的 Windows PE 可执行文件（MZ 特征）、假扩展名及 0 字节空文件；
  - 转换完成后支持一键定位并打开产物目录。
- **首页任务页体验升级与 Docs-as-Code 流水线引导**：
  - 新增 Docs-as-Code 3 步流水线引导条（导入拆解 → 协同撰写 → 规范出稿）与全局命令面板（Ctrl+K）快捷入口；
  - 最近项目列表支持实时关键字过滤、在文件资源管理器中定位、复制绝对路径、快速移除与失效项目标记；
  - 文档互转与 PDF 工具箱卡片增加功能直达胶囊（Pill），项目条增加保存并关闭项目（Ctrl+Shift+W）安全返回主页；
  - 页面支持响应式滚动排版，完美适配小屏幕与副屏显示。
- **命令面板条目委托修复**：
  - 修复 `PaletteItemDelegate` 状态标志属性访问偶发异常，保障多分辨率与高 DPI 下平滑渲染。

## 历史更新（2.4.0）

- **Mermaid 极速矢量预览与沉浸式大图查看器（Lightbox）**：
  - 引入 `want_png=False` 纯矢量 SVG 极速预览模式，跳过 CPU/Chromium 3x PNG 光栅化，实现毫秒级预览响应；
  - 增强图表语法兼容：支持 sequenceDiagram 小写 `note over`、虚线文字连线（`-. text .->`）与链式标签连线；
  - 新增 `DiagramViewer` 架构图/大图沉浸式交互查看器（Lightbox），支持平移抓手、滚轮缩放、双击还原及跳转至 Markdown 源码行；
  - Mermaid 编辑器对话框增加画布缩放、窗口自适应与 1:1 显示控制。
- **现代 Web 预览与编辑器双向联动**：
  - 新增基于 QWebEngineView + marked.js + mermaid.min.js 的现代前端预览引擎，原生支持全量官方 Mermaid 语法与主线程零卡顿；
  - 编辑器支持延迟预览（`lazy_preview`）与按需渲染（`ensure_preview_rendered`），大幅优化多文件同时打开速度；
  - 实现精准双向定位：预览标题反向定位编辑器源码行并高亮闪烁（`jump_to_heading`），Mermaid 图表反向定位源码。
- **异步操作加载遮罩（OperationLoadingOverlay & AsyncOperationWorker）**：
  - 为版本控制（Git/SVN）等耗时操作提供 60 FPS 渐变加载旋转指示器与模态防连击，杜绝主线程冻结；
  - 重构 `ProjectLoadingOverlay` 项目加载遮罩：增加步进药丸胶囊指示、进度条、平滑淡出动画及 Esc/跳过等待支持。
- **版本控制与改动比对体验**：
  - 改动面板支持统一差异（Unified diff）与分栏比对（Side-by-side diff）双视图切换；
  - 支持行内词级/字符级差异高亮；
  - 新建分支对话框支持选择基准分支与常用前缀胶囊（feature/, fix/, docs/ 等）。
- **文档质检与一键自动修复**：
  - 引入 `path_natural_sort_key` 自然排序键（1.2 排在 1.10 前，第2章在第10章前）；
  - 新增 `heading_format` 规则并支持标题空格、空标题、未闭合代码块一键自动修复。
- **Word 内核排版优化**：
  - 修订记录行支持超长摘要自然跨页拆分与自动重复表头，章节名自动映射内部超链接；
  - 评审导出 DOCX 补齐中文字体（微软雅黑、Consolas、Times New Roman）与标准边距。

## 历史更新（2.3.2）

- **修复独立校验模式错配（操作 → 校验项目 / F5）**：
  - **产物刷新状态自适应**：自动探测当前 Word 产物状态（优先读取 `.state.json`，缺失时自动探测 `word/settings.xml` 内 `updateFields` 消费状态）；
  - **精准匹配对应门禁**：对正式合并生成（已由 Word 刷新）的产物自动采用刷新后语义门禁，消除 33+ 处复杂表格 OOXML 重排格式假阳性与模板样式误报；对草稿产物保持严格逐字节门禁；
  - **增强时效与产物防呆提醒**：源 Markdown 修改时间晚于产物时在日志中清晰友好提示；未生成产物时提供弹窗指引先执行构建或合并。

## 历史更新（2.3.1）

- **Mermaid 原生支持与裸流程图自愈**：
  - 原生支持 `graph TD` 语法与 Word 遗留段落注释裸流程图自愈提取。

## 历史更新（2.3.0）

- **全局命令面板与快速章节秒开（Ctrl+K / Ctrl+P）**：
  - **命令面板（Ctrl+K / Ctrl+Shift+P）**：现代化无边框居中浮层，一处聚合新建/打开项目、全部保存、正式出稿、文档全库校验、Word 逆向重新导入与环境诊断等全部核心动作，支持中英文模糊过滤与纯键盘无鼠标操控；
  - **章节秒开（Ctrl+P）**：快速遍历与智能索引项目中所有 Markdown 章节文档，提取一级标题与相对路径，支持拼音与文本关键字模糊即时过滤，回车毫秒级切页打开；
  - 针对多显示器环境副屏坐标、长路径左截断省略以及外部失焦自动关闭进行了专项排版与交互优化。
- **Markdown 表格智能编辑与管道对齐美化**：
  - **等宽管道符智能对齐**：基于 Unicode East Asian Width 自适应中英文字宽计算（汉字/全角标点计为 2 宽，ASCII 计为 1 宽），完整保留左/中/右对齐指示符（`:---:`, `---:`, `:---`）；
  - **单元格 Tab 智能导航**：光标处于表格时按 `Tab` / `Shift+Tab` 自动在单元格间跳转并高亮选中；表格末行末列按 `Tab` 自动插入新行骨架并进入首列编辑；
  - **表格一键美化（Ctrl+Alt+T / 右键菜单 / 工具栏按钮）**：连续表格智能嗅探，格式化后自动同步视口光标并完整接入撤销/重做（Undo/Redo）编辑栈。
- **实时预览区轻量代码块语法高亮**：
  - 内置零外部依赖词法高亮引擎，覆盖 Python、SQL、C/C++、Bash、JSON、YAML、HTML/XML 等常用代码语言；
  - 关键字、字符串、跨行块注释（`\"\"\"...\"\"\"`, `/*...*/`）、数值字面量（支持十六进制与二进制）精准着色，原生自适应深浅色主题；
  - 每个代码块注入行号定位锚点，支持大纲双向跳转与滚动行级同步。
- **改动评审稿导出与闭环**：
  - 支持将改动章节以修改前/修改后上下对照格式导出为会议级离线 Word 评审稿；
  - 评审包附带评审条目快照 `review_items.json`，支持公司评审单格式意见离线解析、幂等回流与章节绑定。

## 安装

- **安装版**：下载 `DocTool-Setup-{VERSION}.exe`，双击运行，按提示安装（默认安装到 `%LOCALAPPDATA%\\DocTool`，无需管理员权限）；
- **免安装便携版**：下载 `DocTool-{VERSION}-portable.zip`，解压到任意目录，首次先双击「安装证书.cmd」导入公司证书，之后双击「启动DocTool.cmd」启动。

> 遇到启动问题，双击安装目录/便携包根部的 `diagnose.cmd`，把生成的 `DocTool-diagnose.txt` 发给维护人员。

## 校验

- 安装版 SHA-256：`{setup_sha}`
- 便携版 SHA-256：`{portable_sha}`

## 构建来源

- 标签：{TAG_NAME}
- 提交：{commit_sha}（main）
- 构建环境：Windows 11 / Python 3.13 / PyInstaller 6.22.1 / Inno Setup 6

## 已知限制

- 正式合并需要交互式 Windows 会话和 Microsoft Word；
- PDF 工具箱与 Markdown 解析各项功能为纯离线本地运算，无需连网，不上传任何隐私或敏感数据；
- 未配置公司代码签名证书时产物仅限受控试点。

## 升级与回滚

- 升级使用相同 AppId 与安装目录，自动关闭旧进程后覆盖；
- 旧设置（窗口几何、最近项目）首次启动时只读迁移，旧值保留便于回滚。
"""

        # 确保正文包含资产下载直链表格与校验和
    if links and "## 下载与安装资产" not in description and "## 资产下载" not in description:
        asset_table_lines = [
            "\n\n## 下载与安装资产 (Release Assets)\n",
            "| 资产文件 | 类型 | 大小 | SHA-256 校验和 | 官方直链下载 |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
        sha_map = {
            f"DocTool-Setup-{VERSION}.exe": setup_sha,
            f"DocTool-{VERSION}-portable.zip": portable_sha,
        }
        for lk in links:
            fn = lk.get("filename", lk["name"])
            sz_bytes = lk.get("size", 0)
            sz_mb = f"{sz_bytes / (1024 * 1024):.1f} MB" if sz_bytes > 1024*1024 else (f"{max(1, sz_bytes // 1024)} KB" if sz_bytes > 0 else "-")
            sha = sha_map.get(fn, "-")
            if len(sha) > 16:
                sha = f"`{sha[:8]}...{sha[-8:]}`"
            type_label = lk['name'].split("（")[0]
            asset_table_lines.append(f"| `{fn}` | {type_label} | {sz_mb} | {sha} | [直接下载]({lk['url']}) |")
        description += "\n" + "\n".join(asset_table_lines) + "\n"

    if not links and not release_only:
        raise SystemExit("未上传任何发布资产，拒绝创建空版本 Release")
    rel = create_or_update_release(token, description, links)
    print("\nRelease 发布成功！")
    print(f"Release URL: {base}/{project_path}/-/releases/{TAG_NAME}")


if __name__ == "__main__":
    main()
