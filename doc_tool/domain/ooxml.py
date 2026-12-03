# -*- coding: utf-8 -*-
"""统一安全 OOXML 解析入口（纯 domain，无 Qt）。

模板生成、复杂表格读取、导入、构建与校验全部经本模块读取 DOCX 包与解析
XML 部件，消除各链路独立的包读取/解析实现，保证安全参数全链路一致：

- 解压前校验包体量：条目数、总展开体积、单条目体积、压缩比均不超过安全上限。
- ZIP 完整性 + CRC 校验：损坏条目在读取前被拒绝。
- XML 安全解析：拒绝 DTD/实体声明，禁用实体解析/网络/DTD/超大树，良构失败
  识别为解析失败而非崩溃。

本模块只抛中性 ``OOXMLSecurityError``（含部件名与原因），由各调用方映射为
自身的错误类型（导入侧 ``InvalidDocxError``/``BrokenRelationshipError`` 等
``DocToolError`` 子类，构建/校验侧 ``AutomationError``）。
"""

from __future__ import annotations

import copy
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from lxml import etree

# 解压前安全检查上限（明显高于当前真实基线文档）。
PARSE_LIMITS = {
    "max_entries": 20_000,
    "max_total_uncompressed_bytes": 512 * 1024 * 1024,
    "max_single_entry_bytes": 256 * 1024 * 1024,
    "max_xml_part_bytes": 64 * 1024 * 1024,
    "max_compression_ratio": 2_000,
}

# 解析前扫描的字节数：DTD/实体声明必须出现在文档头部。
_DECLARATION_SCAN_BYTES = 4096

# 加密 DOCX 在 ZIP 中的特征条目。
_ENCRYPTED_ENTRY = "EncryptedPackage"

# 核心部件（缺失即不是可用的 DOCX 包）。
_REQUIRED_PARTS = ("word/document.xml",)


class OOXMLSecurityError(Exception):
    """统一安全解析入口的中性解析异常。

    Attributes:
        part_name: 出问题的部件名（未知部件为空串）。
        reason: 失败原因分类（"limits" | "crc" | "dtd" | "wellformed" | "missing"）。
        cause: 底层异常（ZIP/读取/解析失败），供各调用方渲染自身错误消息。
    """

    def __init__(
        self,
        message: str,
        *,
        part_name: str = "",
        reason: str = "",
        cause: Optional[BaseException] = None,
    ) -> None:
        super().__init__(message)
        self.part_name = part_name
        self.reason = reason
        self.cause = cause


def _limit(name: str) -> int:
    return int(PARSE_LIMITS[name])


def parse_xml_safe(data: bytes, part_name: str = ""):
    """安全解析 XML 部件字节为 lxml 元素树。

    拒绝 DTD/实体声明（前缀扫描 + doctype 复查），以禁用实体/网络/DTD/超大
    树模式解析；良构失败抛 ``OOXMLSecurityError``（reason="wellformed"）而非
    裸 lxml 异常。
    """
    upper = data[:_DECLARATION_SCAN_BYTES].upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise OOXMLSecurityError(
            "XML 部件包含不允许的 DTD/实体声明：{0}".format(part_name or "未知部件"),
            part_name=part_name,
            reason="dtd",
        )
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
        recover=False,
    )
    try:
        root = etree.fromstring(data, parser=parser)
    except (etree.XMLSyntaxError, ValueError) as exc:
        raise OOXMLSecurityError(
            "XML 部件解析失败：{0}（{1}）".format(part_name or "未知部件", exc),
            part_name=part_name,
            reason="wellformed",
        ) from exc
    if root.getroottree().docinfo.doctype:
        raise OOXMLSecurityError(
            "XML 部件包含不允许的 DTD 声明：{0}".format(part_name or "未知部件"),
            part_name=part_name,
            reason="dtd",
        )
    return root


