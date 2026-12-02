"""The argued report text: defensive phrasing, notes per article, wording fixes."""

from datetime import date

from app.programs import report as rp

WEEK = (date(2026, 11, 22), date(2026, 11, 28))


def fact(n, url, quote="美方已向台灣表達對台政策不變", **over):
    base = {"id": n, "url": url, "title": f"標題{url[-1]}", "source_name": "中央社", "event_date": "2026-11-24",
            "quote": quote, "quantity": None, "action": "表達政策不變", "actor": "外交部"}
    base.update(over)
    return base


def test_defensive_phrasing_is_flagged():
    ch = rp.Chapter("P1", title="美方對台政策仍待觀察", lead="走向尚難斷定。", sections=[
        rp.Section("美方口徑不變", "外交部說美方政策不變〔1〕，這表明北京的說法站不住。", "中"),
        rp.Section("說法仍有分歧", "外交部說美方政策不變〔1〕，但不能據此認定立場未變，仍待觀察。", "中"),
    ])
    rp.check_chapter(ch, [fact(1, "https://x/a")], WEEK)
    assert ch.sections[0].notes == []                       # one decisive point passes
    assert ch.sections[1].notes == ["防禦性表述過多 ['不能據此', '仍待觀察']：請直接下判斷"]
    assert "標題或導語含防禦性表述 ['仍待觀察', '尚難斷定']：請直接下判斷" in ch.notes


def test_notes_are_one_per_article_and_repeated_marks_collapse():
    facts = [fact(1, "https://x/a"), fact(2, "https://x/a"), fact(3, "https://x/b"), fact(4, "https://x/a")]
    ch = rp.Chapter("P1", title="美方口徑未變", lead="導語。", sections=[
        rp.Section("北京說法未獲證實", "新華社如是說〔3〕，美方未確認〔1〕〔2〕〔4〕，外交部亦有說明〔2〕。", "中")],
        watch="預計白宮不會回應。")
    md = rp.render_chapter(1, ch, facts)
    assert "新華社如是說〔1〕，美方未確認〔2〕，外交部亦有說明〔2〕。" in md
    assert md.count("https://x/a") == 1 and md.count("https://x/b") == 1
    assert "〔1〕中央社《標題b》" in md and "〔2〕中央社《標題a》" in md
    assert "**走勢預判：**預計白宮不會回應。" in md


def test_week_is_written_with_the_traditional_character():
    assert rp._tidy(" 本周與上周相比，兩周內 ") == "本週與上週相比，兩週內"
    assert rp._tidy("周邊海域") == "周邊海域"   # 周 as in 周邊 is left alone


def test_high_confidence_needs_two_reports():
    facts = [fact(1, "https://x/a"), fact(2, "https://x/a"), fact(3, "https://x/b")]
    ch = rp.Chapter("P1", title="美方口徑未變", lead="導語。", sections=[
        rp.Section("一篇報導", "外交部說美方政策不變〔1〕〔2〕。", "高"),
        rp.Section("兩篇報導", "外交部說美方政策不變〔1〕〔3〕。", "高"),
    ])
    rp.check_chapter(ch, facts, WEEK)
    assert ch.sections[0].notes == ["把握「高」只有 1 篇報導支撐：請降為「中」或補充依據"]
    assert ch.sections[1].notes == []


def test_overview_confidence_cannot_exceed_its_sources():
    ov = rp.Overview(title="形勢判斷", paragraphs=[
        rp.Paragraph("美方口徑未變。", ["P1-1"], "高"),
        rp.Paragraph("美方口徑未變。", ["P1-1", "P1-2"], "高"),
        rp.Paragraph("美方口徑未變。", ["P1-1"], "中"),
    ])
    refs = {"P1-1": "美方口徑未變。", "P1-2": "美方口徑未變。"}
    rp.check_overview(ov, refs, WEEK, {"P1-1": "中", "P1-2": "高"})
    assert ov.paragraphs[0].notes == ["把握「高」高於所引分論點的最高把握：請下調"]
    assert ov.paragraphs[1].notes == [] and ov.paragraphs[2].notes == []


def test_background_years_are_allowed_but_remembered_figures_are_not():
    allowed = rp._week_numbers(WEEK)
    assert rp._unverified("這為2028年總統大選與2028大選鋪路，1979年台灣關係法仍是基礎。", allowed) == []
    assert rp._unverified("美方曾售台2000億元裝備、1999架次。", allowed) == ["1999", "2000"]
    assert rp._unverified("約300億美元。", allowed) == ["300"]


def test_number_check_ignores_separators_designations_and_statutes():
    facts = [fact(1, "https://x/a", quote="台股早盤一度重挫逾3,000點，川普施壓台積電", title="半導體業備戰232條款")]
    allowed = rp._week_numbers(WEEK) | rp._fact_numbers(facts[0])
    assert rp._unverified("台股重挫逾3000點，台灣將進入232配額協商、爭取232零關稅配額並面對301公聽會。", allowed) == []
    assert rp._unverified("F-15EX、M109A7、PAC-3、殲-16與空警500同時出動，依第3條處理。", allowed) == []
    assert rp._unverified("台股重挫逾4000點。", allowed) == ["4000"]


def test_relayed_ministry_release_names_the_ministry():
    f = fact(1, "https://www.mnd.gov.tw/publication/88360", source_name="行政院", title="國防部新聞稿")
    assert rp._note(f).startswith("國防部《國防部新聞稿》")
    assert rp._note(fact(2, "https://www.ey.gov.tw/x", source_name="行政院")).startswith("行政院《")
