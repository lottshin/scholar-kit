from __future__ import annotations

import argparse
import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from docx import Document
from docx.shared import Cm, Pt

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import literature  # noqa: E402
from thesis_format import audit_document, format_document, load_spec_from_inputs  # noqa: E402


def _make_sample_thesis(path: Path) -> Path:
    doc = Document()
    sec = doc.sections[0]
    sec.top_margin = Cm(2.0)
    sec.left_margin = Cm(2.0)
    doc.styles["Normal"].font.size = Pt(10.5)

    doc.add_paragraph("一、绪论")
    doc.add_paragraph("（一）研究背景")
    doc.add_paragraph("这是一段待格式化的学位论文正文内容。")
    doc.add_paragraph("表 1 样本统计")
    doc.add_paragraph("参考文献")
    doc.add_paragraph("[1] 张三. 人工智能与社会治理[J]. 中国社会科学, 2025(1): 10-25.")
    doc.save(str(path))
    return path


def test_audit_and_format_docx_preserves_source_and_applies_spec(tmp_path: Path):
    src = _make_sample_thesis(tmp_path / "draft.docx")
    spec = load_spec_from_inputs(
        spec_text=(
            "上边距2.5cm，左边距3.0cm；正文小四宋体1.5倍行距首行缩进2字符；"
            "一级标题三号黑体居中；标题自动编号第一章 1.1；页眉：硕士学位论文，带分割线；页脚加页码；"
            "参考文献五号宋体悬挂缩进2字符。"
        )
    )

    audit = audit_document(src, spec)
    assert audit["status"] == "success"
    modified_ids = {item["id"] for item in audit["modified"]}
    assert "margin_top" in modified_ids
    assert "margin_left" in modified_ids
    assert "body_font_size_pt" in modified_ids

    # Refuse to overwrite original file
    overwrite_err = format_document(src, src, spec)
    assert overwrite_err["status"] == "error"
    assert overwrite_err["code"] == "OUTPUT_OVERWRITES_SOURCE"

    out_docx = tmp_path / "draft_formatted.docx"
    fmt = format_document(src, out_docx, spec)
    assert fmt["status"] == "success"
    assert fmt["original_preserved"] is True
    assert out_docx.is_file()
    assert fmt["applied_changes"]["numbered_headings"] >= 2
    assert fmt["applied_changes"]["header_footer"]["headers"] == 1

    formatted_doc = Document(str(out_docx))
    texts = [p.text for p in formatted_doc.paragraphs]
    assert texts[0] == "第一章 绪论"
    assert texts[1] == "1.1 研究背景"
    re_audit = audit_document(out_docx, spec)
    re_modified_ids = {item["id"] for item in re_audit["modified"]}
    assert "margin_top" not in re_modified_ids
    assert "body_font_size_pt" not in re_modified_ids


def test_cli_format_audit_and_format_docx_commands(tmp_path: Path):
    src = _make_sample_thesis(tmp_path / "thesis.docx")
    report_md = tmp_path / "audit.md"

    buf_audit = io.StringIO()
    with redirect_stdout(buf_audit):
        literature.cmd_format_audit(
            argparse.Namespace(
                filepath=str(src),
                template=None,
                spec=None,
                spec_text="正文小四宋体1.5倍行距",
                format="markdown",
                output=str(report_md),
                raw=False,
            )
        )
    audit_json = json.loads(buf_audit.getvalue())
    assert audit_json["status"] == "success"
    assert report_md.is_file()

    buf_fmt = io.StringIO()
    with redirect_stdout(buf_fmt):
        literature.cmd_format_docx(
            argparse.Namespace(
                filepath=str(src),
                template=None,
                spec=None,
                spec_text="正文小四宋体1.5倍行距",
                output=None,
                report_output=None,
                report_format="json",
                raw=False,
            )
        )
    fmt_json = json.loads(buf_fmt.getvalue())
    assert fmt_json["status"] == "success"
    assert Path(fmt_json["output"]).name == "thesis_formatted.docx"
    assert Path(fmt_json["output"]).is_file()


