"""Time-switched election cycle section: 立委补选 -> 2028总统、立委选举."""

from datetime import date, datetime, timezone
from pathlib import Path
import tempfile

from docx import Document

from app.election_cycle import (
    classify_cycle_article,
    group_cycle_articles,
    load_election_cycle_config,
    resolve_active_phase,
)
from app.models import Article
from app.word_digest import build_word_digest

CFG = load_election_cycle_config()


def make(title: str, *, summary: str = "", category: str = "politics", url: str | None = None) -> Article:
    u = url or f"https://example.test/{abs(hash((title, category)))}"
    return Article(
        source_id="test_src",
        source_name="聯合新聞網",
        category=category,
        title=title,
        url=u,
        published_at=datetime(2026, 12, 20, 12, 0),
        fetched_at=datetime(2026, 12, 20, 12, 0),
        position=1,
        summary=summary,
    )


def test_phase_switch_by_date():
    assert resolve_active_phase(CFG, date(2026, 12, 20))[0] == "by_election"
    assert resolve_active_phase(CFG, date(2027, 3, 31))[0] == "by_election"
    assert resolve_active_phase(CFG, date(2027, 4, 1))[0] == "general_2028"
    assert resolve_active_phase(CFG, date(2027, 6, 1))[0] == "general_2028"
    # Timezone conversion: 2027-03-31 16:00 UTC == 2027-04-01 00:00 Taipei
    assert resolve_active_phase(CFG, datetime(2027, 3, 31, 16, 0, tzinfo=timezone.utc))[0] == "general_2028"
    assert resolve_active_phase(CFG, datetime(2027, 3, 31, 15, 59, tzinfo=timezone.utc))[0] == "by_election"


def test_env_override(monkeypatch):
    monkeypatch.setenv("ELECTION_CYCLE_PHASE", "general_2028")
    assert resolve_active_phase(CFG, date(2026, 12, 20))[0] == "general_2028"
    monkeypatch.setenv("ELECTION_CYCLE_PHASE", "by_election")
    assert resolve_active_phase(CFG, date(2027, 5, 1))[0] == "by_election"
    monkeypatch.setenv("ELECTION_CYCLE_PHASE", "off")
    assert resolve_active_phase(CFG, date(2026, 12, 20)) == (None, None)


def test_by_election_classification_and_filters():
    phase_cfg = CFG["phases"]["by_election"]
    assert classify_cycle_article(make("8席立委補選　明年3/13投開票"), "by_election", phase_cfg) == "全局动向"
    assert classify_cycle_article(make("鄭光峰爭取高雄立委補選提名"), "by_election", phase_cfg) == "高雄市"
    assert classify_cycle_article(make("國民黨南市立委補選人選　蔡育輝籲徵召謝龍介"), "by_election", phase_cfg) == "台南市"
    assert classify_cycle_article(make("布局立委補選 國民黨中市黨部月底前協調"), "by_election", phase_cfg) == "台中市"
    assert classify_cycle_article(make("彰化第四選區立委補選藍綠人選未定案"), "by_election", phase_cfg) == "彰化縣"
    assert classify_cycle_article(make("金門立委補選傳出多人表態"), "by_election", phase_cfg) == "金門縣"
    # Anti-false-positives
    assert classify_cycle_article(make("水上鄉柳林村長補選結果不變"), "by_election", phase_cfg) is None
    assert classify_cycle_article(make("里長補選投票率僅三成"), "by_election", phase_cfg) is None
    assert classify_cycle_article(make("日本眾議院補選執政黨失利"), "by_election", phase_cfg) is None
    assert classify_cycle_article(make("立法院三讀通過總預算案"), "by_election", phase_cfg) is None


def test_general_2028_classification_and_foreign_exclusion():
    phase_cfg = CFG["phases"]["general_2028"]
    assert classify_cycle_article(make("國民黨2028總統初選民調機制討論"), "general_2028", phase_cfg) == "总统大选"
    assert classify_cycle_article(make("傳國民黨中央點名2028不提名立委人選"), "general_2028", phase_cfg) == "立委选举"
    assert classify_cycle_article(make("盧秀燕：「檢討非逼宮」表態促2028藍白合"), "general_2028", phase_cfg) == "选战综合"
    assert classify_cycle_article(make("劉和然轉任新北捷運董座　牽動侯友宜2028布局"), "general_2028", phase_cfg) == "选战综合"
    # Foreign 2028 races MUST be excluded
    assert classify_cycle_article(make("范斯2028接班光環鬆動！改打民粹牌", category="international"), "general_2028", phase_cfg) is None
    assert classify_cycle_article(make("魯比歐傾向不選2028？彭博：憂川普尾聲不好選"), "general_2028", phase_cfg) is None
    assert classify_cycle_article(make("万斯保守派集会遭嘘 2028选情受考验", category="international"), "general_2028", phase_cfg) is None
    # Retrospective 2024 MUST be excluded
    assert classify_cycle_article(make("回顧2024大選失利原因"), "general_2028", phase_cfg) is None