@dataclass
class DocxPackage:
    """已通过安全检查的 DOCX 包（上下文管理器）。

    ``read_docx_package`` 打开并校验（扩展名、ZIP 完整性、CRC、上限）后返回
    本对象；``read(name)`` 按需读取单个部件，``read_xml_parts()`` 返回全部
    XML/rels 部件的字典。所有读路径共用同一安全入口。
    """

    _handle: zipfile.ZipFile
    path: Path

    @property
    def names(self) -> List[str]:
        return self._handle.namelist()

    @property
    def infolist(self) -> List[zipfile.ZipInfo]:
        return self._handle.infolist()

    def read(self, name: str) -> bytes:
        """读取单个部件字节（XML 部件超过安全上限时拒绝）。

        条目不存在抛 ``OOXMLSecurityError``（reason="missing"）而非裸
        ``KeyError``，保持「中性解析异常」契约。
        """
        try:
            if name.endswith((".xml", ".rels")):
                info = self._handle.getinfo(name)
                if info.file_size > _limit("max_xml_part_bytes"):
                    raise OOXMLSecurityError(
                        "XML 部件超过安全上限：{0}".format(name),
                        part_name=name,
                        reason="limits",
                    )
            return self._handle.read(name)
        except KeyError as exc:
            raise OOXMLSecurityError(
                "ZIP 条目不存在：{0}".format(name),
                part_name=name,
                reason="missing",
                cause=exc,
            ) from exc
        except (zipfile.BadZipFile, RuntimeError) as exc:
            raise OOXMLSecurityError(
                "读取 ZIP 条目失败：{0}".format(name),
                part_name=name,
                reason="crc",
                cause=exc,
            ) from exc

    def read_xml_parts(self) -> Dict[str, bytes]:
        """返回全部 XML/rels 部件字节（跳过目录与非 XML 部件）。"""
        parts: Dict[str, bytes] = {}
        for info in self._handle.infolist():
            name = info.filename
            if name.endswith("/") or not (name.endswith(".xml") or name.endswith(".rels")):
                continue
            parts[name] = self.read(name)
        return parts

    def read_all(self) -> Dict[str, bytes]:
        """返回全部部件字节（含媒体等二进制部件）。"""
        return {name: self.read(name) for name in self._handle.namelist()}

    def close(self) -> None:
        self._handle.close()

    def __enter__(self) -> "DocxPackage":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def read_docx_package(path: Union[str, Path]) -> DocxPackage:
    """打开 DOCX 包并执行统一安全检查（扩展名、ZIP、CRC、上限）。

    扩展名必须为 ``.docx``（不区分大小写）；非 ZIP、损坏 ZIP、CRC 失败或任一
    体量上限超限均抛 ``OOXMLSecurityError``，不创建可用的读取入口。
    """
    file_path = Path(path)
    if not file_path.name.lower().endswith(".docx"):
        raise OOXMLSecurityError(
            "文件扩展名不是 .docx：{0}".format(file_path.name),
            part_name="",
            reason="extension",
        )
    h = b""
    try:
        with open(str(file_path), "rb") as test_f:
            h = test_f.read(16)
        handle = zipfile.ZipFile(str(file_path), "r")
    except (zipfile.BadZipFile, OSError) as exc:
        if h.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            raise OOXMLSecurityError(
                "文件实际为旧版 Word 97-2003 二进制格式（.doc），仅文件扩展名被修改为了 .docx（路径={0}）".format(file_path),
                part_name="",
                reason="doc_as_docx",
                cause=exc,
            ) from exc
        # 受限环境（透明加密/杀软）会让读取得到密文或直接 PermissionError：
        # 这类情况要给“加入信任列表”的建议，而不是让用户去重新另存 docx。
        environment_advice = ""
        if not h.startswith(b"PK"):
            try:
                from doc_tool.application.env_probe import probe_docx_read

                probe = probe_docx_read(file_path)
                if not probe.ok and probe.advice:
                    environment_advice = probe.advice[0]
            except Exception:  # noqa: BLE001 - 自检不可用不影响原始错误
                environment_advice = ""
        message = "文件不是有效的 ZIP 包或不存在（路径={0}，前16字节={1!r}）：{2}".format(
            file_path, h, exc
        )
        if environment_advice:
            message = "{0}；{1}".format(message, environment_advice)
        raise OOXMLSecurityError(
            message,
            part_name="",
            reason="zip",
            cause=exc,
        ) from exc
    try:
        _check_encryption(handle)
        _check_limits(handle)
        _check_required_parts(handle)
        bad = handle.testzip()
    except OOXMLSecurityError:
        handle.close()
        raise
    except Exception:
        handle.close()
        raise
    if bad is not None:
        handle.close()
        raise OOXMLSecurityError(
            "ZIP 包 CRC 校验失败：{0}".format(bad),
            part_name=bad,
            reason="crc",
        )
    return DocxPackage(handle, file_path)


def _check_encryption(handle: zipfile.ZipFile) -> None:
    """检测加密 DOCX（OOXML 加密后 ZIP 内仅含 ``EncryptedPackage``）。"""
    names = handle.namelist()
    if _ENCRYPTED_ENTRY in names and "word/document.xml" not in names:
        raise OOXMLSecurityError(
            "文件已加密或受密码保护。",
            part_name=_ENCRYPTED_ENTRY,
            reason="encrypted",
        )


