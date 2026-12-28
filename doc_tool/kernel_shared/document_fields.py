# -*- coding: utf-8 -*-
"""Word document property fields shared by export, build and validation."""
from __future__ import annotations

import re

from lxml import etree

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_PROPERTY = re.compile(r'^\s*DOCPROPERTY\s+(?:"([^"]+)"|([^\s\\]+))', re.I)
_DOC_NO = re.compile(r"[a-zA-Z0-9_-]+-\d+-\d+-\d+")
_VERSION = re.compile(r"[vV]?\d+\.\d+(?:\.\d+)?")


def property_name(instruction: str) -> str:
    match = _PROPERTY.match(instruction)
    return (match.group(1) or match.group(2)).strip() if match else ""


def iter_fields(root):
    """Yield complete instructions and their own cached text, excluding nested results."""
    stack = []
    tags = (W + "fldSimple", W + "fldChar", W + "instrText", W + "t")
    for event, node in etree.iterwalk(root, events=("start", "end"), tag=tags):
        if node.tag == W + "fldSimple":
            if event == "start":
                stack.append(([node.get(W + "instr", "")], []))
            elif stack:
                parts, texts = stack.pop()
                yield "".join(parts), texts
        elif event == "end":
            continue
        elif node.tag == W + "fldChar":
            kind = node.get(W + "fldCharType")
            if kind == "begin":
                stack.append(([], None))
            elif kind == "separate" and stack:
                stack[-1] = (stack[-1][0], [])
            elif kind == "end" and stack:
                parts, texts = stack.pop()
                yield "".join(parts), texts or []
        elif stack:
            parts, texts = stack[-1]
            if node.tag == W + "instrText" and texts is None:
                parts.append(node.text or "")
            elif node.tag == W + "t" and texts is not None:
                texts.append(node)


def update_field_results(root, values: dict[str, str], *, header_config=None) -> bool:
    """Write a split result once while keeping run properties and field boundaries."""
    modified = False
    protected = set()
    for instruction, texts in iter_fields(root):
        if header_config is not None:
            protected.update(texts)
        value = values.get(property_name(instruction).casefold())
        if value is None or not texts:
            continue
        if "".join(node.text or "" for node in texts) != value:
            texts[0].text = value
            texts[0].set(XML_SPACE, "preserve")
            for node in texts[1:]:
                node.text = ""
            modified = True

    if header_config is not None:
        # Legacy headers may also contain plain document numbers and versions.
        for node in root.iter(W + "t"):
            if node in protected:
                continue
            text = (node.text or "").strip()
            if _DOC_NO.fullmatch(text):
                value = header_config.get("documentNo")
            elif _VERSION.fullmatch(text):
                value = header_config.get("documentVersion")
            else:
                continue
            if value and node.text != str(value):
                node.text = str(value)
                modified = True
    return modified


def sync_document_fields(root, config: dict, *, header=False) -> bool:
    values = {}
    for key, names in (
        ("documentNo", ("文档编号", "文件编号", "docno")),
        ("documentVersion", ("版本", "版本号", "文档版本", "version")),
        ("documentName", ("文件名称", "文档名称", "title")),
    ):
        value = str(config.get(key) or "").strip()
        if value:
            values.update(dict.fromkeys(names, value))
    return update_field_results(root, values, header_config=config if header else None)
