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


OVERVIEW = {"title": "美方決定與島內立法同週推進",
            "paragraphs": [{"text": "美方軍售決定與立法院預算同週出現，對台安全議程由言轉行。", "refs": ["P3-1", "P6-1"],
                            "confidence": "中"}]}
CHAPTER = {"title": "本週出現具約束力的正式決定", "lead": "本週有正式決定，分量重於一般表態。",
           "sections": [{"heading": "正式決定已經作出", "body": "相關機關已作出正式決定〔1〕，後續仍看執行。", "confidence": "中"}],
           "watch": "後續執行情況。"}


class Router:
    """Fake model: extraction, worksheet judgments, chapters and the overview answer by prompt."""
    model = "deepseek-v4-pro"

    def __init__(self, overview=None, chapter=None):
        self.overview = overview if overview is not None else OVERVIEW
        self.chapter = chapter if chapter is not None else CHAPTER
        self.calls = []

    def analyze(self, system, user):
        self.calls.append(system[:30])
        if "事实抽取" in system:
            url = next(u for u in ARTICLES if u in user)
            return {"status": "success", "claims": [ARTICLES[url][3]]}
        if "开篇「总论」" in system:
            return {"status": "success", **self.overview}
        if "一章" in system:
            return {"status": "success", **self.chapter}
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


def test_report_is_argued_prose_and_the_apparatus_goes_to_the_worksheet(db):
    d = cb.build(db.conn, END, client=Router(), now=NOW)
    md = d.markdown
    assert md.startswith("# 六課題綜合研判週報\n\n**2026年11月23日至11月29日**")
    assert "## 總論：美方決定與島內立法同週推進" in md
    assert "美方軍售決定與立法院預算同週出現，對台安全議程由言轉行。（參見三、六；把握：中）" in md
    assert "## 三、美國與盟友防衛支持\n\n**本週出現具約束力的正式決定**\n\n本週有正式決定" in md
    assert "**（一）正式決定已經作出。**相關機關已作出正式決定〔1〕，後續仍看執行。（把握：中）" in md
    assert "**走勢預判：**後續執行情況。" in md
    assert "注釋：\n〔1〕中央社《美國宣布對台軍售 DSCA 通知國會 台灣》，2026-11-27。https://x/p3" in md
    assert "## 二、賴政府國際空間\n\n（本週未見相關新進展。" in md
    for internal in ("證據階梯", "淨支持", "P3-Q2", "### 一、研判要點", "⚠"):
        assert internal not in md
    ws = d.files["worksheet.md"]
    assert ws.startswith("# 六課題綜合研判週報・工作底稿 2026-11-23 至 2026-11-29")
    for heading in ("## 本週概覽", "## 跨課題報導", "## P1 美國對台戰略運用", "## P6 國內政治動態", "### 一、研判要點"):
        assert heading in ws
    assert "| P3 美國與盟友防衛支持 | 1 | 正式決定 |" in ws
    assert "H1 支持實質升級並制度化（淨支持 +1）" in ws
    assert "共機架次" not in md + ws
    assert d.program == "ALL" and set(d.state["programs"]) == {"P1", "P2", "P3", "P4", "P5", "P6"}
    assert d.state["report"]["P3"]["sections"][0]["heading"] == "正式決定已經作出"
    assert d.n_flagged == 0


def test_chapter_and_overview_checks(db):
    chapter = {"title": "軍售規模達H2級別", "lead": "本週出現99億的交易。",
               "sections": [{"heading": "軍售金額達20億美元", "body": "通知金額為20億美元〔1〕。", "confidence": "中"},
                            {"heading": "沒有依據", "body": "這段沒有任何引用。", "confidence": "中"},
                            {"heading": "數字不符", "body": "共涉及77項裝備〔1〕，見P3-Q2。", "confidence": "很高"},
                            {"heading": "引用不存在", "body": "另有決定〔5〕。", "confidence": "低"}]}
    overview = {"title": "形勢總判斷", "paragraphs": [
        {"text": "軍售金額達99億。", "refs": ["P3-1"], "confidence": "高"},
        {"text": "跨課題連動。", "refs": ["P9-1"], "confidence": "低"},
        {"text": "沒有依據的總論。", "refs": [], "confidence": "中"}]}
    d = cb.build(db.conn, END, client=Router(overview, chapter), now=NOW)
    md = d.markdown
    p3 = md[md.index("## 三、"):md.index("## 四、")]
    assert "**（一）軍售金額達20億美元。**通知金額為20億美元〔1〕。（把握：中）\n\n" in p3   # passes every check
    assert "⚠ 自動檢查：無事實依據：未標注〔n〕" in p3
    assert "⚠ 自動檢查：未核實數字 ['77']；含內部標記或術語 ['P3-Q2']；未標把握程度" in p3
    assert "⚠ 自動檢查：引用不存在的事實 [5]" in p3 and "〔?5〕" in p3
    assert "⚠ 自動檢查：標題、導語或走勢預判中的未核實數字 ['99']；標題、導語或走勢預判含內部標記或術語 ['H2']" in p3
    assert "⚠ 自動檢查：把握「高」高於所引分論點的最高把握：請下調；未核實數字 ['99']" in md[:md.index("## 一、")]
    assert "引用不存在的分論點 ['P9-1']" in md and "無依據：未引用任何分論點" in md
    assert d.n_flagged >= 4 + 3   # at least P3: three failing points and the frame; three overview paragraphs


def test_no_model_still_builds_every_chapter(db):
    d = cb.build(db.conn, END, use_llm=False, now=NOW)
    assert "（總論未生成：以 --no-llm 產生。）" in d.markdown
    assert "## 三、美國與盟友防衛支持\n\n（本章正文未生成：以 --no-llm 產生。" in d.markdown
    assert d.files["worksheet.md"].count("### 一、研判要點") == 6


def test_files_approval_and_per_program_revisions(db):
    d1 = cb.build(db.conn, END, client=Router(), now=NOW)
    folder = pw.write_draft(d1, END, now=NOW)
    assert folder.parent.name == "all"
    assert (folder / "worksheet.md").read_text(encoding="utf-8") == d1.files["worksheet.md"]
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
