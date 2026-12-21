"""Paragraph role detection for Chinese thesis formatting."""
from __future__ import annotations

import re
from typing import Iterable, List, Optional, Tuple

RolePair = Tuple[object, str]


def classify_paragraph_roles(paragraphs: Iterable[object]) -> List[RolePair]:
    roles: List[RolePair] = []
    in_references = False
    for paragraph in paragraphs:
        text = _normalize(paragraph.text)
        role = _role_from_style(paragraph) or _role_from_text(text)
        if role == "references_heading":
            in_references = True
            roles.append((paragraph, "references_heading"))
            continue
        if role == "backmatter_heading":
            in_references = False
            roles.append((paragraph, "backmatter_heading"))
            continue
        if in_references and text and not _is_structural_heading(text):
            roles.append((paragraph, "references"))
            continue
        if role in {"level1", "abstract"}:
            in_references = False
        roles.append((paragraph, role or "body"))
    return roles


def style_name_for_role(role: str) -> Optional[str]:
    return {
        "level1": "Heading 1",
        "level2": "Heading 2",
        "level3": "Heading 3",
    }.get(role)


def _role_from_style(paragraph) -> Optional[str]:
    name = (getattr(paragraph.style, "name", "") or "").lower()
    if "heading 1" in name:
        return "level1"
    if "heading 2" in name:
        return "level2"
    if "heading 3" in name:
        return "level3"
    return None


def _looks_like_heading(text: str, max_len: int = 45) -> bool:
    """标题通常较短且不以句末标点结尾，防止将正文长段落或编号论述句误判为各级标题。"""
    if not text or len(text) > max_len:
        return False
    if text[-1] in "。！？；;!?":
        return False
    return True


def _role_from_text(text: str) -> Optional[str]:
    if not text:
        return None
    if re.match(r"^图\s*[\d一二三四五六七八九十]+(?:[-－.]\d+)?\s+", text) and len(text) <= 80:
        return "figure_caption"
    if re.match(r"^表\s*[\d一二三四五六七八九十]+(?:[-－.]\d+)?\s+", text) and len(text) <= 80:
        return "table_caption"
    if re.match(r"^摘\s*要(?:\s*$|\s*[:：])", text):
        return "abstract"
    if re.match(r"^关\s*键\s*词(?:\s*$|\s*[:：])", text):
        return "keywords"
    if re.match(r"^(参考文献|参考资料)\s*$", text):
        return "references_heading"
    if re.match(r"^(致\s*谢|鸣\s*谢|后\s*记|附\s*录(?:\s*[A-Z一二三四五六七八九十\d]+)?|攻读.{0,12}发表.{0,12}(?:论文|成果))\s*$", text):
        return "backmatter_heading"
    if _looks_like_heading(text):
        if re.match(r"^第[一二三四五六七八九十百千0-9]+[章节篇]\s*", text):
            return "level1"
        if re.match(r"^[一二三四五六七八九十]+[、.．]\s*", text):
            return "level1"
        if re.match(r"^\d+\.\d+\.\d+\s+", text):
            return "level3"
        if re.match(r"^\d+\.\d+\s+", text):
            return "level2"
        if re.match(r"^（[一二三四五六七八九十]+）", text):
            return "level2"
        # 纯数字序号（如 1. xxx）易与正文条目混淆：仅在短标题且不含句内逗号/冒号/分号时判为三级标题
        if re.match(r"^\d+[、.．]\s*\S", text) and len(text) <= 30 and not re.search(r"[，,：:；;。！？]", text):
            return "level3"
    return None


def _is_structural_heading(text: str) -> bool:
    return (_role_from_text(text) or "") in {
        "level1", "level2", "level3", "abstract", "keywords", "backmatter_heading",
    }


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())
