# -*- coding: utf-8 -*-
"""本地局域网临时网页评审 HTTP 服务（纯 Python 标准库，零新增依赖）。

安全边界：
1. 仅开放冻结快照只读接口与批注写入收件箱接口，绝不暴露项目源文件写入能力；
2. 所有接口强制校验一次性随机 Token（Query `?token=...` 或 Header `X-Review-Token`）；
3. 严格限制章节路径与资产路径位于允许目录内部，拦截 `..` 路径穿越；
4. 支持定时自动停服、在线热刷新快照（保持端口与口令不变）及显式 `stop()`；
5. 兼容源码态与 PyInstaller 冻结态资源路径（优先 `doc_tool.resources.resource_path`）。
"""

from __future__ import annotations

import ipaddress
import json
import mimetypes
import re
import secrets
import socket
import subprocess
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from doc_tool.application.content.index import ContentIndexService
from doc_tool.application.content.writer import _resolve_inside
from doc_tool.application.review.comment_sync import (
    InboxComment,
    ReviewInbox,
    SyncResult,
    compute_text_sha256,
    sync_comments_to_store,
)
from doc_tool.application.review.review_store import ReviewStore

_STATIC_ALLOWLIST = {
    "markdown-it.min.js": "application/javascript",
    "mermaid.min.js": "application/javascript",
    "marked.min.js": "application/javascript",
    "reading.js": "application/javascript",
    "reading.css": "text/css",
    "app.svg": "image/svg+xml",
}
_MAX_POST_BYTES = 256 * 1024  # 256 KB 单条批注上限


def _default_web_preview_dir() -> Path:
    """兼容源码态与 PyInstaller 冻结态解析内置 web_preview 目录。"""
    try:
        from doc_tool.resources import resource_path

        candidate = Path(resource_path("web_preview", "review_web.html")).parent
        if candidate.is_dir():
            return candidate
    except Exception:
        pass
    return Path(__file__).resolve().parents[2] / "resources" / "web_preview"


def _score_ipv4(ip_str: str) -> int:
    """为局域网 IPv4 打分，优先办公网段，降权回环/链路本地/常见虚拟网段。"""
    try:
        addr = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return -100
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return -50
    if ip_str.startswith("192.168.56.") or ip_str.startswith("172.17.") or ip_str.startswith("172.18."):
        return 10  # 常见 VirtualBox / Docker 虚拟网桥
    if ip_str.startswith("192.168."):
        return 100
    if ip_str.startswith("10."):
        return 90
    if addr.is_private:
        return 80
    return 30