def _check_limits(handle: zipfile.ZipFile) -> None:
    """解压前校验条目数、总展开体积、单条目体积与压缩比上限。"""
    infos = handle.infolist()
    if len(infos) > _limit("max_entries"):
        raise OOXMLSecurityError(
            "DOCX 包含过多 ZIP 条目：{0}".format(len(infos)),
            part_name="",
            reason="limits",
        )
    total = 0
    for info in infos:
        total += info.file_size
        if info.file_size > _limit("max_single_entry_bytes"):
            raise OOXMLSecurityError(
                "DOCX 包含异常大的条目：{0}".format(info.filename),
                part_name=info.filename,
                reason="limits",
            )
        if (
            info.compress_size > 0
            and info.file_size / info.compress_size
            > _limit("max_compression_ratio")
        ):
            raise OOXMLSecurityError(
                "DOCX 包含异常压缩比的条目：{0}".format(info.filename),
                part_name=info.filename,
                reason="limits",
            )
    if total > _limit("max_total_uncompressed_bytes"):
        raise OOXMLSecurityError(
            "DOCX 解压后的总大小超过安全上限：{0}".format(total),
            part_name="",
            reason="limits",
        )


def _check_required_parts(handle: zipfile.ZipFile) -> None:
    """校验 DOCX 核心部件存在。"""
    names = set(handle.namelist())
    for part in _REQUIRED_PARTS:
        if part not in names:
            raise OOXMLSecurityError(
                "缺少核心部件：{0}".format(part),
                part_name=part,
                reason="missing",
            )


def is_xml_part(name: str) -> bool:
    """是否为应走安全解析的 XML/rels 部件。"""
    return name.endswith(".xml") or name.endswith(".rels")


# --- Heading 样式识别（全仓库唯一实现） ---------------------------------

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = "{" + _W_NS + "}"

# 本工具只处理 Heading 1~6。
HEADING_LEVEL_MIN = 1
HEADING_LEVEL_MAX = 6

# 样式名 -> 级别。英文内置名（"heading 1"）先于本地化名（"标题1"）匹配：
# 两者可能同时存在，内置名是「这是真正的 Word Heading」更可靠的信号。
_HEADING_NAME_PATTERNS = (
    (re.compile(r"(?i)heading[_\s-]*(\d+)"), True),
    (re.compile(r"(?<!副)标题[_\s-]*(\d+)"), True),
    (re.compile(r"(?i)^h([1-6])$"), False),
)


def _qn(tag: str) -> str:
    """限定为 WordprocessingML 主命名空间的标签名。"""
    return _W + tag


@dataclass(frozen=True)
class HeadingStyleCandidate:
    """``styles.xml`` 中一个声称属于某 Heading 级别的段落样式。

    Word 允许用户基于内置 Heading 派生自定义样式并沿用相似名称（例如
    ``标题1`` 基于 ``heading 1``），此时同一级别会有多个候选。这里保留
    全部候选及其判定依据，由 :func:`resolve_heading_styles` 确定性择优。
    """

    style_id: str
    level: int
    name: str
    index: int
    custom: bool
    outline_level: Optional[int]
    based_on: str
    builtin_name: bool


def _style_outline_level(style) -> Optional[int]:
    """读取 ``w:pPr/w:outlineLvl`` 的大纲级别（0 基）；缺失返回 ``None``。"""
    properties = style.find(_qn("pPr"))
    if properties is None:
        return None
    outline = properties.find(_qn("outlineLvl"))
    if outline is None:
        return None
    try:
        return int(outline.get(_qn("val")))
    except (TypeError, ValueError):
        return None


def infer_heading_level_from_style_id(style_id: str) -> Optional[int]:
    """从 styleId 或样式名启发式推断标题级别（1~6），缺省/无法识别时返回 None。"""
    if not style_id:
        return None
    s = style_id.strip()
    for pattern, _ in _HEADING_NAME_PATTERNS:
        match = pattern.match(s)
        if match:
            level = int(match.group(1))
            if HEADING_LEVEL_MIN <= level <= HEADING_LEVEL_MAX:
                return level
    cn_map = {'一': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6}
    m_cn = re.match(r'^(?:第\s*)?(?:(?<!副)标题\s*([一二三四五六1-6])|([一二三四五六1-6])\s*级(?:\s*(?:标题|正文标题|目录))?)$', s)
    if m_cn:
        v = m_cn.group(1) or m_cn.group(2)
        level = cn_map.get(v, int(v) if v.isdigit() else 0)
        if HEADING_LEVEL_MIN <= level <= HEADING_LEVEL_MAX:
            return level
    return None


