"""Combined weekly report: all six research programs in one document.

Decided 2026-12-02 (design doc): one weekly report covering the six programs.
Revised 2026-12-03 after the third trial: the report is an argued text,
judgment first and facts as support, in plain concise prose; the analytical
apparatus moved to a worksheet beside it.

Two files per week, under ``ASSESSMENT_ROOT``/all/<week end>/:

- ``draft.md`` — the report (what the analyst edits, approves and sends):
  **總論** (overview across programs, ``prompts/report_overview.md``), then one
  chapter per program (``prompts/report_chapter.md``): a one-line judgment as
  title, a lead, two to four argued points citing facts as 〔n〕, what to
  watch next, and notes listing the cited reports.  See ``programs.report``.
- ``worksheet.md`` — for the analyst only: overview table (facts, highest
  evidence stage, rising questions, best-supported hypothesis), articles
  spanning programs, and each program's full worksheet (key judgments,
  evidence ladder, hypothesis matrix, facts by question, gaps, sources,
  revision suggestions) from ``programs.weekly``.

Automatic checks mark failing points with ⚠, which blocks approval.  Revision
suggestions compare each program with its part of the last approved combined
report, are numbered across the whole document, and must be decided before
approval.

CLI::

    python -m app.programs.combined generate [--week-ending 2026-11-29] [--no-llm] [--force] [--extract N]
    python -m app.programs.combined approve  --week-ending 2026-11-29 --reviewer NAME
    python -m app.programs.combined revision --week-ending 2026-11-29 --id 3 accept --reviewer NAME
    python -m app.programs.combined status
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone

from .. import programs as prog
from ..pilot import claims as cl
from ..pilot import revisions as pilot_revisions
from ..pilot.weekly import (
    Draft, assessment_dir, decide, decide_revision, write_draft,
)
from . import report as rp
from . import tagging
from . import weekly as gw

PROGRAM = "ALL"
TITLE = "六課題綜合研判週報"

def leading_hypothesis(tally: dict, hypotheses: dict) -> str:
    if not tally:
        return "—"
    best = max(tally.items(), key=lambda kv: (kv[1].get("支持", 0) - kv[1].get("不支持", 0), kv[0]))
    net = best[1].get("支持", 0) - best[1].get("不支持", 0)
    if net <= 0:
        return "無明顯領先"
    return f"{best[0]} {hypotheses.get(best[0], '')}（淨支持 {net:+d}）"


def _top_stage(ladder_top: dict, labels: dict) -> str:
    order = list(labels)
    stages = [s for s in ladder_top.values() if s]
    return labels[max(stages, key=order.index)] if stages else "—"


def _demote(markdown: str) -> str:
    """Drop a chapter draft's title and status lines; shift headings down one level."""
    out = []
    for line in markdown.splitlines():
        if line.startswith("# ") or line.startswith("> 狀態："):
            continue
        out.append("#" + line if line.startswith("#") else line)
    while out and not out[0].strip():
        out.pop(0)
    return "\n".join(out)


def cross_program_items(conn: sqlite3.Connection, start: date, end: date, limit: int = 12) -> list[dict]:
    """Articles that bear on two or more programs this week.

    Articles whose extracted facts (current, not background) fall under two or
    more programs come first; only when no article has such facts does the
    list fall back to keyword tags, which over-match (e.g. promotion ceremonies).
    """
    by_url: dict[str, dict] = {}
    for f in cl.claims_between(conn, start, end, program=None):
        if f.get("background") or f.get("ladder") is None:
            continue
        item = by_url.setdefault(f["url"], {"title": f["title"], "source": f["source_name"], "url": f["url"],
                                             "programs": set(), "date": f.get("article_date") or ""})
        item["programs"].add(f["program"])
    shared = [i for i in by_url.values() if len(i["programs"]) >= 2]
    if shared:
        shared.sort(key=lambda i: i["date"], reverse=True)
        shared.sort(key=lambda i: len(i["programs"]), reverse=True)
        return [{"title": i["title"], "source": i["source"], "url": i["url"], "programs": sorted(i["programs"])}
                for i in shared[:limit]]
    tagging.ensure_table(conn)
    rows = conn.execute(
        "SELECT a.title, a.source_name, a.url, GROUP_CONCAT(t.program) FROM program_tags t "
        "JOIN articles a ON a.url = t.url "
        "WHERE substr(COALESCE(a.published_at, a.fetched_at), 1, 10) BETWEEN ? AND ? "
        "GROUP BY a.url HAVING COUNT(*) >= 2 ORDER BY COUNT(*) DESC, a.published_at DESC LIMIT ?",
        (start.isoformat(), end.isoformat(), limit),
    ).fetchall()
    return [{"title": t, "source": s, "url": u, "programs": sorted(p.split(","))} for t, s, u, p in rows]