def test_thesis_format_protects_body_lists_backmatter_cover_and_latin_font(tmp_path: Path):
    from docx.enum.section import WD_SECTION
    from docx.oxml.ns import qn

    src = tmp_path / "multisection_thesis.docx"
    doc = Document()
    doc.sections[0].top_margin = Cm(2.0)
    doc.add_paragraph("学校代码：10001")
    doc.add_paragraph("学号：2024001")
    doc.add_paragraph("硕士学位论文")
    doc.add_paragraph("指导教师：李四教授")

    sec2 = doc.add_section(WD_SECTION.NEW_PAGE)
    sec2.top_margin = Cm(1.8)
    doc.add_paragraph("一、绪论")
    doc.add_paragraph("摘要部分应当简明扼要地概括研究问题、数据与主要结论。")
    doc.add_paragraph("1. 本文认为政府应当加大投入，推动数字化转型落地。")
    doc.add_paragraph("参考文献")
    doc.add_paragraph("[1] 张三. 数字化转型研究[J]. 管理世界, 2025(1): 1-15.")
    doc.add_paragraph("致谢")
    doc.add_paragraph("感谢导师在论文撰写过程中的悉心指导。")
    doc.save(str(src))

    spec = load_spec_from_inputs(
        spec_text=(
            "上边距2.5cm，左边距3.0cm；正文小四宋体1.5倍行距首行缩进2字符；"
            "一级标题三号黑体居中；标题自动编号第一章 1.1；页眉：硕士学位论文，带分割线；页脚加页码；"
            "参考文献五号宋体悬挂缩进2字符。"
        )
    )
    out = tmp_path / "multisection_formatted.docx"
    res = format_document(src, out, spec)
    assert res["status"] == "success"
    assert res["applied_changes"]["header_footer"]["skipped_cover_sections"] == 1
    assert res["applied_changes"]["header_footer"]["headers"] == 1

    fdoc = Document(str(out))
    # 所有分节的页边距均应更新为 2.5cm
    for s in fdoc.sections:
        assert abs(s.top_margin.cm - 2.5) <= 0.05
    # 封面节无页眉，正文节有页眉且断开前节链接
    assert not any((p.text or "").strip() for p in fdoc.sections[0].header.paragraphs)
    assert "硕士学位论文" in "".join(p.text for p in fdoc.sections[1].header.paragraphs)
    assert fdoc.sections[1].header.is_linked_to_previous is False
    # 页码域保留 xml:space="preserve"
    footer_xml = fdoc.sections[1].footer._element.xml
    assert 'space="preserve"' in footer_xml

    texts = [p.text for p in fdoc.paragraphs]
    # 正文编号句子和“摘要部分应当...”不得被误判为三级标题或改写编号
    assert "1. 本文认为政府应当加大投入，推动数字化转型落地。" in texts
    assert not any(t.startswith("1.1.1 本文认为") for t in texts)
    # 致谢段落退出参考文献悬挂缩进模式
    ack_body = [p for p in fdoc.paragraphs if "感谢导师" in p.text][0]
    assert ack_body.paragraph_format.first_line_indent.cm > 0
    # 中西文字体分离：东亚字体宋体、拉丁字体 Times New Roman
    body_run = ack_body.runs[0]
    rfonts = body_run._element.rPr.rFonts
    assert rfonts.get(qn("w:eastAsia")) == "宋体"
    assert rfonts.get(qn("w:ascii")) == "Times New Roman"

    # 复审应判定字体与页边距均已达标
    re_audit = audit_document(out, spec)
    re_mod_ids = {item["id"] for item in re_audit["modified"]}
    assert "margin_top" not in re_mod_ids
    assert "body_font_name" not in re_mod_ids
    assert "body_font_size_pt" not in re_mod_ids


def test_template_extraction_captures_direct_formatting_and_header(tmp_path: Path):
    tpl = tmp_path / "school_template.docx"
    doc = Document()
    doc.sections[0].top_margin = Cm(2.8)
    doc.sections[0].header.paragraphs[0].text = "XX大学博士学位论文"
    p_body = doc.add_paragraph()
    r = p_body.add_run("模板正文示例段。")
    r.font.size = Pt(12)
    from docx.oxml.ns import qn
    r._element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "仿宋")
    p_body.paragraph_format.line_spacing = 1.25
    doc.save(str(tpl))

    spec = load_spec_from_inputs(template_path=str(tpl))
    assert abs(spec["margins_cm"]["top"] - 2.8) <= 0.05
    assert spec["body"]["font_name"] == "仿宋"
    assert spec["body"]["line_spacing"] == 1.25
    assert spec["header_text"] == "XX大学博士学位论文"