def heading_style_candidates(styles_root) -> List[HeadingStyleCandidate]:
    """列出已解析 ``w:styles`` 根元素中全部 Heading 段落样式候选（按出现顺序）。"""
    if styles_root is None:
        return []
    candidates: List[HeadingStyleCandidate] = []
    for index, style in enumerate(styles_root.iter(_qn("style"))):
        if style.get(_qn("type")) != "paragraph":
            continue
        style_id = style.get(_qn("styleId"))
        name_elem = style.find(_qn("name"))
        if not style_id or name_elem is None:
            continue
        name = name_elem.get(_qn("val")) or ""
        level = 0
        builtin_name = False
        for pattern, is_builtin in _HEADING_NAME_PATTERNS:
            match = pattern.match(name) or pattern.match(style_id)
            if match:
                level = int(match.group(1))
                builtin_name = is_builtin
                break
        if not (HEADING_LEVEL_MIN <= level <= HEADING_LEVEL_MAX):
            cn_map = {'一': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6}
            m_cn = (
                re.match(r'^(?:第\s*)?(?:(?<!副)标题\s*([一二三四五六1-6])|([一二三四五六1-6])\s*级(?:\s*(?:标题|正文标题|目录))?)$', name.strip())
                or re.match(r'^(?:第\s*)?(?:(?<!副)标题\s*([一二三四五六1-6])|([一二三四五六1-6])\s*级(?:\s*(?:标题|正文标题|目录))?)$', style_id.strip())
            )
            if m_cn:
                v = m_cn.group(1) or m_cn.group(2)
                level = cn_map.get(v, int(v) if v.isdigit() else 0)
        if not (HEADING_LEVEL_MIN <= level <= HEADING_LEVEL_MAX):
            otl = _style_outline_level(style)
            if otl is not None and 0 <= otl <= 5:
                level = otl + 1
        if not HEADING_LEVEL_MIN <= level <= HEADING_LEVEL_MAX:
            continue
        based_on_elem = style.find(_qn("basedOn"))
        # 自定义派生样式（customStyle=1 且有 basedOn）即使沿用了内置名称（如“标题1”），
        # 也不是 Word 自带样式；否则同一级的内置样式与派生样式会被当成同类，
        # 使“优先内置名称”的决策失效。
        if builtin_name and based_on_elem is not None and style.get(_qn("customStyle")) == "1":
            builtin_name = False
        candidates.append(
            HeadingStyleCandidate(
                style_id=style_id,
                level=level,
                name=name,
                index=index,
                custom=style.get(_qn("customStyle")) == "1",
                outline_level=_style_outline_level(style),
                based_on=(based_on_elem.get(_qn("val")) or "") if based_on_elem is not None else "",
                builtin_name=builtin_name,
            )
        )
    return candidates


def heading_style_usage(document_root) -> Dict[str, int]:
    """统计 ``document.xml`` 中各段落样式（``w:pStyle``）被引用的次数。"""
    if document_root is None:
        return {}
    usage: Dict[str, int] = {}
    for style_ref in document_root.iter(_qn("pStyle")):
        style_id = style_ref.get(_qn("val"))
        if style_id:
            usage[style_id] = usage.get(style_id, 0) + 1
    return usage


def _candidate_rank(
    candidate: HeadingStyleCandidate,
    heading_ids: set,
    usage: Optional[Dict[str, int]] = None,
) -> tuple:
    """候选优先级排序键（元组越小越优先）。

    文档实际使用次数是最强信号：正文真的在用哪个样式，就应当继续用哪个。
    没有 usage 信息（或并列）时才退化为「哪个更像内置 Heading」。
    """
    count = usage.get(candidate.style_id, 0) if usage else 0
    return (
        -count,
        1 if candidate.custom else 0,
        0 if candidate.outline_level is not None else 1,
        1 if candidate.based_on in heading_ids else 0,
        0 if candidate.builtin_name else 1,
        candidate.index,
    )


