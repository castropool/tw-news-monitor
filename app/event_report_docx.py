"""Official GB-standard Word (.docx) renderer for 突发事件专报 (pure internal briefing).

Typography specification (user requirement 2026-12-21):
  - 文章大标题：方正小标宋简体 二号 (22 pt)，西文 Times New Roman 二号
  - 一级标题：黑体 三号 (16 pt)，西文 Times New Roman 三号
  - 二级标题：楷体_GB2312 三号 (16 pt)，西文 Times New Roman 三号
  - 正文：中文 仿宋_GB2312 三号 (16 pt)，西文 Times New Roman 三号
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt

from .programs import report as rpt

TITLE_CN_FONT = "方正小标宋简体"
H1_CN_FONT = "黑体"
H2_CN_FONT = "楷体_GB2312"
BODY_CN_FONT = "仿宋_GB2312"
WESTERN_FONT = "Times New Roman"

SIZE_ERHAO = Pt(22)   # 二号
SIZE_SANHAO = Pt(16)  # 三号
LINE_SPACING = Pt(28)

_H2_STANDALONE_RE = re.compile(r"^(?:###\s*)?(（[一二三四五六七八九十]+）.+)$")
_H2_INLINE_RE = re.compile(r"^(（[一二三四五六七八九十]+）[^。\n]{1,40}。)(.+)$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ANY_CITE_RE = re.compile(r"〔\??\d+〕")
_DISCLAIMER_RE = re.compile(r"^以下为基于公开事实的研判推演[。：:]?$")


def _clean_text(text: str) -> str:
    s = _BOLD_RE.sub(r"\1", (text or "").strip())
    s = _ANY_CITE_RE.sub("", s)
    s = s.replace("「", "“").replace("」", "”").replace("『", "‘").replace("』", "’")
    return s.strip()


def _set_run_font(run, cn_font: str, size: Pt, *, bold: bool = False) -> None:
    run.font.name = WESTERN_FONT
    run.font.size = size
    run.bold = bold
    rpr = run._r.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    rfonts.set(qn("w:ascii"), WESTERN_FONT)
    rfonts.set(qn("w:hAnsi"), WESTERN_FONT)
    rfonts.set(qn("w:cs"), WESTERN_FONT)
    rfonts.set(qn("w:eastAsia"), cn_font)
    half_pts = str(int(round(size.pt * 2)))
    for tag in ("w:sz", "w:szCs"):
        el = rpr.find(qn(tag))
        if el is None:
            el = OxmlElement(tag)
            rpr.append(el)
        el.set(qn("w:val"), half_pts)


def _format_para(
    p,
    *,
    align=WD_ALIGN_PARAGRAPH.JUSTIFY,
    first_indent: Pt | None = Pt(32),
    space_before: Pt = Pt(0),
    space_after: Pt = Pt(0),
    line_spacing: Pt = LINE_SPACING,
    keep_with_next: bool = False,
) -> None:
    fmt = p.paragraph_format
    fmt.alignment = align
    fmt.first_line_indent = first_indent
    fmt.space_before = space_before
    fmt.space_after = space_after
    fmt.line_spacing_rule = WD_LINE_SPACING.EXACTLY
    fmt.line_spacing = line_spacing
    fmt.keep_with_next = keep_with_next


def _add_title(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    _format_para(
        p,
        align=WD_ALIGN_PARAGRAPH.CENTER,
        first_indent=Pt(0),
        space_before=Pt(0),
        space_after=Pt(14),
        line_spacing=Pt(32),
        keep_with_next=True,
    )
    run = p.add_run(_clean_text(text))
    _set_run_font(run, TITLE_CN_FONT, SIZE_ERHAO, bold=False)


def _add_h1(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    _format_para(
        p,
        align=WD_ALIGN_PARAGRAPH.LEFT,
        first_indent=Pt(32),
        space_before=Pt(6),
        space_after=Pt(0),
        line_spacing=LINE_SPACING,
        keep_with_next=True,
    )
    run = p.add_run(_clean_text(text))
    _set_run_font(run, H1_CN_FONT, SIZE_SANHAO, bold=False)


def _add_h2(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    _format_para(
        p,
        align=WD_ALIGN_PARAGRAPH.LEFT,
        first_indent=Pt(32),
        space_before=Pt(0),
        space_after=Pt(0),
        line_spacing=LINE_SPACING,
        keep_with_next=True,
    )
    run = p.add_run(_clean_text(text).rstrip("。"))
    _set_run_font(run, H2_CN_FONT, SIZE_SANHAO, bold=False)


def _add_body(doc: Document, text: str) -> None:
    p = doc.add_paragraph()
    _format_para(
        p,
        align=WD_ALIGN_PARAGRAPH.JUSTIFY,
        first_indent=Pt(32),
        space_before=Pt(0),
        space_after=Pt(0),
        line_spacing=LINE_SPACING,
    )
    run = p.add_run(_clean_text(text))
    _set_run_font(run, BODY_CN_FONT, SIZE_SANHAO, bold=False)


def _add_section_text(doc: Document, raw: str) -> None:
    for line in (raw or "").splitlines():
        cleaned = _clean_text(line)
        if not cleaned or _DISCLAIMER_RE.match(cleaned):
            continue
        m_standalone = _H2_STANDALONE_RE.match(cleaned)
        if m_standalone and len(cleaned) <= 60 and not cleaned.endswith("。"):
            _add_h2(doc, m_standalone.group(1))
            continue
        m_inline = _H2_INLINE_RE.match(cleaned)
        if m_inline:
            p = doc.add_paragraph()
            _format_para(
                p,
                align=WD_ALIGN_PARAGRAPH.JUSTIFY,
                first_indent=Pt(32),
                line_spacing=LINE_SPACING,
            )
            r_head = p.add_run(m_inline.group(1))
            _set_run_font(r_head, H2_CN_FONT, SIZE_SANHAO, bold=False)
            r_body = p.add_run(m_inline.group(2))
            _set_run_font(r_body, BODY_CN_FONT, SIZE_SANHAO, bold=False)
            continue
        if m_standalone and len(cleaned) <= 60:
            _add_h2(doc, m_standalone.group(1))
            continue
        _add_body(doc, cleaned)


def build_event_report_docx(
    rep,
    material: dict,
    cfg: dict,
    now: datetime,
    out_path: Path,
    *,
    parts_spec: tuple[tuple[str, str], ...],
) -> Path:
    """Write a pure official GB-formatted .docx without citations or source lists."""
    doc = Document()

    sec = doc.sections[0]
    sec.page_width = Mm(210)
    sec.page_height = Mm(297)
    sec.top_margin = Mm(37)
    sec.bottom_margin = Mm(35)
    sec.left_margin = Mm(28)
    sec.right_margin = Mm(26)

    normal = doc.styles["Normal"]
    normal.font.name = WESTERN_FONT
    normal.font.size = SIZE_SANHAO
    rpr = normal.element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    rfonts.set(qn("w:ascii"), WESTERN_FONT)
    rfonts.set(qn("w:hAnsi"), WESTERN_FONT)
    rfonts.set(qn("w:cs"), WESTERN_FONT)
    rfonts.set(qn("w:eastAsia"), BODY_CN_FONT)

    _add_title(doc, rep.title or material.get("title") or "突发事件专报")
    lead = _clean_text(getattr(rep, "summary", "") or "")
    if lead:
        _add_body(doc, lead)

    headings = getattr(rep, "headings", None) or {}
    for i, (key, default_label) in enumerate(parts_spec):
        h_text = _clean_text(headings.get(key) or default_label).rstrip("。")
        _add_h1(doc, f"{rpt.CHINESE_NUMERALS[i]}、{h_text}")
        _add_section_text(doc, rep.parts.get(key, ""))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out_path))
    return out_path
