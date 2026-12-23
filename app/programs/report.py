"""The readable weekly report: an overview, then one argued chapter per program.

The analytical work (facts per question, evidence ladder, rival hypotheses,
automatic checks) stays in the worksheet; this module turns each program's
worksheet into a short argued chapter, judgment first and facts as support,
and writes an overview across the six programs (user decision 2026-12-03:
"先提出觀點和判斷，再用事實支撐；語言簡潔凝練").

Every chapter is written by the strong-tier model from the chapter's own
facts, which it cites inline as 〔n〕.  Checks in code, as for the worksheet:

- each argued point cites at least one existing fact;
- each number in it appears in the facts it cites (or the week's dates);
  years may come from the writer's own background knowledge;
- no internal labels or jargon (P1-Q2, H2, 證據階梯, 淨支持, 事實3, [3]);
- a confidence level is given.

Failing points carry a ⚠ line, which blocks approval until the analyst fixes
or deletes them.  Citations are renumbered per chapter in reading order and
listed as notes (source, title, date, link) at the end of the chapter.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse

from .. import programs as prog
from ..pilot.weekly import CONFIDENCE, NUMBER_RE

ROOT = Path(__file__).resolve().parents[2]
CHAPTER_PROMPT = ROOT / "prompts" / "report_chapter.md"
OVERVIEW_PROMPT = ROOT / "prompts" / "report_overview.md"
CHINESE_NUMERALS = "一二三四五六七八九十"
CITE_RE = re.compile(r"〔(\d+)〕")
JARGON_RE = re.compile(
    r"(?<![A-Za-z0-9])P\d(?:-Q\d+|-\d+)?(?![0-9A-Za-z])|(?<![A-Za-z0-9])H\d(?![0-9A-Za-z])|證據階梯|证据阶梯|淨支持|净支持|假設矩陣|假设矩阵"
    r"|事[實实]\s*\d+|\[\d+\]"
)
# Defensive phrasing the analyst asked to cut (2026-12-03: "要敢於對局勢下判斷"); uncertainty is
# carried by the confidence label.  Two or more in one argued point, or any in a
# title or lead, is flagged.
HEDGES = tuple(sorted((
    "仍待觀察", "有待觀察", "尚待觀察", "仍需觀察", "值得觀察", "尚難斷定", "難以斷定", "尚難認定", "難以認定",
    "難以確認", "仍難確認", "尚難確認", "不能據此", "不能據以", "不能視為", "不能直接等同", "不能斷言", "不宜",
    "尚不足以", "不足以判定", "不足以證明", "尚難一概而論", "僅屬", "並不等於", "不等於", "尚無正式依據",
    "仍屬評論", "仍屬解讀",
), key=len, reverse=True))
HEDGE_RE = re.compile("|".join(map(re.escape, HEDGES)))
MAX_HEDGES_PER_POINT = 1
WEEK_RE = re.compile(r"(?<=[本上下每當当前該该同次一二兩两三四五六七八九十數数])周")
KIND_LABELS = {"fact": "事實", "attributed_statement": "表態", "allegation": "指控", "interpretation": "評論解讀",
               "plan": "計畫"}


@dataclass(slots=True)
class Section:
    heading: str
    body: str
    confidence: str | None
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Chapter:
    program: str
    title: str = ""
    lead: str = ""
    sections: list[Section] = field(default_factory=list)
    watch: str = ""
    error: str | None = None
    notes: list[str] = field(default_factory=list)   # checks on title, lead and watch

    @property
    def n_flagged(self) -> int:
        return sum(1 for s in self.sections if s.notes) + (1 if self.notes else 0)


@dataclass(slots=True)
class Paragraph:
    text: str
    refs: list[str]
    confidence: str | None
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Overview:
    title: str = ""
    paragraphs: list[Paragraph] = field(default_factory=list)
    error: str | None = None
    notes: list[str] = field(default_factory=list)


def _week_numbers(week: tuple[date, date]) -> set[str]:
    days = [(week[0] + timedelta(days=i)).isoformat() for i in range((week[1] - week[0]).days + 1)]
    found = NUMBER_RE.findall(" ".join(days))
    return set(found) | {str(int(x)) for x in found}


# Thousands separators (3,000 = 3000) and digits that name things rather than count
# them: designations (F-15EX, M109A7, PAC-3, 殲-16, 空警500) and statute sections
# (301條款, 232關稅, 第3條).  Found in the sixth trial, where "逾3000點" was flagged
# against a quote reading "3,000點" and "232配額" against facts naming 232條款.
THOUSANDS_RE = re.compile(r"(?<=\d)[,，](?=\d{3}(?!\d))")
DESIGNATION_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]{1,4}[-‐]?\d+[A-Za-z0-9-]*"
    r"|(?:殲|歼|轟|轰|運|运|直|空警|東風|东风|紅旗|红旗|鷹擊|鹰击)[-‐]?\d+[A-Za-z]*"
)
STATUTE_RE = re.compile(
    r"(?:301|232|201|337|1260H)(?=[^\d，。；、]{0,3}(?:條款|条款|調查|调查|關稅|关税|配額|配额|方案|公聽會|公听会|程序|豁免|案|清單|清单))"
    r"|第\s*\d+\s*(?:條|選[區区]|屆|届)"
)


def _numbers(text: str) -> set[str]:
    text = THOUSANDS_RE.sub("", text or "")
    return set(NUMBER_RE.findall(STATUTE_RE.sub(" ", DESIGNATION_RE.sub(" ", text))))


def _fact_numbers(f: dict) -> set[str]:
    return _numbers(" ".join(str(f.get(k) or "") for k in
                             ("quote", "quantity", "event_date", "action", "actor", "unit", "title")))


def _plain(text: str) -> str:
    return CITE_RE.sub("", text or "")


def _jargon(text: str) -> list[str]:
    return sorted(set(m.group(0) for m in JARGON_RE.finditer(_plain(text))))


def _hedges(text: str) -> list[str]:
    from ..election2026.hanzi_utils import to_traditional

    return [m.group(0) for m in HEDGE_RE.finditer(to_traditional(_plain(text)))]


def _tidy(text) -> str:
    """Model text as rendered: stripped, 週 for the week (the model sometimes writes 周)."""
    return WEEK_RE.sub("週", str(text or "").strip())


# Years the writer may bring from its own knowledge as background (2028大選, 1979年);
# a four-digit number followed by a unit (2000億, 1999架次) is still a figure to check.
YEAR_RE = re.compile(r"(?<![\d.,])(?:19|20)\d{2}(?![\d.,％%億万萬千百元點点架艘人席票個个名件項项倍])")


def _unverified(text: str, allowed: set[str]) -> list[str]:
    """Numbers in the text that the cited material does not contain.

    Digits inside internal labels (H2, P3-Q2) are reported as jargon, not as
    numbers; years are allowed as background knowledge (decided 2026-12-03).
    """
    text = YEAR_RE.sub(" ", JARGON_RE.sub(" ", THOUSANDS_RE.sub("", _plain(text))))
    return sorted({x for x in _numbers(text) if x not in allowed}, key=float)


# ── one chapter ───────────────────────────────────────────────────────


def chapter_payload(pid: str, draft, week: tuple[date, date]) -> dict:
    cfg = prog.program(pid)
    state = draft.state or {}
    tally = state.get("tally") or {}
    ranked = sorted(tally.items(), key=lambda kv: kv[1].get("支持", 0) - kv[1].get("不支持", 0))
    comparison = {}
    if ranked:
        comparison = {"most_supported": cfg["hypotheses"].get(ranked[-1][0], ""),
                      "most_weakened": cfg["hypotheses"].get(ranked[0][0], "")}
    labels = prog.load()["ladder_labels"]
    return {
        "week": [week[0].isoformat(), week[1].isoformat()],
        "questions": [q["text"] for q in cfg["questions"]],
        "worksheet": {"judgments": [{"text": j["text"], "confidence": j.get("confidence")}
                                    for j in state.get("judgments") or []],
                      "explanations_compared": comparison},
        "facts": [{"n": n, "date": f.get("event_date"), "actor": f.get("actor"), "content": f.get("action"),
                   "quantity": f.get("quantity"), "unit": f.get("unit"),
                   "nature": KIND_LABELS.get(f.get("kind") or "", "事實"),
                   "stage": labels.get(f.get("ladder") or "", ""),
                   "quote": f.get("quote"), "source": f.get("source_name"),
                   "outlets": len(f.get("sources") or ()) or 1}
                  for n, f in enumerate(draft.facts, 1)],
    }


def check_chapter(ch: Chapter, facts: list[dict], week: tuple[date, date]) -> None:
    known = set(range(1, len(facts) + 1))
    dates = _week_numbers(week)
    every = set(dates).union(*(_fact_numbers(f) for f in facts)) if facts else set(dates)
    for s in ch.sections:
        cites = [int(x) for x in CITE_RE.findall(s.body)]
        missing = sorted({n for n in cites if n not in known})
        if missing:
            s.notes.append(f"引用不存在的事實 {missing}")
        if not cites:
            s.notes.append("無事實依據：未標注〔n〕")
        allowed = set(dates).union(*(_fact_numbers(facts[n - 1]) for n in cites if n in known))
        bad = _unverified(s.heading + " " + s.body, allowed)
        if bad:
            s.notes.append(f"未核實數字 {bad}")
        jargon = _jargon(s.heading + " " + s.body)
        if jargon:
            s.notes.append(f"含內部標記或術語 {jargon}")
        hedges = _hedges(s.heading + " " + s.body)
        if len(hedges) > MAX_HEDGES_PER_POINT:
            s.notes.append(f"防禦性表述過多 {hedges}：請直接下判斷")
        if s.confidence not in CONFIDENCE:
            s.notes.append("未標把握程度")
        articles = {facts[n - 1].get("url") or f"fact:{n}" for n in cites if n in known}
        if s.confidence == "高" and len(articles) < 2:
            s.notes.append("把握「高」只有 1 篇報導支撐：請降為「中」或補充依據")
    frame = " ".join((ch.title, ch.lead, ch.watch))
    bad = _unverified(frame, every)
    if bad:
        ch.notes.append(f"標題、導語或走勢預判中的未核實數字 {bad}")
    jargon = _jargon(frame)
    if jargon:
        ch.notes.append(f"標題、導語或走勢預判含內部標記或術語 {jargon}")
    hedges = _hedges(ch.title + " " + ch.lead)
    if hedges:
        ch.notes.append(f"標題或導語含防禦性表述 {hedges}：請直接下判斷")


def write_chapter(client, pid: str, draft, week: tuple[date, date]) -> Chapter:
    ch = Chapter(pid)
    if not draft.facts:
        ch.error = "本週無有效事實"
        return ch
    if client is None:
        ch.error = "未配置模型"
        return ch
    cfg = prog.program(pid)
    system = CHAPTER_PROMPT.read_text(encoding="utf-8").format(program_name=cfg["name"])
    result = client.analyze(system, json.dumps(chapter_payload(pid, draft, week), ensure_ascii=False))
    if result.get("status") != "success":
        ch.error = str(result.get("error") or "error")
        return ch
    ch.title = _tidy(result.get("title"))
    ch.lead = _tidy(result.get("lead"))
    ch.watch = _tidy(result.get("watch"))
    for raw in result.get("sections") or []:
        if isinstance(raw, dict) and str(raw.get("body") or "").strip():
            ch.sections.append(Section(_tidy(raw.get("heading")).rstrip("。"), _tidy(raw["body"]),
                                       str(raw.get("confidence") or "").strip() or None))
    if not ch.sections:
        ch.error = "模型未給出分論點"
        return ch
    check_chapter(ch, draft.facts, week)
    return ch


# The Executive Yuan feeds relay ministries' press releases; name the ministry that
# issued it (the sixth trial cited an MND release as 「行政院」).
GOV_PUBLISHERS = {"mnd.gov.tw": "國防部", "mofa.gov.tw": "外交部", "mac.gov.tw": "大陸委員會",
                  "moea.gov.tw": "經濟部", "president.gov.tw": "總統府", "cga.gov.tw": "海洋委員會海巡署",
                  "oca.gov.tw": "海洋委員會", "ndc.gov.tw": "國家發展委員會", "mof.gov.tw": "財政部"}


def _publisher(f: dict) -> str:
    name = f.get("source_name") or "來源不明"
    host = urlparse(f.get("url") or "").hostname or ""
    for domain, ministry in GOV_PUBLISHERS.items():
        if (host == domain or host.endswith("." + domain)) and ministry != name:
            return ministry
    return name


def _note(f: dict) -> str:
    sources = sorted(s for s in (f.get("sources") or ()) if s)
    others = f"等 {len(sources)} 家" if len(sources) > 1 else ""
    when = f.get("event_date") or str(f.get("article_date") or "")[:10] or "日期不明"
    return f"{_publisher(f)}{others}《{f.get('title') or ''}》，{when}。{f.get('url') or ''}"


ELECTION_CYCLE_QUESTIONS = {
    "by_election": [
        "本週各政黨（民進黨、國民黨、民眾黨）在立委補選提名規則、時程與整合上有哪些實質進展？",
        "重點補選選區（如台中、高雄、彰化、雲林、嘉義、金門等）人選浮現、派系博弈與藍白競合格局如何變化？",
        "補選布局如何牽動立法院席次結構與各黨中央權力集中？",
    ],
    "general_2028": [
        "本週各政黨在2028總統初選、提名機制與潛在人選布局上有何實質進展？",
        "2028立委選舉（區域與不分區）提名規則與藍白／綠營整合動向如何？",
        "選戰前期布局如何影響黨內權力結構與朝野攻防？",
    ],
}


def write_election_cycle_chapter(
    client,
    phase_key: str,
    heading: str,
    facts: list[dict],
    group_counts: dict[str, int],
    week: tuple[date, date],
) -> Chapter:
    ch = Chapter("ELECTION_CYCLE")
    if not facts:
        ch.error = "本週無有效事實"
        return ch
    if client is None:
        ch.error = "未配置模型"
        return ch
    payload = {
        "week": [week[0].isoformat(), week[1].isoformat()],
        "questions": ELECTION_CYCLE_QUESTIONS.get(phase_key, []),
        "worksheet": {"judgments": [], "group_distribution": group_counts},
        "facts": [
            {
                "n": n,
                "date": f.get("event_date"),
                "actor": f.get("actor"),
                "content": f.get("action"),
                "quantity": f.get("quantity"),
                "unit": f.get("unit"),
                "nature": KIND_LABELS.get(f.get("kind") or "", "事實"),
                "stage": "",
                "quote": f.get("quote"),
                "source": f.get("source_name"),
                "outlets": len(f.get("sources") or ()) or 1,
            }
            for n, f in enumerate(facts, 1)
        ],
    }
    system = CHAPTER_PROMPT.read_text(encoding="utf-8").format(program_name=f"專題週報：{heading}")
    result = client.analyze(system, json.dumps(payload, ensure_ascii=False))
    if result.get("status") != "success":
        ch.error = str(result.get("error") or "error")
        return ch
    ch.title = _tidy(result.get("title"))
    ch.lead = _tidy(result.get("lead"))
    ch.watch = _tidy(result.get("watch"))
    for raw in result.get("sections") or []:
        if isinstance(raw, dict) and str(raw.get("body") or "").strip():
            ch.sections.append(
                Section(
                    _tidy(raw.get("heading")).rstrip("。"),
                    _tidy(raw["body"]),
                    str(raw.get("confidence") or "").strip() or None,
                )
            )
    if not ch.sections:
        ch.error = "模型未給出分論點"
        return ch
    check_chapter(ch, facts, week)
    return ch


def _render_chapter_body(head: str, ch: Chapter, facts: list[dict], *, empty_note: str, error_hint: str) -> str:
    if ch.error:
        if ch.error == "本週無有效事實":
            return f"{head}\n\n（{empty_note}）"
        return f"{head}\n\n（本章正文未生成：{ch.error}。{error_hint}）"
    # One note per article, numbered in reading order; several facts from the
    # same article share its note.
    order: dict[int, int] = {}
    note_of: dict[str, int] = {}
    first_fact: dict[int, int] = {}
    for text_block in [ch.lead, *(s.body for s in ch.sections), ch.watch]:
        for x in CITE_RE.findall(text_block or ""):
            n = int(x)
            if 1 <= n <= len(facts) and n not in order:
                key = facts[n - 1].get("url") or f"fact:{n}"
                if key not in note_of:
                    note_of[key] = len(note_of) + 1
                    first_fact[note_of[key]] = n
                order[n] = note_of[key]

    def renumber(text: str) -> str:
        text = CITE_RE.sub(lambda m: f"〔{order[int(m.group(1))]}〕" if int(m.group(1)) in order
                           else f"〔?{m.group(1)}〕", text)

        def dedupe(run: re.Match) -> str:
            marks = re.findall(r"〔\??\d+〕", run.group(0))
            return "".join(dict.fromkeys(marks))
        return re.sub(r"(?:〔\??\d+〕)+", dedupe, text)

    L = [head, ""]
    if ch.title:
        L += [f"**{ch.title}**", ""]
    if ch.lead:
        L += [renumber(ch.lead), ""]
    if ch.notes:
        L += [f"⚠ 自動檢查：{'；'.join(ch.notes)}", ""]
    for i, s in enumerate(ch.sections, 1):
        label = f"（{CHINESE_NUMERALS[i - 1] if i <= 10 else i}）"
        L.append(f"**{label}{s.heading}。**{renumber(s.body)}（把握：{s.confidence or '未標'}）")
        if s.notes:
            L.append(f"⚠ 自動檢查：{'；'.join(s.notes)}")
        L.append("")
    if ch.watch:
        L += [f"**走勢預判：**{renumber(ch.watch)}", ""]
    if first_fact:
        L += ["注釋："]
        L += [f"〔{k}〕{_note(facts[n - 1])}" for k, n in sorted(first_fact.items())]
    return "\n".join(L).rstrip()


def render_chapter(index: int, ch: Chapter, facts: list[dict]) -> str:
    cfg = prog.program(ch.program)
    head = f"## {CHINESE_NUMERALS[index - 1]}、{cfg['name']}"
    return _render_chapter_body(
        head,
        ch,
        facts,
        empty_note="本週未見相關新進展。研判要點與事實見工作底稿 worksheet.md。",
        error_hint="研判要點與事實見工作底稿 worksheet.md。",
    )


def render_election_cycle_chapter(heading: str, ch: Chapter, facts: list[dict]) -> str:
    head = f"## 專題週報：{heading}"
    return _render_chapter_body(
        head,
        ch,
        facts,
        empty_note="本週未見相關新進展。",
        error_hint="相關報導索引見工作底稿 worksheet.md。",
    )


# ── overview ──────────────────────────────────────────────────────────


def section_confidence(chapters: dict[str, Chapter]) -> dict[str, str | None]:
    return {f"{pid}-{i}": s.confidence for pid, ch in chapters.items() for i, s in enumerate(ch.sections, 1)}


def section_texts(chapters: dict[str, Chapter]) -> dict[str, str]:
    return {f"{pid}-{i}": f"{s.heading}。{_plain(s.body)}"
            for pid, ch in chapters.items() for i, s in enumerate(ch.sections, 1)}


def write_overview(client, chapters: dict[str, Chapter], items: list[dict], week: tuple[date, date]) -> Overview:
    ov = Overview()
    refs = section_texts(chapters)
    if client is None:
        ov.error = "未配置模型"
        return ov
    if not refs:
        ov.error = "各章均無分論點"
        return ov
    payload = {
        "week": [week[0].isoformat(), week[1].isoformat()],
        "chapters": [{"id": pid, "name": prog.program(pid)["name"], "title": ch.title, "lead": ch.lead,
                      "outlook": ch.watch,
                      "sections": [{"ref": f"{pid}-{i}", "heading": s.heading, "body": _plain(s.body),
                                    "confidence": s.confidence} for i, s in enumerate(ch.sections, 1)]}
                     for pid, ch in chapters.items() if ch.sections],
        "cross_program_items": [{"title": i["title"], "programs": i["programs"]} for i in items],
    }
    result = client.analyze(OVERVIEW_PROMPT.read_text(encoding="utf-8"), json.dumps(payload, ensure_ascii=False))
    if result.get("status") != "success":
        ov.error = str(result.get("error") or "error")
        return ov
    ov.title = _tidy(result.get("title"))
    for raw in result.get("paragraphs") or []:
        if isinstance(raw, dict) and str(raw.get("text") or "").strip():
            ov.paragraphs.append(Paragraph(_tidy(raw["text"]), [str(r) for r in raw.get("refs") or []],
                                           str(raw.get("confidence") or "").strip() or None))
    check_overview(ov, refs, week, section_confidence(chapters))
    return ov


def check_overview(ov: Overview, refs: dict[str, str], week: tuple[date, date],
                   confidences: dict[str, str | None] | None = None) -> None:
    dates = _week_numbers(week)
    rank = {c: i for i, c in enumerate(reversed(CONFIDENCE))}   # 低 0, 中 1, 高 2
    for p in ov.paragraphs:
        cited = [rank[c] for r in p.refs if (c := (confidences or {}).get(r)) in rank]
        if confidences is not None and p.confidence in rank and cited and rank[p.confidence] > max(cited):
            p.notes.append(f"把握「{p.confidence}」高於所引分論點的最高把握：請下調")
        missing = [r for r in p.refs if r not in refs]
        if missing:
            p.notes.append(f"引用不存在的分論點 {missing}")
        if not p.refs:
            p.notes.append("無依據：未引用任何分論點")
        allowed = set(dates).union(*(_numbers(refs.get(r, "")) for r in p.refs))
        bad = _unverified(p.text, allowed)
        if bad:
            p.notes.append(f"未核實數字 {bad}")
        jargon = _jargon(p.text)
        if jargon:
            p.notes.append(f"含內部標記或術語 {jargon}")
        hedges = _hedges(p.text)
        if len(hedges) > MAX_HEDGES_PER_POINT:
            p.notes.append(f"防禦性表述過多 {hedges}：請直接下判斷")
        if p.confidence not in CONFIDENCE:
            p.notes.append("未標把握程度")
    every = set(dates).union(*(_numbers(t) for t in refs.values())) if refs else set(dates)
    bad = _unverified(ov.title, every)
    if bad:
        ov.notes.append(f"總標題中的未核實數字 {bad}")
    if _jargon(ov.title):
        ov.notes.append(f"總標題含內部標記或術語 {_jargon(ov.title)}")
    if _hedges(ov.title):
        ov.notes.append(f"總標題含防禦性表述 {_hedges(ov.title)}：請直接下判斷")


def render_overview(ov: Overview) -> str:
    L = ["## 總論" + (f"：{ov.title}" if ov.title else ""), ""]
    if ov.error:
        return "\n".join(L + [f"（總論未生成：{ov.error}。）"])
    if ov.notes:
        L += [f"⚠ 自動檢查：{'；'.join(ov.notes)}", ""]
    for p in ov.paragraphs:
        chapters = sorted({r.split("-")[0] for r in p.refs if r.split("-")[0] in prog.PROGRAM_IDS})
        see = "、".join(CHINESE_NUMERALS[prog.PROGRAM_IDS.index(c)] for c in chapters)
        L.append(f"{p.text}（{'參見' + see + '；' if see else ''}把握：{p.confidence or '未標'}）")
        if p.notes:
            L.append(f"⚠ 自動檢查：{'；'.join(p.notes)}")
        L.append("")
    return "\n".join(L).rstrip()