def resolve_heading_styles(
    styles_root, usage: Optional[Dict[str, int]] = None
) -> Dict[int, str]:
    """建立 Heading 级别 -> styleId 映射，并确定性消解同级多候选冲突。

    这是「构建时要写哪个 styleId」的唯一决策点。同一级别出现多个候选时，
    依次比较：文档实际使用次数、是否自定义样式、是否显式声明大纲级别、
    是否基于其他 Heading 派生、是否英文内置样式名、``styles.xml`` 中的位置。

    缺省按出现顺序覆盖会让靠后的自定义样式（如基于 ``heading 1`` 派生的
    ``标题1``）顶掉真正的内置 Heading，构建出的章节标题因此丢掉内置样式
    语义（大纲级别、编号关联 ``numId``、TOC 归属），故必须显式择优。
    """
    candidates = heading_style_candidates(styles_root)
    if not candidates:
        return {}
    heading_ids = {candidate.style_id for candidate in candidates}
    best: Dict[int, HeadingStyleCandidate] = {}
    for candidate in candidates:
        current = best.get(candidate.level)
        if current is None or _candidate_rank(
            candidate, heading_ids, usage
        ) < _candidate_rank(current, heading_ids, usage):
            best[candidate.level] = candidate
    return {level: candidate.style_id for level, candidate in sorted(best.items())}


def resolve_heading_styles_from_xml(
    styles_xml: bytes, usage: Optional[Dict[str, int]] = None
) -> Dict[int, str]:
    """:func:`resolve_heading_styles` 的字节入口，内部安全解析 ``styles.xml``。"""
    if not styles_xml:
        return {}
    return resolve_heading_styles(
        parse_xml_safe(styles_xml, "word/styles.xml"), usage=usage
    )


def parse_heading_styles(styles_xml: bytes) -> Dict[str, int]:
    """从 ``styles.xml`` 建立 styleId -> Heading 级别（1~6）识别映射。

    识别映射刻意保留**全部**同级候选（不做择优）：正文里出现的任何一种
    标题样式都必须能被认出来，否则标题树会漏掉整章内容。择优只发生在
    :func:`resolve_heading_styles`（决定构建时写哪个 styleId）。
    """
    if not styles_xml:
        return {}
    root = parse_xml_safe(styles_xml, "word/styles.xml")
    return {candidate.style_id: candidate.level for candidate in heading_style_candidates(root)}


def _insert_ordered_child(
    parent,
    child,
    *,
    after_tags: Tuple[str, ...] = (),
    before_tags: Tuple[str, ...] = (),
) -> None:
    """按 OOXML Schema 顺序将 ``child`` 插入 ``parent``。"""
    if before_tags:
        before_set = set(before_tags)
        for idx, existing in enumerate(parent):
            if existing.tag in before_set:
                parent.insert(idx, child)
                return
    if after_tags:
        after_set = set(after_tags)
        last_idx = -1
        for idx, existing in enumerate(parent):
            if existing.tag in after_set:
                last_idx = idx
        if last_idx >= 0:
            parent.insert(last_idx + 1, child)
            return
    parent.append(child)


def _pick_heading_style_id(level: int, used_casefold: set) -> str:
    """为缺失标题级别生成不与 ``styles.xml`` 现有任意 ``styleId``（大小写不敏感）撞号的 ID。"""
    candidates = ["Heading{0}".format(level), "DocHeading{0}".format(level)]
    for cand in candidates:
        if cand.casefold() not in used_casefold:
            return cand
    idx = 2
    while True:
        cand = "DocHeading{0}_{1}".format(level, idx)
        if cand.casefold() not in used_casefold:
            return cand
        idx += 1


