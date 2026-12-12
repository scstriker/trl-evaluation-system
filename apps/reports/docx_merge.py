"""Word 文档合并：企业上传材料 + 系统生成章节。"""

import copy
import logging
import re
import sys
import tempfile
from io import BytesIO
from pathlib import Path

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

logger = logging.getLogger(__name__)

SYSTEM_CHAPTER_MARKERS = (
    "4 评价准则",
    "5 技术就绪度评价",
    "5 制造成熟度评价",
    "6 总结",
    "7 附录",
)

# 与 overview_fill 生成企业模板时的附录标题文案保持一致
ENTERPRISE_APPENDIX_A_HEADING = "附录A  WBST表格"
ENTERPRISE_APPENDIX_B_HEADING = "附录B  评价支撑信息清单"
ENTERPRISE_CHAPTER_3_HEADING = "3 评价对象研发信息"

APPENDIX_A_ANCHOR_RE = re.compile(r"^附录A\s+WBST", re.IGNORECASE)
CHAPTER_FOUR_PLUS_RE = re.compile(r"^([4-9])\s+\S")
NUMBERED_APPENDIX_CHAPTER_RE = re.compile(r"^[0-9]+\s+附录")


class PackageDocxValidationError(ValueError):
    """企业材料含系统正文章节时抛出，携带段落诊断信息。"""

    def __init__(
        self,
        message: str,
        *,
        paragraph_index: int,
        style_name: str | None,
        outline_level: int | None,
        matched_rule: str,
        text_preview: str,
    ):
        super().__init__(message)
        self.paragraph_index = paragraph_index
        self.style_name = style_name
        self.outline_level = outline_level
        self.matched_rule = matched_rule
        self.text_preview = text_preview


def _normalize_paragraph_text(text: str) -> str:
    text = text.replace("\x07", "").replace("\r", "\n")
    text = text.strip()
    return re.sub(r"[ \t\u00a0]+", " ", text)


def _paragraph_text(element, parent):
    if element.tag != qn("w:p"):
        return ""
    return _normalize_paragraph_text("".join(run.text for run in Paragraph(element, parent).runs))


def _is_toc_style(style_name: str) -> bool:
    if not style_name:
        return False
    lower = style_name.lower()
    return lower.startswith("toc") or lower.startswith("目录")


def _paragraph_ooxml_meta(paragraph: Paragraph, *, body_index: int, paragraph_index: int) -> dict:
    style_name = paragraph.style.name if paragraph.style else ""
    outline_level = None
    p_pr = paragraph._p.pPr
    if p_pr is not None:
        ol = p_pr.find(qn("w:outlineLvl"))
        if ol is not None:
            val = ol.get(qn("w:val"))
            if val is not None:
                try:
                    outline_level = int(val)
                except ValueError:
                    outline_level = None
    text = _normalize_paragraph_text(paragraph.text)
    return {
        "body_index": body_index,
        "paragraph_index": paragraph_index,
        "text": text,
        "style_name": style_name,
        "outline_level": outline_level,
        "is_toc_style": _is_toc_style(style_name),
    }


def _iter_body_paragraph_metas(doc):
    paragraph_index = 0
    for body_index, child in enumerate(doc.element.body):
        if child.tag != qn("w:p"):
            continue
        yield _paragraph_ooxml_meta(Paragraph(child, doc), body_index=body_index, paragraph_index=paragraph_index)
        paragraph_index += 1


def _is_structural_h1(text: str, meta: dict) -> bool:
    if meta.get("is_toc_style"):
        return False
    style_name = meta.get("style_name") or ""
    if style_name == "Heading 1":
        return True
    if style_name.startswith("标题") and "1" in style_name:
        return True
    if meta.get("outline_level") == 0:
        return True
    return False


def _is_enterprise_appendix_anchor(text: str) -> bool:
    if not text:
        return False
    norm = _normalize_paragraph_text(text)
    if APPENDIX_A_ANCHOR_RE.match(norm):
        return True
    if re.match(r"^附录B\s+", norm, re.IGNORECASE):
        return True
    return False


