# -*- coding: utf-8 -*-
"""Read and apply one export's editable Word document properties to its template copy."""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
import zipfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict

from lxml import etree

from doc_tool.domain.ooxml import parse_xml_safe, read_docx_package

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
CUSTOM = "{http://schemas.openxmlformats.org/officeDocument/2006/custom-properties}"
VT = "{http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes}"
DC = "{http://purl.org/dc/elements/1.1/}"
CP = "{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}"
EP = "{http://schemas.openxmlformats.org/officeDocument/2006/extended-properties}"

CORE = {
    "title": (DC, "标题", "Title"),
    "creator": (DC, "作者", "Author"),
    "subject": (DC, "主题", "Subject"),
    "description": (DC, "备注", "Comments"),
    "keywords": (CP, "关键词", "Keywords"),
    "category": (CP, "类别", "Category"),
    "contentStatus": (CP, "状态", "Status"),
}
APP = {
    "Company": (EP, "单位/公司", "Company"),
    "Manager": (EP, "经理", "Manager"),
}
TEXT_TYPES = {"lpwstr", "lpstr", "bstr"}
INTEGER_TYPES = {
    "i1": (-128, 127),
    "i2": (-32768, 32767),
    "i4": (-2147483648, 2147483647),
    "int": (-2147483648, 2147483647),
    "i8": (-(2**63), 2**63 - 1),
    "ui1": (0, 255),
    "ui2": (0, 65535),
    "ui4": (0, 2**32 - 1),
    "uint": (0, 2**32 - 1),
    "ui8": (0, 2**64 - 1),
}
SCALAR_TYPES = TEXT_TYPES | set(INTEGER_TYPES) | {"r4", "r8", "decimal", "bool", "date", "filetime"}
RESERVED = {"文档编号", "文件编号", "文件名称", "文档名称", "版本", "版本号"}
_FIELD_RE = re.compile(r'^\s*DOCPROPERTY\s+(?:"([^"]+)"|([^\s\*]+))', re.I)


def _read(path: Path) -> Dict[str, bytes]:
    with read_docx_package(path) as package:
        return package.read_all()


def scan_template_docproperties(path_or_items) -> Dict[str, Dict[str, Any]]:
    """Scan Word document and headers/footers for DOCPROPERTY field instructions.

    Returns a dict mapping casefolded property name to:
    {
        "name": raw_name,
        "locations": sorted(list_of_part_names),
    }
    """
    items = _read(Path(path_or_items)) if isinstance(path_or_items, (str, Path)) else path_or_items
    result: Dict[str, Dict[str, Any]] = {}
    for part, data in items.items():
        if not (part.startswith("word/") and part.endswith(".xml")):
            continue
        if not (part == "word/document.xml" or re.match(r"word/(header|footer)\d+\.xml$", part)):
            continue
        try:
            root = parse_xml_safe(data, part)
        except Exception:
            continue
        for field in root.iter(W + "fldSimple"):
            instr = field.get(W + "instr") or ""
            m = _FIELD_RE.match(instr)
            if m:
                name = (m.group(1) or m.group(2)).strip()
                cf = name.casefold()
                entry = result.setdefault(cf, {"name": name, "locations": set()})
                entry["locations"].add(part)
        stack = []
        for node in root.iter():
            if node.tag == W + "fldChar":
                kind = node.get(W + "fldCharType")
                if kind == "begin":
                    stack.append([])
                elif kind in ("separate", "end") and stack:
                    instr = "".join(stack.pop())
                    m = _FIELD_RE.match(instr)
                    if m:
                        name = (m.group(1) or m.group(2)).strip()
                        cf = name.casefold()
                        entry = result.setdefault(cf, {"name": name, "locations": set()})
                        entry["locations"].add(part)
            elif node.tag == W + "instrText" and stack:
                stack[-1].append(node.text or "")
    for v in result.values():
        v["locations"] = sorted(v["locations"])
    return result