def _clone_heading_style(
    donor_elem,
    new_sid: str,
    level: int,
    body_style: str,
    has_body_style: bool,
):
    """克隆相近级别标题样式并规范化为内置 ``heading {level}`` 段落样式。"""
    elem = copy.deepcopy(donor_elem)
    elem.set(_qn("type"), "paragraph")
    elem.set(_qn("styleId"), new_sid)
    elem.attrib.pop(_qn("default"), None)
    elem.attrib.pop(_qn("customStyle"), None)

    name_el = elem.find(_qn("name"))
    if name_el is None:
        name_el = etree.Element(_qn("name"))
        elem.insert(0, name_el)
    name_el.set(_qn("val"), "heading {0}".format(level))

    for tag in (
        _qn("link"),
        _qn("rsid"),
        _qn("semiHidden"),
        _qn("unhideWhenUsed"),
        _qn("aliases"),
    ):
        for child in list(elem.findall(tag)):
            elem.remove(child)

    if has_body_style and body_style:
        next_el = elem.find(_qn("next"))
        if next_el is None:
            next_el = etree.Element(_qn("next"))
            _insert_ordered_child(
                elem,
                next_el,
                after_tags=(_qn("basedOn"), _qn("name")),
                before_tags=(
                    _qn("autoRedefine"),
                    _qn("hidden"),
                    _qn("uiPriority"),
                    _qn("qFormat"),
                    _qn("locked"),
                    _qn("pPr"),
                    _qn("rPr"),
                ),
            )
        next_el.set(_qn("val"), body_style)

    if elem.find(_qn("qFormat")) is None:
        _insert_ordered_child(
            elem,
            etree.Element(_qn("qFormat")),
            before_tags=(
                _qn("locked"),
                _qn("personal"),
                _qn("personalCompose"),
                _qn("personalReply"),
                _qn("pPr"),
                _qn("rPr"),
                _qn("tblPr"),
                _qn("trPr"),
                _qn("tcPr"),
                _qn("tblStylePr"),
            ),
        )

    ppr = elem.find(_qn("pPr"))
    if ppr is None:
        ppr = etree.Element(_qn("pPr"))
        _insert_ordered_child(
            elem,
            ppr,
            before_tags=(
                _qn("rPr"),
                _qn("tblPr"),
                _qn("trPr"),
                _qn("tcPr"),
                _qn("tblStylePr"),
            ),
        )
    if level > 1:
        for pb in list(ppr.findall(_qn("pageBreakBefore"))):
            ppr.remove(pb)

    otl = ppr.find(_qn("outlineLvl"))
    if otl is None:
        otl = etree.Element(_qn("outlineLvl"))
        _insert_ordered_child(
            ppr,
            otl,
            before_tags=(
                _qn("divId"),
                _qn("cnfStyle"),
                _qn("rPr"),
                _qn("sectPr"),
                _qn("pPrChange"),
            ),
        )
    otl.set(_qn("val"), str(level - 1))

    num_pr = ppr.find(_qn("numPr"))
    if num_pr is not None:
        ilvl_el = num_pr.find(_qn("ilvl"))
        if ilvl_el is None:
            ilvl_el = etree.Element(_qn("ilvl"))
            num_pr.insert(0, ilvl_el)
        ilvl_el.set(_qn("val"), str(level - 1))

    return elem


def _lvl_attr(lvl_elem, child_tag: str) -> str:
    node = lvl_elem.find(_qn(child_tag)) if lvl_elem is not None else None
    return ((node.get(_qn("val")) if node is not None else "") or "").strip()