def test_word_digest_switches_sections_and_deduplicates():
    articles = [
        make("8席立委補選　明年3/13投開票", url="https://x/by1"),
        make("鄭光峰爭取高雄立委補選提名", url="https://x/by2"),
        make("國民黨2028總統初選辦法曝光", url="https://x/g1"),
        make("立法院審查年度預算", url="https://x/p1"),
        make("范斯2028接班光環鬆動", category="international", url="https://x/us1"),
    ]
    with tempfile.TemporaryDirectory() as td:
        p1 = build_word_digest(articles, Path(td), generated_at=datetime(2026, 12, 20, 21, 0), election_cycle_config=CFG)
        texts1 = [p.text for p in Document(str(p1)).paragraphs]
        assert any("一、立委补选" in t for t in texts1)
        assert any("（一）全局动向" in t for t in texts1)
        assert any("（二）高雄市" in t for t in texts1)
        assert not any("2028总统、立委选举" in t for t in texts1)
        # By-election stories appear only once (not duplicated into politics)
        assert sum(1 for t in texts1 if "鄭光峰爭取高雄立委補選提名" in t) == 1

        p2 = build_word_digest(articles, Path(td), generated_at=datetime(2027, 4, 1, 9, 0), election_cycle_config=CFG)
        texts2 = [p.text for p in Document(str(p2)).paragraphs]
        assert any("一、2028总统、立委选举" in t for t in texts2)
        assert any("（一）总统大选" in t for t in texts2)
        assert not any("一、立委补选" in t for t in texts2)
        # US 2028 story stays in international, NOT in 2028 Taiwan section
        i_2028 = next(i for i, t in enumerate(texts2) if "一、2028总统、立委选举" in t)
        i_intl = next(i for i, t in enumerate(texts2) if "国际及两岸新闻" in t)
        assert all("范斯2028" not in t for t in texts2[i_2028:i_intl])
        assert any("范斯2028" in t for t in texts2[i_intl:])

def test_always_show_renders_empty_placeholder():
    articles = [make("立法院審查年度預算", url="https://x/only_p1")]
    with tempfile.TemporaryDirectory() as td:
        p1 = build_word_digest(articles, Path(td), generated_at=datetime(2026, 12, 20, 21, 0), election_cycle_config=CFG)
        texts1 = [p.text for p in Document(str(p1)).paragraphs]
        assert any("一、立委补选" in t for t in texts1)
        assert "本期暂无。" in texts1

        p2 = build_word_digest(articles, Path(td), generated_at=datetime(2027, 4, 1, 9, 0), election_cycle_config=CFG)
        texts2 = [p.text for p in Document(str(p2)).paragraphs]
        assert any("一、2028总统、立委选举" in t for t in texts2)
        assert "本期暂无。" in texts2


def test_summary_related_links_trailer_ignored():
    from app.election_cycle import classify_cycle_article

    cfg = load_election_cycle_config()
    _, by_cfg = resolve_active_phase(cfg, datetime(2026, 12, 20, 9, 0))
    art = Article(
        source_id="nt",
        source_name="Newtalk新聞",
        category="economy",
        title="國泰金前11月海賺1184億！國壽揭3市場因素擾獲利",
        url="https://x/cathay",
        published_at=datetime(2026, 12, 14, 9, 0),
        fetched_at=datetime(2026, 12, 14, 9, 0),
        position=1,
        summary="國泰金控公布11月自結獲利，單月稅後淨利39.1億元。延伸閱讀：是否投入立委補選？張麗善有最新回應！",
    )
    assert classify_cycle_article(art, "by_election", by_cfg) is None