def read_template_reserved_properties(path) -> Dict[str, str]:
    """Read reserved document properties from template (e.g. 文档编号, 文件名称, 版本)."""
    items = _read(Path(path))
    result: Dict[str, str] = {}
    if "docProps/custom.xml" in items:
        root = parse_xml_safe(items["docProps/custom.xml"], "docProps/custom.xml")
        for prop in root.findall(CUSTOM + "property"):
            name = prop.get("name") or ""
            if name in RESERVED and len(prop) == 1:
                result[name] = (prop[0].text or "").strip()
    return result


def inspect_document_properties(path) -> Dict[str, dict]:
    """Return existing scalar properties, with unsupported values marked read-only."""
    path = Path(path)
    if not path.is_file():
        return {}
    items = _read(path)
    active_fields = scan_template_docproperties(items)
    result: Dict[str, dict] = {}

    def _locate(name_or_label_or_key: str) -> list:
        cf = name_or_label_or_key.casefold()
        if cf in active_fields:
            return active_fields[cf]["locations"]
        return []

    if "docProps/custom.xml" in items:
        root = parse_xml_safe(items["docProps/custom.xml"], "docProps/custom.xml")
        for prop in root.findall(CUSTOM + "property"):
            name = prop.get("name") or ""
            if not name or name in RESERVED or len(prop) != 1:
                continue
            child = prop[0]
            if etree.QName(child).namespace == VT[1:-1]:
                kind = etree.QName(child).localname
                value = (child.text or "") if kind in SCALAR_TYPES else "（复杂属性，原值保留）"
                locs = _locate(name)
                result["custom:" + name] = {
                    "label": name,
                    "value": value,
                    "type": kind,
                    "editable": kind in SCALAR_TYPES,
                    "category": "custom",
                    "locations": locs,
                    "is_active_field": bool(locs),
                }

    if "docProps/core.xml" in items:
        root = parse_xml_safe(items["docProps/core.xml"], "docProps/core.xml")
        for key, (namespace, label, field_name) in CORE.items():
            node = root.find(namespace + key)
            locs = _locate(field_name) or _locate(label) or _locate(key)
            result["core:" + key] = {
                "label": label,
                "value": (node.text or "") if node is not None else "",
                "type": "text",
                "editable": True,
                "category": "core",
                "locations": locs,
                "is_active_field": bool(locs),
            }

    if "docProps/app.xml" in items:
        root = parse_xml_safe(items["docProps/app.xml"], "docProps/app.xml")
        for key, (namespace, label, field_name) in APP.items():
            node = root.find(namespace + key)
            locs = _locate(field_name) or _locate(label) or _locate(key)
            result["app:" + key] = {
                "label": label,
                "value": (node.text or "") if node is not None else "",
                "type": "text",
                "editable": True,
                "category": "app",
                "locations": locs,
                "is_active_field": bool(locs),
            }

    # 发现未绑定的活动域（在正文/页眉页脚中引用了 DOCPROPERTY，但在 custom/core/app/RESERVED 均未定义）
    known_names = {v["label"].casefold() for v in result.values()}
    for key, (ns, label, fn) in CORE.items():
        known_names.add(fn.casefold())
        known_names.add(label.casefold())
        known_names.add(key.casefold())
    for key, (ns, label, fn) in APP.items():
        known_names.add(fn.casefold())
        known_names.add(label.casefold())
        known_names.add(key.casefold())
    for r in RESERVED:
        known_names.add(r.casefold())
    known_names.add("pages")
    known_names.add("totaltime")

    for cf, field_data in active_fields.items():
        raw_name = field_data["name"]
        if cf not in known_names and ("custom:" + raw_name) not in result:
            result["custom:" + raw_name] = {
                "label": raw_name,
                "value": "",
                "type": "lpwstr",
                "editable": True,
                "category": "custom",
                "locations": field_data["locations"],
                "is_active_field": True,
                "is_unbound": True,
            }

    return result


