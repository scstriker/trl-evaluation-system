"""企业报告材料 OOXML 校验与附录拆分回归。"""

from io import BytesIO
from pathlib import Path

import pytest
from django.conf import settings
from docx import Document
from docx.enum.style import WD_STYLE_TYPE

from apps.reports import docx_merge

BASE = Path(settings.BASE_DIR)
PACKAGE_TEMPLATE = BASE / "data" / "templates" / "enterprise" / "企业报告材料-模板.docx"


def _save_docx(build) -> bytes:
    buf = BytesIO()
    build.save(buf)
    return buf.getvalue()


def _minimal_with_paragraphs(*items):
    """items: str or (text, style_name)."""

    def _build():
        doc = Document()
        for item in items:
            if isinstance(item, tuple):
                text, style = item
                doc.add_paragraph(text, style=style)
            else:
                doc.add_paragraph(item)
        return doc

    return _save_docx(_build())


def test_validate_allows_body_mentioning_chapter_four():
    payload = _minimal_with_paragraphs(
        "1 概况",
        ("4 评价准则适用于本项目的特殊情况说明。", "Normal"),
        "附录A  WBST表格",
    )
    assert docx_merge.validate_package_docx(payload) is True


def test_validate_rejects_structural_chapter_four():
    payload = _minimal_with_paragraphs(
        "1 概况",
        ("4 评价准则", "Heading 1"),
    )
    with pytest.raises(docx_merge.PackageDocxValidationError) as exc_info:
        docx_merge.validate_package_docx(payload)
    err = exc_info.value
    assert err.paragraph_index == 1
    assert err.style_name == "Heading 1"
    assert "structural_h1:4" in err.matched_rule or err.matched_rule.startswith("marker")
    assert "第 2 段" in str(err)


def test_validate_ignores_toc_style_chapter_line():
    doc = Document()
    doc.styles.add_style("toc 1", WD_STYLE_TYPE.PARAGRAPH)
    doc.add_paragraph("1 概况", style="Heading 1")
    doc.add_paragraph("4 评价准则", style="toc 1")
    payload = _save_docx(doc)
    assert docx_merge.validate_package_docx(payload) is True


def test_split_not_at_inline_appendix_reference():
    payload = _minimal_with_paragraphs(
        ("3 评价对象研发信息", "Heading 1"),
        "正文详见附录A中的表格说明。",
        "附录A  WBST表格",
        "WBST内容",
    )
    chapters, apps = docx_merge.split_package_docx(payload)
    assert apps is not None
    ch_doc = Document(BytesIO(chapters))
    ch_text = "\n".join(p.text for p in ch_doc.paragraphs)
    assert "详见附录A" in ch_text
    app_doc = Document(BytesIO(apps))
    app_text = "\n".join(p.text for p in app_doc.paragraphs)
    assert "附录A  WBST表格" in app_text
    assert "WBST内容" in app_text


def test_split_real_template_anchor():
    if not PACKAGE_TEMPLATE.is_file():
        pytest.skip("企业报告材料模板未部署")
    chapters, apps = docx_merge.split_package_docx(PACKAGE_TEMPLATE.read_bytes())
    assert apps is not None
    ch_doc = Document(BytesIO(chapters))
    assert any("3 评价对象研发信息" in p.text for p in ch_doc.paragraphs)
    assert not any(docx_merge._matches_appendix_a_split_anchor(p.text) for p in ch_doc.paragraphs)
    app_doc = Document(BytesIO(apps))
    assert any(docx_merge._matches_appendix_a_split_anchor(p.text) for p in app_doc.paragraphs)


def test_validate_real_template_passes():
    if not PACKAGE_TEMPLATE.is_file():
        pytest.skip("企业报告材料模板未部署")
    assert docx_merge.validate_package_docx(PACKAGE_TEMPLATE.read_bytes()) is True