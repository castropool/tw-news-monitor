"""Combined six-program weekly report: summary checks, overview, chapters, revisions, approval."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app.database import Database
from app.models import Article
from app.pilot import claims as cl
from app.pilot import weekly as pw
from app.programs import combined as cb
from app.programs import tagging

NOW = datetime(2026, 11, 30, 1, tzinfo=timezone.utc)
END = date(2026, 11, 29)
ARTICLES = {
    "https://x/p3": ("international", "美國宣布對台軍售 DSCA 通知國會 台灣", "美國國防安全合作署今日通知國會，擬對台出售價值20億美元的防空系統。",
                     dict(claim_type="decision", kind="fact", ladder="decision", actor="美國國防安全合作署",
                          action="通知國會對台軍售", quantity=20, unit="億美元", event_date="2026-11-27",
                          question_ids=["P3-Q2"], quote="美國國防安全合作署今日通知國會")),
    "https://x/p6": ("politics", "立法院三讀國防特別預算 國民黨 民眾黨 黨團協商", "立法院今日三讀通過國防特別預算，國民黨與民眾黨黨團協商後支持。",
                     dict(claim_type="vote", kind="fact", ladder="decision", actor="立法院", action="三讀國防特別預算",
                          event_date="2026-11-28", question_ids=["P6-Q3"], quote="立法院今日三讀通過國防特別預算")),
}


class Router:
    """Fake model: extraction, chapter drafts and the summary answer by prompt."""
    model = "deepseek-v4-pro"

    def __init__(self, summary=None):
        self.summary = summary if summary is not None else []
        self.calls = []

    def analyze(self, system, user):
        self.calls.append(system[:30])
        if "事实抽取" in system:
            url = next(u for u in ARTICLES if u in user)
            return {"status": "success", "claims": [ARTICLES[url][3]]}
        if "跨课题总结" in system:
            return {"status": "success", "summary": self.summary}
        payload = json.loads(user)
        if not payload["facts"]:
            return {"status": "success", "judgments": [], "matrix": []}
        return {"status": "success",
                "judgments": [{"text": "本週出現正式決定層級的事實。", "citations": [1], "uses_data": True, "confidence": "中"}],
                "matrix": [{"fact": 1, "H1": "+", "H2": "-", "H3": "0", "H4": "0"}]}


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "n.db")
    d.connect()
    for url, (cat, title, text, _) in ARTICLES.items():
        when = datetime(2026, 11, 27, 9)
        d.save_articles([Article(source_id="s", source_name="中央社", category=cat, title=title, url=url,
                                 published_at=when, fetched_at=when, position=1)])
        d.save_article_texts({url: text}, extractor="t", fetched_at=NOW)
    tagging.tag_range(d.conn, datetime(2026, 11, 20, tzinfo=timezone.utc), NOW, now=NOW)
    for pid in ("P1", "P3", "P6"):
        cl.run_extraction(d.conn, client=Router(), now=NOW, program=pid, days=10)
    yield d
    d.close()


def test_structure_overview_and_chapters(db):
    d = cb.build(db.conn, END, client=Router([{"text": "美方軍售決定與立法院預算同週出現。", "refs": ["P3-1", "P6-1"],
                                               "confidence": "中"}]), now=NOW)
    md = d.markdown
    assert md.startswith("# 六課題綜合研判週報（草稿）2026-11-23 至 2026-11-29")
    for heading in ("## 跨課題總結", "## 本週概覽", "## 跨課題事件", "## P1 美國對台戰略運用", "## P4 台海安全與突發情勢",
                    "## P6 國內政治動態"):
        assert heading in md
    assert "1. 美方軍售決定與立法院預算同週出現。 [P3-1][P6-1]（把握：中）" in md
    assert "| P3 美國與盟友防衛支持 | 1 | 正式決定 |" in md
    assert "H1 支持實質升級並制度化（淨支持 +1）" in md
    assert "### 一、研判要點" in md and "\n# 美國與盟友" not in md  # chapter headings demoted, titles dropped
    assert "共機架次" not in md
    assert d.program == "ALL" and set(d.state["programs"]) == {"P1", "P2", "P3", "P4", "P5", "P6"}


def test_summary_checks(db):
    d = cb.build(db.conn, END, client=Router([
        {"text": "軍售金額達99億。", "refs": ["P3-1"], "confidence": "高"},
        {"text": "跨課題連動。", "refs": ["P9-1"], "confidence": "低"},
        {"text": "沒有依據的總結。", "refs": [], "confidence": "中"},
    ]), now=NOW)
    md = d.markdown
    assert "⚠ 自動檢查：未核實數字 ['99']" in md
    assert "引用不存在的要點 ['P9-1']" in md and "無依據：未引用任何課題要點" in md
    assert d.n_flagged >= 3


def test_no_model_still_builds_every_chapter(db):
    d = cb.build(db.conn, END, use_llm=False, now=NOW)
    assert "（未生成：以 --no-llm 產生。）" in d.markdown and d.markdown.count("### 一、研判要點") == 6


def test_files_approval_and_per_program_revisions(db):
    d1 = cb.build(db.conn, END, client=Router([{"text": "總結。", "refs": ["P3-1"], "confidence": "中"}]), now=NOW)
    folder = pw.write_draft(d1, END, now=NOW)
    assert folder.parent.name == "all"
    assert pw.decide(END, "approved", "analyst", now=NOW, program="ALL")["status"] == "approved"
    # Next week: the P3 fact cited by last week's approved P3 judgment is rejected.
    p3_claim = pw.read_meta(END, "ALL")["programs"]["P3"]["fact_claim_ids"][0]
    cl.set_review(db.conn, p3_claim, "rejected", "analyst")
    nxt = END + timedelta(days=7)
    d2 = cb.build(db.conn, nxt, use_llm=False, now=NOW)
    texts = [r["text"] for r in d2.revisions]
    assert any(t.startswith("[P3]") and "已被駁回或失效" in t for t in texts)
    assert [r["id"] for r in d2.revisions] == list(range(1, len(d2.revisions) + 1))
    pw.write_draft(d2, nxt, now=NOW)
    with pytest.raises(RuntimeError, match="revision suggestions still open"):
        pw.decide(nxt, "approved", "analyst", program="ALL")
    for r in d2.revisions:
        pw.decide_revision(nxt, r["id"], "accepted", "analyst", program="ALL")
    assert pw.decide(nxt, "approved", "analyst", program="ALL")["status"] == "approved"


def test_cross_program_items(db):
    items = cb.cross_program_items(db.conn, END - timedelta(days=6), END)
    assert any(set(i["programs"]) >= {"P1", "P3"} for i in items)


def test_cli_generate_and_status(db, capsys):
    path = str(db._db_path)
    db.close()
    assert cb.main(["generate", "--week-ending", END.isoformat(), "--no-llm", "--db", path]) == 0
    assert cb.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Draft written" in out and "2026-11-23 – 2026-11-29  draft" in out
    db.connect()