def validate_property_value(info: dict, value: str) -> str:
    kind = info.get("type", "text")
    if not info.get("editable", True):
        raise ValueError("该属性类型暂不支持编辑")
    if kind in TEXT_TYPES or kind == "text":
        if any(
            not (
                char in "\t\n\r"
                or "\x20" <= char <= "\ud7ff"
                or "\ue000" <= char <= "\ufffd"
                or "\U00010000" <= char <= "\U0010ffff"
            )
            for char in value
        ):
            raise ValueError("{0} 含有 Word XML 不支持的字符".format(info.get("label", "属性")))
        return value
    value = value.strip()
    try:
        if kind in INTEGER_TYPES:
            if not re.fullmatch(r"[+-]?\d+", value):
                raise ValueError("请输入整数")
            number = int(value)
            low, high = INTEGER_TYPES[kind]
            if not low <= number <= high:
                raise ValueError("超出数值范围")
            value = str(number)
        elif kind in {"r4", "r8", "decimal"}:
            if not Decimal(value).is_finite():
                raise ValueError("数值必须是有限数")
        elif kind == "bool":
            if value.lower() not in {"true", "false", "1", "0"}:
                raise ValueError("布尔值请输入 true 或 false")
            value = "true" if value.lower() in {"true", "1"} else "false"
        elif kind in {"date", "filetime"}:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if kind == "filetime" and parsed.utcoffset() is None:
                raise ValueError("日期时间须带时区，例如 2026-10-27T00:00:00Z")
    except (ValueError, InvalidOperation) as exc:
        raise ValueError("{0} 的值不符合 {1} 类型：{2}".format(info.get("label", "属性"), kind, exc)) from exc
    return value


def _update_field_results(root, values: Dict[str, str]) -> None:
    """Update cached DOCPROPERTY results, retaining fields and run formatting."""
    for field in root.iter(W + "fldSimple"):
        match = _FIELD_RE.match(field.get(W + "instr") or "")
        value = values.get((match.group(1) or match.group(2)).casefold()) if match else None
        if value is not None:
            nodes = list(field.iter(W + "t"))
            if nodes:
                nodes[0].text = value
                nodes[0].set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                for node in nodes[1:]:
                    node.text = ""
    stack = []
    for node in root.iter():
        if node.tag == W + "fldChar":
            kind = node.get(W + "fldCharType")
            if kind == "begin":
                stack.append({"instruction": [], "result": False, "written": False})
            elif kind == "separate" and stack:
                stack[-1]["result"] = True
            elif kind == "end" and stack:
                stack.pop()
        elif node.tag == W + "instrText" and stack and not stack[-1]["result"]:
            stack[-1]["instruction"].append(node.text or "")
        elif node.tag == W + "t" and stack and stack[-1]["result"]:
            entry = stack[-1]
            match = _FIELD_RE.match("".join(entry["instruction"]))
            value = values.get((match.group(1) or match.group(2)).casefold()) if match else None
            if value is not None:
                node.text = "" if entry["written"] else value
                node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                entry["written"] = True