def _matches_appendix_a_split_anchor(text: str) -> bool:
    return bool(APPENDIX_A_ANCHOR_RE.match(_normalize_paragraph_text(text)))


def _is_chapter_three_heading(meta: dict) -> bool:
    text = meta["text"]
    if text != ENTERPRISE_CHAPTER_3_HEADING and not text.startswith(ENTERPRISE_CHAPTER_3_HEADING):
        return False
    return _is_structural_h1(text, meta)


def _matched_forbidden_rule(meta: dict) -> str | None:
    text = meta["text"]
    if not text or meta["is_toc_style"]:
        return None
    if _is_enterprise_appendix_anchor(text):
        return None
    if not _is_structural_h1(text, meta):
        return None
    if NUMBERED_APPENDIX_CHAPTER_RE.match(text):
        return "numbered_appendix_heading"
    chapter = CHAPTER_FOUR_PLUS_RE.match(text)
    if chapter:
        return f"structural_h1:{chapter.group(1)}"
    for marker in SYSTEM_CHAPTER_MARKERS:
        if text == marker:
            return f"marker:{marker}"
        if text.startswith(marker) and len(text) <= len(marker) + 24:
            return f"marker_prefix:{marker}"
    return None


def _validation_user_message(meta: dict, matched_rule: str) -> str:
    idx = meta["paragraph_index"] + 1
    style = meta["style_name"] or "（无样式）"
    outline = meta["outline_level"]
    outline_part = f"，大纲级别：{outline}" if outline is not None else ""
    preview = meta["text"][:80]
    return (
        f"企业报告材料第 {idx} 段（样式：{style}{outline_part}）被判定为系统正文章节「{preview}」"
        f"（依据：{matched_rule}）。请仅填写第 1～3 章与附录 A/B。"
    )


def validate_package_docx(path_or_bytes):
    """企业报告材料不得包含系统生成的正文章节（第 4 章起）；按 OOXML 结构判定，附录 A/B 锚点允许。"""
    if isinstance(path_or_bytes, (bytes, bytearray)):
        doc = Document(BytesIO(path_or_bytes))
    else:
        doc = Document(str(path_or_bytes))
    for meta in _iter_body_paragraph_metas(doc):
        matched = _matched_forbidden_rule(meta)
        if matched is None:
            continue
        message = _validation_user_message(meta, matched)
        raise PackageDocxValidationError(
            message,
            paragraph_index=meta["paragraph_index"],
            style_name=meta["style_name"],
            outline_level=meta["outline_level"],
            matched_rule=matched,
            text_preview=meta["text"][:80],
        )
    return True


def validate_overview_docx(path_or_bytes):
    """兼容旧分卷上传：等同 package 校验。"""
    return validate_package_docx(path_or_bytes)


def _is_appendix_split_heading(text: str, *, after_chapter_3: bool, style_name: str = "") -> bool:
    """是否在正文与附录之间拆分；须在第 3 章之后且命中附录 A 锚点。"""
    if not after_chapter_3:
        return False
    if not _matches_appendix_a_split_anchor(text):
        return False
    return True


def _find_appendix_split_index(source_doc) -> int | None:
    saw_chapter_3 = False
    for meta in _iter_body_paragraph_metas(source_doc):
        text = meta["text"]
        if not text:
            continue
        if text.startswith("请填写") or text.startswith("【填写说明】"):
            continue
        if _is_chapter_three_heading(meta):
            saw_chapter_3 = True
        if _is_appendix_split_heading(text, after_chapter_3=saw_chapter_3, style_name=meta["style_name"]):
            return meta["body_index"]
    return None


def _find_appendix_body_index(source_doc) -> int | None:
    return _find_appendix_split_index(source_doc)