def build(conn: sqlite3.Connection, week_ending: date, *, client=None, use_llm: bool = True,
          now: datetime | None = None) -> Draft:
    now = now or datetime.now(timezone.utc)
    cfg_all = prog.load()
    labels = cfg_all["ladder_labels"]
    start = week_ending - timedelta(days=6)
    if use_llm and client is None:
        from ..ai_client import make_client

        client = make_client("weekly_combined", "strong")
    previous = pilot_revisions.previous_approved(assessment_dir(PROGRAM), start.isoformat())

    chapters: dict[str, Draft] = {}
    next_revision = 1
    for pid in prog.PROGRAM_IDS:
        prev_part = None
        if previous and pid in (previous.get("programs") or {}):
            prev_part = {**previous["programs"][pid], "week_end": previous["week_end"]}
        chapters[pid] = gw.build_draft(conn, pid, week_ending, client=client, use_llm=use_llm,
                                       now=now, previous=prev_part, revision_start=next_revision)
        next_revision += len(chapters[pid].revisions)

    week = (start, week_ending)
    items = cross_program_items(conn, start, week_ending)
    prose: dict[str, rp.Chapter] = {}
    for pid, d in chapters.items():
        if not use_llm and d.facts:
            prose[pid] = rp.Chapter(pid, error="以 --no-llm 產生")
        else:
            prose[pid] = rp.write_chapter(client if use_llm else None, pid, d, week)
    overview = rp.write_overview(client, prose, items, week) if use_llm else rp.Overview(error="以 --no-llm 產生")

    revisions = [r for d in chapters.values() for r in d.revisions]
    for pid, d in chapters.items():
        for r in d.revisions:
            if not r["text"].startswith(f"[{pid}]"):
                r["text"] = f"[{pid}] {r['text']}"
    model = getattr(client, "model", None) if use_llm else None
    md = render_report(start, week_ending, overview, prose, chapters, model=model, now=now,
                       open_revisions=len(revisions))
    worksheet = render(start, week_ending, chapters, items, labels, model=model, now=now)
    flagged = (sum(ch.n_flagged for ch in prose.values()) + sum(1 for p in overview.paragraphs if p.notes)
               + (1 if overview.notes else 0))
    state = {
        "programs": {pid: d.state for pid, d in chapters.items()},
        "overview": {"title": overview.title, "error": overview.error,
                     "paragraphs": [{"text": p.text, "refs": p.refs, "confidence": p.confidence}
                                    for p in overview.paragraphs]},
        "report": {pid: {"title": ch.title, "lead": ch.lead, "watch": ch.watch, "error": ch.error,
                         "sections": [{"heading": s.heading, "body": s.body, "confidence": s.confidence}
                                      for s in ch.sections]}
                   for pid, ch in prose.items()},
    }
    error = overview.error if overview.error and overview.error != "各章均無分論點" else None
    return Draft(start.isoformat(), week_ending.isoformat(), md, model, error,
                 sum(d.n_facts for d in chapters.values()), flagged, state=state, revisions=revisions,
                 program=PROGRAM, files={"worksheet.md": worksheet})


def _period(start: date, end: date) -> str:
    tail = f"{end.year}年{end.month}月{end.day}日" if end.year != start.year else f"{end.month}月{end.day}日"
    return f"{start.year}年{start.month}月{start.day}日至{tail}"


def render_report(start, end, overview, prose, chapters, *, model, now, open_revisions=0) -> str:
    stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")
    pending = f"本週另有 {open_revisions} 條修訂建議待決（見工作底稿）。" if open_revisions else ""
    L = [
        f"# {TITLE}",
        "",
        f"**{_period(start, end)}**",
        "",
        f"> 狀態：草稿，待分析員審核。生成於 {stamp} UTC；模型：{model or '未使用'}。"
        f"正文只使用系統已存資料，判斷所依據的報導列於各章注釋；逐條事實、證據階段與假設比較見同一資料夾的工作底稿 worksheet.md。{pending}",
        "",
        rp.render_overview(overview),
    ]
    for i, pid in enumerate(prog.PROGRAM_IDS, 1):
        L += ["", rp.render_chapter(i, prose[pid], chapters[pid].facts)]
    return "\n".join(L).rstrip() + "\n"