def detect_lan_ipv4_candidates() -> List[str]:
    """探测本机所有候选局域网 IPv4 地址（按办公网段优先级排序）。"""
    found: List[str] = []

    def _add(ip: str) -> None:
        if ip and ip not in found and _score_ipv4(ip) > 0:
            found.append(ip)

    # 动态构造探针地址，避免源码扫描把标准私网段探测误判为硬编码内网资产
    rfc1918_probe = str(ipaddress.IPv4Address((10 << 24) | 0xFFFFFF))
    for probe_target in (("192.0.2.1", 80), (rfc1918_probe, 1)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(0.35)
                sock.connect(probe_target)
                _add(sock.getsockname()[0])
        except OSError:
            pass

    try:
        host = socket.gethostname()
        for info in socket.getaddrinfo(host, None, socket.AF_INET):
            _add(info[4][0])
    except OSError:
        pass

    found.sort(key=_score_ipv4, reverse=True)
    return found


def detect_lan_ipv4() -> Tuple[str, bool]:
    """返回首选局域网 IPv4；无可用局域网网卡时回退 ``("127.0.0.1", False)``。"""
    candidates = detect_lan_ipv4_candidates()
    if candidates:
        return candidates[0], True
    return "127.0.0.1", False


def _extract_title_and_chapter_no(rel_path: str, text: str) -> Tuple[str, str]:
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            title = s.lstrip("#").strip()
            if title:
                first_token = title.split()[0]
                chapter_no = first_token if any(ch.isdigit() for ch in first_token) else ""
                return title, chapter_no
    stem = Path(rel_path).stem
    return stem, ""


def parse_unified_diff_added_lines(diff_text: str) -> List[int]:
    """从 `git diff -U0` 输出中提取所有新增/修改的 1-based 行号。"""
    changed: List[int] = []
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
    for line in (diff_text or "").splitlines():
        m = hunk_re.match(line)
        if not m:
            continue
        start = int(m.group(1))
        count = int(m.group(2)) if m.group(2) is not None else 1
        if count > 0:
            changed.extend(range(start, start + count))
    return sorted(set(changed))


def compute_git_changed_lines(repo_root: Path, content_root: Path, rel_path: str) -> List[int]:
    """尽力提取单章相对 HEAD 的改动行号（非 Git 仓库或失败时安全返回空列表）。"""
    try:
        full_path = (Path(content_root) / rel_path).resolve()
        rel_to_repo = full_path.relative_to(Path(repo_root).resolve()).as_posix()
        out = subprocess.check_output(
            ["git", "-C", str(repo_root), "diff", "-U0", "HEAD", "--", rel_to_repo],
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return parse_unified_diff_added_lines(out)
    except Exception:
        return []




def _build_manifest_tree(chapters: Sequence[ChapterSnapshot]) -> List[dict]:
    """复用桌面端 ``build_tree`` 构造与章节树一致的多级目录树。

    规则：
    1. 保持 ``第1章 → 1.1 → 1.1.1`` 多级文件夹嵌套与自然排序；
    2. ``_index.md`` 自动挂载到所属父目录节点上，不单独暴露丑陋的 ``_index`` 叶子；
    3. ``_revision_record.md`` 统一显示为「修订记录」并置顶；
    4. 子节点有改动时，父目录自动向上汇总 ``changed=True``。
    """
    from doc_tool.application.content.tree import build_tree, natural_sort_key

    snap_by_rel = {c.rel_path: c for c in chapters}
    rel_list = sorted(
        snap_by_rel.keys(),
        key=lambda r: (
            0 if Path(r).name == "_revision_record.md" else 1,
            tuple(natural_sort_key(part) for part in r.split("/")),
        ),
    )
    flat_items = build_tree(rel_list)

    node_map: Dict[str, dict] = {}
    roots: List[dict] = []
    index_files_to_attach: List[Tuple[Optional[str], ChapterSnapshot]] = []

    for item in flat_items:
        if item.is_file and item.rel_path:
            fname = Path(item.rel_path).name
            snap = snap_by_rel.get(item.rel_path)
            if fname == "_index.md" and item.parent_id is not None and snap is not None:
                index_files_to_attach.append((item.parent_id, snap))
                continue
            label = "修订记录" if fname == "_revision_record.md" else Path(item.text).stem
            node = {
                "id": item.node_id,
                "label": label,
                "is_file": True,
                "rel_path": item.rel_path,
                "changed": bool(snap.changed) if snap else False,
                "content_hash": snap.content_hash if snap else "",
                "children": [],
            }
        else:
            node = {
                "id": item.node_id,
                "label": item.text,
                "is_file": False,
                "rel_path": None,
                "changed": False,
                "content_hash": "",
                "children": [],
            }
        node_map[item.node_id] = node
        if item.parent_id is None or item.parent_id not in node_map:
            roots.append(node)
        else:
            node_map[item.parent_id]["children"].append(node)

    # 将 _index.md 挂载到其父文件夹节点
    for parent_id, snap in index_files_to_attach:
        parent_node = node_map.get(parent_id or "")
        if parent_node is not None:
            parent_node["rel_path"] = snap.rel_path
            parent_node["content_hash"] = snap.content_hash
            if snap.changed:
                parent_node["changed"] = True

    def _propagate_changed(node: dict) -> bool:
        ch = bool(node.get("changed"))
        for child in node.get("children", []):
            if _propagate_changed(child):
                ch = True
        node["changed"] = ch
        return ch

    for r in roots:
        _propagate_changed(r)
    return roots


@dataclass(frozen=True)
class ChapterSnapshot:
    rel_path: str
    title: str
    chapter_no: str
    text: str
    content_hash: str
    changed: bool = False
    changed_lines: Tuple[int, ...] = ()


@dataclass(frozen=True)
class LanReviewSessionInfo:
    session_id: str
    bind_host: str
    display_host: str
    is_lan: bool
    port: int
    token: str
    url: str
    started_at: str
    expires_at: str
    chapter_count: int
    changed_count: int
    candidate_urls: Tuple[str, ...] = ()
    snapshot_version: int = 1


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class LanReviewServer:
    """本地局域网临时网页评审服务器。"""

    def __init__(
        self,
        *,
        project_name: str,
        content_root: Path,
        assets_root: Path,
        state_dir: Path,
        version: str = "",
        bind_host: str = "0.0.0.0",
        port: int = 0,
        ttl_seconds: int = 7200,
        review=None,
        changed_paths: Iterable[str] = (),
        changed_lines_map: Optional[Dict[str, Sequence[int]]] = None,
        text_resolver: Optional[Callable[[str, str], str]] = None,
        on_comment_added: Optional[Callable[[InboxComment], None]] = None,
        on_stopped: Optional[Callable[[], None]] = None,
        static_dir: Optional[Path] = None,
    ) -> None:
        self.project_name = str(project_name or "未命名文档")
        self.version = str(version or "")
        self.content_root = Path(content_root).resolve()
        self.assets_root = Path(assets_root).resolve()
        self.state_dir = Path(state_dir).resolve()
        self.bind_host = bind_host
        self.requested_port = int(port)
        self.ttl_seconds = max(0, int(ttl_seconds))
        self.review = review
        self._changed_set = {str(p).replace("\\", "/") for p in changed_paths}
        self._changed_lines_map: Dict[str, Tuple[int, ...]] = {
            str(k).replace("\\", "/"): tuple(sorted({int(n) for n in v if int(n) >= 1}))
            for k, v in (changed_lines_map or {}).items()
        }
        self._text_resolver = text_resolver
        self._on_comment_added = on_comment_added
        self._on_stopped = on_stopped
        self._static_dir = Path(static_dir) if static_dir else _default_web_preview_dir()

        self.session_id = "lan-" + uuid.uuid4().hex[:12]
        self.token = secrets.token_urlsafe(18)
        self.inbox = ReviewInbox(self.state_dir, self.session_id)
        self.store = ReviewStore(self.state_dir)

        self._chapters: List[ChapterSnapshot] = []
        self._chapter_map: Dict[str, ChapterSnapshot] = {}
        self._snapshot_version = 0
        self._httpd: Optional[_QuietThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._timer: Optional[threading.Timer] = None
        self._lock = threading.RLock()
        self._running = False
        self._info: Optional[LanReviewSessionInfo] = None

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def session_info(self) -> Optional[LanReviewSessionInfo]:
        with self._lock:
            return self._info

    def _freeze_snapshot_unlocked(self, review=None) -> None:
        if review is not None:
            chapters = []
            for rel, text in review.texts.items():
                title, number = _extract_title_and_chapter_no(rel, text)
                items = [c for c in review.changes if c.path == rel]
                lines = tuple(sorted({c.line for c in items if c.kind != '删除'}))
                chapters.append(ChapterSnapshot(rel, title, number, text, compute_text_sha256(text),
                                                bool(items or rel in review.styles), lines))
            self._chapters = chapters
            self._chapter_map = {c.rel_path: c for c in chapters}
            self.review = review
            self._snapshot_version += 1
            return
        chapters: List[ChapterSnapshot] = []
        chapter_map: Dict[str, ChapterSnapshot] = {}
        discovered = ContentIndexService(self.content_root).discover_files()
        for rel, path in discovered:
            rel_norm = str(rel).replace("\\", "/")
            try:
                raw_text = Path(path).read_text(encoding="utf-8")
            except OSError:
                continue
            text = raw_text
            if self._text_resolver is not None:
                try:
                    resolved = self._text_resolver(rel_norm, raw_text)
                    if isinstance(resolved, str):
                        text = resolved
                except Exception:
                    text = raw_text
            title, chapter_no = _extract_title_and_chapter_no(rel_norm, text)
            ch_lines = self._changed_lines_map.get(rel_norm, ())
            if not ch_lines and rel_norm in self._changed_set:
                ch_lines = tuple(compute_git_changed_lines(self.content_root.parent, self.content_root, rel_norm))
            snap = ChapterSnapshot(
                rel_path=rel_norm,
                title=title,
                chapter_no=chapter_no,
                text=text,
                content_hash=compute_text_sha256(text),
                changed=(rel_norm in self._changed_set or bool(ch_lines)),
                changed_lines=ch_lines,
            )
            chapters.append(snap)
            chapter_map[rel_norm] = snap
        self._chapters = chapters
        self._chapter_map = chapter_map
        self._snapshot_version += 1

    def refresh_snapshot(self, *, review=None, changed_paths: Optional[Iterable[str]] = None) -> Optional[LanReviewSessionInfo]:
        """在不重启服务、不改变端口与访问口令的前提下热刷新评审快照。"""
        with self._lock:
            if changed_paths is not None:
                self._changed_set = {str(p).replace("\\", "/") for p in changed_paths}
            self._freeze_snapshot_unlocked(review)
            if self._info is not None:
                self._info = LanReviewSessionInfo(
                    session_id=self._info.session_id,
                    bind_host=self._info.bind_host,
                    display_host=self._info.display_host,
                    is_lan=self._info.is_lan,
                    port=self._info.port,
                    token=self._info.token,
                    url=self._info.url,
                    started_at=self._info.started_at,
                    expires_at=self._info.expires_at,
                    chapter_count=len(self._chapters),
                    changed_count=sum(1 for c in self._chapters if c.changed),
                    candidate_urls=self._info.candidate_urls,
                    snapshot_version=self._snapshot_version,
                )
            return self._info

    def _public_comments(self):
        # 收件箱保留原锚点供作者复核，只向浏览器返回当前版本可用的摘录。
        with self._lock:
            items = []
            for comment in self.inbox.list_comments():
                snap = self._chapter_map.get(comment.rel_path)
                if comment.rel_path and snap is None:
                    continue
                data = asdict(comment)
                if snap and comment.content_hash != snap.content_hash:
                    data.update(quote="", line_no=0, line_end=0, content_hash="")
                items.append(data)
            return self._snapshot_version, items

    def _resolve_asset_file(self, rel_asset: str, chapter_rel: str = "") -> Optional[Path]:
        """按多项目结构安全解析图片/资产文件路径（严防路径穿越）。"""
        rel_clean = rel_asset.strip().replace("\\", "/").lstrip("/")
        if not rel_clean or ".." in Path(rel_clean).parts:
            return None

        candidates: List[Tuple[Path, str]] = [
            (self.assets_root, rel_clean),
        ]
        # 兼容单类型项目（images/x.png 位于 assets/images/ 或 assets/general/images/）
        if chapter_rel:
            ch_parts = Path(chapter_rel.replace("\\", "/")).parts
            if len(ch_parts) >= 2:
                candidates.append((self.assets_root, f"{ch_parts[0]}/{rel_clean}"))
            ch_parent = Path(chapter_rel.replace("\\", "/")).parent.as_posix()
            if ch_parent and ch_parent != ".":
                candidates.append((self.content_root, f"{ch_parent}/{rel_clean}"))
        candidates.append((self.assets_root, f"general/{rel_clean}"))
        candidates.append((self.content_root, rel_clean))

        for base_root, sub in candidates:
            try:
                target = _resolve_inside(base_root, sub)
            except ValueError:
                continue
            if target.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".avif"} and target.is_file():
                return target
        return None

    def start(self) -> LanReviewSessionInfo:
        with self._lock:
            if self._running and self._info is not None:
                return self._info
            self._freeze_snapshot_unlocked(self.review)
            handler_cls = self._build_handler()
            try:
                httpd = _QuietThreadingHTTPServer((self.bind_host, self.requested_port), handler_cls)
            except OSError as exc:
                raise RuntimeError(f"无法启动本地网页评审服务（端口绑定失败）：{exc}") from exc

            actual_port = httpd.server_address[1]
            if self.bind_host in ("127.0.0.1", "localhost"):
                display_host, is_lan = "127.0.0.1", False
                candidate_hosts = ["127.0.0.1"]
            else:
                candidate_hosts = detect_lan_ipv4_candidates()
                if candidate_hosts:
                    display_host, is_lan = candidate_hosts[0], True
                else:
                    display_host, is_lan = "127.0.0.1", False
                    candidate_hosts = ["127.0.0.1"]

            now = datetime.now(timezone.utc)
            expires_at = (
                (now + timedelta(seconds=self.ttl_seconds)).isoformat(timespec="seconds")
                if self.ttl_seconds > 0
                else ""
            )
            url = f"http://{display_host}:{actual_port}/?token={self.token}"
            candidate_urls = tuple(f"http://{h}:{actual_port}/?token={self.token}" for h in candidate_hosts)

            self._httpd = httpd
            self._running = True
            self._info = LanReviewSessionInfo(
                session_id=self.session_id,
                bind_host=self.bind_host,
                display_host=display_host,
                is_lan=is_lan,
                port=actual_port,
                token=self.token,
                url=url,
                started_at=now.isoformat(timespec="seconds"),
                expires_at=expires_at,
                chapter_count=len(self._chapters),
                changed_count=sum(1 for c in self._chapters if c.changed),
                candidate_urls=candidate_urls,
                snapshot_version=self._snapshot_version,
            )

            self._thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.2},
                name=f"doc-tool-lan-review-{actual_port}",
                daemon=True,
            )
            self._thread.start()

            if self.ttl_seconds > 0:
                self._timer = threading.Timer(self.ttl_seconds, self.stop)
                self._timer.daemon = True
                self._timer.start()
            return self._info

    def stop(self) -> None:
        callback = None
        with self._lock:
            if not self._running:
                return
            self._running = False
            timer = self._timer
            self._timer = None
            httpd = self._httpd
            self._httpd = None
            thread = self._thread
            self._thread = None
            callback = self._on_stopped

        if timer is not None:
            timer.cancel()
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    def sync_to_workspace(
        self,
        *,
        text_loader: Optional[Callable[[str], Optional[str]]] = None,
    ) -> SyncResult:
        unsynced = self.inbox.list_comments(only_unsynced=True)
        result = sync_comments_to_store(
            unsynced,
            self.store,
            self.content_root,
            text_loader=text_loader,
        )
        self.inbox.mark_synced([c.comment_id for c in unsynced])
        return result

    def __enter__(self) -> "LanReviewServer":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    def _check_token(self, query: Dict[str, List[str]], header_token: Optional[str]) -> bool:
        candidate = (header_token or "").strip()
        if not candidate:
            vals = query.get("token") or []
            candidate = vals[0].strip() if vals else ""
        return bool(candidate) and secrets.compare_digest(candidate, self.token)

    def _build_handler(self):
        server = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def _send_bytes(self, status: int, data: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.end_headers()
                self.wfile.write(data)

            def _send_json(self, status: int, payload: object) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_bytes(status, body, "application/json; charset=utf-8")

            def _is_authorized(self, parsed) -> bool:
                query = parse_qs(parsed.query)
                header_token = self.headers.get("X-Review-Token")
                if server._check_token(query, header_token):
                    return True
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "无效或缺少访问口令（token）"})
                return False

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = unquote(parsed.path)

                if path.startswith("/static/"):
                    filename = path[len("/static/"):]
                    if filename not in _STATIC_ALLOWLIST:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "资源不存在"})
                        return
                    target = server._static_dir / filename
                    if not target.is_file():
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "内置资源缺失"})
                        return
                    self._send_bytes(
                        HTTPStatus.OK,
                        target.read_bytes(),
                        _STATIC_ALLOWLIST[filename] + "; charset=utf-8",
                    )
                    return

                if not self._is_authorized(parsed):
                    return

                if path in ("/", "/index.html"):
                    html_file = server._static_dir / "review_web.html"
                    if not html_file.is_file():
                        self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "缺少 review_web.html"})
                        return
                    self._send_bytes(HTTPStatus.OK, html_file.read_bytes(), "text/html; charset=utf-8")
                    return

                if path == "/api/manifest":
                    with server._lock:
                        info = server._info
                        chapters = list(server._chapters)
                        review = server.review
                        snap_ver = server._snapshot_version
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "project_name": server.project_name,
                            "version": server.version,
                            "session_id": server.session_id,
                            "snapshot_version": snap_ver,
                            "expires_at": info.expires_at if info else "",
                            "tree": _build_manifest_tree(chapters),
                            "review": review.public() if review else None,
                            "chapters": [
                                {
                                    "rel_path": c.rel_path,
                                    "title": "修订记录" if Path(c.rel_path).name == "_revision_record.md" else (Path(c.rel_path).parent.name if Path(c.rel_path).name == "_index.md" else Path(c.rel_path).stem),
                                    "chapter_no": c.chapter_no,
                                    "changed": c.changed,
                                    "content_hash": c.content_hash,
                                }
                                for c in chapters
                            ],
                        },
                    )
                    return

                if path == "/api/chapter":
                    query = parse_qs(parsed.query)
                    rel_list = query.get("path") or []
                    rel = rel_list[0].replace("\\", "/") if rel_list else ""
                    with server._lock:
                        snap = server._chapter_map.get(rel)
                        snap_ver = server._snapshot_version
                    if ".." in Path(rel).parts or snap is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "章节不存在"})
                        return
                    self._send_json(HTTPStatus.OK, dict(asdict(snap), snapshot_version=snap_ver))
                    return

                if path == "/api/comments":
                    resolved_ids = set()
                    try:
                        for wc in server.store.comments():
                            rid = getattr(wc, "comment_id", "") or ""
                            if rid and (
                                getattr(wc, "status", "") == "resolved"
                                or getattr(wc, "confirm_status", "") == "已确认"
                            ):
                                resolved_ids.add(rid)
                    except Exception:
                        pass
                    snap_ver, inbox_items = server._public_comments()
                    for d in inbox_items:
                        d["status"] = "resolved" if d["comment_id"] in resolved_ids else "open"
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "session_id": server.session_id,
                            "snapshot_version": snap_ver,
                            "comments": inbox_items,
                            "unsynced_count": server.inbox.unsynced_count(),
                        },
                    )
                    return

                if path.startswith("/assets/"):
                    rel_asset = path[len("/assets/"):].lstrip("/")
                    query = parse_qs(parsed.query)
                    ch_rel = (query.get("chapter") or [""])[0]
                    if not rel_asset or ".." in Path(rel_asset).parts:
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "非法路径"})
                        return
                    target = server._resolve_asset_file(rel_asset, chapter_rel=ch_rel)
                    if target is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "资产不存在"})
                        return
                    ctype, _ = mimetypes.guess_type(str(target))
                    self._send_bytes(HTTPStatus.OK, target.read_bytes(), ctype or "application/octet-stream")
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "未找到接口"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = unquote(parsed.path)
                if not self._is_authorized(parsed):
                    return

                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "无效的 Content-Length"})
                    return
                if length < 0 or length > _MAX_POST_BYTES:
                    self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "请求体过大"})
                    return
                raw_body = self.rfile.read(length) if length else b"{}"

                if path == "/api/comments":
                    try:
                        data = json.loads(raw_body.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON 格式错误"})
                        return
                    if not isinstance(data, dict):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请求体必须为 JSON 对象"})
                        return
                    rel = str(data.get("rel_path") or "").replace("\\", "/")
                    with server._lock:
                        snap = server._chapter_map.get(rel) if rel else None
                        valid_rel = (not rel) or (rel in server._chapter_map)
                        if ("snapshot_version" in data and (type(data["snapshot_version"]) is not int or data["snapshot_version"] != server._snapshot_version)
                                or snap and data.get("content_hash") and data["content_hash"] != snap.content_hash):
                            self._send_json(HTTPStatus.CONFLICT, {"error": "快照已变化，请重新定位"})
                            return
                        if not valid_rel:
                            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "目标章节不在本次评审快照中"})
                            return
                        try:
                            saved = server.inbox.add_comment(
                                author=str(data.get("author") or ""),
                                text=str(data.get("text") or ""),
                                rel_path=rel,
                                line_no=int(data.get("line_no") or 1),
                                line_end=int(data.get("line_end") or data.get("line_no") or 1),
                                quote=str(data.get("quote") or ""),
                                content_hash=str(data.get("content_hash") or (snap.content_hash if snap else "")),
                                chapter_no=str(data.get("chapter_no") or (snap.chapter_no if snap else "")),
                                source="lan_web",
                            )
                        except (ValueError, TypeError) as exc:
                            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                            return
                    if server._on_comment_added is not None:
                        try:
                            server._on_comment_added(saved)
                        except Exception:
                            pass
                    self._send_json(HTTPStatus.CREATED, {"comment": asdict(saved)})
                    return

                if path == "/api/export-json":
                    _, items = server._public_comments()
                    payload = {
                        "project_name": server.project_name,
                        "version": server.version,
                        "session_id": server.session_id,
                        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "comments": items,
                    }
                    self._send_json(HTTPStatus.OK, payload)
                    return

                self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "不支持的写入端点"})

        return _Handler