def _subset_docx_bytes(source_bytes: bytes, keep_start: int, keep_end: int | None = None) -> bytes:
    doc = Document(BytesIO(source_bytes))
    body = doc.element.body
    children = list(body)
    keep_end = len(children) if keep_end is None else keep_end
    sect = None
    for child in reversed(children):
        if child.tag == qn("w:sectPr"):
            sect = child
            break
    for idx in range(len(children) - 1, -1, -1):
        if keep_start <= idx < keep_end:
            continue
        if children[idx] is sect:
            continue
        body.remove(children[idx])
    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _split_package_python(payload: bytes, split_idx: int) -> tuple[bytes, bytes]:
    chapters = _subset_docx_bytes(payload, 0, split_idx)
    appendices = _subset_docx_bytes(payload, split_idx, None)
    return chapters, appendices


def _split_package_com(payload: bytes, split_start: int) -> tuple[bytes, bytes]:
    import pythoncom
    import shutil
    import win32com.client

    pythoncom.CoInitialize()
    word = None
    try:
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        with tempfile.TemporaryDirectory() as tmp:
            full = Path(tmp) / "full.docx"
            full.write_bytes(payload)
            part1 = Path(tmp) / "chapters.docx"
            part2 = Path(tmp) / "appendices.docx"
            shutil.copy(full, part1)
            shutil.copy(full, part2)

            doc1 = word.Documents.Open(str(part1), ReadOnly=False, AddToRecentFiles=False, Visible=False)
            try:
                doc1.Range(split_start, doc1.Content.End).Delete()
                doc1.Save()
            finally:
                doc1.Close(False)

            doc2 = word.Documents.Open(str(part2), ReadOnly=False, AddToRecentFiles=False, Visible=False)
            try:
                doc2.Range(0, split_start).Delete()
                doc2.Save()
            finally:
                doc2.Close(False)

            return part1.read_bytes(), part2.read_bytes()
    finally:
        if word is not None:
            word.Quit()
        pythoncom.CoUninitialize()


def split_package_docx(path_or_bytes) -> tuple[bytes, bytes | None]:
    """Split enterprise package into (chapters_1_3, appendices_or_None).

    Split at the first appendix-A anchor (``附录A … WBST``) after chapter 3. Prefer COM on
    win32; python-docx fallback by body element index. If no anchor, return (full_bytes, None).
    """
    if isinstance(path_or_bytes, (bytes, bytearray)):
        payload = bytes(path_or_bytes)
    else:
        payload = Path(path_or_bytes).read_bytes()

    split_idx = _find_appendix_body_index(Document(BytesIO(payload)))
    if split_idx is None:
        return payload, None

    if sys.platform == "win32":
        try:
            import pythoncom
            import win32com.client

            pythoncom.CoInitialize()
            word = win32com.client.DispatchEx("Word.Application")
            word.Visible = False
            word.DisplayAlerts = 0
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    full = Path(tmp) / "full.docx"
                    full.write_bytes(payload)
                    doc = word.Documents.Open(str(full), ReadOnly=False, AddToRecentFiles=False, Visible=False)
                    try:
                        split_start = None
                        saw_chapter_3 = False
                        for para in doc.Paragraphs:
                            text = _normalize_paragraph_text(para.Range.Text)
                            style_name = ""
                            try:
                                style_name = str(para.Style.NameLocal or para.Style.Name or "")
                            except Exception:  # noqa: BLE001
                                style_name = ""
                            if text.startswith("请填写") or text.startswith("【填写说明】"):
                                continue
                            if text == ENTERPRISE_CHAPTER_3_HEADING or text.startswith(
                                ENTERPRISE_CHAPTER_3_HEADING
                            ):
                                if style_name == "Heading 1" or style_name.startswith("标题"):
                                    saw_chapter_3 = True
                            if _is_appendix_split_heading(
                                text, after_chapter_3=saw_chapter_3, style_name=style_name
                            ):
                                split_start = para.Range.Start
                                break
                    finally:
                        doc.Close(False)
                    if split_start is not None:
                        return _split_package_com(payload, split_start)
            finally:
                word.Quit()
                pythoncom.CoUninitialize()
        except Exception as exc:
            logger.warning("Word COM 拆分企业材料失败，回退 python-docx：%s", exc)

    return _split_package_python(payload, split_idx)


