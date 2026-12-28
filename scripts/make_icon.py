# -*- coding: utf-8 -*-
"""将开发态的 Merge 多尺寸图标同步至 EXE 和安装器，保留原始帧。"""
from __future__ import annotations

import argparse
from pathlib import Path
from shutil import copyfile

from PIL import Image

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "doc_tool" / "resources" / "app.ico"
TARGET = REPO / "packaging" / "app.ico"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="同步 DocTool 应用图标")
    parser.add_argument("--check", action="store_true", help="只检查图标一致性与分辨率")
    args = parser.parse_args(argv)
    with Image.open(SOURCE) as icon:
        sizes = sorted(icon.ico.sizes())
        print(SOURCE, sizes)
    if not args.check:
        TARGET.parent.mkdir(parents=True, exist_ok=True)
        copyfile(SOURCE, TARGET)
    if not TARGET.is_file() or TARGET.read_bytes() != SOURCE.read_bytes():
        print("打包图标缺失或不一致", TARGET)
        return 1
    print(TARGET, sizes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