def test_combined_weekly_switches_election_section(tmp_path):
    from datetime import date, timezone
    from app.database import Database
    from app.programs import combined as cb

    class FakeElectionClient:
        model = "fake-flash"

        def analyze(self, system, user):
            if "專題週報：立委補選" in system:
                return {
                    "status": "success",
                    "title": "各黨啟動立委補選提名協調",
                    "lead": "本週補選提名程序正式展開。",
                    "sections": [
                        {
                            "heading": "台北補選登記時程先行公告",
                            "body": "中選會公告台北立委補選登記時程〔1〕，意味選戰節奏提前啟動。",
                            "confidence": "中",
                        }
                    ],
                    "watch": "下階段各黨提名小組會議結論將決定對戰格局。",
                }
            if "專題週報：2028總統、立委選舉" in system:
                return {
                    "status": "success",
                    "title": "藍綠提前啟動2028總統大選布局",
                    "lead": "選戰前期協調已浮上檯面。",
                    "sections": [
                        {
                            "heading": "2028選戰提前開跑",
                            "body": "2028總統大選藍綠布局提前開跑〔1〕，黨內競合升溫。",
                            "confidence": "中",
                        }
                    ],
                    "watch": "後續各黨初選規則將成關鍵信號。",
                }
            if "开篇「总论」" in system:
                return {"status": "success", "title": "總論測試", "paragraphs": []}
            return {"status": "success", "judgments": [], "matrix": [], "sections": []}

    db = Database(tmp_path / "weekly_cycle.db")
    db.connect()
    try:
        dec_dt = datetime(2026, 12, 18, 9, 0)
        apr_dt = datetime(2027, 4, 2, 9, 0)
        db.save_articles([
            Article(
                source_id="s1",
                source_name="中央社",
                category="politics",
                title="中選會公告台北立委補選登記時程",
                url="https://x/by_dec",
                published_at=dec_dt,
                fetched_at=dec_dt,
                position=1,
            ),
            Article(
                source_id="s1",
                source_name="中央社",
                category="politics",
                title="2028總統大選藍綠布局提前開跑",
                url="https://x/gen_apr",
                published_at=apr_dt,
                fetched_at=apr_dt,
                position=2,
            ),
        ])

        # --no-llm path: heading still at top before 總論 and 一、
        d_nollm = cb.build(db.conn, date(2026, 12, 19), use_llm=False, now=datetime(2026, 12, 20, 1, 0, tzinfo=timezone.utc))
        assert d_nollm.markdown.index("## 專題週報：立委補選") < d_nollm.markdown.index("## 總論") < d_nollm.markdown.index("## 一、")
        assert "## 專題索引：立委補選" in d_nollm.files["worksheet.md"]

        # LLM path: full prose at top with 0 warnings
        client = FakeElectionClient()
        d_dec = cb.build(db.conn, date(2026, 12, 19), client=client, now=datetime(2026, 12, 20, 1, 0, tzinfo=timezone.utc))
        assert d_dec.markdown.index("## 專題週報：立委補選") < d_dec.markdown.index("## 總論") < d_dec.markdown.index("## 一、")
        assert "**（一）台北補選登記時程先行公告。**" in d_dec.markdown
        assert "**走勢預判：**" in d_dec.markdown
        assert "注釋：" in d_dec.markdown
        assert "⚠" not in d_dec.markdown
        assert d_dec.n_flagged == 0
        assert "九合一" not in d_dec.markdown
        assert d_dec.state["election_cycle"]["phase"] == "by_election"
        assert d_dec.state["election_cycle"]["total"] == 1

        d_apr = cb.build(db.conn, date(2027, 4, 3), client=client, now=datetime(2027, 4, 4, 1, 0, tzinfo=timezone.utc))
        assert d_apr.markdown.index("## 專題週報：2028總統、立委選舉") < d_apr.markdown.index("## 總論") < d_apr.markdown.index("## 一、")
        assert "立委補選" not in d_apr.markdown
        assert "⚠" not in d_apr.markdown
        assert d_apr.n_flagged == 0
        assert d_apr.state["election_cycle"]["phase"] == "general_2028"
        assert d_apr.state["election_cycle"]["total"] == 1
    finally:
        db.close()


def test_report_constituency_ordinals_and_lead_watch_renumbering():
    from datetime import date
    from app.programs import report as rp

    facts = [
        {"title": "甲", "quote": "甲報導", "source_name": "中央社", "url": "https://x/1", "event_date": "2026-12-18"},
        {"title": "乙", "quote": "乙報導", "source_name": "自由時報", "url": "https://x/2", "event_date": "2026-12-18"},
        {"title": "丙", "quote": "丙報導", "source_name": "聯合報", "url": "https://x/3", "event_date": "2026-12-18"},
    ]
    ch = rp.Chapter(
        program="ELECTION_CYCLE",
        title="測試標題",
        lead="導語引丙〔3〕。",
        sections=[
            rp.Section("台中第7選區與彰化第4選區", "依報導啟動協商〔1〕。", "中"),
            rp.Section("超額數字測試", "宣稱共有99席〔1〕。", "中"),
        ],
        watch="走勢引乙〔2〕。",
    )
    rp.check_chapter(ch, facts, (date(2026, 12, 13), date(2026, 12, 19)))
    assert ch.sections[0].notes == []
    assert any("99" in n for n in ch.sections[1].notes)

    rendered = rp.render_election_cycle_chapter("立委補選", ch, facts)
    assert "導語引丙〔1〕。" in rendered
    assert "依報導啟動協商〔2〕。" in rendered
    assert "走勢引乙〔3〕。" in rendered
    assert "〔1〕聯合報《丙》" in rendered
    assert "〔2〕中央社《甲》" in rendered
    assert "〔3〕自由時報《乙》" in rendered