def append_enterprise_part(base_bytes: bytes, part_bytes: bytes, *, use_word_com: bool = True) -> bytes:
    """在文末插入企业 Word 片段，不注入附录章标题。"""
    if use_word_com and sys.platform == "win32":
        try:
            return merge_with_word_com(base_bytes, [(part_bytes, None)])
        except Exception as exc:
            logger.warning("Word COM 插入企业附录失败，回退 python-docx：%s", exc)
    doc = Document(BytesIO(base_bytes))
    append_docx_bytes(doc, part_bytes)
    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _remove_empty_section_before_contents(document):
    paragraphs = document.paragraphs
    section_start = 0
    for index, paragraph in enumerate(paragraphs[:-1]):
        if paragraph._p.find(".//" + qn("w:sectPr")) is None:
            continue
        if "".join(paragraphs[index + 1].text.split()) == "目录":
            section = paragraphs[section_start:index + 1]
            if not any(p.text.strip() or p._p.find(".//" + qn("w:drawing")) is not None for p in section):
                for empty in section:
                    empty._p.getparent().remove(empty._p)
            return
        section_start = index + 1


def trim_template_front_matter(document):
    """删除已渲染模板中从「1 概况」起的正文，保留封面与扉页，供插入企业 Word。"""
    _remove_empty_section_before_contents(document)
    body = document.element.body
    children = list(body)
    start = None
    for idx, child in enumerate(children):
        if child.tag != qn("w:p"):
            continue
        text = _paragraph_text(child, document)
        if text == "1 概况" or text.startswith("1 概况"):
            start = idx
            break
    if start is None:
        return
    sect = None
    for child in reversed(children):
        if child.tag == qn("w:sectPr"):
            sect = child
            break
    for child in children[start:]:
        if child is sect:
            continue
        body.remove(child)


_REL_ID_ATTRS = (qn("r:embed"), qn("r:id"))


def _collect_embed_ids(element, ids):
    for attr in _REL_ID_ATTRS:
        value = element.get(attr)
        if value:
            ids.add(value)
    for child in element:
        _collect_embed_ids(child, ids)


def _remap_embed_ids(element, id_map):
    for attr in _REL_ID_ATTRS:
        old = element.get(attr)
        if old and old in id_map:
            element.set(attr, id_map[old])
    for child in element:
        _remap_embed_ids(child, id_map)


def _part_rel_map(target_doc, source_doc, needed_ids):
    """将 source 中被引用的部件关系复制到 target，避免 rId 与目标壳层错配。"""
    mapping = {}
    for r_id in needed_ids:
        rel = source_doc.part.rels.get(r_id)
        if rel is None:
            continue
        try:
            if rel.is_external:
                mapping[r_id] = target_doc.part.relate_to(rel.target_ref, rel.reltype, is_external=True)
            elif rel.reltype == RT.IMAGE:
                image = target_doc.part.package.get_or_add_image_part(BytesIO(rel.target_part.blob))
                mapping[r_id] = target_doc.part.relate_to(image, RT.IMAGE)
            else:
                mapping[r_id] = target_doc.part.relate_to(rel.target_part, rel.reltype)
        except Exception as exc:  # noqa: BLE001
            logger.warning("复制 Word 关系 %s 失败：%s", r_id, exc)
    return mapping


def _trailing_sect_pr(source_doc):
    for child in reversed(list(source_doc.element.body)):
        if child.tag == qn("w:sectPr"):
            return copy.deepcopy(child)
        if child.tag == qn("w:p"):
            p_pr = child.find(qn("w:pPr"))
            if p_pr is not None:
                sect = p_pr.find(qn("w:sectPr"))
                if sect is not None:
                    return copy.deepcopy(sect)
    return None