def apply_document_properties(path, overrides: Dict[str, str]) -> None:
    """Apply explicitly edited and new custom properties to a private snapshot template."""
    if not overrides:
        return
    path = Path(path)
    supported = inspect_document_properties(path)
    unknown = {
        key for key in overrides
        if (key in supported and not supported[key].get("editable"))
        or (not key.startswith("custom:") and key not in supported)
    }
    if unknown:
        raise ValueError("模板文档属性不可编辑或已变化：" + ", ".join(sorted(unknown)))

    normalized_overrides: Dict[str, str] = {}
    for key, value in overrides.items():
        info = supported.get(key, {"label": key.removeprefix("custom:"), "type": "lpwstr", "editable": True})
        normalized_overrides[key] = validate_property_value(info, str(value))
    overrides = normalized_overrides

    items = _read(path)
    fields: Dict[str, str] = {}

    # 1. docProps/custom.xml (支持修改与动态新增属性)
    custom_props_to_write = {
        key.removeprefix("custom:"): str(val)
        for key, val in overrides.items()
        if key.startswith("custom:")
    }
    if custom_props_to_write or "docProps/custom.xml" in items:
        if "docProps/custom.xml" in items:
            root = parse_xml_safe(items["docProps/custom.xml"], "docProps/custom.xml")
        else:
            root = etree.Element(CUSTOM + "Properties", nsmap={None: CUSTOM[1:-1], "vt": VT[1:-1]})

        existing_pids = []
        prop_by_name = {}
        for prop in root.findall(CUSTOM + "property"):
            pid_str = prop.get("pid")
            if pid_str and pid_str.isdigit():
                existing_pids.append(int(pid_str))
            name = prop.get("name") or ""
            if name:
                prop_by_name[name] = prop

        next_pid = max(existing_pids or [1]) + 1
        for name, value in custom_props_to_write.items():
            if name in prop_by_name:
                prop = prop_by_name[name]
                if len(prop) > 0:
                    prop[0].text = value
                else:
                    lpwstr = etree.SubElement(prop, VT + "lpwstr")
                    lpwstr.text = value
            else:
                prop = etree.SubElement(root, CUSTOM + "property")
                prop.set("fmtid", "{D5CDD505-2E9C-101B-9397-08002B2CF9AE}")
                prop.set("pid", str(next_pid))
                prop.set("name", name)
                next_pid += 1
                lpwstr = etree.SubElement(prop, VT + "lpwstr")
                lpwstr.text = value
            fields[name.casefold()] = value
        items["docProps/custom.xml"] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    # 2. docProps/core.xml (支持 core 属性修改)
    if "docProps/core.xml" in items:
        root = parse_xml_safe(items["docProps/core.xml"], "docProps/core.xml")
        for key, (namespace, label, field_name) in CORE.items():
            override_key = "core:" + key
            if override_key in overrides:
                node = root.find(namespace + key)
                if node is None:
                    node = etree.SubElement(root, namespace + key)
                node.text = str(overrides[override_key])
                val_str = str(overrides[override_key])
                fields[field_name.casefold()] = val_str
                fields[label.casefold()] = val_str
                fields[key.casefold()] = val_str
        items["docProps/core.xml"] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    # 3. docProps/app.xml (支持 app 属性修改)
    if "docProps/app.xml" in items:
        root = parse_xml_safe(items["docProps/app.xml"], "docProps/app.xml")
        for key, (namespace, label, field_name) in APP.items():
            override_key = "app:" + key
            if override_key in overrides:
                node = root.find(namespace + key)
                if node is None:
                    node = etree.SubElement(root, namespace + key)
                node.text = str(overrides[override_key])
                val_str = str(overrides[override_key])
                fields[field_name.casefold()] = val_str
                fields[label.casefold()] = val_str
                fields[key.casefold()] = val_str
                if key == "Company":
                    fields["单位"] = val_str
                    fields["公司"] = val_str
        items["docProps/app.xml"] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    for part in list(items):
        if part.startswith("word/") and part.endswith(".xml") and (
            part == "word/document.xml" or re.match(r"word/(header|footer)\d+\.xml$", part)
        ):
            root = parse_xml_safe(items[part], part)
            _update_field_results(root, fields)
            items[part] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    fd, temporary = tempfile.mkstemp(prefix=".properties-", suffix=".docx", dir=str(path.parent))
    os.close(fd)
    try:
        with zipfile.ZipFile(path) as original, zipfile.ZipFile(temporary, "w") as output:
            for info in original.infolist():
                if info.filename in items:
                    output.writestr(info, items[info.filename])
                else:
                    output.writestr(info, original.read(info.filename))
            if "docProps/custom.xml" in items and "docProps/custom.xml" not in original.namelist():
                output.writestr("docProps/custom.xml", items["docProps/custom.xml"])
        _replace_file_with_retry(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def _replace_file_with_retry(temporary: str, target: Path, attempts: int = 5) -> None:
    """替换目标文件；容忍 Windows 索引/杀软短时占用与受管盘跨卷错误。"""
    last_exc: OSError | None = None
    for attempt in range(attempts):
        try:
            os.replace(temporary, target)
            return
        except PermissionError as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                time.sleep(0.05 * (attempt + 1))
        except OSError as exc:
            last_exc = exc
            break
    try:
        shutil.move(temporary, str(target))
    except OSError:
        if last_exc is not None:
            raise last_exc
        raise