def _upgrade_heading_numbering(
    numbering_xml: Optional[bytes], synthesized_levels: List[int]
) -> Optional[bytes]:
    """为新补齐的深层标题启用 ``numId=1`` 中被置为 ``none`` 的多级小数编号。"""
    if not numbering_xml or not synthesized_levels:
        return numbering_xml
    nroot = parse_xml_safe(numbering_xml, "word/numbering.xml")
    num1 = next(
        (n for n in nroot.findall(_qn("num")) if n.get(_qn("numId")) == "1"),
        None,
    )
    if num1 is None:
        return numbering_xml
    abs_ref = num1.find(_qn("abstractNumId"))
    abs_id = (
        abs_ref.get(_qn("val")) if abs_ref is not None else num1.get(_qn("abstractNumId"))
    ) or ""
    if not abs_id:
        return numbering_xml
    abstract = next(
        (
            a
            for a in nroot.findall(_qn("abstractNum"))
            if a.get(_qn("abstractNumId")) == abs_id
        ),
        None,
    )
    if abstract is None:
        return numbering_xml

    lvls_by_ilvl: Dict[int, etree._Element] = {}
    for lvl_el in abstract.findall(_qn("lvl")):
        try:
            ilvl = int(lvl_el.get(_qn("ilvl"), ""))
        except (TypeError, ValueError):
            continue
        lvls_by_ilvl[ilvl] = lvl_el

    lvl1 = lvls_by_ilvl.get(1)
    if lvl1 is None:
        return numbering_xml
    if (
        _lvl_attr(lvl1, "numFmt") != "decimal"
        or "%1" not in _lvl_attr(lvl1, "lvlText")
        or "%2" not in _lvl_attr(lvl1, "lvlText")
    ):
        return numbering_xml

    changed = False
    for lvl in sorted(synthesized_levels):
        if lvl < 2:
            continue
        ilvl = lvl - 1
        prev_el = lvls_by_ilvl.get(ilvl - 1)
        if prev_el is None:
            continue
        if _lvl_attr(prev_el, "numFmt") != "decimal" or "%1" not in _lvl_attr(prev_el, "lvlText"):
            continue
        cur_el = lvls_by_ilvl.get(ilvl)
        cur_fmt = _lvl_attr(cur_el, "numFmt")
        cur_txt = _lvl_attr(cur_el, "lvlText")
        if cur_el is not None and cur_fmt not in ("", "none") and cur_txt != "":
            continue

        expected_txt = ".".join("%{0}".format(i) for i in range(1, lvl + 1))
        if cur_el is None:
            cur_el = copy.deepcopy(prev_el)
            cur_el.set(_qn("ilvl"), str(ilvl))
            for ps in list(cur_el.findall(_qn("pStyle"))):
                cur_el.remove(ps)
            abstract.insert(list(abstract).index(prev_el) + 1, cur_el)

        start_el = cur_el.find(_qn("start"))
        if start_el is None:
            start_el = etree.Element(_qn("start"))
            cur_el.insert(0, start_el)
        start_el.set(_qn("val"), "1")

        fmt_el = cur_el.find(_qn("numFmt"))
        if fmt_el is None:
            fmt_el = etree.Element(_qn("numFmt"))
            _insert_ordered_child(
                cur_el,
                fmt_el,
                after_tags=(_qn("start"),),
                before_tags=(
                    _qn("lvlRestart"),
                    _qn("pStyle"),
                    _qn("isLgl"),
                    _qn("suff"),
                    _qn("lvlText"),
                    _qn("lvlPicBulletId"),
                    _qn("lvlJc"),
                    _qn("pPr"),
                    _qn("rPr"),
                ),
            )
        fmt_el.set(_qn("val"), "decimal")

        prev_suff = prev_el.find(_qn("suff"))
        for old_suff in list(cur_el.findall(_qn("suff"))):
            cur_el.remove(old_suff)
        if prev_suff is not None:
            _insert_ordered_child(
                cur_el,
                copy.deepcopy(prev_suff),
                before_tags=(
                    _qn("lvlText"),
                    _qn("lvlPicBulletId"),
                    _qn("lvlJc"),
                    _qn("pPr"),
                    _qn("rPr"),
                    _qn("legacy"),
                ),
            )

        txt_el = cur_el.find(_qn("lvlText"))
        if txt_el is None:
            txt_el = etree.Element(_qn("lvlText"))
            _insert_ordered_child(
                cur_el,
                txt_el,
                before_tags=(
                    _qn("lvlPicBulletId"),
                    _qn("lvlJc"),
                    _qn("pPr"),
                    _qn("rPr"),
                    _qn("legacy"),
                ),
            )
        txt_el.set(_qn("val"), expected_txt)

        prev_tabs = prev_el.find("./" + _qn("pPr") + "/" + _qn("tabs"))
        if prev_tabs is not None:
            cur_ppr = cur_el.find(_qn("pPr"))
            if cur_ppr is None:
                cur_ppr = etree.Element(_qn("pPr"))
                _insert_ordered_child(
                    cur_el, cur_ppr, before_tags=(_qn("rPr"), _qn("legacy"))
                )
            if cur_ppr.find(_qn("tabs")) is None:
                new_tabs = copy.deepcopy(prev_tabs)
                for tab in new_tabs.findall(_qn("tab")):
                    raw_pos = (tab.get(_qn("pos")) or "").strip()
                    try:
                        tab.set(_qn("pos"), str(int(raw_pos) + 360))
                    except ValueError:
                        pass
                _insert_ordered_child(
                    cur_ppr,
                    new_tabs,
                    before_tags=(
                        _qn("suppressAutoHyphens"),
                        _qn("kinsoku"),
                        _qn("wordWrap"),
                        _qn("overflowPunct"),
                        _qn("topLinePunct"),
                        _qn("autoSpaceDE"),
                        _qn("autoSpaceDN"),
                        _qn("bidi"),
                        _qn("adjustRightInd"),
                        _qn("snapToGrid"),
                        _qn("spacing"),
                        _qn("ind"),
                        _qn("contextualSpacing"),
                        _qn("mirrorIndents"),
                        _qn("suppressOverlap"),
                        _qn("jc"),
                        _qn("textDirection"),
                        _qn("textAlignment"),
                        _qn("textboxTightWrap"),
                        _qn("outlineLvl"),
                        _qn("divId"),
                        _qn("cnfStyle"),
                        _qn("rPr"),
                        _qn("sectPr"),
                        _qn("pPrChange"),
                    ),
                )

        lvls_by_ilvl[ilvl] = cur_el
        changed = True

    if not changed:
        return numbering_xml
    return etree.tostring(nroot, xml_declaration=True, encoding="UTF-8", standalone=True)