def _section_break_paragraph(sect_pr):
    paragraph = OxmlElement("w:p")
    p_pr = OxmlElement("w:pPr")
    p_pr.append(sect_pr)
    paragraph.append(p_pr)
    return paragraph


def _append_body_elements(
    target_doc,
    source_doc,
    skip_before_heading=None,
    *,
    apply_source_section=False,
):
    """将 source 正文元素追加到 target（不含末尾 sectPr），并复制关系与分节。"""
    body = target_doc.element.body
    sect = None
    for child in list(body):
        if child.tag == qn("w:sectPr"):
            sect = child
    insert_at = body.index(sect) if sect is not None else len(body)
    if apply_source_section:
        source_sect = _trailing_sect_pr(source_doc)
        if source_sect is not None:
            body.insert(insert_at, _section_break_paragraph(source_sect))
            insert_at += 1
    started = skip_before_heading is None
    to_insert = []
    for child in list(source_doc.element.body):
        if child.tag == qn("w:sectPr"):
            continue
        if not started and child.tag == qn("w:p"):
            text = _paragraph_text(child, source_doc)
            if text.startswith(skip_before_heading or ""):
                started = True
            else:
                continue
        if not started:
            continue
        clone = copy.deepcopy(child)
        for section in clone.iter(qn("w:sectPr")):
            for tag in ("w:headerReference", "w:footerReference"):
                for reference in section.findall(qn(tag)):
                    section.remove(reference)
        needed = set()
        _collect_embed_ids(clone, needed)
        _remap_embed_ids(clone, _part_rel_map(target_doc, source_doc, needed))
        if sect is not None:
            for section in clone.iter(qn("w:sectPr")):
                for tag in ("w:footerReference", "w:headerReference"):
                    for reference in reversed(sect.findall(qn(tag))):
                        section.insert(0, copy.deepcopy(reference))
        to_insert.append(clone)
    for clone in to_insert:
        body.insert(insert_at, clone)
        insert_at += 1


def append_docx_file(
    target_doc,
    path,
    skip_before_heading=None,
    *,
    apply_source_section=False,
):
    if not Path(path).is_file():
        return
    source = Document(str(path))
    _append_body_elements(
        target_doc,
        source,
        skip_before_heading=skip_before_heading,
        apply_source_section=apply_source_section,
    )


def append_docx_bytes(
    target_doc,
    data: bytes,
    skip_before_heading=None,
    *,
    apply_source_section=False,
):
    source = Document(BytesIO(data))
    _append_body_elements(
        target_doc,
        source,
        skip_before_heading=skip_before_heading,
        apply_source_section=apply_source_section,
    )


def merge_overview_com(shell_bytes: bytes, overview_bytes: bytes) -> bytes:
    """用 Word 在壳层文末插入企业概况，避免跨文档合并时样式 ID 错位（版式与金标准一致）。"""
    return _merge_appendix_parts_word(shell_bytes, [(overview_bytes, None)])


def _body_section_start_index(doc) -> int:
    """返回包含「1 概况」的节序号（其后页眉应为项目名称，而非「目录」）。"""
    sec_idx = 0
    for paragraph in doc.paragraphs:
        p_pr = paragraph._p.pPr
        if p_pr is not None and p_pr.sectPr is not None:
            sec_idx += 1
        if re.fullmatch(r"1\s+概况", paragraph.text.strip()):
            return sec_idx
    return min(1, len(doc.sections))