def render(start, end, chapters, items, labels, *, model, now) -> str:
    """The analyst's worksheet (worksheet.md); its ⚠ notes are for checking and do not block approval."""
    L = [
        f"# {TITLE}・工作底稿 {start} 至 {end}",
        "",
        f"> 供分析員核對，不發送。生成於 {now.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC；"
        f"模型：{model or '未使用'}。各章事實均附原文引文與出處；正文見同一資料夾的 draft.md。",
        "",
        "## 本週概覽",
        "",
          "| 課題 | 本週事實 | 最高證據階段 | 證據階梯上升的問題 | 最被支持的假設 | ⚠ | 待決修訂 |",
          "|---|---|---|---|---|---|---|"]
    for pid, d in chapters.items():
        cfg = prog.program(pid)
        climbs = "、".join(d.state.get("ladder_climbs") or []) or "—"
        L.append(f"| {pid} {cfg['name']} | {d.n_facts} | {_top_stage(d.state.get('ladder_top') or {}, labels)} | "
                 f"{climbs} | {leading_hypothesis(d.state.get('tally') or {}, cfg['hypotheses'])} | "
                 f"{d.n_flagged} | {len(d.revisions)} |")
    L += ["", "## 跨課題報導", ""]
    L += [f"- [{'、'.join(i['programs'])}] {i['title']}（{i['source']}）{i['url']}" for i in items] or ["- 本週無同時屬於兩個以上課題的報導。"]
    for pid, d in chapters.items():
        L += ["", f"## {pid} {prog.program(pid)['name']}", "", _demote(d.markdown)]
    return "\n".join(L).rstrip() + "\n"


def topup_extraction(conn: sqlite3.Connection, week_ending: date, per_program: int, *, client=None,
                     now: datetime | None = None) -> dict:
    """Extract the week's most relevant not-yet-extracted articles for every program."""
    from ..pilot import claims as cl

    now = now or datetime.now(timezone.utc)
    start = week_ending - timedelta(days=6)
    days = max(7, (now.date() - start).days + 1)
    out = {}
    for pid in prog.PROGRAM_IDS:
        out[pid] = cl.run_extraction(conn, days=days, limit=per_program, client=client, now=now, program=pid,
                                     until=week_ending)
        if out[pid].get("status") in ("budget_exceeded", "no_model_configured"):
            break
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.programs.combined")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("generate", "approve", "reject", "revision"):
        p = sub.add_parser(name)
        p.add_argument("--week-ending", type=date.fromisoformat,
                       help="YYYY-MM-DD, last day of the week (default: last Saturday, Taipei)")
        if name == "generate":
            p.add_argument("--no-llm", action="store_true")
            p.add_argument("--extract", type=int, default=0, metavar="N",
                           help="first extract up to N of the week's most relevant articles per program (AI budget)")
            p.add_argument("--force", action="store_true")
            p.add_argument("--db")
        elif name == "revision":
            p.add_argument("--id", type=int, required=True)
            p.add_argument("decision", choices=("accept", "dismiss"))
            p.add_argument("--reviewer", required=True)
            p.add_argument("--note", default="")
        else:
            p.add_argument("--reviewer", required=True)
            p.add_argument("--note", default="")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    from ..time_utils import TAIPEI
    from .delivery import last_saturday

    if args.cmd == "status":
        root = assessment_dir(PROGRAM)
        for path in sorted(root.glob("*/meta.json")) if root.exists() else []:
            m = json.loads(path.read_text(encoding="utf-8"))
            open_r = sum(1 for r in m.get("revisions") or [] if r.get("status") == "open")
            print(f"{m['week_start']} – {m['week_end']}  {m['status']:<8} facts={m['facts']} "
                  f"flagged={m['flagged_judgments']} open_revisions={open_r} {m.get('reviewer') or ''}")
        return 0
    week_ending = args.week_ending or last_saturday(datetime.now(TAIPEI).date())
    if args.cmd == "generate":
        from ..database import Database
        from ..settings import get_settings

        with Database(args.db or get_settings().news_db_path) as db:
            if args.extract > 0 and not args.no_llm:
                print(topup_extraction(db.conn, week_ending, args.extract))
            draft = build(db.conn, week_ending, use_llm=not args.no_llm)
        folder = write_draft(draft, week_ending, force=args.force)
        print(f"Draft written: {folder / 'draft.md'}  worksheet: {folder / 'worksheet.md'}  (facts={draft.n_facts}, flagged={draft.n_flagged}, "
              f"revisions={len(draft.revisions)}{', overview not generated: ' + draft.judgment_error if draft.judgment_error else ''})")
        return 0
    if args.cmd == "revision":
        r = decide_revision(week_ending, args.id, "accepted" if args.decision == "accept" else "dismissed",
                            args.reviewer, args.note, program=PROGRAM)
        print(f"R{r['id']} {r['status']} by {r['decided_by']}")
        return 0
    meta = decide(week_ending, "approved" if args.cmd == "approve" else "rejected", args.reviewer, args.note,
                  program=PROGRAM)
    print(f"{meta['status']} by {meta['reviewer']}; edit ratio {meta['edit_ratio']:.1%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