def ensure_heading_styles_xml(
    styles_xml: bytes,
    heading_styles: Optional[Dict[int, str]] = None,
    *,
    numbering_xml: Optional[bytes] = None,
    body_style: str = "",
    max_level: int = HEADING_LEVEL_MAX,
) -> Tuple[bytes, Optional[bytes], Dict[int, str], List[int]]:
    """补齐模板 ``styles.xml`` 中缺失的内置标题样式及对应多级编号。

    许多 Word 模板仅在文档实际用到 1~4 级时才物化 ``heading 1``~``heading 4``，
    5/6 级只留在 ``latentStyles`` 中。此前回退映射到 ``heading 4`` 会导致导出
    Word 里 5/6 级标题全部变成 4 级。本函数克隆相邻已定义标题样式生成真正
    独立的 ``heading {N}``（``outlineLvl = N - 1``），并在 ``numId=1`` 为
    多级点号标题列表时启用被置 ``none`` 的层级编号。
    """
    if not styles_xml:
        return styles_xml, numbering_xml, dict(heading_styles or {}), []
    styles_root = parse_xml_safe(styles_xml, "word/styles.xml")
    all_style_ids_cf = set()
    para_style_elems: Dict[str, etree._Element] = {}
    for style in styles_root.findall(_qn("style")):
        sid = (style.get(_qn("styleId")) or "").strip()
        if not sid:
            continue
        all_style_ids_cf.add(sid.casefold())
        if style.get(_qn("type")) == "paragraph":
            para_style_elems[sid] = style

    defined: Dict[int, str] = {
        lvl: sid
        for lvl, sid in resolve_heading_styles(styles_root).items()
        if HEADING_LEVEL_MIN <= lvl <= max_level and sid in para_style_elems
    }
    if heading_styles:
        used_sids = set(defined.values())
        for raw_lvl in sorted(heading_styles.keys(), key=lambda k: int(k)):
            try:
                lvl = int(raw_lvl)
            except (TypeError, ValueError):
                continue
            sid = str(heading_styles[raw_lvl] or "").strip()
            if not (HEADING_LEVEL_MIN <= lvl <= max_level) or not sid:
                continue
            if lvl not in defined and sid in para_style_elems and sid not in used_sids:
                defined[lvl] = sid
                used_sids.add(sid)

    if not defined:
        return styles_xml, numbering_xml, dict(heading_styles or {}), []

    missing = [lvl for lvl in range(HEADING_LEVEL_MIN, max_level + 1) if lvl not in defined]
    if not missing:
        return styles_xml, numbering_xml, dict(sorted(defined.items())), []

    has_body_style = bool(body_style and body_style in para_style_elems)
    synthesized: List[int] = []
    for lvl in missing:
        shallower = [k for k in defined if k < lvl]
        deeper = [k for k in defined if k > lvl]
        donor_lvl = max(shallower) if shallower else min(deeper)
        donor_elem = para_style_elems[defined[donor_lvl]]
        new_sid = _pick_heading_style_id(lvl, all_style_ids_cf)
        new_elem = _clone_heading_style(
            donor_elem, new_sid, lvl, body_style, has_body_style
        )
        styles_root.append(new_elem)
        defined[lvl] = new_sid
        para_style_elems[new_sid] = new_elem
        all_style_ids_cf.add(new_sid.casefold())
        synthesized.append(lvl)

    new_styles_xml = etree.tostring(
        styles_root, xml_declaration=True, encoding="UTF-8", standalone=True
    )
    new_numbering_xml = _upgrade_heading_numbering(numbering_xml, synthesized)
    return new_styles_xml, new_numbering_xml, dict(sorted(defined.items())), synthesized


# 兼容性别名：旧调用方按 ``OOXMLSecurityError`` 或 ``is_*`` 辅助使用。
__all__ = [
    "infer_heading_level_from_style_id",
    "OOXMLSecurityError",
    "PARSE_LIMITS",
    "DocxPackage",
    "HeadingStyleCandidate",
    "HEADING_LEVEL_MAX",
    "HEADING_LEVEL_MIN",
    "heading_style_candidates",
    "heading_style_usage",
    "parse_heading_styles",
    "resolve_heading_styles",
    "resolve_heading_styles_from_xml",
    "ensure_heading_styles_xml",
    "read_docx_package",
    "parse_xml_safe",
    "is_xml_part",
]