def fix_body_section_headers(docx_bytes: bytes, header_line: str) -> bytes:
    """Word InsertFile 后常把正文节页眉落成「目录」；从第 1 章起恢复为报告页眉。"""
    if not header_line:
        return docx_bytes
    doc = Document(BytesIO(docx_bytes))
    start = _body_section_start_index(doc)
    for section in doc.sections[start:]:
        header = section.header
        if not header.paragraphs:
            header.add_paragraph(header_line)
            continue
        for paragraph in header.paragraphs:
            paragraph.text = header_line
    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def merge_with_word_com(base_bytes: bytes, inserts: list[tuple[bytes, str | None]]) -> bytes:
    """Windows Word COM：在文末依次 InsertFile。inserts: [(bytes, optional_heading)]."""
    if sys.platform != "win32":
        raise OSError("Word COM 仅适用于 Windows")
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    word = None
    try:
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        with tempfile.TemporaryDirectory() as tmp:
            base_path = Path(tmp) / "base.docx"
            base_path.write_bytes(base_bytes)
            doc = word.Documents.Open(str(base_path), ReadOnly=False, AddToRecentFiles=False, Visible=False)
            try:
                rng = doc.Content
                rng.Collapse(0)  # wdCollapseEnd
                for payload, heading in inserts:
                    if heading:
                        rng.InsertAfter("\r" + heading + "\r")
                        rng.Collapse(0)
                    part_path = Path(tmp) / "part.docx"
                    part_path.write_bytes(payload)
                    rng.InsertFile(str(part_path))
                    rng.Collapse(0)
                out_path = Path(tmp) / "merged.docx"
                doc.SaveAs2(str(out_path), FileFormat=16)
                return out_path.read_bytes()
            finally:
                doc.Close(False)
    finally:
        if word is not None:
            word.Quit()
        pythoncom.CoUninitialize()


def append_appendices_only(
    base_bytes: bytes,
    wbst_bytes: bytes | None,
    support_bytes: bytes | None,
    *,
    appendix_chapter: int = 7,
    use_word_com: bool = True,
) -> bytes:
    """在已含正文的 docx 末尾追附录章及 WBST、评价支撑信息文件内容。"""
    appendix_parts: list[tuple[bytes | None, str | None]] = [(None, f"{appendix_chapter} 附录")]
    if wbst_bytes:
        appendix_parts.append((wbst_bytes, "附录A  WBST表格"))
    if support_bytes:
        appendix_parts.append((support_bytes, "附录B  评价支撑信息清单"))
    if len(appendix_parts) == 1:
        return base_bytes

    if use_word_com and sys.platform == "win32":
        try:
            return _merge_appendix_parts_word(base_bytes, appendix_parts)
        except Exception as exc:
            logger.warning("Word COM 合并附录失败，回退 python-docx：%s", exc)

    doc = Document(BytesIO(base_bytes))
    for payload, heading in appendix_parts:
        if heading:
            doc.add_paragraph(heading)
        if payload:
            append_docx_bytes(doc, payload, apply_source_section=payload is wbst_bytes)
    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _merge_appendix_parts_word(base_bytes: bytes, parts: list[tuple[bytes | None, str | None]]) -> bytes:
    """COM 合并：支持仅标题或 InsertFile。"""
    if sys.platform != "win32":
        raise OSError("Word COM 仅适用于 Windows")
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    word = None
    try:
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        with tempfile.TemporaryDirectory() as tmp:
            base_path = Path(tmp) / "base.docx"
            base_path.write_bytes(base_bytes)
            doc = word.Documents.Open(str(base_path), ReadOnly=False, AddToRecentFiles=False, Visible=False)
            try:
                rng = doc.Content
                rng.Collapse(0)
                for payload, heading in parts:
                    if heading:
                        rng.InsertAfter("\r" + heading + "\r")
                        rng.Collapse(0)
                    if payload:
                        part_path = Path(tmp) / "part.docx"
                        part_path.write_bytes(payload)
                        rng.InsertFile(str(part_path))
                        rng.Collapse(0)
                out_path = Path(tmp) / "merged.docx"
                doc.SaveAs2(str(out_path), FileFormat=16)
                return out_path.read_bytes()
            finally:
                doc.Close(False)
    finally:
        if word is not None:
            word.Quit()
        pythoncom.CoUninitialize()
