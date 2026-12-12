"""Low-level OOXML helpers for thesis formatting."""
from __future__ import annotations

from typing import Dict


def add_bottom_border(paragraph, color: str = "000000", size: int = 6) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    ppr = paragraph._p.get_or_add_pPr()
    pbdr = ppr.find(qn("w:pBdr"))
    if pbdr is None:
        pbdr = OxmlElement("w:pBdr")
        ppr.append(pbdr)
    bottom = pbdr.find(qn("w:bottom"))
    if bottom is None:
        bottom = OxmlElement("w:bottom")
        pbdr.append(bottom)
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), str(size))
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), color)


def add_page_number(paragraph, prefix: str = "第 ", suffix: str = " 页") -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    paragraph.add_run(prefix)
    run = paragraph.add_run()
    for fld_type, text in [("begin", None), (None, " PAGE "), ("separate", None), (None, "1"), ("end", None)]:
        if fld_type:
            fld = OxmlElement("w:fldChar")
            fld.set(qn("w:fldCharType"), fld_type)
            run._r.append(fld)
        else:
            node = OxmlElement("w:instrText" if text == " PAGE " else "w:t")
            if text == " PAGE ":
                node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            node.text = text
            run._r.append(node)
    paragraph.add_run(suffix)


def _has_cover_section_hint(doc) -> bool:
    """多节论文若首节含典型封面字段（学校代码/学号/指导教师/学位论文），默认跳过封面节页眉页码。"""
    if len(doc.sections) <= 1:
        return False
    head_text = "\n".join((p.text or "").strip() for p in doc.paragraphs[:15] if (p.text or "").strip())
    cover_markers = ("学校代码", "分类号", "密级", "学号", "指导教师", "答辩日期", "学位论文", "申请学位")
    return sum(1 for m in cover_markers if m in head_text) >= 2


def apply_headers_footers(doc, spec: Dict) -> Dict[str, int]:
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    counts = {"headers": 0, "footers": 0, "separator_lines": 0, "skipped_cover_sections": 0}
    skip_first_section = bool(spec.get("skip_cover_header_footer", True)) and _has_cover_section_hint(doc)

    for idx, section in enumerate(doc.sections):
        if skip_first_section and idx == 0:
            counts["skipped_cover_sections"] += 1
            continue
        if skip_first_section and idx == 1:
            section.header.is_linked_to_previous = False
            section.footer.is_linked_to_previous = False
        if spec.get("header_text"):
            paragraph = _first_paragraph(section.header)
            _replace_paragraph_text(paragraph, str(spec["header_text"]))
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            if spec.get("header_separator_line"):
                add_bottom_border(paragraph)
                counts["separator_lines"] += 1
            counts["headers"] += 1
        if spec.get("footer_page_numbers"):
            paragraph = _first_paragraph(section.footer)
            _clear_paragraph_content(paragraph)
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
            add_page_number(paragraph)
            counts["footers"] += 1
    return counts


def format_note_parts(doc, footnote_rule: Dict, endnote_rule: Dict) -> Dict[str, int]:
    from docx.opc.constants import RELATIONSHIP_TYPE as RT

    counts = {"footnotes": _format_note_part(doc, RT.FOOTNOTES, footnote_rule)}
    endnote_rel = getattr(
        RT,
        "ENDNOTES",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes",
    )
    counts["endnotes"] = _format_note_part(doc, endnote_rel, endnote_rule)
    return counts


def _first_paragraph(container):
    if container.paragraphs:
        return container.paragraphs[0]
    return container.add_paragraph()


def _replace_paragraph_text(paragraph, text: str) -> None:
    _clear_paragraph_content(paragraph)
    paragraph.add_run(text)


def _clear_paragraph_content(paragraph) -> None:
    from docx.oxml.ns import qn

    for child in list(paragraph._p):
        if child.tag in {qn("w:r"), qn("w:hyperlink")}:
            paragraph._p.remove(child)


def _is_content_note(note_el, qn) -> bool:
    note_type = note_el.get(qn("w:type")) or ""
    if note_type in ("separator", "continuationSeparator", "continuationNotice"):
        return False
    raw_id = note_el.get(qn("w:id"))
    if raw_id is not None:
        try:
            if int(raw_id) <= 0:
                return False
        except ValueError:
            pass
    return True


def _format_note_part(doc, rel_type, rule: Dict) -> int:
    from docx.oxml.ns import qn

    try:
        part = doc.part.part_related_by(rel_type)
    except KeyError:
        return 0
    root = _part_root(part)
    count = 0
    note_tags = {qn("w:footnote"), qn("w:endnote")}
    ref_tags = {qn("w:footnoteRef"), qn("w:endnoteRef")}
    for note_el in list(root):
        if note_el.tag not in note_tags or not _is_content_note(note_el, qn):
            continue
        for paragraph in note_el.findall(".//" + qn("w:p")):
            _set_paragraph_spacing(paragraph, rule)
        for run in note_el.findall(".//" + qn("w:r")):
            if any(child.tag in ref_tags for child in run):
                continue
            _set_run_rule(run, rule)
            count += 1
    _write_part_root(part, root)
    return count


def _part_root(part):
    if hasattr(part, "element"):
        return part.element
    from lxml import etree

    return etree.fromstring(part.blob)


def _write_part_root(part, root) -> None:
    if hasattr(part, "element"):
        return
    from lxml import etree

    part._blob = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _set_paragraph_spacing(paragraph, rule: Dict) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    if rule.get("line_spacing") is None:
        return
    ppr = paragraph.find(qn("w:pPr"))
    if ppr is None:
        ppr = OxmlElement("w:pPr")
        paragraph.insert(0, ppr)
    spacing = ppr.find(qn("w:spacing"))
    if spacing is None:
        spacing = OxmlElement("w:spacing")
        ppr.append(spacing)
    spacing.set(qn("w:lineRule"), "auto")
    spacing.set(qn("w:line"), str(int(float(rule["line_spacing"]) * 240)))


def _set_run_rule(run, rule: Dict) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    rpr = run.find(qn("w:rPr"))
    if rpr is None:
        rpr = OxmlElement("w:rPr")
        run.insert(0, rpr)
    if rule.get("font_name"):
        font_name = str(rule["font_name"])
        is_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in font_name)
        latin_font = str(rule.get("latin_font_name") or ("Times New Roman" if is_cjk else font_name))
        rfonts = rpr.find(qn("w:rFonts"))
        if rfonts is None:
            rfonts = OxmlElement("w:rFonts")
            rpr.append(rfonts)
        rfonts.set(qn("w:eastAsia"), font_name)
        rfonts.set(qn("w:ascii"), latin_font)
        rfonts.set(qn("w:hAnsi"), latin_font)
    if rule.get("font_size_pt") is not None:
        half_pt = str(int(round(float(rule["font_size_pt"]) * 2)))
        for tag in ("w:sz", "w:szCs"):
            size = rpr.find(qn(tag))
            if size is None:
                size = OxmlElement(tag)
                rpr.append(size)
            size.set(qn("w:val"), half_pt)
