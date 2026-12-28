# -*- coding: utf-8 -*-
"""V3.0.6 本地局域网临时网页评审服务自动化测试。"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from doc_tool.application.review.lan_server import LanReviewServer


def _http_json(url: str, *, method: str = "GET", data: dict | None = None, headers: dict | None = None):
    hdrs = dict(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestLanReviewServer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.content = self.root / "content"
        self.assets = self.root / "assets"
        self.state = self.root / ".state"
        (self.content / "design").mkdir(parents=True)
        (self.assets / "design" / "images").mkdir(parents=True)
        (self.content / "design" / "01_arch.md").write_text(
            "# 1 系统架构\n\n核心模块负责处理文档同步。\n\n```mermaid\nflowchart LR\n  A --> B\n```\n",
            encoding="utf-8",
        )
        (self.content / "design" / "02_api.md").write_text(
            "# 2 接口设计\n\n所有接口均需校验访问口令。\n",
            encoding="utf-8",
        )
        (self.assets / "design" / "images" / "demo.png").write_bytes(b"\x89PNG\r\n\x1a\nDEMO")
        (self.root / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_token_auth_and_snapshot_read(self) -> None:
        with LanReviewServer(
            project_name="架构设计说明书",
            content_root=self.content,
            assets_root=self.assets,
            state_dir=self.state,
            version="3.0.6",
            bind_host="127.0.0.1",
            ttl_seconds=60,
            changed_paths=["design/01_arch.md"],
        ) as srv:
            info = srv.session_info
            base = f"http://127.0.0.1:{info.port}"

            # 1. 无 token 返回 401
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/api/manifest", timeout=3)
            self.assertEqual(ctx.exception.code, 401)

            # 2. 错误 token 返回 401
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/api/manifest?token=wrong", timeout=3)
            self.assertEqual(ctx.exception.code, 401)

            # 3. 正确 Header Token 读取 manifest 与 chapter
            status, manifest = _http_json(
                f"{base}/api/manifest", headers={"X-Review-Token": info.token}
            )
            self.assertEqual(status, 200)
            self.assertEqual(manifest["project_name"], "架构设计说明书")
            self.assertEqual(len(manifest["chapters"]), 2)
            changed_flags = {c["rel_path"]: c["changed"] for c in manifest["chapters"]}
            self.assertTrue(changed_flags["design/01_arch.md"])
            self.assertFalse(changed_flags["design/02_api.md"])

            status, ch = _http_json(
                f"{base}/api/chapter?path=design/01_arch.md&token={info.token}"
            )
            self.assertEqual(status, 200)
            self.assertIn("核心模块负责处理文档同步", ch["text"])

            # 4. 内置静态资源白名单可读，非法静态路径被拒
            with urllib.request.urlopen(f"{base}/static/app.svg", timeout=3) as r:
                self.assertEqual(r.headers.get_content_type(), "image/svg+xml")
                self.assertIn(b"Merge", r.read())
            with urllib.request.urlopen(f"{base}/static/markdown-it.min.js", timeout=3) as r:
                self.assertEqual(r.status, 200)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/static/preview.html", timeout=3)
            self.assertEqual(ctx.exception.code, 404)

    def test_path_traversal_blocked(self) -> None:
        with LanReviewServer(
            project_name="安全测试",
            content_root=self.content,
            assets_root=self.assets,
            state_dir=self.state,
            bind_host="127.0.0.1",
            ttl_seconds=60,
        ) as srv:
            info = srv.session_info
            base = f"http://127.0.0.1:{info.port}"
            for bad_url in [
                f"{base}/api/chapter?path=../secret.txt&token={info.token}",
                f"{base}/assets/../secret.txt?token={info.token}",
            ]:
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_url, timeout=3)
                self.assertIn(ctx.exception.code, (403, 404))

            # 合法资产可读取
            with urllib.request.urlopen(
                f"{base}/assets/design/images/demo.png?token={info.token}", timeout=3
            ) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(resp.read().startswith(b"\x89PNG"))

    def test_concurrent_comment_submission_and_export(self) -> None:
        with LanReviewServer(
            project_name="并发测试",
            content_root=self.content,
            assets_root=self.assets,
            state_dir=self.state,
            bind_host="127.0.0.1",
            ttl_seconds=60,
        ) as srv:
            info = srv.session_info
            base = f"http://127.0.0.1:{info.port}"
            errors = []

            def worker(idx: int) -> None:
                try:
                    status, _ = _http_json(
                        f"{base}/api/comments?token={info.token}",
                        method="POST",
                        data={
                            "author": f"评审员{idx}",
                            "text": f"意见内容 #{idx}",
                            "rel_path": "design/01_arch.md",
                            "line_no": 3,
                            "quote": "核心模块负责处理文档同步。",
                        },
                    )
                    if status != 201:
                        errors.append(f"unexpected status {status}")
                except Exception as exc:
                    errors.append(str(exc))

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            self.assertEqual(errors, [])
            self.assertEqual(srv.inbox.unsynced_count(), 8)

            status, exported = _http_json(
                f"{base}/api/export-json?token={info.token}", method="POST", data={}
            )
            self.assertEqual(status, 200)
            self.assertEqual(len(exported["comments"]), 8)

    def test_auto_stop_ttl(self) -> None:
        srv = LanReviewServer(
            project_name="自动停服测试",
            content_root=self.content,
            assets_root=self.assets,
            state_dir=self.state,
            bind_host="127.0.0.1",
            ttl_seconds=1,
        )
        srv.start()
        self.assertTrue(srv.is_running)
        time.sleep(1.5)
        self.assertFalse(srv.is_running)



    def test_hot_refresh_snapshot_and_multi_layout_assets(self) -> None:
        # 测试：1) 单类型/多类型/中文空格图片路径解析；2) 热刷新快照不改变 URL/Token 且递增 snapshot_version
        (self.assets / "images").mkdir(parents=True, exist_ok=True)
        (self.assets / "images" / "架构图 1.png").write_bytes(b"\x89PNG\r\n\x1a\nZH")

        with LanReviewServer(
            project_name="热刷新测试",
            content_root=self.content,
            assets_root=self.assets,
            state_dir=self.state,
            bind_host="127.0.0.1",
            ttl_seconds=60,
        ) as srv:
            info1 = srv.session_info
            base = f"http://127.0.0.1:{info1.port}"
            self.assertEqual(info1.snapshot_version, 1)

            # 中文空格资产 + chapter 参数解析
            import urllib.parse
            encoded = urllib.parse.quote("images/架构图 1.png")
            with urllib.request.urlopen(
                f"{base}/assets/{encoded}?token={info1.token}&chapter=design/01_arch.md",
                timeout=3,
            ) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(resp.read().endswith(b"ZH"))

            # 修改章节后热刷新，URL 和 Token 不变，内容和 snapshot_version 更新
            (self.content / "design" / "01_arch.md").write_text("# 1 系统架构（已更新）\n\n新内容。\n", encoding="utf-8")
            info2 = srv.refresh_snapshot()
            self.assertEqual(info2.url, info1.url)
            self.assertEqual(info2.token, info1.token)
            self.assertEqual(info2.snapshot_version, 2)

            status, ch = _http_json(f"{base}/api/chapter?path=design/01_arch.md&token={info1.token}")
            self.assertEqual(status, 200)
            self.assertIn("已更新", ch["text"])

            # 布尔 true 在 Python 中等于 1，不能绕过 snapshot_version 校验
            req = urllib.request.Request(
                f"{base}/api/comments?token={info1.token}",
                data=json.dumps({
                    "author": "评审人",
                    "text": "版本类型校验",
                    "rel_path": "design/01_arch.md",
                    "snapshot_version": True,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx.exception.code, 409)

    def test_web_html_mermaid_and_table_wrapper_safety(self) -> None:
        html_path = Path(__file__).resolve().parents[2] / "doc_tool" / "resources" / "web_preview" / "review_web.html"
        html = html_path.read_text(encoding="utf-8")
        shared = (html_path.parent / "reading.js").read_text(encoding="utf-8")
        self.assertIn('/static/reading.js', html)
        self.assertIn('/static/app.svg', html)
        self.assertIn('id="viewSource"', html)
        self.assertIn('row.textContent = text', html)
        self.assertNotIn('row.innerHTML = text', html)
        self.assertIn('<div class="mermaid">', shared)
        self.assertIn('class="table-wrapper"', shared)
        self.assertIn('el.cells?.[0] || el', shared)
        self.assertIn('md.renderer.rules.image', html)


if __name__ == "__main__":
    unittest.main()
